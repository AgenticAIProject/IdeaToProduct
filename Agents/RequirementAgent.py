import re
from typing import Literal

from pydantic import BaseModel, Field
import imports
from skill_registry import load_agent_skills
from tools import fetch_github_grounding


class UserStory(BaseModel):
    id: str = Field(description="Unique ID, e.g. US-01")
    actor: str = Field(description="The role or persona (e.g. 'user', 'admin')")
    story: str = Field(description="Full user story: As a [actor], I want [capability], so that [benefit].")
    priority: str = Field(description="Must, Should, Could, or Won't")


class FunctionalRequirement(BaseModel):
    id: str = Field(description="Unique ID, e.g. FR-01")
    description: str = Field(description="Precise system behavior: 'The system shall...'")
    priority: str = Field(description="Must, Should, Could, or Won't")
    user_story_ids: list[str] = Field(default_factory=list, description="IDs of related user stories, e.g. ['US-01']")


class NonFunctionalRequirement(BaseModel):
    id: str = Field(description="Unique ID, e.g. NFR-01")
    category: str = Field(description="Category: performance, security, usability, reliability, scalability, etc.")
    description: str = Field(description="Quality requirement description")


class AcceptanceCriterion(BaseModel):
    id: str = Field(description="Unique ID, e.g. AC-01")
    requirement_id: str = Field(description="ID of the functional requirement this validates, e.g. FR-01")
    description: str = Field(description="Concrete, testable condition. Prefer Given/When/Then format.")


class Constraint(BaseModel):
    id: str = Field(description="Unique ID, e.g. CON-01")
    description: str = Field(description="A limitation or boundary explicitly established by the problem or user.")


class Assumption(BaseModel):
    id: str = Field(description="Unique ID, e.g. ASM-01")
    description: str = Field(description="A condition assumed to be true for V1. Can be challenged later.")


class OpenQuestion(BaseModel):
    id: str = Field(description="Unique ID, e.g. OQ-01")
    question: str = Field(description="An unresolved question that could materially change requirements.")
    impacts: list[str] = Field(default_factory=list, description="FR or US IDs affected if this question changes, e.g. ['FR-01', 'US-02']")


class RequirementsList(BaseModel):
    problem_statement: str
    objectives: list[str]
    actors: list[str]
    user_stories: list[UserStory]
    functional_requirements: list[FunctionalRequirement]
    non_functional_requirements: list[NonFunctionalRequirement] = Field(default_factory=list)
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    in_scope: list[str] = Field(default_factory=list, description="List of specific features and items that are in scope.")
    out_of_scope: list[str] = Field(default_factory=list, description="List of specific features and items that are out of scope.")
    open_questions: list[OpenQuestion] = Field(default_factory=list)




class ClarificationQuestion(BaseModel):
    question: str = Field(description="One focused clarification question.")
    category: Literal["product", "ui", "technology"] = Field(
        description="Whether the question concerns product behavior, UI preferences, or supported implementation stack."
    )
    options: list[str] = Field(
        default_factory=list,
        description="Three to five concise, relevant choices. The user can also provide custom details.",
    )
    selection_mode: Literal["single", "multiple"] = Field(
        default="single",
        description="Whether the user should choose one option or any number of options.",
    )


class ClarificationResponse(BaseModel):
    needs_clarification: bool
    questions: list[ClarificationQuestion] = Field(default_factory=list)


SUPPORTED_STACK_OPTIONS = [
    "Plain JavaScript with HTML/CSS",
    "C",
    "C++",
    "Choose for me based on the product requirements",
]


def _technology_question() -> dict:
    return ClarificationQuestion(
        question="Which supported implementation stack should the generated project use?",
        category="technology",
        options=SUPPORTED_STACK_OPTIONS,
        selection_mode="single",
    ).model_dump()


def _normalize_question(question: ClarificationQuestion) -> dict | None:
    question_text = question.question.strip()
    options = list(dict.fromkeys(option.strip() for option in question.options if option.strip()))
    if not question_text:
        return None

    if question.category == "technology":
        return _technology_question()
    if len(options) < 2:
        return None

    return question.model_copy(
        update={"question": question_text, "options": options[:5]}
    ).model_dump()


def _has_stack_decision(answers: list) -> bool:
    return any(
        isinstance(answer, dict)
        and answer.get("category") == "technology"
        and (answer.get("selected_options") or answer.get("details"))
        for answer in answers
    )


def _format_clarification_answer(answer) -> str:
    if not isinstance(answer, dict):
        return str(answer)
    if answer.get("skip"):
        return "Clarification skipped; proceed with reasonable defaults."

    parts = []
    question = answer.get("question")
    if question:
        parts.append(f"Question: {question}")
    selected_options = answer.get("selected_options") or []
    if selected_options:
        parts.append(f"Selected options: {', '.join(map(str, selected_options))}")
    details = str(answer.get("details") or "").strip()
    if details:
        parts.append(f"Additional details: {details}")
    return " | ".join(parts)


def _technology_constraint(answers: list) -> str | None:
    for answer in answers:
        if not isinstance(answer, dict) or answer.get("category") != "technology":
            continue
        selected = answer.get("selected_options") or []
        if "Plain JavaScript with HTML/CSS" in selected:
            return "The application must be implemented using plain JavaScript with HTML/CSS."
        if "C" in selected:
            return "The application must be implemented in C language (C11 standard)."
        if "C++" in selected:
            return "The application must be implemented in C++ (C++17 standard)."
        detail = str(answer.get("details") or "").strip()
        if detail.lower() in {"c", "c language", "c11"}:
            return "The application must be implemented in C language (C11 standard)."
        if detail.lower() in {"c++", "cpp", "c++17"}:
            return "The application must be implemented in C++ (C++17 standard)."
        detail_constraint = _explicit_stack_constraint(detail)
        if detail_constraint:
            return detail_constraint
    return None


def _explicit_stack_constraint(text: str) -> str | None:
    lowered = text.lower()
    if "c++" in lowered or re.search(r"\bcpp\b", lowered):
        return "The application must be implemented in C++ (C++17 standard)."
    if any(term in lowered for term in ("javascript", "java script", "html/css", "plain html", "plain css")):
        return "The application must be implemented using plain JavaScript with HTML/CSS."
    if lowered.strip() in {"c", "c11"} or re.search(r"\b(?:in\s+c\b|c\s+language|using\s+c\b|c\s+programming|\bc\s+code\b)", lowered):
        return "The application must be implemented in C language (C11 standard)."
    return None


def _has_unsupported_technology(text: str) -> bool:
    return bool(
        re.search(r"\b(?:java|python|rust|ruby|php|kotlin|swift|typescript|react|vue|angular|svelte)\b", text.lower())
        or re.search(r"\b(?:golang|go language|go programming|go code|in go)\b", text.lower())
        or "c#" in text.lower()
    )


def Requirement_Agent(state: imports.AgentState) -> dict:
    # Returns a PARTIAL state update (LangGraph merges it), so the return type is dict, not AgentState.

    idea = state["idea"]

    print("Requirement Agent received:")
    print(idea)
    print()

    # ---------------------------------------------------------
    # 1. Create LLM
    # ---------------------------------------------------------

    requirement_skill_messages = [
        imports.SystemMessage(content=skill.instructions)
        for skill in load_agent_skills("requirement")
    ]
    llm = imports.get_llm(agent_type="requirement", max_tokens=3000)

    # ---------------------------------------------------------
    # 2. Build user input (include previous answers if any)
    # ---------------------------------------------------------

    user_input = idea

    if state["user_answers"]:
        user_input += "\n\nPrevious clarification answers:\n"
        for answer in state["user_answers"]:
            user_input += f"- {_format_clarification_answer(answer)}\n"

    # ---------------------------------------------------------
    # 3. Maximum clarification rounds — skip check if exceeded
    # ---------------------------------------------------------

    MAX_CLARIFICATION_ROUNDS = 2

    # Check if user explicitly skipped clarification or exceeded max rounds
    user_requested_skip = any(
        (isinstance(answer, dict) and answer.get("skip") is True)
        or (isinstance(answer, str) and answer.strip().lower() == "skip")
        for answer in state.get("user_answers", [])
    )

    if state["clarification_round"] >= MAX_CLARIFICATION_ROUNDS or user_requested_skip:
        clarification_check = ClarificationResponse(
            needs_clarification=False,
            questions=[]
        )
    elif (
        state["clarification_round"] >= 1
        and not _explicit_stack_constraint(idea)
        and not _has_stack_decision(state.get("user_answers", []))
    ):
        clarification_check = ClarificationResponse(
            needs_clarification=True,
            questions=[ClarificationQuestion(**_technology_question())],
        )
    else:
        # ---------------------------------------------------------
        # 4. Ask LLM whether clarification is needed
        # ---------------------------------------------------------

        clarification_prompt = imports.SystemMessage(content=imports.load_prompt("prompts/clarification_prompt.txt"))
        
        clarification_check = imports.invoke_structured(
            llm, ClarificationResponse,
            [clarification_prompt, *requirement_skill_messages, imports.HumanMessage(content=user_input)]
        )

    # ---------------------------------------------------------
    # 5. If clarification is needed, stop here
    # ---------------------------------------------------------

    if clarification_check.needs_clarification:
        questions = [
            normalized
            for question in clarification_check.questions[:1]
            if (normalized := _normalize_question(question)) is not None
        ]
        if (
            not questions
            and not _explicit_stack_constraint(idea)
            and not _has_stack_decision(state.get("user_answers", []))
        ):
            questions = [_technology_question()]
        if questions:
            return {
                "clarification_questions": questions,
                "clarification_round":     state["clarification_round"] + 1,
                "current_stage":           "clarification",
                "workflow_status":         "waiting_for_user"
            }
    elif (
        state["clarification_round"] == 0
        and not user_requested_skip
        and not _explicit_stack_constraint(idea)
        and not _has_stack_decision(state.get("user_answers", []))
    ):
        return {
            "clarification_questions": [_technology_question()],
            "clarification_round":     state["clarification_round"] + 1,
            "current_stage":           "clarification",
            "workflow_status":         "waiting_for_user"
        }

    # ---------------------------------------------------------
    # 6. Developer Issue Grounding (Phase 3)
    # ---------------------------------------------------------

    print("  [Grounding] Querying GH Archive for real developer issue patterns...")
    grounding_result = fetch_github_grounding.invoke({"idea": state["idea"]})
    github_data = grounding_result["github_data"]
    issues_text = grounding_result["issues_text"]
    if len(issues_text) > 6000:
        issues_text = issues_text[:6000].rsplit("\n", 1)[0] + "\n[Grounding context truncated]"

    grounding_prompt = imports.SystemMessage(content=f"""
Empirical Developer Issues & Edge Cases (GH Archive):
{issues_text}

INSTRUCTION: Use the above real developer issues to directly inform your:
1. Acceptance criteria (include safeguards against the edge cases above)
2. Constraints and assumptions
3. Non-functional requirements (scalability, security, input validation)
""")

    # ---------------------------------------------------------
    # 7. Generate requirements
    # ---------------------------------------------------------

    requirement_prompt = imports.SystemMessage(content=imports.load_prompt("prompts/requirement_prompt.txt"))
    response = imports.invoke_structured(llm, RequirementsList, [
        requirement_prompt,
        *requirement_skill_messages,
        grounding_prompt,
        imports.HumanMessage(content=user_input)
    ])

    output_requirements = response.model_dump()

    # Deterministically preserve user technology constraints if mentioned in idea
    user_idea_raw = state.get("idea", "")
    existing_constraints_text = " ".join(
        str(c.get("description", "")) if isinstance(c, dict) else str(c)
        for c in output_requirements.get("constraints", [])
    ).lower()

    def _ensure_constraint(text: str):
        cid = f"CON-{len(output_requirements.get('constraints', [])) + 1:02d}"
        output_requirements.setdefault("constraints", []).append({
            "id": cid,
            "description": text
        })

    selected_stack_constraint = _technology_constraint(state.get("user_answers", []))
    explicit_stack_constraint = _explicit_stack_constraint(user_idea_raw)
    if selected_stack_constraint and selected_stack_constraint.lower() not in existing_constraints_text:
        _ensure_constraint(selected_stack_constraint)
    elif explicit_stack_constraint and explicit_stack_constraint.lower() not in existing_constraints_text:
        _ensure_constraint(explicit_stack_constraint)
    elif not selected_stack_constraint and _has_unsupported_technology(user_idea_raw):
        supported = "The generated project must use C, C++, or plain JavaScript with HTML/CSS; other languages and frontend frameworks are unsupported."
        if supported.lower() not in existing_constraints_text:
            _ensure_constraint(supported)

    # ---------------------------------------------------------
    # 8. Return requirements with grounding evidence
    # ---------------------------------------------------------

    return {
        "requirements":          output_requirements,
        "requirements_version":  state["requirements_version"] + 1,
        "github_evidence":       github_data.get("issues", []),
        "clarification_questions": [],
        "current_stage":         "requirements",
        "workflow_status":       "running"
    }