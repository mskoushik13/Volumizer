from typing import Any, Dict, List, TypedDict, Optional


class VolumizerState(TypedDict):
    # ---------------------------------------
    # INPUT CONFIG
    # ---------------------------------------
    tables: List[str]
    multiplier: int
    source_config: Dict[str, Any]
    target_config: Dict[str, Any]
    truncate_target_tables: bool
    load_mode: str

    # ---------------------------------------
    # SOURCE DATA
    # ---------------------------------------
    source_counts: Dict[str, int]
    source_data: Dict[str, List[Dict[str, Any]]]
    sample_data: Dict[str, List[Dict[str, Any]]]

    # ---------------------------------------
    # SCHEMA
    # ---------------------------------------
    ddl_map: Dict[str, str]
    schema_graph: Dict[str, Any]
    dependency_order: List[str]

    # ---------------------------------------
    # SPEC + RULES
    # ---------------------------------------
    spec_json: Dict[str, Any]
    spec_file_path: str
    llm_rules: Dict[str, Any]   # 🔥 NEW

    # ---------------------------------------
    # GENERATION CONTROL
    # ---------------------------------------
    batch_size: int
    seed: int                  # 🔥 NEW (deterministic generation)

    # ---------------------------------------
    # OUTPUT DATA
    # ---------------------------------------
    generated_data: Dict[str, List[Dict[str, Any]]]

    # ---------------------------------------
    # VALIDATION + REPORTS
    # ---------------------------------------
    spec_validation_report: Dict[str, Any]
    validation_report: Dict[str, Any]
    load_report: Dict[str, Any]

    # ---------------------------------------
    # SYSTEM
    # ---------------------------------------
    pii_columns: List[str]
    errors: List[str]
    retry_count: int
    
    # ---------------------------------------
    # API TRACKING (🔥 CRITICAL FOR FRONTEND)
    # ---------------------------------------
    request_id: Optional[str]
    table_id_map: Optional[Dict[str, int]]