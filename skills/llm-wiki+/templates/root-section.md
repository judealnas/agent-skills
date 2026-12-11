<!-- llm-wiki:start -->
## Project knowledge wiki (`llm-wiki/`)

This repo keeps an LLM-maintained knowledge wiki in `llm-wiki/`, which serves as the project's long-term memory. Full conventions are in `llm-wiki/AGENTS.md`.

- **Before non-trivial work**, check `llm-wiki/wiki/index.md` for pages about the area you're touching (architecture, decisions, gotchas), and respect accepted decisions.
- **When you learn something durable**, such as a design decision and why, a non-obvious gotcha, how a subsystem works, or an investigation's result, record it. In Claude Code run `/llm-wiki-plus capture`. Otherwise follow the Capture workflow in `llm-wiki/AGENTS.md`.
- Project knowledge goes in the wiki, not in personal or auto memory. Memory is for how the user likes to work.
- Don't record what the code or git history already makes obvious.
- Raw sources (PDFs etc.) are not committed. They are listed in `llm-wiki/sources.json`; run `python llm-wiki/scripts/wiki_fetch.py` to download them when you need to check one. `llm-wiki/scripts/` is gitignored too; if it's empty, see `llm-wiki/AGENTS.md`.
<!-- llm-wiki:end -->
