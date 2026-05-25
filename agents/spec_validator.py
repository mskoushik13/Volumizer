import os
from typing import Any, Dict, List
from collections import defaultdict

from agents.schema_parser import get_db_column_specs
from agents.spec_builder import SUPPORTED_STRATEGIES
from agents.state import VolumizerState
from agents.spec_utils import normalize_config, normalize_spec


# ---------------------------------------
# COLUMN VALIDATION
# ---------------------------------------
def _validate_column(table: str, column: str, config: Dict[str, Any], ddl_cols: Dict[str, Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    config = normalize_config(config)

    if column not in ddl_cols:
        errors.append(f"Spec table {table} contains unknown column {column}")
        return errors

    ddl_meta = ddl_cols.get(column, {})

    if config.get("db_generated"):
        if "strategy" in config:
            errors.append(f"Spec column {table}.{column} cannot set both db_generated and strategy")
        return errors

    strategy = config.get("strategy")

    if strategy not in SUPPORTED_STRATEGIES:
        errors.append(f"Spec column {table}.{column} uses unsupported strategy {strategy}")

    # ---------------------------------------
    # FK VALIDATION (STRICT)
    # ---------------------------------------
    if strategy == "fk":
        reference = config.get("references")

        if not isinstance(reference, str) or "." not in reference:
            errors.append(f"Spec column {table}.{column} has invalid fk reference")

        if not reference:
            errors.append(f"Spec column {table}.{column} missing fk reference")

    # ---------------------------------------
    # FAKER VALIDATION
    # ---------------------------------------
    if strategy == "faker":
        provider = config.get("provider")

        if not provider:
            errors.append(f"Spec column {table}.{column} faker strategy missing provider")

        if not isinstance(provider, str):
            errors.append(f"Spec column {table}.{column} faker provider must be string")

    # ---------------------------------------
    # CHOICE VALIDATION
    # ---------------------------------------
    if strategy in {"weighted_choice", "uniform_choice"} and "values" not in config:
        errors.append(f"Spec column {table}.{column} choice strategy missing values")

    # ---------------------------------------
    # NUMERIC RANGE VALIDATION
    # ---------------------------------------
    if strategy == "numeric_range":
        min_v = config.get("min")
        max_v = config.get("max")

        if min_v is None or max_v is None:
            errors.append(f"Spec column {table}.{column} numeric_range missing min/max")
        elif min_v > max_v:
            errors.append(f"Spec column {table}.{column} has invalid numeric range (min > max)")

    # ---------------------------------------
    # TIMESTAMP VALIDATION
    # ---------------------------------------
    if strategy == "timestamp_range":
        if "min" not in config or "max" not in config:
            errors.append(f"Spec column {table}.{column} timestamp_range missing min/max")

        after = config.get("after")
        if after and not isinstance(after, str):
            errors.append(f"Spec column {table}.{column} invalid 'after' reference")

    # ---------------------------------------
    # DERIVED VALIDATION
    # ---------------------------------------
    if strategy == "derived":
        has_formula = bool(config.get("formula_expression") or config.get("expr"))

        if not has_formula:
            errors.append(f"Spec column {table}.{column} derived strategy missing formula")

        if not config.get("source_table"):
            errors.append(f"Spec column {table}.{column} derived strategy missing source_table")

        if not config.get("join_on"):
            errors.append(f"Spec column {table}.{column} derived strategy missing join_on")

    # ---------------------------------------
    # LOOKUP VALIDATION
    # ---------------------------------------
    if strategy == "lookup":
        source = config.get("source")

        if not source:
            errors.append(f"Spec column {table}.{column} lookup strategy missing source")
        else:
            source_path = source if os.path.isabs(source) else os.path.join(os.getcwd(), source)
            if not os.path.exists(source_path):
                errors.append(f"Spec column {table}.{column} lookup source not found: {source}")

    # ---------------------------------------
    # EXPRESSION VALIDATION (SAFE)
    # ---------------------------------------
    if strategy == "expression":
        expr = config.get("expr") or config.get("formula_expression")

        if not expr:
            errors.append(f"Spec column {table}.{column} expression missing formula")

        if "__" in str(expr):
            errors.append(f"Spec column {table}.{column} unsafe expression detected")

    # ---------------------------------------
    # NULLABLE VALIDATION
    # ---------------------------------------
    if not ddl_meta.get("nullable", True):
        if config.get("nullable"):
            errors.append(f"Spec column {table}.{column} cannot be nullable (DB constraint)")

    return errors


# ---------------------------------------
# FK HELPERS
# ---------------------------------------
def _find_fk_configs(columns: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        normalize_config(config)
        for config in columns.values()
        if isinstance(config, dict) and normalize_config(config).get("strategy") == "fk"
    ]


def _has_parent_attribute(columns: Dict[str, Dict[str, Any]], attr_name: str) -> bool:
    for config in _find_fk_configs(columns):
        if attr_name in config.get("carry_attributes", []):
            return True
    return False


# ---------------------------------------
# ORDER DEPENDENCY VALIDATION
# ---------------------------------------
def _validate_order_dependencies(table: str, columns: Dict[str, Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    seen: List[str] = []

    for column, config in columns.items():
        if not isinstance(config, dict):
            continue
        config = normalize_config(config)

        if config.get("strategy") == "fk":
            carry = set(config.get("carry_attributes", []))
            for filter_key in config.get("filter", {}).keys():
                if filter_key not in carry:
                    errors.append(f"Spec column {table}.{column} filter key {filter_key} must be included in carry_attributes")

        if config.get("strategy") == "conditional":
            on_value = str(config.get("on", ""))

            if on_value.startswith("$parent."):
                parent_attr = on_value.split(".", 1)[1]
                if not _has_parent_attribute(columns, parent_attr):
                    errors.append(f"Spec column {table}.{column} conditional depends on missing carried parent attribute {parent_attr}")

            elif on_value and on_value not in seen:
                errors.append(f"Spec column {table}.{column} conditional depends on earlier same-row column {on_value}")

        if config.get("strategy") == "timestamp_range":
            after = str(config.get("after", ""))

            if after.startswith("$parent."):
                parent_attr = after.split(".", 1)[1]
                if not _has_parent_attribute(columns, parent_attr):
                    errors.append(f"Spec column {table}.{column} timestamp after dependency missing carried parent attribute {parent_attr}")

            elif after and after not in seen:
                errors.append(f"Spec column {table}.{column} timestamp after dependency must reference an earlier column")

        seen.append(column)

    return errors


# ---------------------------------------
# FK RELATIONSHIP VALIDATION
# ---------------------------------------
def _validate_fk_relationships(spec_tables: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    edges: Dict[str, List[str]] = defaultdict(list)

    for table, table_spec in spec_tables.items():
        columns = table_spec.get("columns", {})

        for column, config in columns.items():
            if not isinstance(config, dict):
                continue
            config = normalize_config(config)
            if config.get("strategy") != "fk":
                continue

            reference = config.get("references", "")

            if "." not in reference:
                continue

            ref_table, ref_col = reference.split(".", 1)

            if ref_table not in spec_tables:
                errors.append(f"Spec column {table}.{column} references missing table {ref_table}")
                continue

            parent_columns = spec_tables.get(ref_table, {}).get("columns", {})

            if ref_col not in parent_columns:
                errors.append(f"Spec column {table}.{column} references missing column {ref_table}.{ref_col}")

            for attr in config.get("carry_attributes", []):
                if attr not in parent_columns:
                    errors.append(f"Spec column {table}.{column} carry_attributes includes missing parent column {ref_table}.{attr}")

            if ref_table != table:
                edges[table].append(ref_table)

    visit_state: Dict[str, int] = {}

    def has_cycle(node: str) -> bool:
        state = visit_state.get(node, 0)
        if state == 1:
            return True
        if state == 2:
            return False

        visit_state[node] = 1
        for nxt in edges.get(node, []):
            if has_cycle(nxt):
                return True

        visit_state[node] = 2
        return False

    for table in spec_tables:
        if has_cycle(table):
            errors.append("Spec contains circular FK references between tables")
            break

    return errors


# ---------------------------------------
# SELF REFERENCE VALIDATION
# ---------------------------------------
def _validate_self_reference(table: str, table_spec: Dict[str, Any]) -> List[str]:
    errors: List[str] = []

    self_ref = table_spec.get("self_reference")
    if not isinstance(self_ref, dict):
        return errors

    column = self_ref.get("column")
    columns = table_spec.get("columns", {})

    if not column:
        errors.append(f"Spec table {table} self_reference must define column")
        return errors

    if column not in columns:
        errors.append(f"Spec table {table} self_reference column {column} is missing from columns")

    if columns.get(column, {}).get("strategy") == "fk":
        errors.append(f"Spec table {table} self_reference column {column} must not also use fk strategy")

    return errors


# ---------------------------------------
# UNIQUE GROUP VALIDATION
# ---------------------------------------
def _validate_unique_groups(table: str, columns: Dict[str, Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    groups: Dict[str, List[str]] = defaultdict(list)

    for column, config in columns.items():
        if isinstance(config, dict) and config.get("unique_group"):
            groups[config["unique_group"]].append(column)

    for group_name, members in groups.items():
        if len(members) < 2:
            errors.append(f"Spec table {table} unique_group {group_name} must be used on at least two columns")

    return errors


# ---------------------------------------
# LLM RULE VALIDATION
# ---------------------------------------
def _validate_llm_rules(state, spec_tables):
    errors = []
    rules = state.get("llm_rules", {}).get("rules", [])

    for rule in rules:
        table = rule.get("table")
        if table not in spec_tables:
            errors.append(f"LLM rule references missing table {table}")

    return errors


# ---------------------------------------
# MAIN VALIDATOR NODE
# ---------------------------------------
def spec_validator_node(state: VolumizerState) -> Dict[str, Any]:

    print("--- SPEC VALIDATOR ---")

    spec = normalize_spec(state.get("spec_json", {}))
    ddl_map = state.get("ddl_map", {})
    dependency_order = state.get("dependency_order", [])
    errors = list(state.get("errors", []))

    if not isinstance(spec, dict) or "tables" not in spec:
        errors.append("spec_json is missing or invalid")
        return {"errors": errors, "spec_validation_report": {"status": "fail", "errors": errors}}

    tables = spec.get("tables", {})

    errors.extend(_validate_fk_relationships(tables))
    errors.extend(_validate_llm_rules(state, tables))

    for table in dependency_order:

        ddl_cols = get_db_column_specs(ddl_map.get(table, ""))
        table_spec = tables.get(table)

        if not isinstance(table_spec, dict):
            errors.append(f"Spec missing table {table}")
            continue

        columns = table_spec.get("columns", {})

        if not columns:
            errors.append(f"Spec table {table} has empty columns block")
            continue

        if not isinstance(columns, dict):
            errors.append(f"Spec table {table} has invalid columns block")
            continue

        missing_columns = sorted(set(ddl_cols.keys()) - set(columns.keys()))
        if missing_columns:
            errors.append(f"Spec table {table} is missing columns: {', '.join(missing_columns)}")

        for column, config in columns.items():
            if not isinstance(config, dict):
                errors.append(f"Spec column {table}.{column} config is invalid")
                continue

            errors.extend(_validate_column(table, column, normalize_config(config), ddl_cols))

        errors.extend(_validate_order_dependencies(table, {c: normalize_config(v) if isinstance(v, dict) else v for c, v in columns.items()}))
        errors.extend(_validate_self_reference(table, table_spec))
        errors.extend(_validate_unique_groups(table, columns))

    status = "pass" if not errors else "fail"

    return {
        "errors": errors,
        "spec_json": spec,
        "spec_validation_report": {
            "status": status,
            "errors": errors
        }
    }
