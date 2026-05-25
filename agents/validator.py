import re
import random
from collections import defaultdict
from typing import Any, Dict, List

import numexpr as ne

from agents.schema_parser import find_join_path
from agents.state import VolumizerState


# ---------------------------------------
# SAFE EVAL
# ---------------------------------------
def safe_eval(expr: str):
    try:
        return float(ne.evaluate(expr))
    except Exception:
        return 0.0


# ---------------------------------------
# JOIN PARSER
# ---------------------------------------
def parse_join_on(join_on, src, tgt):
    if not isinstance(join_on, dict) or len(join_on) != 1:
        return None

    (left, right), = join_on.items()

    def split(expr):
        parts = expr.split(".")
        if len(parts) != 2:
            return None
        return parts[0].strip(), parts[1].strip()

    left_table, left_col = split(left) or (None, None)
    right_table, right_col = split(right) or (None, None)

    if left_table == src and right_table == tgt:
        return left_col, right_col

    if left_table == tgt and right_table == src:
        return right_col, left_col

    return None


# ---------------------------------------
# DERIVED EXPRESSION EVAL
# ---------------------------------------
def _evaluate_derived_expr(expr: str, row: Dict[str, Any]):
    temp_expr = expr

    for key, value in row.items():
        temp_expr = re.sub(rf"\b{key}\b", str(value or 0), temp_expr)

    return safe_eval(temp_expr)


# ---------------------------------------
# COLLECT DERIVED RULES
# ---------------------------------------
def _collect_derived_rules(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    rules: List[Dict[str, Any]] = []

    for table, table_spec in spec.get("tables", {}).items():
        for column, column_spec in table_spec.get("columns", {}).items():
            if column_spec.get("strategy") != "derived":
                continue

            rules.append(
                {
                    "table": table,
                    "column": column,
                    "source_table": column_spec.get("source_table"),
                    "formula_expression": column_spec.get("formula_expression") or column_spec.get("expr"),
                    "join_on": column_spec.get("join_on", {}),
                }
            )

    return rules


# ---------------------------------------
# DERIVED VALIDATION
# ---------------------------------------
def _validate_derived_columns(data, rules, schema_graph):
    report = {}

    for rule in rules:
        target_table = rule.get("table")
        target_column = rule.get("column")
        source_table = rule.get("source_table")
        expr = rule.get("formula_expression")
        join_on = rule.get("join_on", {})

        if not target_table or not target_column or not source_table or not expr:
            continue

        key = f"derived:{target_table}.{target_column}"

        if source_table not in data or target_table not in data:
            report[key] = {"status": "skip"}
            continue

        source_rows = data.get(source_table, [])
        target_rows = data.get(target_table, [])
        mismatches = 0

        direct_join = parse_join_on(join_on, source_table, target_table)

        if direct_join:
            src_fk, tgt_pk = direct_join

            grouped = defaultdict(list)
            for row in source_rows:
                key_val = row.get(src_fk)
                if key_val is not None:
                    grouped[key_val].append(row)

            sample_size = max(100, len(target_rows) // 100) if target_rows else 0
            rows_to_check = random.sample(target_rows, min(sample_size, len(target_rows))) if target_rows else []

            for target_row in rows_to_check:
                related_rows = grouped.get(target_row.get(tgt_pk), [])
                expected = sum(_evaluate_derived_expr(expr, row) for row in related_rows)
                actual = float(target_row.get(target_column, 0) or 0)

                if abs(actual - expected) > 0.01:
                    mismatches += 1

            if rows_to_check and len(rows_to_check) < len(target_rows):
                mismatches = int(mismatches * len(target_rows) / len(rows_to_check))

            report[key] = {
                "status": "pass" if mismatches == 0 else "fail",
                "mismatches": mismatches
            }
            continue

        # multi-hop join
        path = find_join_path(schema_graph, source_table, target_table)

        if not path:
            report[key] = {"status": "skip"}
            continue

        sample_size = max(100, len(target_rows) // 100) if target_rows else 0
        rows_to_check = random.sample(target_rows, min(sample_size, len(target_rows))) if target_rows else []

        for target_row in rows_to_check:
            related_rows = source_rows[:]

            for _, fk_col, _, pk_col in path:
                related_rows = [
                    row for row in related_rows
                    if row.get(fk_col) == target_row.get(pk_col)
                ]
                if not related_rows:
                    break

            expected = sum(_evaluate_derived_expr(expr, row) for row in related_rows)
            actual = float(target_row.get(target_column, 0) or 0)

            if abs(actual - expected) > 0.01:
                mismatches += 1

        if rows_to_check and len(rows_to_check) < len(target_rows):
            mismatches = int(mismatches * len(target_rows) / len(rows_to_check))

        report[key] = {
            "status": "pass" if mismatches == 0 else "fail",
            "mismatches": mismatches
        }

    return report


# ---------------------------------------
# FK VALIDATION
# ---------------------------------------
def _validate_foreign_keys(data, schema_graph):
    report = {}

    for table, meta in schema_graph.items():
        for col, ref in meta.get("fks", {}).items():

            parent_table = ref["ref_table"]
            parent_col = ref["ref_column"]

            parent_values = {
                r.get(parent_col)
                for r in data.get(parent_table, [])
            }

            invalid = 0

            for row in data.get(table, []):
                if row.get(col) not in parent_values:
                    invalid += 1

            key = f"fk:{table}.{col}"
            report[key] = {
                "status": "pass" if invalid == 0 else "fail",
                "invalid_rows": invalid
            }

    return report


# ---------------------------------------
# NOT NULL VALIDATION
# ---------------------------------------
def _validate_not_null(data, schema_graph):
    report = {}

    for table, meta in schema_graph.items():
        for col, col_meta in meta.get("columns", {}).items():

            if col_meta.get("nullable", True):
                continue

            nulls = sum(
                1 for row in data.get(table, [])
                if row.get(col) in (None, "")
            )

            key = f"not_null:{table}.{col}"
            report[key] = {
                "status": "pass" if nulls == 0 else "fail",
                "null_count": nulls
            }

    return report


# ---------------------------------------
# NUMERIC VALIDATION
# ---------------------------------------
def _validate_numeric(data):
    report = {}

    for table, rows in data.items():
        for row in rows:
            for col, val in row.items():

                if isinstance(val, (int, float)) and val < 0:
                    key = f"numeric:{table}.{col}"
                    report.setdefault(key, {"invalid": 0})
                    report[key]["invalid"] += 1

    for k in report:
        report[k]["status"] = "fail" if report[k]["invalid"] > 0 else "pass"

    return report


# ---------------------------------------
# DISTRIBUTION VALIDATION
# ---------------------------------------
def _validate_distribution(data, rules):
    report = {}

    for rule in rules.get("rules", []):
        if rule.get("type") != "distribution":
            continue

        table = rule.get("table")
        column = rule.get("column")
        expected = rule.get("values", {})

        actual_counts = {}

        for row in data.get(table, []):
            val = row.get(column)
            actual_counts[val] = actual_counts.get(val, 0) + 1

        total = sum(actual_counts.values())

        if total == 0:
            continue

        actual_dist = {k: v / total for k, v in actual_counts.items()}

        key = f"distribution:{table}.{column}"
        report[key] = {
            "expected": expected,
            "actual": actual_dist
        }

    return report


# ---------------------------------------
# MAIN VALIDATOR NODE
# ---------------------------------------
def validator_node(state: VolumizerState) -> Dict[str, Any]:

    data = state.get("generated_data", {})
    spec = state.get("spec_json", {})
    schema_graph = state.get("schema_graph", {})
    rules = state.get("llm_rules", {})

    report = {}

    # Derived validation (existing)
    report.update(
        _validate_derived_columns(
            data,
            _collect_derived_rules(spec),
            schema_graph
        )
    )

    # New validations
    report.update(_validate_foreign_keys(data, schema_graph))
    report.update(_validate_not_null(data, schema_graph))
    report.update(_validate_numeric(data))
    report.update(_validate_distribution(data, rules))

    return {"validation_report": report}
