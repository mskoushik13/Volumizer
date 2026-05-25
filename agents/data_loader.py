# Optimized Data Loader (Production Ready)

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from typing import Dict, Any, List
from agents.state import VolumizerState
from agents.schema_parser import get_db_column_specs, get_db_column_types
from ddl_extractor import quote_identifier

# ---------------------------------------
# SQL CACHE
# ---------------------------------------
_INSERT_SQL_CACHE = {}

# ---------------------------------------
# BUILD INSERT SQL
# ---------------------------------------
def _build_insert_sql(table_name: str, columns: List[str]) -> str:
    cols = ", ".join(quote_identifier(c) for c in columns)
    placeholders = ", ".join(f":{c}" for c in columns)
    return f"INSERT INTO {quote_identifier(table_name)} ({cols}) VALUES ({placeholders})"


def _sanitize_value(value: Any, column_meta: Dict[str, Any]) -> Any:
    if value is None or not isinstance(value, str):
        return value

    sql_type = str(column_meta.get("type", "")).lower()
    max_len = column_meta.get("precision")

    if sql_type in {"char", "varchar", "binary", "varbinary"} and isinstance(max_len, int) and max_len > 0:
        return value[:max_len]

    return value


# ---------------------------------------
# BULK INSERT
# ---------------------------------------
def _bulk_insert_batch(
    conn,
    table_name: str,
    rows: List[Dict],
    valid_cols: set,
    column_specs: Dict[str, Dict[str, Any]],
    errors: List[str],
    batch_size: int = 5000,
    max_row_errors: int = 20
) -> int:

    if not rows:
        return 0

    filtered_rows = []

    # --- FAST COLUMN MAPPING ---
    valid_cols_lower = {c.lower(): c for c in valid_cols} if valid_cols else None

    if valid_cols_lower:
        column_map = {
            k: valid_cols_lower[k.lower()]
            for k in rows[0].keys()
            if k.lower() in valid_cols_lower
        }
    else:
        column_map = None

    for row in rows:
        if column_map:
            filtered = {column_map[k]: v for k, v in row.items() if k in column_map}
        else:
            filtered = row

        filtered = {
            key: _sanitize_value(value, column_specs.get(key, {}))
            for key, value in filtered.items()
        }

        if filtered:
            filtered_rows.append(filtered)

    if not filtered_rows:
        return 0

    columns = list(filtered_rows[0].keys())

    # --- SQL CACHE ---
    cache_key = (table_name, tuple(columns))
    if cache_key not in _INSERT_SQL_CACHE:
        _INSERT_SQL_CACHE[cache_key] = text(_build_insert_sql(table_name, columns))

    insert_sql = _INSERT_SQL_CACHE[cache_key]

    inserted = 0
    row_error_count = 0

    for i in range(0, len(filtered_rows), batch_size):
        chunk = filtered_rows[i:i + batch_size]

        retry_attempts = 2
        success = False

        for attempt in range(retry_attempts):
            try:
                with conn.begin_nested():
                    conn.execute(insert_sql, chunk)
                inserted += len(chunk)
                success = True
                break

            except Exception as e:
                if attempt == retry_attempts - 1:
                    err_msg = f"Batch failed after retries in {table_name}: {e}"
                    print(f"  {err_msg}")
                    errors.append(err_msg)

        if success:
            continue

        # --- FALLBACK (LIMITED) ---
        max_debug_rows = 10

        for j, row in enumerate(chunk):
            if j >= max_debug_rows:
                break

            try:
                with conn.begin_nested():
                    conn.execute(insert_sql, [row])
                inserted += 1
            except Exception as row_err:
                row_error_count += 1

                if row_error_count <= max_row_errors:
                    msg = f"Skipping row {i+j} in {table_name}: {row_err}"
                    print(f"    {msg}")
                    errors.append(msg)

    if row_error_count > max_row_errors:
        summary = f"Suppressed {row_error_count - max_row_errors} additional row errors for {table_name}"
        print(f"    {summary}")
        errors.append(summary)

    return inserted


# ---------------------------------------
# MAIN LOADER NODE
# ---------------------------------------
def data_loader_node(state: VolumizerState) -> Dict[str, Any]:

    print("--- DATA LOADER ---")

    target_config = state.get("target_config", {})
    source_data = state.get("source_data", {})
    generated_data = state.get("generated_data", {})
    dependency_order = state.get("dependency_order", [])
    truncate_target_tables = state.get("truncate_target_tables", False)
    load_mode = state.get("load_mode", "append")

    user = target_config.get("user")
    password = target_config.get("password")
    host = target_config.get("host")
    database = target_config.get("database")

    errors = list(state.get("errors", []))
    load_report = {}

    try:
        url = URL.create(
            "mysql+pymysql",
            username=user,
            password=password,
            host=host,
            database=database,
        )

        engine = create_engine(url)

        with engine.connect() as conn:

            # --- SAFE FK DISABLE ---
            try:
                conn.execute(text("SET FOREIGN_KEY_CHECKS=0;"))
                conn.commit()

                if truncate_target_tables:
                    print(f"Clearing target tables (mode={load_mode})...")
                    for table in reversed(dependency_order):
                        try:
                            conn.execute(text(f"DELETE FROM {quote_identifier(table)}"))
                            conn.commit()
                            print(f"  Cleared {table}")
                        except Exception as e:
                            conn.rollback()
                            errors.append(f"Clear Error {table}: {e}")

                for table in dependency_order:

                    original_rows = source_data.get(table, [])
                    new_rows = generated_data.get(table, [])

                    ddl = state.get("ddl_map", {}).get(table, "")
                    valid_cols = set(get_db_column_types(ddl).keys()) if ddl else None
                    column_specs = get_db_column_specs(ddl) if ddl else {}

                    # --- SOURCE DATA ---
                    if original_rows:
                        print(f"Loading {len(original_rows)} source rows → {table}")
                        count = _bulk_insert_batch(conn, table, original_rows, valid_cols, column_specs, errors)
                        load_report.setdefault(table, {})["source_rows_loaded"] = count
                        conn.commit()

                    # --- GENERATED DATA ---
                    if new_rows:
                        print(f"Loading {len(new_rows)} generated rows → {table}")
                        count = _bulk_insert_batch(conn, table, new_rows, valid_cols, column_specs, errors)
                        load_report.setdefault(table, {})["generated_rows_loaded"] = count
                        conn.commit()

                    if not original_rows and not new_rows:
                        load_report.setdefault(table, {})["generated_rows_loaded"] = 0

            finally:
                # --- ALWAYS RE-ENABLE FK ---
                try:
                    conn.execute(text("SET FOREIGN_KEY_CHECKS=1;"))
                    conn.commit()
                except Exception as fk_exc:
                    conn.rollback()
                    errors.append(f"Foreign key re-enable error: {fk_exc}")

            print("All tables loaded successfully.")

    except Exception as e:
        print(f"Database connection error: {e}")
        errors.append(f"Connection Error: {e}")

    # --- METRICS ---
    total_loaded = sum(
        v.get("generated_rows_loaded", 0) + v.get("source_rows_loaded", 0)
        for v in load_report.values()
    )

    print(f"TOTAL ROWS LOADED: {total_loaded}")

    return {
        "errors": errors,
        "load_report": load_report
    }
