import os
import json

# env_parser.py

# This code parses the env.json file and extracts the source and target database configurations, as well as the PII columns.


def _parse_env_list(key, default):
    raw = os.getenv(key)
    if raw is None:
        return default
    try:
        return [item.strip().lower() for item in json.loads(raw)]
    except Exception:
        return [item.strip().lower() for item in raw.split(",") if item.strip()]


def _parse_env_json(key, default):
    raw = os.getenv(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _build_key_map(json_key, env_overrides, default_map):
    raw = _parse_env_json(json_key, None)
    if isinstance(raw, dict):
        return raw

    result = {}
    for name, default_value in default_map.items():
        result[name] = os.getenv(env_overrides.get(name), default_value)
    return result


SRC_CONFIG_KEY_MAP = _build_key_map(
    "SRC_CONFIG_KEY_MAP",
    {
        "host": "SRC_HOST_KEY",
        "database": "SRC_DATABASE_KEY",
        "user": "SRC_USER_KEY",
        "password": "SRC_PASSWORD_KEY",
    },
    {
        "host": "srcServerName",
        "database": "srcInstanceName",
        "user": "srcUserName",
        "password": "srcPassword",
    }
)

TAR_CONFIG_KEY_MAP = _build_key_map(
    "TAR_CONFIG_KEY_MAP",
    {
        "host": "TAR_HOST_KEY",
        "database": "TAR_DATABASE_KEY",
        "user": "TAR_USER_KEY",
        "password": "TAR_PASSWORD_KEY",
    },
    {
        "host": "tarServerName",
        "database": "tarInstanceName",
        "user": "tarUserName",
        "password": "tarPassword",
    }
)

PII_CONFIG = _parse_env_json("PII_CONFIG", {
    "list_key": os.getenv("PII_LIST_KEY", "piiList"),
    "category_key": os.getenv("PII_CATEGORY_KEY", "categoryName"),
    "header_key": os.getenv("PII_HEADER_KEY", "headerName"),
    "category_values": ["pii", "phi"],
})

PII_NAME_HINTS = set(_parse_env_list("PII_NAME_HINTS", []))

PII_EXACT_NAMES = set(_parse_env_list("PII_EXACT_NAMES", []))


def _looks_like_pii_column(column_name):
    normalized = str(column_name or "").strip().lower()
    if not normalized:
        return False
    if normalized in PII_EXACT_NAMES:
        return True
    return any(hint in normalized for hint in PII_NAME_HINTS)

def extract_source_config(env_json):
    """
    Extract source database configuration dynamically
    """

    return {
        "host": env_json.get(SRC_CONFIG_KEY_MAP["host"]),
        "database": env_json.get(SRC_CONFIG_KEY_MAP["database"]),
        "user": env_json.get(SRC_CONFIG_KEY_MAP["user"]),
        "password": env_json.get(SRC_CONFIG_KEY_MAP["password"])
    }


def extract_target_config(env_json):
    """
    Extract target database configuration dynamically
    """

    return {
        "host": env_json.get(TAR_CONFIG_KEY_MAP["host"]),
        "database": env_json.get(TAR_CONFIG_KEY_MAP["database"]),
        "user": env_json.get(TAR_CONFIG_KEY_MAP["user"]),
        "password": env_json.get(TAR_CONFIG_KEY_MAP["password"])
    }


def extract_pii_columns(env_json):
    """
    Extract PII columns dynamically
    """

    pii_list = env_json.get(PII_CONFIG.get("list_key", "piiList"), [])

    pii_columns = []
    seen = set()
    category_values = set([v.strip().lower() for v in PII_CONFIG.get("category_values", ["pii", "phi"]) if v])

    for item in pii_list:
        category_name = str(item.get(PII_CONFIG.get("category_key", "categoryName"), "")).strip().lower()
        header_name = item.get(PII_CONFIG.get("header_key", "headerName"))
        if category_name not in category_values:
            continue
        if not _looks_like_pii_column(header_name):
            continue
        normalized = str(header_name).strip().lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        pii_columns.append(header_name)

    return pii_columns
