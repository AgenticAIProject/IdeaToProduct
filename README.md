# IdeaToProduct

# Hackathon-to-Product Studio Agent

An agentic AI software engineering system that transforms a raw product idea into a validated, designed, implemented, tested, reviewed, documented, and release-ready software project.

The system models a structured software development workflow using specialized AI agents, external tools, persistent artifacts, project memory, and governance controls.

---

## Overview

Given a raw software idea, the system coordinates a multi-stage agentic workflow:

```text
Raw Idea
   |
   v
Requirement
   |
   v
Design
   |
   v
Code
   |
   v
Test
   |
   v
Review
   |
   +---- Reject ----> Rework
   |
   +---- Approve
           |
           v
         Docs
           |
           v
        Release
```

Each stage consumes the output of the preceding stage and produces a versioned artifact.

The system is designed around two core principles:

1. **Artifact traceability** — outputs from each stage are preserved rather than silently overwritten.
2. **Governed progression** — downstream stages are allowed to execute only when their prerequisites are satisfied.

## Session persistence

The server stores session metadata and artifact file paths in SQLite at
`logs/pipeline_audit.db`. Requirements, design, test results, reviews,
documentation, and other workflow artifacts are saved as JSON files under
`pipeline_artifacts/<session-id>/`; generated project files remain under
`generated_projects/`. LangGraph checkpoints use the same SQLite database, with
structured or large checkpoint values stored as content-addressed files under
`pipeline_checkpoints/`. These runtime data directories are local and excluded
from Git.

Install the checkpoint dependency before starting the server:

```bash
pip install -r requirements-checkpoint.txt
```

SQLite is local and requires no database credentials. Provider credentials
remain in the project `.env` file. Sessions that were running when the server
stopped can be resumed from the interface; resuming may call configured models.

---

## Agent skills

The agents use skills stored as `Agents/skills/<skill-name>/SKILL.md`. Each file
uses the Agent Skills format's YAML frontmatter (`name` and `description`)
followed by its instruction body. The application validates that metadata and
assigns fixed role skills through `Agents/skill_registry.py`.

This project uses deterministic, code-controlled selection rather than asking a
model to pick skills. Stack-specific skills are selected from the approved
design's technology choices. To add a task-specific skill, create its
`SKILL.md`, register it as optional for the target agent, and add an explicit
agent-side rule for when to load it. For example, a database skill can be
registered for Code and selected when the design includes a database; a
diagram skill can be registered for Design and selected when a diagram is
requested and supported by its output contract.

The `SKILL.md` format standardizes how skill instructions are packaged; the
registry and the logic that attaches instructions to model calls are specific
to this application. The loader sends the skill's instruction body as prompt
text; it does not execute skill code or automatically load referenced files.

Generated project stacks are limited to C, C++, and plain JavaScript with
HTML/CSS. The Test Agent selects one matching testing skill; JavaScript tests
use Node's built-in runner, while C/C++ tests use compiled native harnesses.
The sandbox does not install external packages or allow network access. Test
suites must include executable assertions and map test cases to all acceptance
criteria (or functional requirements when no acceptance criteria exist); missing
assertions or incomplete mapping blocks approval.

---

## Problem

Current AI coding systems can generate code from natural-language prompts, but a software project involves more than code generation.

A real development workflow requires:

* understanding and validating the problem
* defining requirements
* designing the system
* implementing the solution
* executing tests
* independently reviewing the result
* documenting the product
* preparing a release

This project explores how an agentic AI system can coordinate these activities while maintaining context, artifacts, decisions, and quality gates across the development lifecycle.

---

## Objectives

The project aims to build an agentic pipeline that can:

* transform unstructured ideas into structured requirements
* ground requirements using external evidence
* generate an implementation-oriented system design
* generate and modify an actual software repository
* execute tests against generated code
* independently evaluate the resulting software
* enforce approval before release
* preserve artifacts and their lineage
* retain the rationale behind important decisions
* support controlled rework when a stage fails review

---

## Pipeline

The system consists of seven primary stages.

### 1. Requirement

**Input:** Raw idea

**Output:** Requirement artifact

The Requirement Agent converts a vague product idea into structured user stories and requirements. The stage may also perform market validation and use external developer issue data for grounding.

---

### 2. Design

**Input:** Requirement artifact

**Output:** Design artifact

The Design Agent converts the requirements into an implementation-oriented system design, including architecture, components, interfaces, data models, and relevant technical decisions.

---

### 3. Code

**Input:** Design artifact

**Output:** Source repository / code artifact

The Code Agent implements the system described by the design. Repository scaffolding and code-generation tools are used to create and modify the project workspace.

The initial implementation is generated with Ollama. If the Review Agent rejects it, the targeted code rework uses Groq instead and receives the review findings and test output. Configure `GROQ_API_KEY` in `.env`; `GROQ_CODE_MODEL` is optional and defaults to `openai/gpt-oss-120b`. Install the optional integration with:

```bash
pip install -r requirements-groq.txt
```

The Test and Review Agents continue to use Ollama. If Groq is unavailable during a code retry, the failed call falls back to the configured Ollama model and logs that fallback.

---

### 4. Test

**Input:** Generated repository

**Output:** Test results

The Test Agent executes the generated software and evaluates it using an execution tool. Test results are based on actual execution rather than only static inspection or the Code Agent's explanation.

---

### 5. Review

**Input:** Pipeline artifacts and test results

**Output:** Review artifact + approval decision

The Review Agent evaluates the consistency and quality of the project across requirements, design, implementation, and testing.

Review is a hard quality gate.

```text
Review
   |
   +---- REJECT ----> Rework
   |
   +---- APPROVE ---> Documentation
```

---

### 6. Documentation

**Input:** Approved project artifacts

**Output:** Documentation artifact

The Documentation Agent writes the structured requirements and design to
`REQUIREMENTS.md` and `DESIGN.md` in the generated project. It also writes
`README.md`, `USER_GUIDE.md`, `API_REFERENCE.md`, `ARCHITECTURE.md`, and
`CHANGELOG.md` when those documents are generated. The project manifest records
the documentation file list, while the README continues to include the
requirements and design sections for a single-file overview.

---

### 7. Release

**Input:** Review approval + final artifacts

**Output:** Private GitHub repository and release artifact

After explicit confirmation in the GitHub Integration UI, the Release Agent
creates the requested private repository if it does not exist, commits the
generated project using the supplied commit message, and pushes it. An existing
repository is reused only when it has no commits; non-empty repositories are
rejected to avoid overwriting existing work. The project remains available
locally after publishing or a failed release.

Release execution is blocked unless the required review approval exists.
The token must be permitted to create a private repository and write its
contents. It is not retained in the session result or server persistence.

---

## Agent Architecture

Agents are separated from the tools they use.

```text
                    Orchestrator
                         |
        +----------------+----------------+
        |                |                |
   Requirement        Design            Code
      Agent            Agent            Agent
        |                |                |
      Tools            Tools            Tools
        |                |                |
        +----------------+----------------+
                         |
                      Test Agent
                         |
                    Test Runner
                         |
                    Review Agent
                         |
                 Approval / Rework
                    /         \
                Reject       Approve
                  |             |
                Rework         Docs
                                |
                              Release
```

The orchestrator is responsible for coordinating execution and enforcing pipeline transitions.

Agents are responsible for reasoning and producing stage-specific outputs.

Tools provide controlled interaction with external systems or execution environments.

---

## Tools

The initial system is designed around the following tools.

### `market_check`

Evaluates a product idea against available startup outcome data and returns evidence that can be used during requirement generation.

### `repo_scaffold`

Creates the initial repository structure from a system design specification.

### `test_runner`

Executes generated code/tests and returns objective execution results such as pass, fail, error, and timeout information.

### GitHub MCP

The Requirement Agent connects to GitHub's hosted, read-only MCP issues endpoint
and calls its `search_issues` tool to find relevant developer issue reports for
grounding. The connection uses the official MCP Python SDK and Streamable HTTP;
it does not call GitHub's REST API directly.

Install the MCP client dependency:

```bash
pip install -r requirements-mcp.txt
```

Set `GITHUB_MCP_TOKEN` in `.env` to a GitHub token with only the permissions
needed to read issues. The default endpoint is
`https://api.githubcopilot.com/mcp/x/issues/readonly`. The endpoint is fixed so
the GitHub token is sent only to GitHub. If the token is not configured or the
MCP service is unavailable, the agent logs the reason and falls back to
matching the curated issue samples in `Agents/github_archive_samples.json`.
Only the idea's search keywords are sent to GitHub for issue search.

---

## Grounding Data

The current project specification identifies two primary sources for grounding:

### Startup Success Prediction Dataset

Used by the Requirement stage to support market-oriented evaluation of an idea.

### GH Archive / GitHub Issue Data

Used to provide realistic examples of developer-reported problems, feature requests, and issue descriptions.

The grounding layer is intended to reduce reliance on purely generative assumptions during requirement formation.

---

## Agent Skills

The system uses structured skills rather than relying exclusively on unconstrained prompts.

For example, the Requirement Agent follows a defined requirements-writing method that consistently converts an idea into structured user stories and requirements.

Skills are intended to make agent behavior:

* repeatable
* testable
* inspectable
* easier to evaluate

---

## Memory

The system maintains project-level memory for important decisions and their rationale.

Example:

```text
Decision:
Remove feature X from V1

Reason:
Implementation complexity exceeds the current scope

Impact:
Design
Code
Documentation
Release
```

The objective is to preserve not only the current project state, but also the reasoning behind significant changes.

---

## Artifact Model

Every pipeline stage produces a persistent artifact.

Conceptually:

```text
Artifact
├── id
├── project_id
├── stage
├── version
├── content
├── parent_artifact
├── created_at
└── metadata
```

Artifacts form a lineage:

```text
Requirement v1
      |
      v
Design v1
      |
      v
Code v1
      |
      v
Test v1
      |
      v
Review v1
```

Later revisions create new versions rather than silently replacing historical artifacts.

---

## Governance

The pipeline enforces stage-transition rules.

The primary governance constraint is:

```text
Release requires Review approval.
```

An unapproved project cannot proceed through the normal release path.

This provides an explicit quality gate and an auditable decision point before release.

---

## Rework

A rejected project can enter a controlled rework cycle.

```text
Code
  |
Test
  |
Review
  |
  +---- Reject
          |
          v
       Rework
          |
          v
        Test
          |
          v
       Review
```

The rework mechanism is intended to pass relevant failure information back to the appropriate stage while preserving previous artifacts.

---

## Development Roadmap

| Phase    | Focus                                       | Status  |
| -------- | ------------------------------------------- | ------- |
| Phase 0  | Project Foundation & Architecture           | Planned |
| Phase 1  | Agent Runtime & Core Infrastructure         | Planned |
| Phase 2  | Requirement Agent                           | Planned |
| Phase 3  | Grounding, Market Intelligence & MCP        | Planned |
| Phase 4  | Design Agent                                | Planned |
| Phase 5  | Code Agent & Repository Generation          | Planned |
| Phase 6  | Test Agent & Code Execution                 | Planned |
| Phase 7  | Review Agent & Governance                   | Planned |
| Phase 8  | Documentation & Release                     | Planned |
| Phase 9  | Memory, Artifact Versioning & Rework        | Planned |
| Phase 10 | Integration, Evaluation & Product Interface | Planned |

Detailed implementation plans are maintained under `docs/`.

---

## Repository Structure

```text
.
├── agents/              # Agent implementations
├── api/                 # API layer
├── artifacts/            # Generated project artifacts
├── memory/              # Project memory and decisions
├── models/              # Shared data models and schemas
├── orchestration/       # Pipeline orchestration
├── tools/               # Agent tools and integrations
├── tests/               # Unit, integration and E2E tests
├── docs/                # Architecture and engineering documentation
├── .env.example         # Environment variable template
├── .gitignore
├── README.md
└── pyproject.toml
```

---

## Engineering Principles

### Separation of concerns

Agents, tools, orchestration, memory, and artifacts are separate components.

### Explicit contracts

Agent inputs, outputs, tools, and artifacts use defined schemas rather than relying on unstructured text wherever possible.

### Artifact immutability

Historical stage outputs are preserved and versioned.

### Independent testing

The Test stage evaluates executable output independently from the Code Agent's reasoning.

### Governed execution

Certain transitions require explicit conditions, particularly the Review → Release transition.

### Observability

Agent executions, tool calls, failures, decisions, and pipeline transitions should be traceable.

### Reproducibility

The same input and pipeline configuration should produce inspectable intermediate artifacts that allow the result to be evaluated.

---

## Testing Strategy

Testing will be performed at three levels.

### Unit Tests

Individual agents, tools, schemas, and state-transition logic.

### Integration Tests

Interactions between agents, tools, artifacts, and the orchestrator.

### End-to-End Tests

Execution of the complete pipeline from a raw idea through release.

Particular attention will be given to governance cases such as:

```text
Rejected Review -> Release must be blocked
Missing Artifact -> Downstream stage must not execute
Failed Test -> Review receives failure information
Rework -> Previous artifacts remain preserved
```

---
