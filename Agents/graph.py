from langgraph.graph import StateGraph, END
from langgraph.types import interrupt
import imports
from State_definition import AgentState
from RequirementAgent import Requirement_Agent
from DesignAgent import Design_Agent
from ReviewAgent import Review_Agent
from TestAgent import Test_Agent
from DocumentationAgent import Documentation_Agent
from CodeAgent import Code_Agent
from checkpoint_store import create_checkpointer


def requirement_node(state: AgentState) -> dict:
    return _run_with_usage("requirement", Requirement_Agent, state)


def design_node(state: AgentState) -> dict:
    return _run_with_usage("design", Design_Agent, state)


def code_node(state: AgentState) -> dict:
    return _run_with_usage("code", Code_Agent, state)


def test_node(state: AgentState) -> dict:
    return _run_with_usage("test", Test_Agent, state)


def test_approval_node(state: AgentState) -> dict:
    test_approval = state.get("test_execution_approval", "pending")
    docker_approval = state.get("docker_access_approval", "pending")
    if test_approval == "pending" or docker_approval == "pending":
        decision = interrupt({
            "type": "test_execution",
            "title": "Approve test execution",
            "message": (
                "The Test Agent wants to run generated tests. This requires access to the Docker daemon. "
                "Generated project files and "
                "tests will run in an isolated container with networking disabled. "
                "This approval covers test runs during this pipeline, including after a code repair."
            ),
        })
        if not isinstance(decision, dict):
            raise ValueError("Test execution approval must include test and Docker consent.")
        test_approval = "approved" if decision.get("allow_tests") is True else "declined"
        docker_approval = "approved" if decision.get("allow_docker") is True else "declined"

    if test_approval not in ("approved", "declined") or docker_approval not in ("approved", "declined"):
        raise ValueError("Test execution and Docker access approvals must be approved or declined.")

    return {
        "test_execution_approval": test_approval,
        "docker_access_approval": docker_approval,
        "current_stage": "test_approval",
        "workflow_status": "running",
    }


def skip_tests_node(state: AgentState) -> dict:
    return {
        "test_results": {
            "success": False,
            "execution_status": "user_declined",
            "total_tests": 0,
            "passed_tests": 0,
            "failed_tests": 0,
            "errors": [],
            "raw_output": "",
            "summary": "Test execution was declined by the user.",
        },
        "test_version": state.get("test_version", 0) + 1,
        "current_stage": "test",
        "workflow_status": "running",
    }


def review_node(state: AgentState) -> dict:
    return _run_with_usage("review", Review_Agent, state)


def documentation_node(state: AgentState) -> dict:
    return _run_with_usage("documentation", Documentation_Agent, state)


def _run_with_usage(agent_type: str, agent, state: AgentState) -> dict:
    update = agent(state)
    usage = dict(state.get("token_usage", {}))
    usage[agent_type] = imports.get_token_usage(agent_type)
    update["token_usage"] = usage
    return update


def requirement_router(state: AgentState):
    if state["current_stage"] == "clarification":
        return "clarification"

    if state["current_stage"] == "requirements":
        return "design"

    return "design"


def code_router(state: AgentState):
    """If code generation itself failed (provider error, no plan), stop. Testing nothing wastes calls."""
    if state.get("workflow_status") == "failed" or not (state.get("code") or {}).get("files"):
        return "failed"
    return "test_approval"


def test_approval_router(state: AgentState):
    if (
        state.get("test_execution_approval") == "approved"
        and state.get("docker_access_approval") == "approved"
    ):
        return "approved"
    return "declined"


def review_router(state: AgentState):
    if state.get("approval_status") == "approved":
        return "approved"

    # Code generation runs once per pipeline; preserve the artifacts if review rejects.
    retry_count = state.get("retry_count", {})
    code_retries = retry_count.get("code", 0)
    if code_retries >= 1:
        print("  [Review Router] Code Agent already ran once. Routing rejected artifacts to documentation.")
        return "give_up"

    return "rejected"


builder = StateGraph(AgentState)  # pyrefly: ignore[bad-specialization]

builder.add_node("requirement", requirement_node)
builder.add_node("design", design_node)
builder.add_node("code", code_node)
builder.add_node("test_approval", test_approval_node)
builder.add_node("test", test_node)
builder.add_node("skip_tests", skip_tests_node)
builder.add_node("review", review_node)
builder.add_node("documentation", documentation_node)

builder.set_entry_point("requirement")

builder.add_conditional_edges(
    "requirement",
    requirement_router,
    {
        "clarification": END,
        "design": "design"
    }
)

# Flow from design -> code -> test -> review
builder.add_edge("design", "code")
builder.add_conditional_edges(
    "code",
    code_router,
    {"failed": END, "test_approval": "test_approval"}
)
builder.add_conditional_edges(
    "test_approval",
    test_approval_router,
    {"approved": "test", "declined": "skip_tests"}
)
builder.add_edge("test", "review")
builder.add_edge("skip_tests", "review")

# Review routes to documentation if approved, loops back to code if rejected
builder.add_conditional_edges(
    "review",
    review_router,
    {
        "approved": "documentation",
        "rejected": "code",
        "give_up": "documentation"
    }
)

builder.add_edge("documentation", END)

_checkpointer_connection, checkpointer = create_checkpointer()
graph = builder.compile(checkpointer=checkpointer)

if __name__ == "__main__":
    print("\n========== LangGraph Workflow Diagram (Mermaid) ==========\n")
    print(graph.get_graph().draw_mermaid())