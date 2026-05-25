import json
import os
import re
from collections import defaultdict
from typing import Any, Dict, List, Tuple

import networkx as nx
from langchain_core.messages import HumanMessage, SystemMessage

from agents.llm_factory import get_llm
from agents.schema_parser import build_schema_graph
from agents.state import VolumizerState
from agents.spec_utils import normalize_config, normalize_spec


def _extract_unique_keys(ddl: str) -> List[str]:
    uniques = set()
    unique_pattern = re.compile(r"UNIQUE(?: KEY| INDEX)?\s*`?\w+`?\s*\((.*?)\)", re.IGNORECASE | re.DOTALL)
    inline_pattern = re.compile(r"`?([a-zA-Z0-9_]+)`?\s+[^,]*?\bUNIQUE\b", re.IGNORECASE)
    for match in unique_pattern.finditer(ddl):
        uniques.update(c.strip().strip('`"') for c in match.group(1).split(","))
    for match in inline_pattern.finditer(ddl):
        uniques.add(match.group(1))
    return sorted(uniques)

def _extract_nullable_columns(ddl: str) -> Dict[str, bool]:
    nullable: Dict[str, bool] = {}
    for raw_line in ddl.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.lower().startswith("create table") or line in {"(", ")"}:
            continue
        if re.match(r"^(primary|foreign|constraint|unique|index|key)\b", line, re.IGNORECASE):
            continue
        match = re.match(r'`?([a-zA-Z0-9_]+)`?\s+.+', line)
        if match:
            nullable[match.group(1)] = "not null" not in line.lower()
    return nullable

def _extract_auto_increment_columns(ddl: str) -> List[str]:
    return [
        match.group(1)
        for match in (
            re.match(r'`?([a-zA-Z0-9_]+)`?\s+.+\bauto_increment\b', raw_line.strip().rstrip(","), re.IGNORECASE)
            for raw_line in ddl.splitlines()
        )
        if match
    ]

def _extract_column_names(ddl: str) -> List[str]:
    columns: List[str] = []
    for raw_line in ddl.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.lower().startswith("create table") or line in {"(", ")"}:
            continue
        if re.match(r"^(primary|foreign|constraint|unique|index|key)\b", line, re.IGNORECASE):
            continue
        match = re.match(r'`?([a-zA-Z0-9_]+)`?\s+[a-zA-Z]', line)
        if match:
            columns.append(match.group(1))
    return columns

def build_schema_context(state: VolumizerState) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    ddl_map = state.get("ddl_map", {})
    schema_graph = build_schema_graph(ddl_map)
    source_counts = state.get("source_counts", {})
    multiplier = state.get("multiplier", 1)

    graph = nx.DiGraph()
    schema_context: Dict[str, Any] = {}
    for table, ddl in ddl_map.items():
        graph.add_node(table)
        fks = schema_graph.get(table, {}).get("fks", {})
        for ref in fks.values():
            ref_table = ref.get("ref_table")
            if ref_table in ddl_map and ref_table != table:
                graph.add_edge(ref_table, table)

        schema_context[table] = {
            "columns": _extract_column_names(ddl),
            "primary_keys": schema_graph.get(table, {}).get("pk", []),
            "foreign_keys": [
                {
                    "column": col,
                    "references_table": ref.get("ref_table"),
                    "references_column": ref.get("ref_column"),
                }
                for col, ref in fks.items()
            ],
            "unique_columns": _extract_unique_keys(ddl),
            "nullable_columns": _extract_nullable_columns(ddl),
            "auto_increment_columns": _extract_auto_increment_columns(ddl),
            "target_row_count": max(source_counts.get(table, 1) * multiplier, multiplier),
        }

    try:
        dependency_order = list(nx.topological_sort(graph))
    except nx.NetworkXUnfeasible:
        dependency_order = list(ddl_map.keys())

    return schema_context, schema_graph, dependency_order


def sample_values_map(state: VolumizerState) -> Dict[str, Dict[str, List[Any]]]:
    result: Dict[str, Dict[str, List[Any]]] = {}
    for table, rows in state.get("sample_data", {}).items():
        table_map: Dict[str, List[Any]] = defaultdict(list)
        for row in rows:
            for column, value in row.items():
                if value is not None:
                    table_map[column].append(value)
        result[table] = dict(table_map)
    return result

def detect_faker_provider(column: str, sample_values: List[Any]) -> str:
    values = [str(v).strip() for v in sample_values if v not in (None, "")]
    if any("@" in v and "." in v for v in values):
        return "email"
    if values and all(re.fullmatch(r"https?://\S+", v) for v in values):
        return "url"
    if values and sum(1 for v in values if any(ch.isdigit() for ch in v) and any(ch.isalpha() for ch in v)) >= max(1, len(values) // 2):
        if sum(1 for v in values if len(v) >= 8 and " " not in v) >= max(1, len(values) // 2):
            return "password"
    if values and sum(1 for v in values if len(v.split()) >= 2 and all(part.replace("-", "").isalpha() for part in v.split())) >= max(1, len(values) // 2):
        return "name"
    if values and sum(1 for v in values if any(ch.isdigit() for ch in v) and (" " in v or "," in v)) >= max(1, len(values) // 2):
        return "address"

    lower = column.lower()
    if "email" in lower:
        return "email"
    if "address" in lower:
        return "address"
    if "name" in lower:
        return "name"
    if "password" in lower or "passwd" in lower:
        return "password"
    if "url" in lower or "link" in lower:
        return "url"
    return "word"

def _distinct_sample_values(sample_values: List[Any]) -> List[Any]:
    distinct: List[Any] = []
    seen = set()
    for value in sample_values:
        key = json.dumps(value, default=str, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        distinct.append(value)
    return distinct

def _normalize_expression_text(expression: Any) -> str | None:
    if expression in (None, ""):
        return None
    text = str(expression).strip()
    if not text:
        return None

    interval_match = re.fullmatch(
        r"([A-Za-z_][A-Za-z0-9_]*)\s*([+-])\s*interval\s+'(\d+)\s+days?'",
        text,
        re.IGNORECASE,
    )
    if interval_match:
        column_name, operator, days = interval_match.groups()
        helper = "add_days" if operator == "+" else "subtract_days"
        return f"{helper}({column_name}, {days})"

    return text

def _convert_llm_config(column: str, config: Dict[str, Any], sample_values: List[Any]) -> str:
    normalized_expr = _normalize_expression_text(
        config.get("expr") or config.get("formula_expression") or config.get("expression")
    )
    if normalized_expr:
        config["strategy"] = "expression"
        config["expr"] = normalized_expr
        config["formula_expression"] = normalized_expr
        config.pop("expression", None)
        config.pop("prompt", None)
        return "expression"

    distinct = _distinct_sample_values(sample_values)
    lower_column = column.lower()
    numeric_values: List[float] = []
    for value in sample_values:
        try:
            numeric_values.append(float(value))
        except (TypeError, ValueError):
            continue

    if numeric_values or any(token in lower_column for token in {"amount", "price", "total", "qty", "quantity", "score", "count"}):
        config["strategy"] = "numeric_range"
        if numeric_values:
            config.setdefault("min", min(numeric_values))
            config.setdefault("max", max(numeric_values))
        else:
            config.setdefault("min", config.get("min", 0))
            config.setdefault("max", config.get("max", 100))
        config.pop("prompt", None)
        config.pop("expression", None)
        config.pop("formula_expression", None)
        return "numeric_range"

    date_values: List[str] = []
    for value in sample_values:
        text = str(value).strip()
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
        if match:
            date_values.append(match.group(1))
    if date_values or any(token in lower_column for token in {"date", "time", "timestamp", "created", "updated"}):
        config["strategy"] = "timestamp_range"
        if date_values:
            date_values.sort()
            config.setdefault("min", date_values[0])
            config.setdefault("max", date_values[-1])
        else:
            config.setdefault("min", config.get("start", "2020-01-01"))
            config.setdefault("max", config.get("end", "now"))
        config.pop("prompt", None)
        config.pop("expression", None)
        config.pop("formula_expression", None)
        return "timestamp_range"

    if distinct and len(distinct) <= 25:
        config["strategy"] = "uniform_choice"
        config["values"] = distinct
        config.pop("prompt", None)
        config.pop("expression", None)
        config.pop("formula_expression", None)
        return "uniform_choice"

    if any(token in lower_column for token in {"description", "comment", "summary", "detail", "html", "body", "text", "message"}):
        config["strategy"] = "lorem"
        if config.get("max_length") and "max_chars" not in config:
            config["max_chars"] = config["max_length"]
        config.pop("prompt", None)
        config.pop("expression", None)
        config.pop("formula_expression", None)
        config.pop("provider", None)
        return "lorem"

    provider = detect_faker_provider(column, sample_values)
    if provider == "word" and config.get("unique"):
        config["strategy"] = "unique_sequence"
        config.setdefault("template", f"{column}_{{n}}")
        config.pop("prompt", None)
        config.pop("expression", None)
        config.pop("formula_expression", None)
        config.pop("provider", None)
        return "unique_sequence"

    config["strategy"] = "faker"
    config["provider"] = provider
    config.pop("prompt", None)
    config.pop("expression", None)
    config.pop("formula_expression", None)
    return "faker"

def repair_spec(spec: Dict[str, Any], state: VolumizerState, dependency_order: List[str]) -> Dict[str, Any]:
    sample_map = sample_values_map(state)
    ddl_map = state.get("ddl_map", {})
    schema_graph = state.get("schema_graph") or build_schema_graph(ddl_map)
    ddl_specs_by_table = {
        table: schema_graph.get(table, {}).get("columns", {})
        for table in dependency_order
    }
    unique_columns_by_table = {
        table: set(_extract_unique_keys(ddl))
        for table, ddl in ddl_map.items()
    }
    legacy_tables = spec.get("synthetic_data_specification", {})
    if isinstance(legacy_tables, dict):
        for table, legacy_columns in legacy_tables.items():
            if not isinstance(legacy_columns, dict):
                continue
            table_spec = spec["tables"].setdefault(table, {})
            columns = table_spec.setdefault("columns", {})
            if not columns:
                columns.update(legacy_columns)

    for table in dependency_order:
        table_spec = spec["tables"].setdefault(table, {})
        columns = table_spec.setdefault("columns", {})
        samples_for_table = sample_map.get(table, {})
        table_fks = schema_graph.get(table, {}).get("fks", {})
        ddl_columns = ddl_specs_by_table.get(table, {})

        for column, config in columns.items():
            if not isinstance(config, dict):
                continue

            config = normalize_config(config)
            columns[column] = config

            fk_meta = table_fks.get(column)
            if fk_meta:
                config["strategy"] = "fk"
                config["references"] = f"{fk_meta['ref_table']}.{fk_meta['ref_column']}"

            strategy = config.get("strategy")
            sample_values = samples_for_table.get(column, [])
            ddl_meta = ddl_columns.get(column, {})
            if column in unique_columns_by_table.get(table, set()):
                config["unique"] = True

            max_db_length = ddl_meta.get("precision")
            if isinstance(max_db_length, int) and max_db_length > 0:
                if strategy in {"faker", "unique_sequence"}:
                    config.setdefault("max_length", max_db_length)
                elif strategy == "lorem":
                    config.setdefault("max_chars", max_db_length)
                elif strategy == "regex":
                    config.setdefault("max_length", max_db_length)

            if table in {"order_items", "payments"} and column in {"price", "amount"}:
                strategy = "constant"
                config["strategy"] = strategy
                config["value"] = 0
                config.pop("prompt", None)
                continue

            if "provider" not in config and "type" in config:
                config["provider"] = config["type"]

            if "formula_expression" not in config and "expression" in config:
                config["formula_expression"] = config["expression"]

            if config.get("strategy") == "timestamp_range" and config.get("start") and config.get("end"):
                if not config.get("min") or config.get("min") == config.get("max"):
                    config["min"] = config["start"]
                    config["max"] = config["end"]
            elif "min" not in config and "start" in config:
                config["min"] = config["start"]
            if "max" not in config and "end" in config:
                config["max"] = config["end"]

            lower_column = column.lower()
            if strategy == "faker":
                if "email" in lower_column:
                    config["provider"] = "email"
                elif lower_column in {"full_name", "customer_name", "name"} or lower_column.endswith("_name"):
                    if lower_column not in {"category_name", "product_name"}:
                        config["provider"] = "name"
                elif "username" in lower_column or "user_name" in lower_column:
                    config["provider"] = "user_name"
                elif "password" in lower_column:
                    config["provider"] = "password"
                elif "address" in lower_column:
                    config["provider"] = "address"
                elif "description" in lower_column:
                    config["provider"] = "sentence"

            if strategy == "derived":
                required_keys = {"source_table", "join_on"}
                has_formula = bool(config.get("formula_expression") or config.get("expr"))
                if not has_formula or any(not config.get(key) for key in required_keys):
                    if table in {"order_items", "payments"} and column in {"price", "amount"}:
                        strategy = "constant"
                        config["strategy"] = strategy
                        config["value"] = 0
                        continue
                    strategy = _convert_llm_config(column, config, sample_values)

            if strategy in {"uniform_choice", "weighted_choice"} and "values" not in config:
                distinct = _distinct_sample_values(sample_values)
                if distinct:
                    if strategy == "weighted_choice":
                        counts: Dict[str, int] = {}
                        for value in sample_values:
                            counts[str(value)] = counts.get(str(value), 0) + 1
                        total = sum(counts.values()) or 1
                        config["values"] = {key: count / total for key, count in counts.items()}
                    else:
                        config["values"] = distinct
                else:
                    strategy = _convert_llm_config(column, config, sample_values)

            if strategy == "llm":
                strategy = _convert_llm_config(column, config, sample_values)

            if strategy == "faker" and not config.get("provider"):
                config["provider"] = detect_faker_provider(column, sample_values)

            if strategy == "unique_sequence" and not config.get("template"):
                # Instead of blindly doing column_{n}, we check if it's a known semantic type
                provider = detect_faker_provider(column, sample_values)
                if provider != "word":
                    config["strategy"] = "faker"
                    config["provider"] = provider
                    config.pop("template", None)
                else:
                    config["template"] = f"{column}_{{n}}"

            if strategy == "numeric_range":
                numeric_values = []
                for value in sample_values:
                    try:
                        numeric_values.append(float(value))
                    except (TypeError, ValueError):
                        continue
                if numeric_values:
                    config.setdefault("min", min(numeric_values))
                    config.setdefault("max", max(numeric_values))

            if strategy == "timestamp_range":
                parsed = []
                for value in sample_values:
                    text = str(value).strip()
                    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
                    if match:
                        parsed.append(match.group(1))
                if parsed:
                    parsed.sort()
                    config.setdefault("min", parsed[0])
                    config.setdefault("max", parsed[-1])

    return spec


SUPPORTED_STRATEGIES = [
    "sequence", "uuid", "constant", "weighted_choice", "uniform_choice", "regex",
    "numeric_range", "timestamp_range", "faker", "unique_sequence", "expression",
    "lookup", "lorem", "fk", "conditional", "credit_card", "ssn", "cvv",
    "expiry_date", "policy_number", "stock_symbol", "derived"
]

def _strip_code_fences(content: str) -> str:
    content = content.strip()
    if content.startswith("```json"):
        content = content[7:]
    if content.startswith("```"):
        content = content[3:]
    if content.endswith("```"):
        content = content[:-3]
    return content.strip()
def fix_legacy_format(spec: Dict[str, Any]) -> Dict[str, Any]:
    # Fix old format: synthetic_data_specification → tables
    if "synthetic_data_specification" in spec:
        legacy = spec["synthetic_data_specification"].get("tables", {})
        spec["tables"] = legacy
        del spec["synthetic_data_specification"]

    # Fix nested tables issue
    if "tables" in spec and isinstance(spec["tables"], dict):
        if "tables" in spec["tables"]:
            nested = spec["tables"]["tables"]
            if isinstance(nested, dict):
                nested_columns = nested.get("columns", {})
                for table, data in nested_columns.items():
                    spec["tables"][table] = data
            del spec["tables"]["tables"]

    return spec
def _normalize_spec(spec: Dict[str, Any], state: VolumizerState, dependency_order: List[str]) -> Dict[str, Any]:
    spec.setdefault("version", "2.1")
    spec.setdefault("metadata", {})
    spec.setdefault("config", {})
    spec.setdefault("tables", {})

    batch_size = state.get("batch_size")
    if batch_size is not None:
        spec["config"].setdefault("default_batch_size", batch_size)

    source_counts = state.get("source_counts", {})
    multiplier = state.get("multiplier", 1)
    for table in dependency_order:
        table_spec = spec["tables"].setdefault(table, {})
        table_spec.setdefault("columns", {})
        table_spec.setdefault("row_count", max(source_counts.get(table, 1) * multiplier, multiplier))

    spec = repair_spec(spec, state, dependency_order)
    return normalize_spec(spec)

def spec_builder_node(state: VolumizerState) -> Dict[str, Any]:
    print("--- SPEC BUILDER ---")
    schema_context, schema_graph, dependency_order = build_schema_context(state)
    payload = {
        "schema": schema_context,
        "sample_data": state.get("sample_data", {}),
        "pii_columns": state.get("pii_columns", []),
        "supported_strategies": SUPPORTED_STRATEGIES,
    }

    system_prompt = """
You are a senior data engineer generating a synthetic data specification.

Return ONLY valid JSON. No explanation. No markdown.

STRICT REQUIREMENTS:

1. STRUCTURE (CRITICAL)
- ONLY output ONE top-level key: "tables"
- DO NOT include "synthetic_data_specification"
- DO NOT nest "tables" inside another "tables"

Correct format:

{
  "tables": {
    "<table_name>": {
      "columns": {
        "<column_name>": {
          "strategy": "...",
          ...
        }
      }
    }
  }
}

2. FULL COVERAGE
- Include ALL tables
- Include ALL columns
- DO NOT leave any "columns": {}
- DO NOT skip any column

3. USE ONLY THESE STRATEGIES:
sequence, uuid, constant, weighted_choice, uniform_choice, regex,
numeric_range, timestamp_range, faker, unique_sequence, expression,
lookup, lorem, fk, conditional, credit_card, ssn, cvv,
expiry_date, policy_number, stock_symbol, derived

- NEVER use strategy "llm"

4. PRIMARY KEYS
- Use "sequence" or "uuid"

5. FOREIGN KEYS
- Use "fk"
- Format:
  {
    "strategy": "fk",
    "parameters": {
      "references": "parent_table.parent_column"
    }
  }

6. FAKER MAPPING

Use intelligent providers:

- email → email
- name → name
- first_name → first_name
- last_name → last_name
- phone → phone_number
- address → address
- city → city
- state → state
- country → country
- postal → postcode
- company → company
- description → sentence

DO NOT default to "word" unless necessary.

7. NUMERIC
Use numeric_range with reasonable min/max

8. DATE
Use timestamp_range with realistic dates

9. TEXT
Use faker or lorem depending on size

10. DERIVED
Use expression for same-row logic
Use derived only for cross-table

FINAL RULE:
Return ONLY JSON. No extra text.
"""

    llm = get_llm()
    errors = list(state.get("errors", []))
    spec: Dict[str, Any] | None = None

    for attempt in range(2):
        try:
            response = llm.invoke([
                SystemMessage(content=system_prompt),
                HumanMessage(content=json.dumps(payload, indent=2, default=str)),
            ])
            spec = json.loads(_strip_code_fences(response.content))

            # 🔥 FIX STRUCTURE HERE
            spec = fix_legacy_format(spec)
            break
        except Exception as exc:
            print(f"Spec generation attempt {attempt + 1} failed: {exc}")
            if attempt == 1:
                errors.append(f"Spec generation failed: {exc}")

    if not isinstance(spec, dict):
        spec = {"version": "2.1", "metadata": {}, "config": {}, "tables": {}}

    spec = _normalize_spec(spec, state, dependency_order)
    # Safety: ensure no empty columns
    for table, t in spec.get("tables", {}).items():
        if not t.get("columns"):
            print(f"Warning: Empty columns for table {table}")
    spec_file_path = os.getenv("SPEC_FILE_PATH", os.path.join(os.getcwd(), "spec.json"))
    os.makedirs(os.path.dirname(spec_file_path) or ".", exist_ok=True)
    with open(spec_file_path, "w", encoding="utf-8") as handle:
        json.dump(spec, handle, indent=2)

    return {
        "spec_json": spec,
        "spec_file_path": spec_file_path,
        "schema_graph": schema_graph,
        "dependency_order": dependency_order,
        "errors": errors,
    }

