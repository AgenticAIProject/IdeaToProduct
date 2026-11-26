import json
import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AGENT_DIR))

from DocumentationAgent import DocumentationDocument, _write_project_documentation


def test_documentation_writes_requirement_design_and_generated_docs_separately(tmp_path):
    project_dir = tmp_path / "generated_project"
    project_dir.mkdir()
    (project_dir / "manifest.json").write_text(
        json.dumps({"project_id": "project-1", "files": ["src/main.js"]}),
        encoding="utf-8",
    )
    requirements = {
        "problem_statement": "Keep product requirements available in the project.",
        "acceptance_criteria": ["Save the requirements to disk."],
    }
    design = {
        "architecture": "A small web application.",
        "components": [{"name": "Frontend", "responsibility": "Render the UI."}],
    }
    documentation = DocumentationDocument(
        readme="# Product\n\nSetup details.",
        api_reference="# API\n\nNo public API.",
        architecture_overview="# Architecture\n\nFrontend component.",
        user_guide="# User Guide\n\nOpen the application.",
        changelog="# Changelog\n\nInitial version.",
    )

    payload, written_files = _write_project_documentation(
        project_dir,
        documentation,
        requirements,
        design,
    )

    requirements_text = (project_dir / "REQUIREMENTS.md").read_text(encoding="utf-8")
    design_text = (project_dir / "DESIGN.md").read_text(encoding="utf-8")
    readme_text = (project_dir / "README.md").read_text(encoding="utf-8")
    manifest = json.loads((project_dir / "manifest.json").read_text(encoding="utf-8"))

    assert "Keep product requirements available in the project." in requirements_text
    assert "Save the requirements to disk." in requirements_text
    assert "A small web application." in design_text
    assert "Render the UI." in design_text
    assert "## Requirements Agent Output" in readme_text
    assert "## Design Agent Output" in readme_text
    assert (project_dir / "USER_GUIDE.md").is_file()
    assert (project_dir / "API_REFERENCE.md").is_file()
    assert (project_dir / "ARCHITECTURE.md").is_file()
    assert (project_dir / "CHANGELOG.md").is_file()
    assert manifest["files"] == ["src/main.js"]
    assert set(manifest["documentation_files"]) == set(written_files)
    assert payload["files_written"] == written_files
