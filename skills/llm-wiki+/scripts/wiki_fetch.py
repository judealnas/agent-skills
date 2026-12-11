#!/usr/bin/env python3
"""Fetch this wiki's raw sources (PDFs etc.), which are not committed. Standard library only.

Usage: python llm-wiki/scripts/wiki_fetch.py [ID ...] [--force] [--json]

Fetches every missing raw file listed in llm-wiki/sources.json (or only the IDs given),
verifying each against its recorded sha256. Same as `wiki_sources.py fetch`; run
`wiki_sources.py --help` for the other manifest commands.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wiki_sources  # noqa: E402

if __name__ == "__main__":
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        sys.exit(0)
    flags = [a for a in args if a in ("--json",)]
    rest = [a for a in args if a not in flags]
    sys.exit(wiki_sources.main([*flags, "fetch", *rest]))
