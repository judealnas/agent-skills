# Project Knowledge Wiki — Agent Instructions

`llm-wiki/` holds this project's LLM-maintained knowledge wiki (Karpathy "LLM Wiki" pattern). It sits next to the code and is the project's long-term memory: architecture, decisions and their rationale, gotchas, investigation results, and digests of external sources. Any coding agent (Claude Code, Codex, Cursor, Gemini CLI, …) follows this file. `llm-wiki/CLAUDE.md` imports it, and the repo's root `AGENTS.md`/`CLAUDE.md` point here.

**Raw sources are not committed.** PDFs and other external inputs are listed in `llm-wiki/sources.json`, which records each file's hash and where to get it again. In a fresh clone or fork, run `python llm-wiki/scripts/wiki_fetch.py` to download them. The wiki pages themselves are committed and are fully usable without the raw files: you only need a raw file to re-ingest it, check a citation against the original, or run a deep lint.

**The scripts are not committed either.** `llm-wiki/scripts/` is gitignored: the `llm-wiki-plus` skill copies its scripts there and refreshes them. In a fresh clone the folder is empty. In Claude Code, any `/llm-wiki-plus` operation fills it; otherwise copy the `scripts/*.py` files of the llm-wiki-plus skill into `llm-wiki/scripts/` before following the workflows below. They are standard-library Python with no dependencies.

All paths below are relative to the **repo root**.

## Scope

<!-- One paragraph: what knowledge belongs here for this project, and what doesn't. -->

Don't record what the code or git history already makes obvious: function signatures, a changelog, or the content of a diff. Record the *why*, the *how it fits together*, and the *things that bit us*.

## Layout

```
llm-wiki/
  AGENTS.md            this file (humans edit it to change conventions)
  CLAUDE.md            @AGENTS.md + Claude Code routing table
  wiki-models.json     operation → model routing
  sources.json         source manifest: id → file, versions (sha256), locators. Committed.
  .sources.local.json  gitignored: your private aliases (stores, Zotero libraries, folders)
  scripts/             gitignored copies of the skill's scripts
    wiki_lint.py       deterministic checker (stdlib Python)
    wiki_sources.py    manifest tool: status, fetch, add, locate, approve, reject, push, migrate
    wiki_fetch.py      fetch missing raw files (= wiki_sources.py fetch)
  .obsidian/           open llm-wiki/ itself as the Obsidian vault, not the repo root
  raw/                 immutable inputs: read, never edit. Gitignored except sessions/, notes/, assets/
    <id>.<ext>         external sources, named by manifest id; fetched, not committed
    sessions/          digests of working sessions (written by capture; committed)
    notes/             pasted text and notes you wrote (committed)
    assets/            Obsidian attachments (committed)
  wiki/                LLM-maintained pages: all synthesis lives here
    index.md  log.md  sources/  entities/  concepts/  decisions/  answers/
```

## Page types

| type     | folder                     | one page per…                                                   |
|----------|----------------------------|-----------------------------------------------------------------|
| source   | `llm-wiki/wiki/sources/`   | raw input: paper, doc, article, or session digest               |
| entity   | `llm-wiki/wiki/entities/`  | component, module, service, external system/API, dataset, person |
| concept  | `llm-wiki/wiki/concepts/`  | idea, method, algorithm, term, recurring problem                |
| decision | `llm-wiki/wiki/decisions/` | design decision: context, options, choice, rationale, status    |
| answer   | `llm-wiki/wiki/answers/`   | query answer worth keeping                                      |

Filenames are kebab-case, such as `llm-wiki/wiki/entities/auth-service.md`. Decisions are prefixed with the date: `2026-10-20-use-sqlite-for-cache.md`.
- Every page stem must be **unique across the vault**, because Obsidian resolves `[[stem]]` by name.
- Raw file names must be unique too, because pages link to them by bare name (`[[paper.pdf]]`). External sources are named `<id>.<ext>` after their manifest id.
- Filenames must not contain the characters Obsidian rejects: `# ^ [ ] | \ : * " < > ?`

## Frontmatter (required on every page)

Obsidian reads it as Properties, and Dataview can query it.

```yaml
---
type: source | entity | concept | decision | answer
title: Human Readable Title
aliases: [Auth]                       # alternate names; [[Auth]] resolves here
tags: [wiki/entity]                   # always include wiki/<type>
sources: ["[[2026-10-20-auth-refactor]]"]   # source pages this draws on
code: [src/auth/, src/auth/session.py]      # repo-relative paths this page describes (optional)
updated: 2026-10-20                   # ISO date
---
```

- Source pages also carry `raw: "[[<raw file name>]]"`, the one raw file they summarize, and `raw_version: v1`, the manifest version they were written from. Page citations (`#page=7`) are only correct for that version.
- Decision pages also carry `status: proposed | accepted | superseded`. A superseded decision links to its replacement and is never deleted.
- `code:` is how the wiki notices it has gone stale. Lint flags paths that no longer exist. List the files and folders the page actually explains, not every file it mentions.

## Linking

- Use Obsidian wikilinks between pages by filename stem: `[[auth-service]]`, or `[[auth-service|the auth service]]` for display text. Use `[[stem#Heading]]` for sections.
- Refer to code with repo-relative paths in backticks, `src/auth/session.py:42`, not wikilinks. Code files aren't vault notes.
- Link every entity or concept mention the first time it appears on a page.
- Don't create a page just to satisfy a link. Create one when there's at least a paragraph of real content.

## Claims and citations

- Back every non-obvious claim with the source page that supports it, or with the code path it was verified against.
- Cite PDF locations with page links that open the PDF at that page in Obsidian: `[[paper.pdf#page=7|p. 7]]`.
- When sources disagree, or when code contradicts the wiki, keep both claims and add a callout. Don't silently pick one:
  ```
  > [!warning] Contradiction
  > [[2026-09-02-perf-notes]] says the cache is per-process; `src/cache.py` now shares it across workers.
  ```
- Use `> [!question] Open question` callouts for gaps.

## Raw sources and the manifest (`sources.json`)

Every raw file, including committed session digests, has an entry in `llm-wiki/sources.json`:

```json
"vaswani2017attention": {
  "file": "vaswani2017attention.pdf",
  "title": "Attention Is All You Need", "authors": ["Vaswani"], "year": 2017,
  "versions": [
    {"id": "v1", "sha256": "bdfa…", "size": 2215244, "pages": 15, "added": "2026-10-20",
     "locators": [{"arxiv": "1706.03762v7"}, {"doi": "10.48550/arXiv.1706.03762"},
                  {"zotero": "personal", "item": "ABCD1234", "attachment": "EFGH5678"}]},
    {"id": "v2", "sha256": "41ab…", "relation": "revision", "approved": "2026-12-10",
     "note": "v8 adds appendix C; pages shift +1 after p. 9", "locators": [{"arxiv": "1706.03762v8"}]}
  ]
}
```

- **The id** is stable and never changes. Use the Zotero/Better BibTeX citekey when there is one, otherwise the same style (`smith2020title`); dated slugs for web pages and notes. The raw file is `raw/<id>.<ext>`.
- **sha256** decides whether a file is a recorded version. `size`, `pages`, `title`, `authors`, `year`, `venue` and `kind` are optional hints.
- **Locators** are tried in order until one returns a recorded hash: `arxiv` (pin the version, `1706.03762v7`), `doi`, `url`, `wayback`, `repo` (committed in this repo), `store`, `zotero`, `folder`, and `manual` (instructions for a human, last).
- **Private locations are aliases.** `store`, `zotero` and `folder` locators name an alias (`"personal"`, `"lab"`) that each person maps to a real path, rclone remote, Zotero library or API key in the gitignored `.sources.local.json`. Never write a real path, URL with credentials, email address or key into `sources.json`. `manual` text follows the same rule.
- **A source with no locators** is allowed only with `"locators": []` and a `note` saying why (e.g. an internal memo).
- **New versions are never accepted silently.** When a fetch returns bytes with an unknown hash, they are staged as a *candidate* in `llm-wiki/.candidates/` (never over a file in `raw/`) until a human approves it with a `relation`: `mirror` (same content, different bytes: citations still valid), `alternate-format` (same work, different layout: page citations may be off), or `revision` (content changed: review the page). Lint then flags source pages whose `raw_version` differs from the local file accordingly.
- **Edit `sources.json` only through `scripts/wiki_sources.py`** (`add`, `locate`, `approve`, `push`), which keeps hashes and ordering right.

## index.md and log.md

- `llm-wiki/wiki/index.md`: one line per page under its type heading, `- [[stem]] — one-line hook`, alphabetical within each heading.
- `llm-wiki/wiki/log.md`: append-only, one entry per operation. Format: `## 2026-10-20 capture auth-refactor`, then bullets listing pages created and updated.

## Workflows

These procedures work in any harness. If your harness can run subagents on a chosen model, route each workflow to the model named in `llm-wiki/wiki-models.json`. If it can't, run them inline.

### Consult (before non-trivial work)
Check `llm-wiki/wiki/index.md` for pages about the area you're touching, and read the relevant entity, decision and concept pages. Respect accepted decisions. If you're about to go against one, raise it with the human first.

### Capture (during or after work)
When a session produces durable knowledge (a decision and its rationale, a non-obvious gotcha, how a subsystem actually works, the result of an investigation or benchmark):
1. Write a digest to `llm-wiki/raw/sessions/YYYY-MM-DD-<slug>.md`. Include what was learned, decisions with the options considered and why, gotchas, the repo-relative code paths involved, and open questions. Write facts, not narrative, and nothing that's obvious from the diff.
2. Register it: `python llm-wiki/scripts/wiki_sources.py add llm-wiki/raw/sessions/<file> --id <file stem> --committed --kind session`.
3. Ingest that digest (next workflow), with `raw_version: v1`. Decisions get their own `decisions/` page.

### Ingest a source
1. Register the source, which copies it to `llm-wiki/raw/<id>.<ext>` and hashes it:
   `python llm-wiki/scripts/wiki_sources.py add <file> --id <id> [--locator '<json>' ...] [--title … --author … --year …]`.
   Give every public locator you already know (the URL it came from, a DOI, an arXiv id). Save a web page as markdown or HTML first and pass its URL as a `url` locator, then run `wiki_sources.py wayback <id>` to add an archived snapshot. Pasted text you wrote goes in `raw/notes/` as `YYYY-MM-DD-<slug>.md` and is added with `--committed` (only `raw/sessions/` and `raw/notes/` are committed). Never edit existing raw files.
2. Read the whole source. Read long PDFs in chunks and don't skip sections.
3. Write `llm-wiki/wiki/sources/<slug>.md`: a summary, key claims with citations, notable data, and open questions. Its frontmatter has `raw: "[[<id>.<ext>]]"` and `raw_version: v1`.
   While reading, look for identifiers the manifest lacks (DOI, arXiv id with version, canonical URL, title, authors, year) and add them: `wiki_sources.py locate <id> --locator '{"doi": "…"}' --title … --author … --year …`.
4. For each significant entity, concept or decision: merge into the existing page, rewriting rather than appending fragments, or create one if there's enough substance. Update `sources:`, `code:` and `updated:`.
5. Flag contradictions with a `[!warning]` callout on both pages.
6. Update `llm-wiki/wiki/index.md` and append to `llm-wiki/wiki/log.md`.
7. Ingest one source at a time. Parallel ingests race on shared pages.
8. If `wiki_sources.py status <id>` shows `private-only` or `unobtainable`, tell the human: they can push it to a private store (`wiki_sources.py push <id>`), add `manual` instructions, or mark it unobtainable with a note (`locate <id> --unobtainable --note "…"`).

### Fetch raw sources
1. `python llm-wiki/scripts/wiki_fetch.py [id …]` fetches every missing raw file (or only those given) and checks each hash. It's free and needs no model.
2. If it reports a **candidate** (bytes matching no recorded version), show the human what it printed: the locator, old and new hash, size and page-count change, and the pages that cite the source. They approve with `wiki_sources.py approve <id> --relation mirror|alternate-format|revision [--note …]` or reject with `wiki_sources.py reject <id>`. Never approve on their behalf.
3. If every locator fails, show any `manual` instructions to the human.

### Answer a query
1. Start from `llm-wiki/wiki/index.md`, follow links, and grep `llm-wiki/wiki/`. Answer from the wiki, and check claims against the code when they describe code.
2. Cite pages with wikilinks and code with paths. If the wiki doesn't cover the question, say so and suggest what to capture or ingest.
3. If an answer is a reusable synthesis, file it as `llm-wiki/wiki/answers/<slug>.md` and add it to the index and log.

### Lint
1. Run the deterministic checker from the repo root: `python llm-wiki/scripts/wiki_lint.py . --json`. Exit code 1 means findings exist, not that the run failed.
   It checks: broken wikilinks, orphan pages, index drift, frontmatter, duplicate stems, Obsidian-illegal filenames, raw files never ingested, and `code:` paths that no longer exist (`stale_code_ref`). With a manifest it also checks: manifest schema, privacy and path safety, raw files missing from the manifest, committed raw files (`tracked_raw`) or scripts (`tracked_script`), committed entries git would ignore (`ignored_committed`), unverified local files and staged candidates, and `version_drift` between a page's `raw_version` and the local file. Links to raw files that are listed in the manifest but not fetched are fine (`not_fetched` is info only).
2. Fix the mechanical findings: index entries, frontmatter fields, and unambiguous link typos.
3. Report anything that needs judgment: stale code references (the code moved or the knowledge is obsolete?), contradictions, and pages that should merge or split.
4. Append a lint entry to `llm-wiki/wiki/log.md`.

## Don'ts
- Don't edit `llm-wiki/raw/`, and don't commit files in it other than `sessions/` and `assets/`.
- Don't approve a new source version, or mark a source unobtainable, without the human.
- Don't delete pages. Propose deletions or merges to the human, and mark superseded decisions instead of removing them.
- Don't touch `llm-wiki/.obsidian/`.
- Don't put secrets, credentials, or personal data in the wiki. It's committed with the code.
