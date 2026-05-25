import re
import random
from collections import defaultdict
from datetime import datetime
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
# DERIVED EXPRESSION EVALUATION
# ---------------------------------------
def _evaluate_derived_expr(expr: str, row: Dict[str, Any]):
    temp_expr = expr

    # Normalize percentage-like values
    for key, value in row.items():
        try:
            numeric = float(value)
            if 1 < numeric <= 100:
                temp_expr = re.sub(rf"\b{key}\b", f"({key}/100)", temp_expr)
        except Exception:
            pass

    for key, value in row.items():
        temp_expr = re.sub(rf"\b{key}\b", str(value or 0), temp_expr)

    return safe_eval(temp_expr)


# ---------------------------------------
# COLLECT DERIVED RULES FROM SPEC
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
# DATE PARSER
# ---------------------------------------
def _parse_datetime(value):
    if isinstance(value, datetime):
        return value

    if not value:
        return None

    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m/%y", "%m/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(value), fmt)
        except Exception:
            continue

    return None


# ---------------------------------------
# FIX DATE RANGES
# ---------------------------------------
def _fix_date_ranges(data):
    for table_rows in data.values():
        for row in table_rows:

            start_keys = [k for k in row if "start" in k.lower() and "date" in k.lower()]
            end_keys = [k for k in row if "end" in k.lower() and "date" in k.lower()]

            for start_key in start_keys:
                for end_key in end_keys:
                    start = _parse_datetime(row.get(start_key))
                    end = _parse_datetime(row.get(end_key))

                    if start and end and end < start:
                        row[end_key] = start.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------
# APPLY DERIVED COLUMNS
# ---------------------------------------
def _apply_derived_columns(data, rules, schema_graph):

    for rule in rules:
        target_table = rule.get("table")
        target_column = rule.get("column")
        source_table = rule.get("source_table")
        expr = rule.get("formula_expression")
        join_on = rule.get("join_on", {})

        if not target_table or not target_column or not source_table or not expr:
            continue

        if source_table not in data or target_table not in data:
            continue

        # Direct join
        direct_join = parse_join_on(join_on, source_table, target_table)

        if direct_join:
            src_fk, tgt_pk = direct_join

            grouped = defaultdict(list)

            for row in data.get(source_table, []):
                key = row.get(src_fk)
                if key is not None:
                    grouped[key].append(row)

            for target_row in data[target_table]:
                related_rows = grouped.get(target_row.get(tgt_pk), [])
                target_row[target_column] = (
                    round(sum(_evaluate_derived_expr(expr, row) for row in related_rows), 2)
                    if related_rows else 0
                )
            continue

        # Multi-hop join
        path = find_join_path(schema_graph, source_table, target_table)

        if not path:
            continue

        for target_row in data.get(target_table, []):
            related_rows = data.get(source_table, [])

            for child, fk_col, _, pk_col in path:
                related_rows = [
                    row for row in related_rows
                    if row.get(fk_col) == target_row.get(pk_col)
                ]
                if not related_rows:
                    break

            target_row[target_column] = (
                round(sum(_evaluate_derived_expr(expr, row) for row in related_rows), 2)
                if related_rows else 0
            )


# ---------------------------------------
# FK ENFORCEMENT
# ---------------------------------------
def _enforce_foreign_keys(data, schema_graph):
    for table, meta in schema_graph.items():
        fks = meta.get("fks", {})

        for col, ref in fks.items():
            parent_table = ref.get("ref_table")
            parent_col = ref.get("ref_column")

            parent_candidates = [
                row.get(parent_col)
                for row in data.get(parent_table, [])
                if row.get(parent_col) is not None
            ]
            parent_values = set(parent_candidates)

            for row in data.get(table, []):
                if row.get(col) not in parent_values:
                    if parent_candidates:
                        row[col] = random.choice(parent_candidates)


# ---------------------------------------
# NOT NULL ENFORCEMENT
# ---------------------------------------
def _enforce_not_null(data, schema_graph):
    for table, meta in schema_graph.items():
        columns = meta.get("columns", {})

        for col, col_meta in columns.items():
            if not col_meta.get("nullable", True):
                for row in data.get(table, []):
                    if row.get(col) in (None, ""):
                        row[col] = 0


# ---------------------------------------
# NUMERIC SANITY
# ---------------------------------------
def _enforce_numeric_bounds(data):
    for rows in data.values():
        for row in rows:
            for k, v in row.items():
                if isinstance(v, (int, float)):
                    if v < 0:
                        row[k] = abs(v)


def _enforce_llm_rule_constraints(data: Dict[str, List[Dict[str, Any]]], rules: Dict[str, Any]) -> None:
    for rule in rules.get("rules", []):
        rule_type = rule.get("type")
        table = rule.get("table")

        if table not in data:
            continue

        if rule_type == "range_constraint":
            column = rule.get("column")
            min_val = rule.get("min")
            max_val = rule.get("max")
            for row in data.get(table, []):
                value = row.get(column)
                if value is None:
                    continue
                try:
                    if min_val is not None and value < min_val:
                        row[column] = min_val
                    if max_val is not None and row.get(column) > max_val:
                        row[column] = max_val
                except Exception:
                    continue

        elif rule_type == "distribution":
            column = rule.get("column")
            values = rule.get("values", {})
            if not values:
                continue
            keys = list(values.keys())
            weights = list(values.values())
            for row in data.get(table, []):
                if row.get(column) not in values:
                    row[column] = random.choices(keys, weights)[0]

        elif rule_type == "uniqueness":
            column = rule.get("column")
            seen = set()
            for row in data.get(table, []):
                value = row.get(column)
                if value in seen:
                    row[column] = f"{value}_{random.randint(1, 9999)}"
                seen.add(row.get(column))


# ---------------------------------------
# MAIN NODE
# ---------------------------------------
def consistency_enforcer_node(state: VolumizerState) -> Dict[str, Any]:
    data = state.get("generated_data", {})
    spec = state.get("spec_json", {})
    schema_graph = state.get("schema_graph", {})
    rules = state.get("llm_rules", {})

    # Existing logic
    _apply_derived_columns(data, _collect_derived_rules(spec), schema_graph)
    _fix_date_ranges(data)

    # New enforcement layer
    _enforce_llm_rule_constraints(data, rules)
    _enforce_foreign_keys(data, schema_graph)
    _enforce_not_null(data, schema_graph)
    _enforce_numeric_bounds(data)

    return {"generated_data": data}
