from copy import deepcopy
from typing import Any, Dict


def _normalize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return normalize_config(value)
    if isinstance(value, list):
        return [_normalize_value(item) for item in value]
    return value


def normalize_config(config: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(config, dict):
        return config

    normalized: Dict[str, Any] = {}
    parameters = config.get("parameters")

    if isinstance(parameters, dict):
        normalized["parameters"] = _normalize_value(parameters)
        for key, value in parameters.items():
            normalized[key] = _normalize_value(value)

    for key, value in config.items():
        if key == "parameters":
            continue
        normalized[key] = _normalize_value(value)

    return normalized


def normalize_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    normalized = deepcopy(spec)

    for table_spec in normalized.get("tables", {}).values():
        columns = table_spec.get("columns", {})
        if not isinstance(columns, dict):
            continue
        for column, config in list(columns.items()):
            if isinstance(config, dict):
                columns[column] = normalize_config(config)

    return normalized
