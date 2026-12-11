@AGENTS.md

## Claude Code specifics

The `llm-wiki-plus` skill (`/llm-wiki-plus <init|capture|ingest|fetch|query|lint|migrate|models>`) runs the workflows in AGENTS.md. Each operation goes to a dedicated subagent, using the model and effort set in `llm-wiki/wiki-models.json`:

| operation | subagent      | default model |
|-----------|---------------|---------------|
| ingest    | wiki-ingester | opus, high    |
| capture   | wiki-ingester | sonnet        |
| query     | wiki-querier  | sonnet        |
| lint      | wiki-linter   | haiku, low    |
| lint_deep | wiki-linter   | sonnet        |
| locate    | general-purpose | sonnet, low |
| verify    | general-purpose | sonnet      |

To change routing, edit `llm-wiki/wiki-models.json` or run `/llm-wiki-plus models capture=haiku ingest=opus`.

When working in this directory without the skill, still follow AGENTS.md exactly.
