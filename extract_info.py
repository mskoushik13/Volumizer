import os
import logging
from flask import Flask, request, jsonify
import requests
import urllib3
from pathlib import Path
from configparser import ConfigParser
from ddl_extractor import create_mysql_engine, get_table_ddls
from env_parser import extract_source_config, extract_target_config, extract_pii_columns
from sample_data_extractor import get_sample_data, get_actual_record_counts, get_source_data
from graph import volumizer_app
from utils.api_client import call_event_status, call_load_monitor
# Disable SSL warning
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
log = logging.getLogger("VOLUMIZER_API")

app = Flask(__name__)

# Load config
config = ConfigParser()
CONFIG_PATH = Path(os.getenv("CONFIG_PATH", "")) if os.getenv("CONFIG_PATH") else Path(__file__).with_name("configvolNew.ini")
if CONFIG_PATH.exists():
    config.read(CONFIG_PATH)
else:
    print(f"[WARN] Config file not found at {CONFIG_PATH}, falling back to environment variables.")

GET_ENV_URL = os.getenv("GET_ENV_URL") or config.get("url_db", "url", fallback=None)

if not GET_ENV_URL:
    raise ValueError("GET_ENV_URL must be provided as an environment variable or in config file under [url_db] url")

DEFAULT_BATCH_SIZE = int(os.getenv("DEFAULT_BATCH_SIZE", "10000"))
DEFAULT_SAMPLE_LIMIT = int(os.getenv("DEFAULT_SAMPLE_LIMIT", "5"))


# ==============================
# API CALL (CORRECT - YOUR SYSTEM)
# ==============================
def get_environment(request_id):

    response = requests.get(
        GET_ENV_URL,
        json={"RequestId": request_id},   # 🔥 IMPORTANT (from your code)
        verify=False,
        timeout=30
    )

    response.raise_for_status()
    return response.json()


# ==============================
# EXTRACT TABLES
# ==============================
def extract_tables(payload):
    return [
        item.get("Table")
        for item in payload.get("_hierarchyList", [])
        if item.get("Table")
    ]


def parse_bool_flag(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"true", "1", "yes", "y", "on"}


def parse_load_mode(value):
    if value is None:
        return "append"

    normalized = str(value).strip().lower()
    if normalized in {"append", "replace"}:
        return normalized
    raise ValueError("LoadMode must be either 'append' or 'replace'")


def build_result(mode, source_config, target_config, tables, source_data, final_state):
    row_counts = {t: len(rows) for t, rows in final_state.get("generated_data", {}).items()}
    result = {
        "mode": mode,
        "source_schema": source_config["database"],
        "target_schema": target_config["database"],
        "tables": tables,
        "spec": final_state.get("spec_json", {}),
        "spec_validation_report": final_state.get("spec_validation_report", {}),
        "validation_report": final_state.get("validation_report", {}),
        "generated_row_counts": row_counts,
        "errors": final_state.get("errors", []),
        "table_status": {}  # Add table-level status tracking
    }

    if mode == "volumizer":
        result["message"] = "Source rows copied to target and extra volumized rows attempted for target database load"
        result["source_row_counts"] = {t: len(rows) for t, rows in source_data.items()}
        result["target_load_row_counts"] = {
            t: len(source_data.get(t, [])) + row_counts.get(t, 0)
            for t in tables
        }
    else:
        result["message"] = "Synthetic rows attempted for target database load without copying source rows"

    return result, 200


def _prepare_common_context(payload):
    # Step 1: Extract RequestId
    request_id = payload.get("RequestId")

    if not request_id:
        return {"error": "RequestId missing"}, 400

    # Step 2: Get environment
    env = get_environment(request_id)

    # Step 3: Extract configs dynamically
    source_config = extract_source_config(env)
    target_config = extract_target_config(env)
    pii_columns = extract_pii_columns(env)

    print("\nSOURCE CONFIG:", source_config)
    print("TARGET CONFIG:", target_config)
    print("PII COLUMNS:", pii_columns)

    # Step 4: Extract tables from source selection
    tables = extract_tables(payload)
    if not tables:
        return {"error": "No source tables found in _hierarchyList"}, 400

    multiplier = int(payload.get("RecordCount", payload.get("record_count", 1)))
    load_mode = parse_load_mode(payload.get("LoadMode", payload.get("load_mode")))
    truncate_target_tables = parse_bool_flag(
        payload.get("TruncateTargetTables", payload.get("truncate_target_tables")),
        default=False
    )
    if load_mode == "replace":
        truncate_target_tables = True

    sample_limit = int(payload.get("SampleLimit", payload.get("sample_limit", DEFAULT_SAMPLE_LIMIT)))

    # Step 5: Create source DB connection
    engine = create_mysql_engine(source_config)

    # Step 6: Fetch source DDL + sample rows
    ddl_map = get_table_ddls(engine, tables)
    sample_data = get_sample_data(engine, tables, limit=sample_limit)
    source_counts = get_actual_record_counts(engine, tables)

    return {
        "tables": tables,
        "multiplier": multiplier,
        "source_counts": source_counts,
        "source_config": source_config,
        "target_config": target_config,
        "truncate_target_tables": truncate_target_tables,
        "load_mode": load_mode,
        "ddl_map": ddl_map,
        "sample_data": sample_data,
        "pii_columns": pii_columns,
        "batch_size": int(payload.get("BatchSize", payload.get("batch_size", DEFAULT_BATCH_SIZE)))
    }, 200


def run_generate(payload):
    common_state, status_code = _prepare_common_context(payload)
    if status_code != 200:
        return common_state, status_code

    request_id = payload.get("RequestId")
    table_id_map = {
        item["Table"]: item["TableId"]
        for item in payload.get("_hierarchyList", [])
    }
    
    initial_state = {
        **common_state,
        "request_id": request_id,  # 🔥 CRITICAL: Pass request_id to pipeline
        "table_id_map": table_id_map,
        "source_data": {},
        "dependency_order": [],
        "generated_data": {},
        "validation_report": {},
        "spec_validation_report": {},
        "errors": [],
        "retry_count": 0,
        "batch_size": common_state.get("batch_size", DEFAULT_BATCH_SIZE),
        "spec_file_path": ""
    }

    print("Starting Ai Generate Graph Workflow...")
    final_state = volumizer_app.invoke(initial_state)

    return build_result(
        "generate",
        common_state["source_config"],
        common_state["target_config"],
        common_state["tables"],
        {},
        final_state
    )


def run_volumizer(payload):
    common_state, status_code = _prepare_common_context(payload)
    if status_code != 200:
        return common_state, status_code

    source_data = get_source_data(
        create_mysql_engine(common_state["source_config"]),
        common_state["tables"]
    )

    request_id = payload.get("RequestId")
    table_id_map = {
        item["Table"]: item["TableId"]
        for item in payload.get("_hierarchyList", [])
    }
    
    # Step 7: Build Initial State & Run Graph
    initial_state = {
        **common_state,
        "request_id": request_id,  # 🔥 CRITICAL: Pass request_id to pipeline
        "table_id_map": table_id_map,
        "source_data": source_data,
        "dependency_order": [],
        "generated_data": {},
        "validation_report": {},
        "spec_validation_report": {},
        "errors": [],
        "retry_count": 0,
        "batch_size": common_state.get("batch_size", DEFAULT_BATCH_SIZE),
        "spec_file_path": ""
    }

    print("Starting Ai Volumizer Graph Workflow...")
    final_state = volumizer_app.invoke(initial_state)

    result, status_code = build_result(
        "volumizer",
        common_state["source_config"],
        common_state["target_config"],
        common_state["tables"],
        source_data,
        final_state
    )
    result["load_mode"] = common_state["load_mode"]
    result["truncate_target_tables"] = common_state["truncate_target_tables"]
    return result, status_code


# ==============================
# MAIN API
# ==============================
@app.route("/generate", methods=["POST"])
def generate():
    request_id = None
    result = None
    
    try:
        payload = request.json

        state = {}
        state["request_id"] = payload.get("RequestId")
        state["table_id_map"] = {
            item["Table"]: item["TableId"]
            for item in payload.get("_hierarchyList", [])
        }

        print("ENTRY RequestId:", state["request_id"])
        print("TABLE MAP:", state["table_id_map"])

        request_id = state["request_id"]
        
        log.info(f"========== VOLUMIZER GENERATE START ==========")
        log.info(f"RequestID: {request_id}")
        
        result, status_code = run_generate(payload)
        
        # ✅ EventStatus Success (StatusId = 2)
        call_event_status(request_id, status_id=2)
        print(call_event_status(request_id, status_id=2))
        
        log.info(f"========== VOLUMIZER GENERATE COMPLETE ==========")
        return jsonify(result), status_code

    except Exception as e:
        log.error(f"Generate failed: {str(e)}")
        
        # ❌ EventStatus Failure (StatusId = 3)
        call_event_status(request_id, status_id=3)
        print(call_event_status(request_id, status_id=3))
        return jsonify({"error": str(e)}), 500
    
    finally:
        # ✅ LoadMonitor always called
        tables = result.get("tables", []) if result else []
        total_tables = len(tables)
        completed_count = total_tables if result and (result.get("errors") is None or len(result.get("errors", [])) == 0) else 0
        aborted_count = len(result.get("errors", [])) if result and result.get("errors") else 0
        call_load_monitor(request_id, total_tables, completed_count, aborted_count)


@app.route("/volumizer", methods=["POST"])
def volumizer():
    request_id = None
    result = None
    
    try:
        payload = request.json

        state = {}
        state["request_id"] = payload.get("RequestId")
        state["table_id_map"] = {
            item["Table"]: item["TableId"]
            for item in payload.get("_hierarchyList", [])
        }

        print("ENTRY RequestId:", state["request_id"])
        print("TABLE MAP:", state["table_id_map"])

        request_id = state["request_id"]
        
        log.info(f"========== VOLUMIZER VOLUMIZE START ==========")
        log.info(f"RequestID: {request_id}")
        
        result, status_code = run_volumizer(payload)
        
        # ✅ EventStatus Success (StatusId = 2)
        call_event_status(request_id, status_id=2)
        print(call_event_status(request_id, status_id=2))
        log.info(f"========== VOLUMIZER VOLUMIZE COMPLETE ==========")
        return jsonify(result), status_code

    except Exception as e:
        log.error(f"Volumizer failed: {str(e)}")
        
        # ❌ EventStatus Failure (StatusId = 3)
        call_event_status(request_id, status_id=3)
        print(call_event_status(request_id, status_id=3))
        
        return jsonify({"error": str(e)}), 500
    
    finally:
        # ✅ LoadMonitor always called
        tables = result.get("tables", []) if result else []
        total_tables = len(tables)
        completed_count = total_tables if result and (result.get("errors") is None or len(result.get("errors", [])) == 0) else 0
        aborted_count = len(result.get("errors", [])) if result and result.get("errors") else 0
        call_load_monitor(request_id, total_tables, completed_count, aborted_count)
    


# ==============================
# HEALTH CHECK
# ==============================
@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "healthy"}), 200


# ==============================
# ==============================
if __name__ == "__main__":
    host = os.getenv("FLASK_HOST", "0.0.0.0")
    port = int(os.getenv("FLASK_PORT", "2025"))
    app.run(host=host, port=port)
