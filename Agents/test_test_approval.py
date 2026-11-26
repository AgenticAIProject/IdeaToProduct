import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from graph import graph as pipeline_graph
from graph import skip_tests_node, test_approval_router as approval_router
from ReviewAgent import generate_review_fallback
from TestAgent import Test_Agent


def test_test_execution_requires_both_user_approvals():
    assert approval_router({
        "test_execution_approval": "approved",
        "docker_access_approval": "approved",
    }) == "approved"
    assert approval_router({
        "test_execution_approval": "approved",
        "docker_access_approval": "declined",
    }) == "declined"
    assert approval_router({
        "test_execution_approval": "pending",
        "docker_access_approval": "approved",
    }) == "declined"


def test_pipeline_does_not_publish_to_github_automatically():
    assert "release" not in pipeline_graph.nodes


def test_declined_execution_is_recorded_and_tests_are_skipped():
    result = skip_tests_node({"test_version": 2})

    assert result["test_results"]["execution_status"] == "user_declined"
    assert result["test_version"] == 3
    assert result["workflow_status"] == "running"


def test_test_agent_refuses_execution_without_both_approvals():
    with pytest.raises(PermissionError, match="explicit user approval"):
        Test_Agent({})


def test_review_marks_user_declined_tests_as_unverified():
    review = generate_review_fallback({
        "code": {"files": [{"path": "main.js", "content": "console.log('ready');"}]},
        "test_results": {"execution_status": "user_declined"},
    })

    tests_check = next(check for check in review.checks if check.area == "Tests")
    assert tests_check.status == "warn"
    assert "not been verified" in tests_check.note
