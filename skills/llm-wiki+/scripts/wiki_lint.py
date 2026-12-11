#!/usr/bin/env python3
"""Deterministic lint for an LLM Wiki / Obsidian vault. Standard library only.

Usage: python wiki_lint.py <wiki-root> [--json]

<wiki-root> is the folder holding AGENTS.md. Wiki files are read from its llm-wiki/
subfolder (or from the root itself if there is none). Reported paths are relative to the root.
When llm-wiki/sources.json exists (llm-wiki+), raw files listed there count as link targets
even when they haven't been fetched, and the manifest, versions and privacy rules are checked too.
Findings carry a level: "error", "warning" or "info". Info findings (e.g. not_fetched) don't
affect the exit code.
Exit code: 0 if no error/warning findings, 1 if there are some, 2 on usage error.
"""
import hashlib
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

TYPE_FOLDERS = {"sources": "source", "entities": "entity", "concepts": "concept",
                "decisions": "decision", "answers": "answer"}
STATUSES = {"proposed", "accepted", "superseded"}
SPECIAL = {"index", "log"}
REQUIRED = ("type", "title", "updated")
ILLEGAL = set('#^[]|\\:*"<>?')
LINK_RE = re.compile(r"!?\[\[([^\]|#^]+)(?:[#^][^\]|]*)?(?:\|[^\]]*)?\]\]")
FENCE_RE = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
INFO_CHECKS = {"not_fetched", "unobtainable_source", "private_only_source"}
LEVELS = {"broken_link": "error", "index_dangling": "error", "duplicate_stem": "error",
          "illegal_filename": "error", "manifest_schema": "error", "manifest_privacy": "error",
          "tracked_raw": "error", "manifest_unsafe": "error", "ignored_committed": "error"}
COMMITTED_DIRS = ("sessions", "notes")  # raw/ subfolders committed to git; assets/ too, but it isn't manifest data
RELATIONS = ("mirror", "alternate-format", "revision")
LOCATOR_KINDS = ("arxiv", "doi", "url", "wayback", "repo", "store", "zotero", "folder", "manual")
PUBLIC = ("arxiv", "doi", "url", "wayback")
ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
TOKEN_RE = re.compile(r"(api[_-]?key|token|secret|password)\s*[:=]|\b(sk|ghp|gho|xox[bp])[-_][A-Za-z0-9]{10,}"
                      r"|\b[A-Za-z0-9]{32,}\b", re.I)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_rel(rel):
    """Same rule as wiki_sources.safe_rel: relative, '/'-separated, no traversal, drive or stream syntax."""
    if not isinstance(rel, str) or not rel or "\\" in rel or ":" in rel or rel.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def check_manifest(manifest, add, mpath):
    """Schema and privacy checks on sources.json. Returns {lowercase file name: (id, entry)}."""
    files = {}
    sources = manifest.get("sources")
    if not isinstance(sources, dict):
        add("manifest_schema", mpath, "top-level 'sources' object missing")
        return files
    for sid, e in sorted(sources.items()):
        where = f"[{sid}]"
        if not isinstance(e, dict) or not e.get("file") or not e.get("versions"):
            add("manifest_schema", mpath, f"{where} needs 'file' and a non-empty 'versions' list")
            continue
        unsafe = [f for f in [e["file"]] + [v.get("file") for v in e["versions"] if isinstance(v, dict) and "file" in v]
                  if not safe_rel(f)]
        if unsafe:
            add("manifest_unsafe", mpath, f"{where} file path escapes raw/: {unsafe[0]!r} (fetch refuses this manifest)")
            continue
        names = {Path(e["file"]).name.lower()} | {Path(v["file"]).name.lower() for v in e["versions"]
                                                  if isinstance(v, dict) and v.get("file")}
        for n in names:
            if n in files:
                add("manifest_schema", mpath, f"{where} file name {n} also used by [{files[n][0]}]")
            files[n] = (sid, e)
        seen = set()
        for i, v in enumerate(e["versions"]):
            vw = f"{where} {v.get('id', f'#{i + 1}')}"
            if not v.get("id") or v["id"] in seen:
                add("manifest_schema", mpath, f"{vw}: missing or duplicate version id")
            seen.add(v.get("id"))
            if not SHA_RE.match(str(v.get("sha256", ""))):
                add("manifest_schema", mpath, f"{vw}: sha256 must be 64 lowercase hex characters")
            if i > 0 and v.get("relation") not in RELATIONS:
                add("manifest_schema", mpath, f"{vw}: later versions need relation in {list(RELATIONS)}")
            locs = v.get("locators")
            if not isinstance(locs, list):
                add("manifest_schema", mpath, f"{vw}: 'locators' must be a list")
                continue
            for loc in locs:
                k = next((k for k in LOCATOR_KINDS if isinstance(loc, dict) and k in loc), None)
                if k is None:
                    add("manifest_schema", mpath, f"{vw}: unknown locator {loc}")
                elif k in ("store", "zotero", "folder") and not ALIAS_RE.match(str(loc[k])):
                    add("manifest_privacy", mpath, f"{vw}: {k} locator must be an alias, not a path or URL")
                elif k == "zotero" and not re.match(r"^[A-Za-z0-9]+$", str(loc.get("attachment", ""))):
                    add("manifest_unsafe", mpath, f"{vw}: zotero locator needs an alphanumeric 'attachment' key")
                elif k in ("url", "wayback") and not re.match(r"^https?://", str(loc[k]), re.I):
                    add("manifest_unsafe", mpath, f"{vw}: {k} locator must be an http(s) URL")
                elif k == "folder" and not safe_rel(loc.get("path")):
                    add("manifest_unsafe", mpath, f"{vw}: folder locator path must stay inside its folder")
                if k == "manual" and (EMAIL_RE.search(loc["manual"]) or TOKEN_RE.search(loc["manual"])):
                    add("manifest_privacy", mpath, f"{vw}: manual text looks like it holds an email or credential")
        all_locs = [l for v in e["versions"] for l in v.get("locators") or []]
        if not all_locs:
            if not (e.get("note") or any(v.get("note") for v in e["versions"])):
                add("manifest_schema", mpath, f"{where} has no locators and no note saying why")
            else:
                add("unobtainable_source", mpath, f"{where} can't be fetched again (documented)")
        elif not any(any(k in l for k in PUBLIC + ("repo",)) for l in all_locs):
            add("private_only_source", mpath, f"{where} has only private locators; forks can't fetch it")
    return files


def parse_frontmatter(text):
    """Minimal YAML subset: scalars, [a, b] lists, and '- item' lists."""
    if not text.startswith("---"):
        return None, text
    end = text.find("\n---", 3)
    if end == -1:
        return None, text
    block, body = text[3:end], text[end + 4:]
    fm, key = {}, None
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).split(" #")[0].strip()
            if val.startswith("[") and val.endswith("]"):
                fm[key] = [v.strip().strip("'\"") for v in val[1:-1].split(",") if v.strip()]
            else:
                fm[key] = val.strip("'\"") if val else []
        elif key and line.lstrip().startswith("- "):
            if not isinstance(fm.get(key), list):
                fm[key] = []
            fm[key].append(line.lstrip()[2:].strip().strip("'\""))
    return fm, body


def link_targets(text):
    text = INLINE_CODE_RE.sub("", FENCE_RE.sub("", text))
    return [m.group(1).strip() for m in LINK_RE.finditer(text)]


def norm(target):
    """Obsidian resolves by name: drop folders and a trailing .md, compare case-insensitively."""
    name = target.replace("\\", "/").rsplit("/", 1)[-1]
    if name.lower().endswith(".md"):
        name = name[:-3]
    return name.lower()


def lint(root):
    root = Path(root).resolve()
    home = root / "llm-wiki" if (root / "llm-wiki").is_dir() else root
    wiki, raw = home / "wiki", home / "raw"
    findings = []

    def add(check, path, detail):
        level = "info" if check in INFO_CHECKS else LEVELS.get(check, "warning")
        findings.append({"check": check, "level": level, "file": path.relative_to(root).as_posix(),
                         "detail": detail})

    if not wiki.is_dir():
        return [{"check": "layout", "level": "error", "file": wiki.relative_to(root).as_posix(),
                 "detail": "wiki folder not found"}]

    pages = sorted(wiki.rglob("*.md"))
    raw_files = sorted(p for p in raw.rglob("*") if p.is_file() and not p.name.endswith((".part", ".tmp"))) \
        if raw.is_dir() else []

    # llm-wiki+ manifest: raw files listed there resolve as link targets even when not fetched
    mpath = home / "sources.json"
    manifest, mfiles = None, {}
    if mpath.exists():
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            add("manifest_schema", mpath, f"not valid JSON: {e}")
        else:
            mfiles = check_manifest(manifest, add, mpath)

    # Name table: page stems, aliases, and raw file names (links to PDFs etc. resolve by full name)
    names, stems = {}, {}
    for p in pages:
        stems.setdefault(p.stem.lower(), []).append(p)
    for stem, ps in stems.items():
        if len(ps) > 1:
            for p in ps:
                add("duplicate_stem", p, f"stem '{stem}' is ambiguous in Obsidian ({len(ps)} pages)")
        names[stem] = ps[0]
    for p in raw_files:
        names.setdefault(p.name.lower(), p)
        if p.suffix == ".md":
            names.setdefault(p.stem.lower(), p)
    for name in mfiles:  # manifest-listed raw files, fetched or not
        names.setdefault(name, mpath)
        if name.endswith(".md"):
            names.setdefault(name[:-3], mpath)

    parsed, inbound, index_links = {}, {p: 0 for p in pages}, set()
    for p in pages:
        fm, body = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        parsed[p] = (fm, body)
        for alias in (fm or {}).get("aliases", []) or []:
            names.setdefault(str(alias).lower(), p)

    for p in pages:
        fm, body = parsed[p]
        if ILLEGAL & set(p.stem):
            add("illegal_filename", p, f"contains characters Obsidian rejects: {''.join(sorted(ILLEGAL & set(p.stem)))}")

        targets = link_targets(body)
        for v in (fm or {}).values():  # links inside properties count too (sources:, raw:)
            for item in v if isinstance(v, list) else [v]:
                targets += link_targets(str(item))
        for t in targets:
            hit = names.get(norm(t)) or names.get(t.replace("\\", "/").rsplit("/", 1)[-1].lower())
            if hit is None:
                if not (p.parent == wiki and p.stem == "log"):  # log is history; old names are expected
                    add("broken_link", p, f"[[{t}]] has no matching page, alias, or raw file")
            elif p.stem in SPECIAL and p.parent == wiki:
                if p.stem == "index" and hit in inbound:
                    index_links.add(hit)
            elif hit in inbound and hit != p:
                inbound[hit] += 1

    # Second pass: per-page checks that need the complete link graph
    for p in pages:
        fm, body = parsed[p]
        if p.parent == wiki and p.stem in SPECIAL:
            continue
        expected = TYPE_FOLDERS.get(p.relative_to(wiki).parts[0]) if len(p.relative_to(wiki).parts) > 1 else None
        if fm is None:
            add("frontmatter", p, "missing frontmatter block")
        else:
            missing = [k for k in REQUIRED if not fm.get(k)]
            if missing:
                add("frontmatter", p, f"missing: {', '.join(missing)}")
            if expected and fm.get("type") and fm["type"] != expected:
                add("frontmatter", p, f"type '{fm['type']}' but folder implies '{expected}'")
            if fm.get("updated") and not ISO_RE.match(str(fm["updated"])):
                add("frontmatter", p, f"updated '{fm['updated']}' is not YYYY-MM-DD")
            tag = f"wiki/{expected or fm.get('type')}"
            if fm.get("type") and tag not in (fm.get("tags") or []):
                add("frontmatter", p, f"tags should include {tag}")
            if expected == "source" and not fm.get("raw"):
                add("frontmatter", p, "source page missing raw:")
            if expected == "decision" and fm.get("status") not in STATUSES:
                add("frontmatter", p, f"decision status must be one of {sorted(STATUSES)}")
            code = fm.get("code") or []
            for ref in code if isinstance(code, list) else [code]:
                path = re.sub(r":\d+(-\d+)?$", "", str(ref).strip())  # allow file.py:42
                if path and not (root / path).exists():
                    add("stale_code_ref", p, f"code: path '{ref}' no longer exists")
        if inbound[p] == 0:
            add("orphan", p, "no inbound links from other pages (index/log excluded)")
        if (wiki / "index.md").exists() and p not in index_links:
            add("missing_from_index", p, "not listed in wiki/index.md")

    # Index lines whose link doesn't resolve are dangling entries
    index_rel = (wiki / "index.md").relative_to(root).as_posix()
    for f in [f for f in findings if f["check"] == "broken_link" and f["file"] == index_rel]:
        f["check"] = "index_dangling"

    # Raw files no source page claims via raw:
    claimed = {}
    for p, (fm, _) in parsed.items():
        if fm and fm.get("raw"):
            for t in link_targets(str(fm["raw"])) or [str(fm["raw"])]:
                claimed[t.replace("\\", "/").rsplit("/", 1)[-1].lower()] = (p, fm)
    for p in raw_files:
        if "assets" in p.relative_to(raw).parts[:-1]:
            continue
        if p.name.lower() not in claimed and p.name.lower() not in mfiles:  # manifest entries: uningested_source
            add("uningested_raw", p, "no source page has raw: pointing here")
        if manifest is not None and p.name.lower() not in mfiles:
            add("unmanifested_raw", p, "raw file not listed in sources.json (wiki_sources.py add, or migrate)")

    if manifest is not None:
        lint_versions(root, raw, mpath, manifest, claimed, add)
        for sid, f in ignored_committed(root, raw, manifest):
            add("ignored_committed", mpath, f"[{sid}] has a repo locator but git ignores raw/{f}: "
                                            "it would never reach a clone (move it to raw/notes/)")
        cpath = home / ".candidates.json"
        if cpath.exists():
            try:
                for sid in sorted(json.loads(cpath.read_text(encoding="utf-8"))):
                    add("pending_candidate", cpath, f"[{sid}] a fetched candidate awaits approval "
                                                    f"(wiki_sources.py approve|reject {sid})")
            except json.JSONDecodeError:
                pass
        for line in tracked_raw(root, home):
            add("tracked_raw", root / line, "raw source is committed; git rm --cached it (sources.json fetches it)")
        for line in git_ls(root, home / "scripts"):
            add("tracked_script", root / line, "wiki scripts are copied in by the skill, not committed; "
                                               "git rm --cached it (llm-wiki/.gitignore lists scripts/)")

    return findings


def lint_versions(root, raw, mpath, manifest, claimed, add):
    """Fetch state, pending candidates, and drift between a page's raw_version and the local file."""
    for sid, e in sorted((manifest.get("sources") or {}).items()):
        if not isinstance(e, dict) or not e.get("file") or not e.get("versions"):
            continue
        versions = e["versions"]
        if not safe_rel(e["file"]) or any(not safe_rel(v.get("file")) for v in versions
                                          if isinstance(v, dict) and "file" in v):
            continue  # reported as manifest_unsafe; never read outside raw/
        by_id = {v.get("id"): (i, v) for i, v in enumerate(versions)}
        by_sha = {v.get("sha256"): v for v in versions}
        local = next((raw / f for f in [e["file"]] + [v["file"] for v in versions if v.get("file")]
                      if (raw / f).is_file()), None)
        page = claimed.get(Path(e["file"]).name.lower())
        if page is None:
            add("uningested_source", mpath, f"[{sid}] no source page has raw: [[{Path(e['file']).name}]]")
        local_v = None
        if local is None:
            if not any("repo" in l for v in versions for l in v.get("locators") or []):
                add("not_fetched", mpath, f"[{sid}] {e['file']} not fetched (python llm-wiki/scripts/wiki_fetch.py {sid})")
            else:
                add("missing_committed", mpath, f"[{sid}] committed file {e['file']} is missing from the checkout")
        else:
            local_v = by_sha.get(sha256_file(local))
            if local_v is None:
                add("candidate_version", local, f"[{sid}] local file matches no recorded version: approve it "
                                                f"(wiki_sources.py approve {sid} --file <path>) or delete it and fetch")
        if page is None:
            continue
        p, fm = page
        pinned = fm.get("raw_version")
        if not pinned:
            add("frontmatter", p, "source page missing raw_version: (the manifest version it was ingested from)")
            continue
        if pinned not in by_id:
            add("frontmatter", p, f"raw_version '{pinned}' is not a version of [{sid}] in sources.json")
            continue
        if local_v is None or local_v.get("id") == pinned:
            continue
        # Judge the gap by the relation of the later of the two versions.
        later = max(by_id[pinned], by_id[local_v["id"]], key=lambda t: t[0])[1]
        rel = later.get("relation", "revision")
        if rel == "alternate-format":
            add("version_drift", p, f"built from {pinned}, local file is {local_v['id']} (alternate-format): "
                                    "page citations may point to the wrong pages")
        elif rel == "revision":
            add("version_drift", p, f"built from {pinned}, local file is {local_v['id']} (revision): "
                                    "content changed; review the page or re-ingest")


def ignored_committed(root, raw, manifest):
    """Manifest entries meant to be committed (repo locator) whose path git ignores."""
    want = [(sid, e["file"]) for sid, e in sorted((manifest.get("sources") or {}).items())
            if isinstance(e, dict) and safe_rel(e.get("file"))
            and any(isinstance(l, dict) and "repo" in l for v in e.get("versions") or [] for l in v.get("locators") or [])]
    out = []
    for sid, f in want:
        if f.split("/")[0] not in COMMITTED_DIRS:
            out.append((sid, f))
            continue
        try:
            r = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--no-index", str(raw / f)],
                               capture_output=True, text=True)
        except FileNotFoundError:
            continue
        if r.returncode == 0:
            out.append((sid, f))
    return out


def git_ls(root, path):
    """Files under <path> that git tracks, relative to root ([] when git or a repo is unavailable)."""
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "--", str(path)], capture_output=True, text=True)
    except FileNotFoundError:
        return []
    return [] if r.returncode else [l for l in r.stdout.splitlines() if l]


def tracked_raw(root, home):
    """Raw files committed to git that should be fetched instead (everything outside sessions/, notes/, assets/)."""
    out = []
    for line in git_ls(root, home / "raw"):
        rel = Path(line).relative_to((home / "raw").relative_to(root)) if line else None
        if rel and rel.parts[0] not in COMMITTED_DIRS + ("assets",):
            out.append(line)
    return out


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
    findings = lint(args[0])
    counts = {}
    for f in findings:
        counts[f["check"]] = counts.get(f["check"], 0) + 1
    if "--json" in argv:
        print(json.dumps({"date": date.today().isoformat(), "counts": counts, "findings": findings}, indent=2))
    else:
        for f in findings:
            print(f"{f['level']:7} {f['check']:20} {f['file']}: {f['detail']}")
        print(f"\n{len(findings)} finding(s)" + (f": {counts}" if counts else ""))
    return 1 if any(f["level"] != "info" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
