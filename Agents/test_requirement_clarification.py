import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from RequirementAgent import (
    ClarificationQuestion,
    ClarificationResponse,
    SUPPORTED_STACK_OPTIONS,
    _format_clarification_answer,
    _has_stack_decision,
    _normalize_question,
    _technology_constraint,
    _explicit_stack_constraint,
)


def test_clarification_response_keeps_question_specific_choices():
    response = ClarificationResponse(
        needs_clarification=True,
        questions=[
            ClarificationQuestion(
                question="Which input method should be central to the first version?",
                category="ui",
                options=["Keyboard", "Touch controls", "Voice input"],
            )
        ],
    )

    question = _normalize_question(response.questions[0])

    assert question["category"] == "ui"
    assert question["options"] == ["Keyboard", "Touch controls", "Voice input"]
    assert question["selection_mode"] == "single"


def test_technology_question_only_offers_supported_stacks():
    question = ClarificationQuestion(
        question="Which language?",
        category="technology",
        options=["Python", "React", "Other"],
    )

    normalized = _normalize_question(question)

    assert normalized["options"] == SUPPORTED_STACK_OPTIONS
    assert normalized["selection_mode"] == "single"


def test_clarification_answer_round_trips_as_readable_context():
    answer = {
        "question": "Which stack should be used?",
        "category": "technology",
        "selected_options": ["C++"],
        "details": "Prefer a command-line interface.",
    }

    assert _has_stack_decision([answer])
    assert _format_clarification_answer(answer) == (
        "Question: Which stack should be used? | "
        "Selected options: C++ | Additional details: Prefer a command-line interface."
    )
    assert _technology_constraint([answer]) == (
        "The application must be implemented in C++ (C++17 standard)."
    )


def test_a_website_does_not_implicitly_select_a_stack():
    assert _explicit_stack_constraint("Build a website for personal recipes.") is None
