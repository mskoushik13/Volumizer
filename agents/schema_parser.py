import re
from typing import Any, Dict, List, Tuple


# ---------------------------------------
# COLUMN SPEC EXTRACTION (IMPROVED)
# ---------------------------------------
def get_db_column_specs(ddl: str) -> Dict[str, Dict[str, Any]]:
    col_specs = {}

    for line in ddl.splitlines():
        line = line.strip().rstrip(",")

        if not line:
            continue

        lower = line.lower()

        if (
            lower.startswith("create table")
            or line.startswith("(")
            or line.startswith(")")
        ):
            continue

        # Skip constraints
        if any(lower.startswith(k) for k in ["primary", "foreign", "constraint", "key", "unique", "index"]):
            continue

        # --- IMPROVED REGEX ---
        match = re.match(
            r'`?([a-zA-Z0-9_]+)`?\s+([a-zA-Z]+)(?:\(([^)]*)\))?(.*)',
            line
        )

        if not match:
            continue

        col_name = match.group(1)
        sql_type = match.group(2).lower()
        params = match.group(3)
        extras = match.group(4).lower()

        spec = {
            "type": sql_type,
            "nullable": "not null" not in extras,
            "auto_increment": "auto_increment" in extras,
        }

        # --- DEFAULT VALUE ---
        default_match = re.search(r'default\s+([^ ]+)', extras)
        if default_match:
            spec["default"] = default_match.group(1).strip("'\"")

        # --- PRECISION / SCALE ---
        if params:
            parts = [p.strip() for p in params.split(",")]
            if all(p.isdigit() for p in parts):
                spec["precision"] = int(parts[0])
                if len(parts) > 1:
                    spec["scale"] = int(parts[1])

        col_specs[col_name] = spec

    return col_specs


# ---------------------------------------
# COLUMN TYPES (UNCHANGED BUT CLEAN)
# ---------------------------------------
def get_db_column_types(ddl: str) -> Dict[str, str]:
    specs = get_db_column_specs(ddl)
    return {col: meta.get("type") for col, meta in specs.items()}


# ---------------------------------------
# PRIMARY KEYS
# ---------------------------------------
def extract_primary_keys(ddl: str) -> List[str]:
    pk_match = re.search(r'PRIMARY KEY\s*\((.*?)\)', ddl, re.IGNORECASE)
    if not pk_match:
        return []

    return [
        c.strip().strip('`"')
        for c in pk_match.group(1).split(",")
    ]


# ---------------------------------------
# FOREIGN KEYS (UPDATED STRUCTURE)
# ---------------------------------------
def extract_foreign_keys(ddl: str) -> Dict[str, Dict[str, str]]:
    fk_pattern = re.compile(
        r'FOREIGN KEY\s*\((.*?)\)\s*REFERENCES\s*`?(\w+)`?\s*\((.*?)\)',
        re.IGNORECASE | re.DOTALL
    )

    fks = {}

    for match in fk_pattern.finditer(ddl):
        local_cols = [c.strip().strip('`"') for c in match.group(1).split(",")]
        ref_table = match.group(2).strip()
        ref_cols = [c.strip().strip('`"') for c in match.group(3).split(",")]

        for l, r in zip(local_cols, ref_cols):
            fks[l] = {
                "ref_table": ref_table,
                "ref_column": r
            }

    return fks


# ---------------------------------------
# SCHEMA GRAPH (UPDATED)
# ---------------------------------------
def build_schema_graph(ddl_map: Dict[str, str]) -> Dict[str, Any]:
    schema = {}

    for table, ddl in ddl_map.items():
        schema[table] = {
            "columns": get_db_column_specs(ddl),   # 🔥 NEW
            "pk": extract_primary_keys(ddl),
            "fks": extract_foreign_keys(ddl)       # 🔥 UPDATED STRUCTURE
        }

    return schema


# ---------------------------------------
# FIND JOIN PATH (UPDATED FOR NEW FK STRUCTURE)
# ---------------------------------------
def find_join_path(schema_graph, source, target):
    """
    Find path like:
    order_items → orders → payments
    """

    from collections import deque

    queue = deque([(source, [])])
    visited = set()

    while queue:
        current, path = queue.popleft()

        if current == target:
            return path

        visited.add(current)

        # forward edges
        for col, ref in schema_graph.get(current, {}).get("fks", {}).items():
            ref_table = ref["ref_table"]
            ref_col = ref["ref_column"]

            if ref_table not in visited:
                queue.append(
                    (ref_table, path + [(current, col, ref_table, ref_col)])
                )

        # reverse edges
        for t, meta in schema_graph.items():
            for c, ref in meta.get("fks", {}).items():
                if ref["ref_table"] == current and t not in visited:
                    queue.append(
                        (t, path + [(t, c, current, ref["ref_column"])])
                    )

    return None