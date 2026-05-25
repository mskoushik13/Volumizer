"""
Dynamic Rule Engine (LLM-driven)

Supports multiple rule types safely.
NO hardcoded domain logic.
"""

import ast
import random
import re
from typing import Any, Dict

import numexpr as ne


_FAILED = object()


# -------------------------------
# SAFE EXPRESSION EVALUATOR
# -------------------------------
def _coerce_numexpr_result(value: Any) -> Any:
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            return value
    return value


def _numeric_locals(row: Dict[str, Any]) -> Dict[str, Any]:
    locals_dict: Dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, (bool, int, float)):
            locals_dict[key] = value
    return locals_dict


def _evaluate_numexpr(expr: str, row: Dict[str, Any]) -> Any:
    result = ne.evaluate(expr, local_dict=_numeric_locals(row))
    return _coerce_numexpr_result(result)


def _safe_ast_eval(expr: str, row: Dict[str, Any]) -> Any:
    node = ast.parse(expr, mode="eval")

    def _eval(current: ast.AST) -> Any:
        if isinstance(current, ast.Expression):
            return _eval(current.body)
        if isinstance(current, ast.Constant):
            return current.value
        if isinstance(current, ast.Name):
            return row.get(current.id)
        if isinstance(current, ast.UnaryOp):
            operand = _eval(current.operand)
            if isinstance(current.op, ast.USub):
                return -operand
            if isinstance(current.op, ast.UAdd):
                return +operand
            if isinstance(current.op, ast.Not):
                return not operand
            raise ValueError("Unsupported unary operator")
        if isinstance(current, ast.BinOp):
            left = _eval(current.left)
            right = _eval(current.right)
            if isinstance(current.op, ast.Add):
                return left + right
            if isinstance(current.op, ast.Sub):
                return left - right
            if isinstance(current.op, ast.Mult):
                return left * right
            if isinstance(current.op, ast.Div):
                return left / right
            if isinstance(current.op, ast.Mod):
                return left % right
            if isinstance(current.op, ast.Pow):
                return left ** right
            if isinstance(current.op, ast.BitAnd):
                return left & right
            if isinstance(current.op, ast.BitOr):
                return left | right
            raise ValueError("Unsupported binary operator")
        if isinstance(current, ast.BoolOp):
            values = [_eval(v) for v in current.values]
            if isinstance(current.op, ast.And):
                return all(values)
            if isinstance(current.op, ast.Or):
                return any(values)
            raise ValueError("Unsupported boolean operator")
        if isinstance(current, ast.Compare):
            left = _eval(current.left)
            for op, comparator in zip(current.ops, current.comparators):
                right = _eval(comparator)
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.Lt):
                    ok = left < right
                elif isinstance(op, ast.LtE):
                    ok = left <= right
                elif isinstance(op, ast.Gt):
                    ok = left > right
                elif isinstance(op, ast.GtE):
                    ok = left >= right
                elif isinstance(op, ast.In):
                    ok = left in right
                elif isinstance(op, ast.NotIn):
                    ok = left not in right
                elif isinstance(op, ast.Is):
                    ok = left is right
                elif isinstance(op, ast.IsNot):
                    ok = left is not right
                else:
                    raise ValueError("Unsupported comparison operator")
                if not ok:
                    return False
                left = right
            return True
        if isinstance(current, ast.IfExp):
            return _eval(current.body) if _eval(current.test) else _eval(current.orelse)
        if isinstance(current, (ast.List, ast.Tuple, ast.Set)):
            return [_eval(elt) for elt in current.elts]
        if isinstance(current, ast.Dict):
            return {_eval(k): _eval(v) for k, v in zip(current.keys, current.values)}
        raise ValueError(f"Unsupported expression node: {type(current).__name__}")

    return _eval(node)


def _evaluate_expression_value(expr: str, row: Dict[str, Any]) -> Any:
    try:
        return _evaluate_numexpr(expr, row)
    except Exception:
        try:
            return _safe_ast_eval(expr, row)
        except Exception:
            return _FAILED


def evaluate_expression(expr: str, row: Dict[str, Any]):
    result = _evaluate_expression_value(expr, row)
    return None if result is _FAILED else result


def _evaluate_condition(expr: str, row: Dict[str, Any]) -> bool:
    result = _evaluate_expression_value(expr, row)
    return bool(result) if result is not _FAILED else False


def _apply_assignment(statement: str, row: Dict[str, Any]) -> bool:
    try:
        parsed = ast.parse(statement, mode="exec")
    except Exception:
        return False

    if len(parsed.body) != 1 or not isinstance(parsed.body[0], ast.Assign):
        return False

    assignment = parsed.body[0]
    if len(assignment.targets) != 1:
        return False

    target = assignment.targets[0]
    if isinstance(target, ast.Name):
        column = target.id
    elif (
        isinstance(target, ast.Subscript)
        and isinstance(target.value, ast.Name)
        and target.value.id == "row"
        and isinstance(target.slice, ast.Constant)
        and isinstance(target.slice.value, str)
    ):
        column = target.slice.value
    else:
        return False

    try:
        rhs_expr = ast.unparse(assignment.value)
    except Exception:
        return False

    value = _evaluate_expression_value(rhs_expr, row)
    if value is _FAILED:
        return False

    row[column] = value
    return True


def _repair_temporal_rule(expr: str, row: Dict[str, Any]) -> None:
    parts = [part.strip() for part in re.split(r"<=|<", expr) if part.strip()]
    if len(parts) < 2:
        return

    previous_value = row.get(parts[0])
    for column in parts[1:]:
        current_value = row.get(column)
        if previous_value is None or current_value is None:
            previous_value = current_value
            continue
        if current_value < previous_value:
            row[column] = previous_value
            current_value = previous_value
        previous_value = current_value


# -------------------------------
# APPLY RULES
# -------------------------------
def apply_llm_rules(generated_data: Dict[str, Any], rules: Dict[str, Any]):

    for rule in rules.get("rules", []):

        rtype = rule.get("type")

        # ----------------------------------
        # 1. COLUMN DEPENDENCY
        # ----------------------------------
        if rtype == "column_dependency":
            table = rule.get("table")
            target = rule.get("target_column")
            expr = rule.get("rule")

            for row in generated_data.get(table, []):
                val = evaluate_expression(expr, row)
                if val is not None:
                    row[target] = val

        # ----------------------------------
        # 2. CROSS TABLE
        # ----------------------------------
        elif rtype == "cross_table":
            table = rule.get("table")
            source = rule.get("source_table")
            join = rule.get("join_on")
            target = rule.get("target_column")
            source_field = rule.get("rule")

            lookup = {
                r.get(join): r for r in generated_data.get(source, [])
            }

            for row in generated_data.get(table, []):
                ref = lookup.get(row.get(join))
                if ref:
                    row[target] = ref.get(source_field)

        # ----------------------------------
        # 3. DISTRIBUTION
        # ----------------------------------
        elif rtype == "distribution":
            table = rule.get("table")
            col = rule.get("column")
            values = rule.get("values", {})

            if not values:
                continue

            keys = list(values.keys())
            probs = list(values.values())

            for row in generated_data.get(table, []):
                row[col] = random.choices(keys, probs)[0]

        # ----------------------------------
        # 4. CONDITIONAL
        # ----------------------------------
        elif rtype == "conditional":
            table = rule.get("table")
            conditions = rule.get("conditions", [])

            for row in generated_data.get(table, []):
                for cond in conditions:
                    try:
                        if _evaluate_condition(cond["if"], row):
                            _apply_assignment(cond["then"], row)
                    except Exception:
                        continue

        # ----------------------------------
        # 5. TEMPORAL
        # ----------------------------------
        elif rtype == "temporal":
            table = rule.get("table")
            rules_list = rule.get("rules", [])

            for row in generated_data.get(table, []):
                for expr in rules_list:
                    try:
                        if not _evaluate_condition(expr, row):
                            _repair_temporal_rule(expr, row)
                    except Exception:
                        continue

        # ----------------------------------
        # 6. RANGE CONSTRAINT
        # ----------------------------------
        elif rtype == "range_constraint":
            table = rule.get("table")
            col = rule.get("column")
            min_val = rule.get("min")
            max_val = rule.get("max")

            for row in generated_data.get(table, []):
                val = row.get(col)
                if val is None:
                    continue
                try:
                    if min_val is not None and val < min_val:
                        row[col] = min_val
                    if max_val is not None and val > max_val:
                        row[col] = max_val
                except Exception:
                    continue

        # ----------------------------------
        # 7. NULLABILITY
        # ----------------------------------
        elif rtype == "nullability":
            table = rule.get("table")
            col = rule.get("column")
            prob = rule.get("probability", 0.0)

            for row in generated_data.get(table, []):
                if random.random() < prob:
                    row[col] = None

        # ----------------------------------
        # 8. UNIQUENESS
        # ----------------------------------
        elif rtype == "uniqueness":
            table = rule.get("table")
            col = rule.get("column")

            seen = set()
            for row in generated_data.get(table, []):
                val = row.get(col)
                if val in seen:
                    row[col] = f"{val}_{random.randint(1, 9999)}"
                seen.add(row[col])

        # ----------------------------------
        # 9. FORMAT
        # ----------------------------------
        elif rtype == "format":
            # Placeholder for future regex/pattern enforcement.
            continue

        # ----------------------------------
        # 10. CORRELATION (basic)
        # ----------------------------------
        elif rtype == "correlation":
            # Placeholder for future correlation modeling.
            continue


# -------------------------------
# ENTRY POINT
# -------------------------------
def apply_business_rules(state: Dict[str, Any], generated_data: Dict[str, Any]) -> Dict[str, Any]:

    rules = state.get("llm_rules", {})

    if rules:
        apply_llm_rules(generated_data, rules)

    return generated_data
