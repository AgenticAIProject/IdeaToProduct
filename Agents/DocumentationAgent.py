import imports
import json
from pathlib import Path
from pydantic import BaseModel, Field
from State_definition import AgentState
from skill_registry import load_agent_skills


class DocumentationDocument(BaseModel):
    readme: str = Field(
        description="Comprehensive project README in Markdown. Include only facts supported by the supplied artifacts: problem statement, requirements, design, V1 features, setup, exact run command, exact test command, testing status, and known issues. Organize requirements and design with clear headings, tables, and bullet lists."
    )
    api_reference: str = Field(
        description="Detailed API and module reference in Markdown. Document only endpoints, functions, classes, arguments, and response models visible in the supplied design and source code. For frontend-only projects, document public UI behavior instead of inventing APIs."
    )
    architecture_overview: str = Field(
        description="Technical architecture document in Markdown. Explain only the supplied components, interactions, data entities, technologies, decisions, and edge cases. Do not invent components or infrastructure."
    )
    
    user_guide: str = Field(
        description="User-facing Markdown guide organized only around the supplied actors and implemented V1 workflows. Do not invent personas or capabilities."
    )
    changelog: str = Field(
        description="Markdown V1.0.0 changelog based only on implemented features and actual test/review status. Never claim all tests passed unless test_results confirms it."
    )



def _markdown_label(value: str) -> str:
    """Convert an artifact key into a readable Markdown label."""
    return str(value).replace("_", " ").strip().capitalize()


def _artifact_to_markdown(value, level: int = 3) -> str:
    """Render requirement/design artifacts as readable Markdown without dropping fields."""
    if value is None or value == "":
        return "Not provided."
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            label = _markdown_label(key)
            if isinstance(item, (dict, list)):
                parts.append(f"{'#' * min(level, 6)} {label}\n\n{_artifact_to_markdown(item, level + 1)}")
            else:
                text = str(item).strip() if item is not None else "Not specified"
                parts.append(f"- **{label}:** {text or 'Not specified'}")
        return "\n\n".join(parts) if parts else "Not provided."
    if isinstance(value, list):
        if not value:
            return "- None specified."
        parts = []
        for item in value:
            if isinstance(item, (dict, list)):
                parts.append(_artifact_to_markdown(item, level + 1))
            else:
                parts.append(f"- {str(item)}")
        return "\n\n".join(parts)
    return str(value)


def _include_requirement_and_design_outputs(readme: str, requirements: dict, design: dict) -> str:
    """Guarantee the generated README includes both upstream agent artifacts in full."""
    readme = (readme or "").strip()
    sections = [
        "## Requirements Agent Output\n\n"
        "The following is the structured output produced by the Requirement Agent.\n\n"
        + _artifact_to_markdown(requirements),
        "## Design Agent Output\n\n"
        "The following is the structured output produced by the Design Agent.\n\n"
        + _artifact_to_markdown(design),
    ]
    return (readme + "\n\n---\n\n" if readme else "") + "\n\n---\n\n".join(sections) + "\n"


def _write_project_documentation(
    project_dir: Path,
    documentation: DocumentationDocument,
    requirements: dict,
    design: dict,
) -> tuple[dict, list[str]]:
    """Write generated documentation and source artifacts as separate project files."""
    project_dir.mkdir(parents=True, exist_ok=True)
    documentation_payload = documentation.model_dump()
    written_files = []

    requirements_path = project_dir / "REQUIREMENTS.md"
    requirements_path.write_text(
        "# Requirements\n\n" + _artifact_to_markdown(requirements, level=2) + "\n",
        encoding="utf-8",
    )
    written_files.append(requirements_path.name)

    design_path = project_dir / "DESIGN.md"
    design_path.write_text(
        "# Design\n\n" + _artifact_to_markdown(design, level=2) + "\n",
        encoding="utf-8",
    )
    written_files.append(design_path.name)

    if documentation.readme:
        complete_readme = _include_requirement_and_design_outputs(
            documentation.readme,
            requirements,
            design,
        )
        (project_dir / "README.md").write_text(complete_readme, encoding="utf-8")
        documentation_payload["readme"] = complete_readme
        written_files.append("README.md")

    documentation_files = {
        "api_reference": "API_REFERENCE.md",
        "architecture_overview": "ARCHITECTURE.md",
        "user_guide": "USER_GUIDE.md",
        "changelog": "CHANGELOG.md",
    }
    for field, filename in documentation_files.items():
        content = getattr(documentation, field)
        if content:
            (project_dir / filename).write_text(content, encoding="utf-8")
            written_files.append(filename)

    manifest_path = project_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(f"Generated project manifest must be a JSON object: {manifest_path}")
        manifest["documentation_files"] = written_files
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    documentation_payload["files_written"] = written_files
    documentation_payload["project_dir"] = str(project_dir)
    return documentation_payload, written_files


def Documentation_Agent(state: AgentState) -> dict:
    """
    Documentation Agent (Stage 6):
    Consumes approved project artifacts (Requirements, Design, Code, Test Results)
    and synthesizes comprehensive user-facing and technical documentation.
    """
    print("\nDocumentation Agent synthesizing project documentation...")

    idea = state.get("idea", "")
    requirements = state.get("requirements", {})
    design = state.get("design", {})
    code_artifact = state.get("code", {})
    test_results = state.get("test_results", {})
    review = state.get("review", {})

    code_files = code_artifact.get("files", [])
    if isinstance(code_files, list):
        code_summary = "\n\n".join(
            f"""--- File: `{f.get('path', '')}` ---
Description: {f.get('description', '')}
Exports: {f.get('exports', [])}
Requirement IDs: {f.get('requirement_ids', [])}
Source:
{(f.get('content') or '')[:5000]}"""
            for f in (code_files if isinstance(code_files, list) else [])[:8]
            if isinstance(f, dict)
        )
    elif isinstance(code_files, dict):
        code_summary = "\n".join(
            [f"- File: `{filename}` ({len(content)} chars)" for filename, content in code_files.items()]
        )
    else:
        code_summary = ""
    code_summary = code_summary or "No code files provided."

    llm = imports.get_llm(agent_type="documentation", max_tokens=5000)

    doc_prompt = imports.SystemMessage(content=imports.load_prompt("prompts/documentation_prompt.txt"))
    doc_skills = [
        imports.SystemMessage(content=skill.instructions)
        for skill in load_agent_skills("documentation")
    ]

    human_prompt = imports.HumanMessage(
        content=f"""
=== PROJECT IDEA ===
{idea}

=== REQUIREMENTS ===
{requirements}

=== SYSTEM DESIGN ===
{design}

=== SOURCE CODE FILES ===
{code_summary}

=== RUN AND TEST COMMANDS ===
Run command: {code_artifact.get("setup_instructions", "")}
Test command: {code_artifact.get("test_command", "")}
Dependencies: {code_artifact.get("dependencies", [])}
Implementation notes: {code_artifact.get("implementation_notes", [])}

=== TEST RESULTS ===
{test_results}

=== REVIEW FINDINGS ===
{review}

Generate the complete project documentation package. Treat the supplied
requirements, design, source, test results, and review as authoritative.
Do not fill missing facts with guesses; say "Not specified" or "Not applicable"
when the artifacts do not provide the information.
"""
    )

    response = imports.invoke_structured(llm, DocumentationDocument, [
        doc_prompt,
        *doc_skills,
        human_prompt
    ])

    # ---------------------------------------------------------
    # Persist documentation files to the generated project folder
    # ---------------------------------------------------------
    project_id = state.get("project_id") or "project"
    generated_project_path = state.get("generated_project_path")
    project_dir = Path(generated_project_path) if generated_project_path else None
    if project_dir is None or not project_dir.exists():
        project_dir = Path(__file__).resolve().parent.parent / "generated_projects" / project_id

    documentation_payload, written_doc_files = _write_project_documentation(
        project_dir,
        response,
        requirements if isinstance(requirements, dict) else {},
        design if isinstance(design, dict) else {},
    )

    print(f"  [Documentation Agent] Wrote {len(written_doc_files)} documentation files to: {project_dir}")
    for doc_name in written_doc_files:
        print(f"    - {doc_name}")

    return {
        "documentation": documentation_payload,
        "documentation_version": state.get("documentation_version", 0) + 1,
        "current_stage": "documentation",
        "workflow_status": "running"
    }