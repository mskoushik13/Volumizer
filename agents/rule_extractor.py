"""
LLM-based Business Rule Extractor

Purpose:
- Analyze schema + sample data
- Extract structured business rules
- Store in state["llm_rules"]

NO data generation here.
ONLY rule discovery.
"""

import json
from typing import Any, Dict

from langchain_core.messages import SystemMessage, HumanMessage

from agents.llm_factory import get_llm
from agents.state import VolumizerState


# -------------------------------------------------------
# PROMPT
# -------------------------------------------------------

RULE_PROMPT = """
You are a senior data modeling expert.

Your task:
Analyze the database schema and sample data, and extract business rules.

Return ONLY valid JSON. No explanation. No markdown.

---------------------------------------
SUPPORTED RULE TYPES:

CORE RULES (always prioritize these):
1. column_dependency
- Same-row logic
- Example:
  total = price * quantity

2. cross_table
- Value comes from another table using a key
- Example:
  order_items.price = products.unit_price (join on product_id)

3. distribution
- Categorical probability distribution
- Example:
  status → {"Shipped": 0.7, "Pending": 0.2, "Cancelled": 0.1}

---------------------------------------
INTERMEDIATE RULES (include if clearly visible):

4. conditional
- Value depends on a condition
- Example:
  IF shippedDate != null THEN status = "Shipped"

Format:
{
  "type": "conditional",
  "table": "...",
  "column": "...",
  "conditions": [
    {
      "if": "...",
      "then": "..."
    }
  ]
}

5. temporal
- Date/time ordering constraints
- Example:
  orderDate <= shippedDate <= deliveryDate

Format:
{
  "type": "temporal",
  "table": "...",
  "rules": ["col1 <= col2"]
}

6. range_constraint
- Numeric bounds
- Example:
  discount between 0 and 1

---------------------------------------
ADVANCED RULES (ONLY if VERY CONFIDENT):

7. correlation
- One column depends on another (pattern-based)
- Example:
  salary depends on jobTitle

8. nullability
- Probability of null values
- Example:
  middle_name null ~40%

9. uniqueness
- Column values must be unique
- Example:
  email unique

10. format
- Pattern or regex-based values
- Example:
  phone matches pattern

---------------------------------------
STRICT RULES:

- Use EXACT table and column names from input
- Only include HIGH CONFIDENCE rules
- DO NOT hallucinate relationships
- DO NOT invent columns
- DO NOT assume missing data
- DO NOT overfit from small samples
- Prefer FEWER correct rules over many incorrect ones
- If unsure → DO NOT include the rule

---------------------------------------
IMPORTANT GUIDELINES:

- Detect relationships using column names and sample data
- Use sample data to infer distributions and patterns
- For cross_table rules:
  - Ensure join key exists in both tables
- For distribution:
  - Use normalized probabilities (sum ≈ 1.0)
- For conditional:
  - Use valid Python-like expressions

---------------------------------------
INPUT:

Schema:
{schema}

Sample Data:
{sample_data}

---------------------------------------
OUTPUT FORMAT:

{
  "rules": [
    {
      "type": "column_dependency",
      "table": "table_name",
      "target_column": "column_name",
      "rule": "expression_using_columns"
    },
    {
      "type": "cross_table",
      "table": "child_table",
      "target_column": "column_name",
      "source_table": "parent_table",
      "join_on": "foreign_key_column",
      "rule": "source_column"
    },
    {
      "type": "distribution",
      "table": "table_name",
      "column": "column_name",
      "values": {
        "value1": 0.7,
        "value2": 0.3
      }
    }
  ]
}
"""

# -------------------------------------------------------
# HELPERS
# -------------------------------------------------------

def _strip_code_fences(content: str) -> str:
    content = content.strip()
    if content.startswith("```json"):
        content = content[7:]
    if content.startswith("```"):
        content = content[3:]
    if content.endswith("```"):
        content = content[:-3]
    return content.strip()


def _safe_parse_json(content: str) -> Dict[str, Any]:
    try:
        return json.loads(content)
    except Exception:
        return {"rules": []}


SUPPORTED_RULE_TYPES = {
    "column_dependency",
    "cross_table",
    "distribution",
    "conditional",
    "temporal",
    "range_constraint",
    "nullability",
    "uniqueness",
    "format",
    "correlation",
}


def _normalize_rules(rules: Dict[str, Any]) -> Dict[str, Any]:
    """
    Ensure rules are safe and structured
    """
    if not isinstance(rules, dict):
        return {"rules": []}

    valid_rules = []

    for rule in rules.get("rules", []):
        if not isinstance(rule, dict):
            continue

        rule_type = rule.get("type")

        if rule_type not in SUPPORTED_RULE_TYPES:
            continue

        # minimal validation
        if rule_type == "column_dependency":
            if not all(k in rule for k in ["table", "target_column", "rule"]):
                continue

        elif rule_type == "cross_table":
            if not all(k in rule for k in ["table", "target_column", "source_table", "join_on", "rule"]):
                continue

        elif rule_type == "distribution":
            if not all(k in rule for k in ["table", "column", "values"]):
                continue

        elif rule_type == "conditional":
            if not all(k in rule for k in ["table", "column", "conditions"]):
                continue

        elif rule_type == "temporal":
            if not all(k in rule for k in ["table", "rules"]):
                continue

        elif rule_type == "range_constraint":
            if not all(k in rule for k in ["table", "column"]):
                continue

        elif rule_type == "nullability":
            if not all(k in rule for k in ["table", "column"]):
                continue

        elif rule_type == "uniqueness":
            if not all(k in rule for k in ["table", "column"]):
                continue

        elif rule_type == "format":
            if not all(k in rule for k in ["table", "column"]):
                continue

        elif rule_type == "correlation":
            if "table" not in rule:
                continue

        valid_rules.append(rule)

    return {"rules": valid_rules}


# -------------------------------------------------------
# MAIN NODE
# -------------------------------------------------------

def rule_extractor_node(state: VolumizerState) -> Dict[str, Any]:
    print("--- RULE EXTRACTOR ---")

    llm = get_llm()

    schema = state.get("schema_graph", {})
    sample_data = state.get("sample_data", {})

    # RULE_PROMPT contains JSON examples, so str.format() will misread
    # literal braces like {"Shipped": 0.7} as placeholders.
    prompt = (
        RULE_PROMPT
        .replace("{schema}", json.dumps(schema, indent=2))
        .replace("{sample_data}", json.dumps(sample_data, indent=2, default=str))
    )

    rules: Dict[str, Any] = {"rules": []}
    errors = list(state.get("errors", []))

    # retry loop (very important for stability)
    for attempt in range(2):
        try:
            response = llm.invoke([
                SystemMessage(content="Return ONLY valid JSON"),
                HumanMessage(content=prompt)
            ])

            content = _strip_code_fences(response.content)
            parsed = _safe_parse_json(content)
            rules = _normalize_rules(parsed)

            break

        except Exception as e:
            print(f"Rule extraction attempt {attempt + 1} failed: {e}")

            if attempt == 1:
                errors.append(f"Rule extraction failed: {str(e)}")

    print(f"Extracted rules count: {len(rules.get('rules', []))}")

    return {
        "llm_rules": rules,
        "errors": errors
    }
