import csv
import json
import os
import random
import string
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List
import numexpr as ne
from faker import Faker
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from agents.business_rules import apply_business_rules
from agents.state import VolumizerState
from agents.spec_utils import normalize_config, normalize_spec
from utils.api_client import call_insert_update
GLOBAL_SEED = 42

def set_seed(seed=GLOBAL_SEED):
    random.seed(seed)
    Faker.seed(seed)
fake = Faker()
_LOOKUP_CACHE: Dict[str, List[Dict[str, Any]]] = {}


def strategy_sequence(config, row_index, **kwargs):
    return config.get("start", 1) + row_index

def strategy_uuid(**kwargs):
    return str(uuid.uuid4())

def strategy_constant(config, **kwargs):
    return config.get("value")

def strategy_weighted_choice(config, **kwargs):
    vals = config.get("values", {})
    if not vals:
        return None
    return random.choices(list(vals.keys()), weights=list(vals.values()))[0]

def strategy_uniform_choice(config, **kwargs):
    vals = config.get("values", [])
    return random.choice(vals) if vals else None

def strategy_numeric_range(config, **kwargs):
    min_v, max_v = config.get("min", 1), config.get("max", 100)
    scale = config.get("scale", config.get("precision"))

    if scale is not None:
        value = Decimal(str(random.uniform(min_v, max_v)))
        quant = Decimal("1").scaleb(-scale)
        return float(value.quantize(quant, rounding=ROUND_HALF_UP))

    return random.randint(int(min_v), int(max_v))


def _faker_unique_username(unique_seed):
    username = fake.user_name()
    separator = "_" if username and username[-1] not in {"_", "."} else ""
    return f"{username}{separator}{unique_seed}"


def _faker_unique_email(provider, unique_seed):
    if provider == "safe_email":
        local_part = fake.user_name()
        domain = "example.com"
    elif provider == "free_email":
        local_part, domain = fake.free_email().split("@", 1)
    else:
        local_part, domain = fake.email().split("@", 1)
    separator = "_" if local_part and local_part[-1] not in {"_", "."} else ""
    return f"{local_part}{separator}{unique_seed}@{domain}"


def _expand_regex_token(charset: str) -> str:
    if charset == "A-Z":
        return random.choice(string.ascii_uppercase)
    if charset == "a-z":
        return random.choice(string.ascii_lowercase)
    if charset == "0-9":
        return random.choice(string.digits)
    if charset == "a-zA-Z0-9":
        return random.choice(string.ascii_letters + string.digits)
    if charset == "a-zA-Z":
        return random.choice(string.ascii_letters)
    return random.choice(charset)

def strategy_regex(config, **kwargs):
    pattern = str(config.get("pattern", ""))
    out = []
    idx = 0
    while idx < len(pattern):
        ch = pattern[idx]
        if ch == "[":
            end = pattern.find("]", idx)
            if end == -1:
                out.append(ch)
                idx += 1
                continue
            charset = pattern[idx + 1:end]
            idx = end + 1
            min_rep = max_rep = 1
            if idx < len(pattern) and pattern[idx] == "{":
                close = pattern.find("}", idx)
                if close != -1:
                    rep_text = pattern[idx + 1:close]
                    if "," in rep_text:
                        left, right = rep_text.split(",", 1)
                        min_rep = int(left)
                        max_rep = int(right)
                    else:
                        min_rep = max_rep = int(rep_text)
                    idx = close + 1
            out.extend(_expand_regex_token(charset) for _ in range(random.randint(min_rep, max_rep)))
            continue
        out.append(ch)
        idx += 1
    return "".join(out)

def strategy_faker(config, **kwargs):
    provider = config.get("provider", "word")
    max_length = config.get("max_length", config.get("length"))
    row_data = kwargs.get("row_data", {})
    row_index = kwargs.get("row_index", 0)
    unique_seed = (
        row_data.get("user_id")
        or row_data.get("id")
        or config.get("start", 1) + row_index
    )

    if config.get("unique") and provider in {"email", "safe_email", "free_email"}:
        value = _faker_unique_email(provider, unique_seed)
    elif config.get("unique") and provider in {"user_name", "username"}:
        value = _faker_unique_username(unique_seed)
    else:
        value = getattr(fake, provider, fake.word)()

    if config.get("unique") and isinstance(value, str) and provider not in {"email", "safe_email", "free_email", "user_name", "username"}:
        value = f"{value}_{unique_seed}"

    if max_length and isinstance(value, str) and len(value) > max_length:
        suffix = str(unique_seed)
        if config.get("unique") and len(suffix) < max_length:
            value = f"{value[:max_length - len(suffix) - 1]}_{suffix}"
        else:
            value = value[:max_length]
    return value

def strategy_lorem(config, **kwargs):
    if config.get("paragraphs"):
        value = "\n\n".join(fake.paragraph() for _ in range(int(config["paragraphs"])))
    else:
        value = " ".join(fake.sentence() for _ in range(int(config.get("sentences", 1))))
    max_chars = config.get("max_chars", config.get("max_length", config.get("length")))
    if max_chars:
        value = value[: int(max_chars)]
    return value


def strategy_credit_card(config, **kwargs):
    prefix = str(config.get("prefix", ""))
    length = int(config.get("length", 16))
    remaining = length - len(prefix)
    return prefix + "".join(str(random.randint(0, 9)) for _ in range(max(0, remaining)))

def strategy_ssn(config, **kwargs):
    return f"{random.randint(100,999)}-{random.randint(10,99)}-{random.randint(1000,9999)}"

def strategy_cvv(config, **kwargs):
    min_val = int(config.get("min", 100))
    max_val = int(config.get("max", 999))
    return f"{random.randint(min_val, max_val)}"

def strategy_expiry_date(config, **kwargs):
    start_year = int(config.get("start_year", datetime.now().year))
    year_range = int(config.get("year_range", 8))
    year = random.randint(start_year, start_year + year_range)
    month = random.randint(1, 12)
    return f"{month:02d}/{str(year)[-2:]}"

def strategy_policy_number(config, **kwargs):
    prefix = str(config.get("prefix", "POL"))
    return prefix + str(random.randint(1000, 9999))

def strategy_stock_symbol(config, **kwargs):
    min_len = int(config.get("min_length", 3))
    max_len = int(config.get("max_length", 5))
    length = random.randint(min_len, max_len)
    return "".join(random.choices(string.ascii_uppercase, k=length))

def strategy_unique_sequence(config, row_index, **kwargs):
    template = config.get("template", "val_{n}")
    max_length = config.get("max_length", config.get("length"))
    base_index = int(config.get("start", 1))
    n_value = base_index + row_index
    value = template.replace("{n}", str(n_value))
    if max_length and len(value) > max_length:
        n_str = str(n_value)
        prefix_budget = max_length - len(n_str) - 1
        if prefix_budget > 0:
            col_prefix = template.split("_{n}")[0][:prefix_budget]
            value = f"{col_prefix}_{n_str}"
        else:
            value = n_str[:max_length]
    return value


def _parse_datetime_value(value):
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m/%y", "%m/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except Exception:
            continue
    return None

def _format_datetime_value(value: datetime, fmt_name: str | None):
    fmt_name = (fmt_name or "datetime").lower()
    if fmt_name in {"date_only", "date"}:
        return value.strftime("%Y-%m-%d")
    if fmt_name == "unix_epoch":
        return int(value.timestamp())
    if fmt_name == "iso8601":
        return value.isoformat()
    return value.strftime("%Y-%m-%d %H:%M:%S")

def strategy_timestamp_range(config, row_data, **kwargs):
    min_val = config.get("min", "2020-01-01")
    max_val = config.get("max", "now")
    after = config.get("after")
    max_offset_days = int(config.get("max_offset_days", 365))
    output_format = config.get("format")

    min_dt = _parse_datetime_value(min_val) if isinstance(min_val, str) else min_val
    if isinstance(max_val, str) and max_val.lower() == "now":
        max_dt = datetime.now()
    else:
        max_dt = _parse_datetime_value(max_val) if isinstance(max_val, str) else max_val

    if after:
        ref_value = row_data.get(after.replace("$parent.", "_carried_"))
        ref_dt = _parse_datetime_value(ref_value)
        if ref_dt:
            min_dt = max(min_dt, ref_dt) if min_dt else ref_dt
            candidate_max = ref_dt + timedelta(days=max_offset_days)
            max_dt = min(max_dt, candidate_max) if max_dt else candidate_max

    if max_dt < min_dt:
        max_dt = min_dt

    delta = (max_dt - min_dt).days
    if delta <= 0:
        return _format_datetime_value(min_dt, output_format)
    generated = min_dt + timedelta(days=random.randint(0, delta))
    return _format_datetime_value(generated, output_format)

def _add_days(value, days):
    parsed = _parse_datetime_value(value)
    if not parsed:
        return None
    return parsed + timedelta(days=int(days))

def _subtract_days(value, days):
    parsed = _parse_datetime_value(value)
    if not parsed:
        return None
    return parsed - timedelta(days=int(days))

def _coalesce(*values):
    for value in values:
        if value not in (None, ""):
            return value
    return None

def _round_money(value, scale=2):
    if value in (None, ""):
        return None
    quant = Decimal("1").scaleb(-int(scale))
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))

def _coerce_expression_result(value, config):
    if isinstance(value, datetime):
        return _format_datetime_value(value, config.get("format"))
    if isinstance(value, Decimal):
        return float(value)
    fmt = str(config.get("format", "")).strip()
    if isinstance(value, float) and fmt == "0.00":
        return _round_money(value, 2)
    scale = config.get("scale")
    if isinstance(value, float) and scale is not None:
        return _round_money(value, int(scale))
    return value

def strategy_expression(config, row_data, **kwargs):
    expr = config.get("expr") or config.get("formula_expression") or ""
    scope = {
        "row": row_data,
        "add_days": _add_days,
        "subtract_days": _subtract_days,
        "coalesce": _coalesce,
        "round_money": _round_money,
        "Decimal": Decimal,
    }
    for key, value in row_data.items():
        if key.startswith("_carried_"):
            continue
        scope[key] = value


    try:
        result = ne.evaluate(expr, local_dict=scope)
    except Exception:
        result = None
    return _coerce_expression_result(result, config)

def strategy_derived(**kwargs):
    return None


def _apply_value_constraints(value, config):
    if isinstance(value, str):
        max_len = config.get("max_length", config.get("max_chars", config.get("length")))
        if max_len is not None:
            return value[: int(max_len)]
    return value


_LOOKUP_CACHE: Dict[str, List[Dict[str, Any]]] = {}

def _load_lookup_rows(source: str) -> List[Dict[str, Any]]:
    if source in _LOOKUP_CACHE:
        return _LOOKUP_CACHE[source]
    with open(source, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    _LOOKUP_CACHE[source] = rows
    return rows

def strategy_lookup(config, **kwargs):
    source = config.get("source")
    if not source:
        return None
    source_path = source if os.path.isabs(source) else os.path.join(os.getcwd(), source)
    rows = _load_lookup_rows(source_path)
    if not rows:
        return None
    column = config.get("column")
    if config.get("distribution") == "weighted" and config.get("weight_column"):
        weight_column = config["weight_column"]
        chosen = random.choices(rows, weights=[float(r.get(weight_column, 1) or 1) for r in rows])[0]
    else:
        chosen = random.choice(rows)
    return chosen.get(column)

# --- REPLACE FULL FUNCTION ---
_FK_CACHE: Dict[str, Dict[str, Any]] = {}

def _get_fk_candidates(reference: str, generated_data: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    ref_table, ref_col = reference.split(".", 1)
    parent_rows = generated_data.get(ref_table, [])
    cache_entry = _FK_CACHE.get(reference)
    parent_rows_id = id(parent_rows)
    parent_row_count = len(parent_rows)

    if (
        not cache_entry
        or cache_entry.get("parent_rows_id") != parent_rows_id
        or cache_entry.get("parent_row_count") != parent_row_count
    ):
        candidates = [
            row for row in parent_rows
            if row.get(ref_col) is not None
        ]
        cache_entry = {
            "parent_rows_id": parent_rows_id,
            "parent_row_count": parent_row_count,
            "candidates": candidates,
        }
        _FK_CACHE[reference] = cache_entry

    return cache_entry.get("candidates", [])

def strategy_fk(config, row_data, generated_data, **kwargs):
    key = config.get("references")
    if not key or "." not in key:
        return None

    ref_table, ref_col = key.split(".", 1)
    candidates = _get_fk_candidates(key, generated_data)

    if not candidates:
        return None

    chosen = random.choice(candidates)

    for attr in config.get("carry_attributes", []):
        row_data[f"_carried_{attr}"] = chosen.get(attr)

    return chosen.get(ref_col)


def strategy_conditional(config, row_data, row_index, generated_data, **kwargs):
    # This requires apply_strategy to evaluate nested, so we import locally or rely on kwargs
    apply_strategy_fn = kwargs.get("apply_strategy_fn")
    on_col = config.get("on", "")
    val = row_data.get(on_col.replace("$parent.", "_carried_"))
    rule = config.get("map", {}).get(str(val), config.get("map", {}).get("__default__", {}))
    if not isinstance(rule, dict):
        return rule
    if "value" in rule and "strategy" not in rule:
        return rule.get("value")
    nested_strategy = rule.get("strategy")
    if nested_strategy == "constant":
        return rule.get("value")
    if apply_strategy_fn:
        return apply_strategy_fn(nested_strategy, rule, row_index, row_data, generated_data)
    return None


STRATEGY_DISPATCHER = {
    "sequence": strategy_sequence,
    "uuid": strategy_uuid,
    "constant": strategy_constant,
    "weighted_choice": strategy_weighted_choice,
    "uniform_choice": strategy_uniform_choice,
    "regex": strategy_regex,
    "numeric_range": strategy_numeric_range,
    "timestamp_range": strategy_timestamp_range,
    "faker": strategy_faker,
    "unique_sequence": strategy_unique_sequence,
    "expression": strategy_expression,
    "lookup": strategy_lookup,
    "lorem": strategy_lorem,
    "fk": strategy_fk,
    "conditional": strategy_conditional,
    "credit_card": strategy_credit_card,
    "ssn": strategy_ssn,
    "cvv": strategy_cvv,
    "expiry_date": strategy_expiry_date,
    "policy_number": strategy_policy_number,
    "stock_symbol": strategy_stock_symbol,
    "derived": strategy_derived,
}

def apply_strategy(strategy, config, row_index, row_data, generated_data):
    config = normalize_config(config)
    if config.get("nullable") and random.random() < config.get("null_ratio", 0.1):
        return None

    func = STRATEGY_DISPATCHER.get(strategy)
    if not func:
        return None

    try:
        value = func(
            config=config,
            row_index=row_index,
            row_data=row_data,
            generated_data=generated_data,
            apply_strategy_fn=apply_strategy
        )
        return _apply_value_constraints(value, config)
    except Exception as e:
        print(f"Error in strategy {strategy}: {e}")
        return None


def _build_unique_groups(cols: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    groups: Dict[str, List[str]] = defaultdict(list)
    for column, conf in cols.items():
        conf = normalize_config(conf)
        group = conf.get("unique_group")
        if group:
            groups[group].append(column)
    return dict(groups)

def _enforce_unique_groups(row, cols, row_index, generated_data, unique_group_sets, unique_groups):
    for group_name, group_cols in unique_groups.items():
        key = tuple(row.get(col) for col in group_cols)
        attempts = 0
        max_attempts = 100
        while key in unique_group_sets[group_name] and attempts < max_attempts:
            for col in group_cols:
                conf = normalize_config(cols.get(col, {}))
                if conf.get("db_generated") or conf.get("strategy") in {"derived", "fk"}:
                    continue
                row[col] = apply_strategy(conf.get("strategy"), conf, row_index, row, generated_data)
            key = tuple(row.get(col) for col in group_cols)
            attempts += 1
        unique_group_sets[group_name].add(key)
        if attempts >= max_attempts:
            raise RuntimeError(f"Unique constraint failed for group {group_name}")
    return row
def validate_row(row):
    for k, v in row.items():
        if isinstance(v, float) and (v != v):  # NaN check
            raise ValueError(f"Invalid value in {k}")
def _generate_self_reference_values(table_rows, self_reference, pk_column):
    if not table_rows or not pk_column:
        return
    ref_column = self_reference.get("column")
    if not ref_column:
        return
    null_ratio = float(self_reference.get("null_ratio", 0.02))
    max_depth = int(self_reference.get("max_depth", 5))
    fan_out = self_reference.get("fan_out", {})
    fan_min = int(fan_out.get("min", 1))
    fan_max = int(fan_out.get("max", 10))

    parent_pool: List[Dict[str, Any]] = []
    child_counts: Dict[Any, int] = defaultdict(int)
    depths: Dict[Any, int] = {}

    for row in table_rows:
        row_id = row.get(pk_column)
        eligible_parents = [
            p for p in parent_pool
            if depths.get(p.get(pk_column), 0) < max_depth and child_counts[p.get(pk_column)] < fan_max
        ]
        if (not parent_pool) or (random.random() < null_ratio) or not eligible_parents:
            row[ref_column] = None
            depths[row_id] = 0
        else:
            underfilled = [p for p in eligible_parents if child_counts[p.get(pk_column)] < fan_min]
            candidates = underfilled or eligible_parents
            parent = random.choice(candidates)
            parent_id = parent.get(pk_column)
            row[ref_column] = parent_id
            child_counts[parent_id] += 1
            depths[row_id] = depths.get(parent_id, 0) + 1
        parent_pool.append(row)

def generate_batch(table, t_spec, start, batch_size, generated_data):
    cols = t_spec.get("columns", {})
    end = min(start + batch_size, t_spec.get("row_count", 0))
    unique_groups = _build_unique_groups(cols)
    unique_group_sets: Dict[str, set] = {group_name: set() for group_name in unique_groups}

    batch = []
    for i in range(start, end):
        row = {}
        for c, conf in cols.items():
            if conf.get("db_generated") or conf.get("strategy") in {"derived", "conditional"}:
                continue
            row[c] = apply_strategy(conf.get("strategy"), conf, i, row, generated_data)

        for c, conf in cols.items():
            if not conf.get("db_generated") and conf.get("strategy") == "conditional":
                row[c] = apply_strategy(conf.get("strategy"), conf, i, row, generated_data)

        if unique_groups:
            row = _enforce_unique_groups(row, cols, i, generated_data, unique_group_sets, unique_groups)
        clean_row = {k: v for k, v in row.items() if not k.startswith("_carried_")}
        validate_row(clean_row)
        batch.append(clean_row)
    return batch

def generate_table_batches(table, t_spec, batch_size, generated_data):
    total = t_spec.get("row_count", 0)
    for start in range(0, total, batch_size):
        yield generate_batch(table, t_spec, start, batch_size, generated_data)


def _apply_sequence_offsets(spec: Dict[str, Any], state: VolumizerState) -> Dict[str, Any]:
    source_data = state.get("source_data", {})
    for table, table_spec in spec.get("tables", {}).items():
        existing_rows = source_data.get(table, [])
        if not existing_rows:
            continue
        for column, config in table_spec.get("columns", {}).items():
            if not isinstance(config, dict):
                continue
            if config.get("strategy") == "sequence":
                existing_values = [r.get(column) for r in existing_rows if isinstance(r.get(column), int)]
                if existing_values:
                    config["start"] = max(existing_values) + 1
            elif config.get("strategy") == "unique_sequence":
                config["start"] = max(int(config.get("start", 1)), len(existing_rows) + 1)
    return spec

def _apply_target_sequence_offsets(spec: Dict[str, Any], state: VolumizerState) -> Dict[str, Any]:
    if state.get("truncate_target_tables") or state.get("load_mode", "append") != "append":
        return spec
    target_config = state.get("target_config", {})
    user, password = target_config.get("user"), target_config.get("password")
    host, database = target_config.get("host"), target_config.get("database")
    if not all([user, host, database]):
        return spec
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
            for table, table_spec in spec.get("tables", {}).items():
                for column, config in table_spec.get("columns", {}).items():
                    if not isinstance(config, dict):
                        continue
                    if config.get("strategy") == "sequence":
                        try:
                            max_id = conn.execute(text(f"SELECT MAX(`{column}`) AS max_id FROM `{table}`")).scalar()
                            if max_id is not None:
                                config["start"] = max(int(config.get("start", 1)), int(max_id) + 1)
                        except Exception:
                            pass
                    elif config.get("strategy") == "unique_sequence":
                        try:
                            row_count = conn.execute(text(f"SELECT COUNT(*) AS row_count FROM `{table}`")).scalar()
                            if row_count is not None:
                                config["start"] = max(int(config.get("start", 1)), int(row_count) + 1)
                        except Exception:
                            pass
    except Exception as exc:
        print(f"Warning: could not read target max PKs: {exc}")
    return spec
def preload_fk_caches(spec, generated_data):
    _FK_CACHE.clear()
    for table, t_spec in spec.get("tables", {}).items():
        for col, conf in t_spec.get("columns", {}).items():
            conf = normalize_config(conf)
            if conf.get("strategy") == "fk":
                key = conf.get("references")
                if key and "." in key:
                    _get_fk_candidates(key, generated_data)
def data_generator_node(state: VolumizerState):
    set_seed(state.get("seed", GLOBAL_SEED))
    print("--- DATA GENERATOR (FINAL DYNAMIC) ---")
    
    # 🔥 STATE VALIDATION (CRITICAL)
    print("FULL STATE KEYS:", state.keys())
    print("request_id:", state.get("request_id"))
    print("table_id_map:", state.get("table_id_map"))
    
    # Hard fail if state is missing
    if not state.get("request_id"):
        raise Exception("❌ request_id missing in state")
    if not state.get("table_id_map"):
        raise Exception("❌ table_id_map missing in state")
    
    if state.get("errors"):
        return {"generated_data": {}, "errors": state.get("errors"), "request_id": state.get("request_id"), "table_id_map": state.get("table_id_map")}
    spec = state.get("spec_json", {})
    if not spec:
        spec_file_path = state.get("spec_file_path") or os.getenv("SPEC_FILE_PATH", "spec.json")
        if os.path.exists(spec_file_path):
            with open(spec_file_path, "r") as f:
                spec = json.load(f)

    spec = normalize_spec(spec)
    spec = _apply_sequence_offsets(spec, state)
    spec = _apply_target_sequence_offsets(spec, state)
    
    dependency_order = state.get("dependency_order", [])
    if spec.get("tables"):
        dependency_order = sorted(dependency_order, key=lambda t: spec.get("tables", {}).get(t, {}).get("phase", 0))
    batch_size = state.get("batch_size") or spec.get("config", {}).get("default_batch_size") or 10000

    generated_data = {}
    _FK_CACHE.clear()
    preload_fk_caches(spec, generated_data)
    
    request_id = state.get("request_id")
    table_id_map = state.get("table_id_map", {})
    print("FLOW CHECK request_id:", request_id)
    
    for table in dependency_order:
        table_id = table_id_map.get(table)
        print(f"TABLE DEBUG: {table} → {table_id}")
        
        # 🔥 STEP 1: Call InsertUpdate with StatusId=1 (Started)
        call_insert_update(
            request_id,
            status_id=1,
            table_id=table_id,
            message=f"{table} processing started"
        )
        
        try:
            t_spec = spec.get("tables", {}).get(table, {})
            table_rows = []
            for batch in generate_table_batches(table, t_spec, batch_size, generated_data):
                table_rows.extend(batch)
            self_reference = t_spec.get("self_reference")
            if isinstance(self_reference, dict):
                pk_cols = [c for c, conf in t_spec.get("columns", {}).items() if isinstance(conf, dict) and conf.get("strategy") in {"sequence", "uuid"}]
                _generate_self_reference_values(table_rows, self_reference, pk_cols[0] if pk_cols else None)
            generated_data[table] = table_rows
            print(f"{table}: {len(table_rows)} rows")
            
            # 🔥 STEP 2: Call InsertUpdate with StatusId=2 (Success)
            call_insert_update(
                request_id,
                status_id=2,
                table_id=table_id,
                message=f"{table} processed successfully"
            )
        
        except Exception as e:
            # 🔥 STEP 3: Call InsertUpdate with StatusId=3 (Failed)
            call_insert_update(
                request_id,
                status_id=3,
                table_id=table_id,
                message=f"{table} failed"
            )
            raise

    generated_data = apply_business_rules(state, generated_data)
    return {
        "generated_data": generated_data,
        "request_id": state.get("request_id"),
        "table_id_map": state.get("table_id_map")
    }


