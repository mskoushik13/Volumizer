from langgraph.graph import END, StateGraph

from agents.rule_extractor import rule_extractor_node
from agents.consistency_enforcer import consistency_enforcer_node
from agents.data_generator import data_generator_node
from agents.data_loader import data_loader_node
from agents.spec_builder import spec_builder_node
from agents.spec_validator import spec_validator_node
from agents.validator import validator_node
from agents.state import VolumizerState


# ---------------------------------------
# RETRY DECISION (SMART)
# ---------------------------------------
def should_retry(state: VolumizerState):
    errors = state.get("errors", [])
    retry_count = state.get("retry_count", 0)

    if not errors:
        return "data_loader"

    if retry_count >= 2:
        return END

    error_text = " ".join(errors).lower()

    # Spec-related errors → rebuild spec
    if "spec" in error_text:
        return "retry_spec"

    # Otherwise → regenerate data
    return "retry_data"


# ---------------------------------------
# RETRY NODES
# ---------------------------------------
def retry_spec_node(state: VolumizerState):
    return {
        "retry_count": state.get("retry_count", 0) + 1,
        "errors": [],
    }


def retry_data_node(state: VolumizerState):
    return {
        "retry_count": state.get("retry_count", 0) + 1,
        "errors": [],
    }


# ---------------------------------------
# WORKFLOW
# ---------------------------------------
workflow = StateGraph(VolumizerState)

# Nodes
workflow.add_node("rule_extractor", rule_extractor_node)
workflow.add_node("spec_builder", spec_builder_node)
workflow.add_node("spec_validator", spec_validator_node)
workflow.add_node("data_generator", data_generator_node)
workflow.add_node("consistency_enforcer", consistency_enforcer_node)
workflow.add_node("validator", validator_node)
workflow.add_node("retry_spec", retry_spec_node)
workflow.add_node("retry_data", retry_data_node)
workflow.add_node("data_loader", data_loader_node)

# Entry point
workflow.set_entry_point("rule_extractor")

# Main flow
workflow.add_edge("rule_extractor", "spec_builder")
workflow.add_edge("spec_builder", "spec_validator")
workflow.add_edge("spec_validator", "data_generator")
workflow.add_edge("data_generator", "consistency_enforcer")
workflow.add_edge("consistency_enforcer", "validator")

# Conditional retry
workflow.add_conditional_edges(
    "validator",
    should_retry,
    {
        "data_loader": "data_loader",
        "retry_spec": "retry_spec",
        "retry_data": "retry_data",
        END: END,
    },
)

# Retry paths
workflow.add_edge("retry_spec", "spec_builder")
workflow.add_edge("retry_data", "data_generator")

# Final step
workflow.add_edge("data_loader", END)

# Compile
volumizer_app = workflow.compile()