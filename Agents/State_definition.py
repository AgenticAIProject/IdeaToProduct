
from typing import TypedDict


class AgentState(TypedDict):

    # Project
    project_id: str
    user_id: str
    idea: str

    # Requirements & Grounding
    clarification_questions: list[dict]
    user_answers: list[dict | str]
    clarification_round: int
    requirements: dict
    requirements_version: int
    github_evidence: list

    # Design
    design: dict
    design_version: int

    # Code
    code: dict
    code_version: int
    generated_project_path: str

    # Testing
    test_execution_approval: str
    docker_access_approval: str
    test_results: dict
    test_version: int

    # Review
    review: dict
    review_version: int

    # Documentation
    documentation: dict
    documentation_version: int
    token_usage: dict

    # Release
    release: dict
    release_version: int

    # Workflow
    current_stage: str
    workflow_status: str

    # Retry
    retry_count: dict[str, int]

    # Approval
    approval_status: str

# agent states 
# tools filewriting, github access, commit, etcc..
# system prompts
# conditional edges
# edges
# skills
# LLM calls 
# number of tokens(input and output), context window, security, 
# edges
# skills
# LLM calls 
# number of tokens(input and output), context window, security, 
