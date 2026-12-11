#!/usr/bin/env python3
"""Source manifest tool for a version-controlled LLM Wiki. Standard library only.

Raw sources (PDFs, saved web pages, ...) are not committed. llm-wiki/sources.json records,
for every raw file, its content hash and the locators that can fetch it again. Private
locations are aliases resolved through the gitignored llm-wiki/.sources.local.json.

Usage: python wiki_sources.py [--root REPO] [--json] <command> [args]

  status [ID ...]                 what is present, missing, or a pending candidate
  fetch [ID ...] [--force]        fetch missing raw files (all by default)
  add FILE --id ID [opts]         register a new raw file (copies it to raw/<id><ext>)
  locate ID [opts]                add locators or hint fields to an entry
  approve ID --relation R         accept the pending candidate file as a new version
  reject ID                       discard the pending candidate file
  push [ID ...] [--store A]       copy raw files to a private content-addressed store
  wayback ID                      add a Wayback Machine snapshot locator for url locators
  check-public ID                 download the public copy and compare it with the local one
  migrate [--apply]               convert a wiki with committed raw files to the manifest

Locators are JSON objects, e.g. '{"arxiv": "1706.03762v7"}', '{"doi": "10.1000/x"}',
'{"url": "https://..."}', '{"store": "personal"}', '{"zotero": "personal", "item": "K",
"attachment": "K"}', '{"folder": "lab", "path": "a/b.pdf"}', '{"manual": "how to get it"}'.

Exit code: 0 ok, 1 something needs attention (missing, candidate, failure), 2 usage error.
"""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wiki_lint import parse_frontmatter  # noqa: E402

FORMAT = 1
PUBLIC = ("arxiv", "doi", "url", "wayback")
KIND_ORDER = {k: i for i, k in enumerate(("arxiv", "doi", "url", "wayback", "repo", "store",
                                          "zotero", "folder", "manual"))}
RELATIONS = ("mirror", "alternate-format", "revision")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
ZKEY_RE = re.compile(r"^[A-Za-z0-9]+$")
HTTP_RE = re.compile(r"^https?://", re.I)
# raw/ subfolders that are committed to git (everything else in raw/ is fetched, not committed)
COMMITTED_DIRS = ("sessions", "notes")
UA = "llm-wiki-fetch/1.0"
ZOTERO_LOCAL = "http://localhost:23119/api"
ZOTERO_WEB = "https://api.zotero.org"


class Fail(Exception):
    """A locator could not produce a file."""


def safe_rel(rel):
    """A manifest path under raw/: relative, '/'-separated, no traversal, no drive or stream syntax."""
    if not isinstance(rel, str) or not rel or "\\" in rel or ":" in rel or rel.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def locator_errors(loc):
    """Safety problems with one locator (a fork's manifest is untrusted input)."""
    if not isinstance(loc, dict) or not loc:
        return [f"locator must be a JSON object: {loc!r}"]
    k = kind(loc)
    if k not in KIND_ORDER:
        return [f"unknown locator kind {k!r}"]
    errs = []
    if k in ("store", "zotero", "folder") and not ALIAS_RE.match(str(loc[k])):
        errs.append(f"{k} locator must name an alias (letters, digits, - _), not a path: {loc[k]!r}")
    if k == "zotero":
        if not ZKEY_RE.match(str(loc.get("attachment", ""))):
            errs.append("zotero locator needs an alphanumeric 'attachment' key")
        if "item" in loc and not ZKEY_RE.match(str(loc["item"])):
            errs.append("zotero 'item' key must be alphanumeric")
    if k == "folder" and not safe_rel(loc.get("path")):
        errs.append(f"folder locator 'path' must be a relative path without '..': {loc.get('path')!r}")
    if k in ("url", "wayback") and not HTTP_RE.match(str(loc[k])):
        errs.append(f"{k} locator must be an http(s) URL: {loc[k]!r}")
    if k in ("arxiv", "doi") and not isinstance(loc[k], str):
        errs.append(f"{k} locator must be a string")
    return errs


def manifest_errors(m):
    """Refuse manifests that could make fetch read or write outside the wiki."""
    srcs = m.get("sources") if isinstance(m, dict) else None
    if not isinstance(srcs, dict):
        return ["top-level 'sources' must be an object"]
    errs = []
    for sid, e in srcs.items():
        if not ID_RE.match(str(sid)):
            errs.append(f"id {sid!r} is not a valid id")
        if not isinstance(e, dict) or not isinstance(e.get("versions"), list) or not e["versions"]:
            errs.append(f"[{sid}] needs 'file' and a non-empty 'versions' list")
            continue
        if not safe_rel(e.get("file")):
            errs.append(f"[{sid}] unsafe file path {e.get('file')!r}")
        for v in e["versions"]:
            if not isinstance(v, dict):
                errs.append(f"[{sid}] version must be an object")
                continue
            if "file" in v and not safe_rel(v["file"]):
                errs.append(f"[{sid}] {v.get('id')}: unsafe file path {v['file']!r}")
            if not SHA_RE.match(str(v.get("sha256", ""))):
                errs.append(f"[{sid}] {v.get('id')}: sha256 must be 64 lowercase hex characters")
            for loc in v.get("locators") or []:
                errs += [f"[{sid}] {v.get('id')}: {x}" for x in locator_errors(loc)]
    return errs


def is_within(path, folder):
    try:
        path.relative_to(folder)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- wiki layout & io

class Wiki:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.home = self.root / "llm-wiki"
        self.raw = self.home / "raw"
        self.wiki = self.home / "wiki"
        self.manifest_path = self.home / "sources.json"
        self.local_path = self.home / ".sources.local.json"
        self.candidates_path = self.home / ".candidates.json"
        self.staging = self.home / ".candidates"
        self.log_path = self.home / ".fetch-log.jsonl"
        self._manifest = None

    @property
    def manifest(self):
        if self._manifest is None:
            if self.manifest_path.exists():
                self._manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            else:
                self._manifest = {"format": FORMAT, "sources": {}}
            self._manifest.setdefault("sources", {})
            errs = manifest_errors(self._manifest)
            if errs:
                raise SystemExit("error: sources.json failed safety checks; refusing to touch files:\n  "
                                 + "\n  ".join(errs))
        return self._manifest

    @property
    def sources(self):
        return self.manifest["sources"]

    def save(self):
        for entry in self.sources.values():
            for v in entry.get("versions", []):
                v["locators"] = sort_locators(v.get("locators", []))
        write_json(self.manifest_path, self.manifest)

    def local(self):
        if self.local_path.exists():
            return json.loads(self.local_path.read_text(encoding="utf-8"))
        return {}

    def candidates(self):
        if self.candidates_path.exists():
            return json.loads(self.candidates_path.read_text(encoding="utf-8"))
        return {}

    def save_candidates(self, c):
        if c:
            write_json(self.candidates_path, c)
        elif self.candidates_path.exists():
            self.candidates_path.unlink()

    def log(self, **rec):
        rec = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")

    def entry(self, sid):
        if sid not in self.sources:
            raise SystemExit(f"error: no manifest entry '{sid}'")
        return self.sources[sid]

    def raw_path(self, rel):
        """raw/<rel>, guaranteed (after resolving symlinks and junctions) to stay inside raw/."""
        if not safe_rel(rel):
            raise SystemExit(f"error: unsafe raw path {rel!r}")
        raw = self.raw.resolve()
        if not is_within(raw, self.home.resolve()):
            raise SystemExit(f"error: {self.raw} resolves outside the wiki ({raw})")
        path = self.raw / rel
        if not is_within(path.resolve(), raw):
            raise SystemExit(f"error: raw path {rel!r} resolves outside raw/ ({path.resolve()})")
        return path

    def file_for(self, sid, version=None):
        entry = self.sources[sid]
        return self.raw_path((version or {}).get("file") or entry["file"])

    def staged_path(self, sid, version_file):
        """Where a candidate for <sid> waits for approval: outside raw/, never over a verified file."""
        self.staging.mkdir(parents=True, exist_ok=True)
        return self.staging / f"{sid}{Path(version_file).suffix.lower()}"

    def source_pages(self):
        """raw file name (lowercase) -> (page path, frontmatter)."""
        out = {}
        folder = self.wiki / "sources"
        if not folder.is_dir():
            return out
        for p in sorted(folder.rglob("*.md")):
            fm, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
            if fm and fm.get("raw"):
                name = re.sub(r"^\[\[|\]\]$", "", str(fm["raw"]).strip()).split("|")[0].split("#")[0]
                out[name.replace("\\", "/").rsplit("/", 1)[-1].lower()] = (p, fm)
        return out

    def pinned_version(self, sid, pages=None):
        pages = self.source_pages() if pages is None else pages
        hit = pages.get(Path(self.sources[sid]["file"]).name.lower())
        return hit[1].get("raw_version") if hit else None

    def citing_pages(self, sid):
        name = Path(self.sources[sid]["file"]).name
        pat = re.compile(r"\[\[" + re.escape(name) + r"(?=[\]#|])", re.I)
        return sorted(p.stem for p in self.wiki.rglob("*.md")
                      if pat.search(p.read_text(encoding="utf-8", errors="replace")))


def find_root(given):
    if given:
        return Path(given)
    here = Path(__file__).resolve().parent.parent  # running the copy in llm-wiki/scripts/
    if here.name == "llm-wiki" and (here / "wiki-models.json").exists():
        return here.parent
    for d in [Path.cwd(), *Path.cwd().parents]:
        if (d / "llm-wiki" / "wiki-models.json").exists() or (d / "llm-wiki" / "sources.json").exists():
            return d
    raise SystemExit("error: no llm-wiki/ found; pass --root <repo root>")


def write_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pdf_pages(path):
    """Rough page count from uncompressed page objects; None when unknown."""
    if Path(path).suffix.lower() != ".pdf":
        return None
    data = Path(path).read_bytes()
    counts = [int(m) for m in re.findall(rb"/Type\s*/Pages\b[^>]*?/Count\s+(\d+)", data)]
    if counts:
        return max(counts)
    n = len(re.findall(rb"/Type\s*/Page(?![s\w])", data))
    return n or None


def plausible(path, ext):
    """Reject obvious non-files (an HTML error page instead of a PDF)."""
    size = Path(path).stat().st_size
    if size == 0:
        return False
    with open(path, "rb") as f:
        head = f.read(1024)
    if ext.lower() == ".pdf":
        return b"%PDF" in head
    return True


def sort_locators(locs):
    return sorted(locs, key=lambda l: KIND_ORDER.get(kind(l), 50))


def kind(loc):
    for k in KIND_ORDER:
        if k in loc:
            return k
    return next(iter(loc), "?")


def describe(loc):
    k = kind(loc)
    if k == "zotero":
        return f"zotero:{loc['zotero']}/{loc.get('attachment', '?')}"
    if k == "folder":
        return f"folder:{loc['folder']}/{loc.get('path', '')}"
    if k == "repo":
        return "repo"
    val = str(loc.get(k, ""))
    return f"{k}:{val[:70] + '…' if len(val) > 70 else val}"


def parse_locator(text):
    try:
        loc = json.loads(text)
    except json.JSONDecodeError as e:
        raise SystemExit(f"error: locator is not JSON: {text!r} ({e})")
    errs = locator_errors(loc)
    if errs:
        raise SystemExit(f"error: {errs[0]}")
    return loc


def has_public(entry):
    return any(kind(l) in PUBLIC or kind(l) == "repo"
               for v in entry.get("versions", []) for l in v.get("locators", []))


def known_hashes(entry):
    return {v["sha256"]: v for v in entry.get("versions", [])}


# ---------------------------------------------------------------- locator resolvers

def http_get(url, dest, headers=None, timeout=60):
    headers = {"User-Agent": UA, **(headers or {})}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
            return r.headers.get("Content-Type", ""), r.geturl()
    except urllib.error.URLError as e:
        # Some bundled Pythons (e.g. one shipped inside another app) have no CA certificates.
        # curl ships with Windows 10+, macOS and most Linux, and uses the system trust store.
        if not isinstance(e.reason, ssl.SSLError) or not shutil.which("curl"):
            raise
    cmd = ["curl", "-fsSL", "--max-time", str(timeout * 5), "-o", str(dest),
           "-w", "%{content_type}\n%{url_effective}"]
    for k, v in headers.items():
        cmd += ["-H", f"{k}: {v}"]
    r = subprocess.run(cmd + [url], capture_output=True, text=True)
    if r.returncode:
        raise Fail(f"curl: {r.stderr.strip()[:200] or 'exit ' + str(r.returncode)}")
    ctype, _, final = r.stdout.partition("\n")
    return ctype, final.strip() or url


def resolve_url(url, dest, ext):
    ctype, final = http_get(url, dest, {"Accept": "application/pdf,*/*;q=0.8"} if ext == ".pdf" else None)
    if ext == ".pdf" and "html" in ctype.lower():
        # Publisher landing page: follow the citation_pdf_url meta tag when there is one.
        page = Path(dest).read_text(encoding="utf-8", errors="replace")
        m = (re.search(r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)', page, re.I)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url', page, re.I))
        if not m:
            raise Fail(f"landing page without a PDF link ({final})")
        http_get(urllib.parse.urljoin(final, html.unescape(m.group(1))), dest, {"Accept": "application/pdf"})


def resolve(w, loc, dest, ext, local):
    k = kind(loc)
    if k == "arxiv":
        resolve_url(f"https://arxiv.org/pdf/{loc['arxiv']}", dest, ext)
    elif k == "doi":
        doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", loc["doi"], flags=re.I)
        m = re.match(r"10\.48550/arxiv\.(.+)$", doi, re.I)
        resolve_url(f"https://arxiv.org/pdf/{m.group(1)}" if m else f"https://doi.org/{doi}", dest, ext)
    elif k == "url":
        resolve_url(loc["url"], dest, ext)
    elif k == "wayback":
        # id_ after the timestamp returns the archived bytes without the Wayback toolbar.
        resolve_url(re.sub(r"(/web/\d+)(?:[a-z_]+)?/", r"\1id_/", loc["wayback"], count=1), dest, ext)
    elif k == "repo":
        raise Fail("committed file is missing from the checkout (git checkout -- it)")
    elif k == "store":
        cfg = (local.get("stores") or {}).get(loc["store"])
        if not cfg:
            raise Fail(f"store alias '{loc['store']}' not defined in .sources.local.json")
        resolve_store(cfg, loc.get("_sha"), ext, dest)
    elif k == "zotero":
        resolve_zotero(loc, (local.get("zotero") or {}).get(loc["zotero"]), dest)
    elif k == "folder":
        base = (local.get("folders") or {}).get(loc["folder"])
        if not base:
            raise Fail(f"folder alias '{loc['folder']}' not defined in .sources.local.json")
        src = Path(base) / loc["path"]
        if not is_within(src.resolve(), Path(base).resolve()):
            raise Fail(f"path escapes folder alias '{loc['folder']}'")
        if not src.is_file():
            raise Fail(f"not found in folder alias '{loc['folder']}'")
        shutil.copyfile(src, dest)
    elif k == "manual":
        raise Fail(f"manual: {loc['manual']}")
    else:
        raise Fail(f"unknown locator kind '{k}'")


def store_key(sha, ext):
    return f"{sha[:2]}/{sha}{ext}"


def resolve_store(cfg, sha, ext, dest):
    if not sha or not SHA_RE.match(sha):
        raise Fail("store locator without a valid hash")
    if cfg.get("path"):
        src = Path(cfg["path"]) / store_key(sha, ext)
        if not src.is_file():
            raise Fail("not in store")
        shutil.copyfile(src, dest)
    elif cfg.get("rclone"):
        r = subprocess.run(["rclone", "copyto", f"{cfg['rclone'].rstrip('/')}/{store_key(sha, ext)}", str(dest)],
                           capture_output=True, text=True)
        if r.returncode:
            raise Fail(f"rclone: {r.stderr.strip()[:200]}")
    else:
        raise Fail("store alias needs 'path' or 'rclone'")


def resolve_zotero(loc, cfg, dest):
    if not cfg:
        raise Fail(f"zotero alias '{loc['zotero']}' not defined in .sources.local.json")
    att = loc["attachment"]
    library = cfg.get("library", "users/0")
    local_lib = "users/0" if library.startswith("users/") else library
    errors = []
    # 1. Zotero desktop local API (Zotero 7+, "Allow other applications ..." enabled).
    try:
        req = urllib.request.Request(f"{ZOTERO_LOCAL}/{local_lib}/items/{att}/file/view/url",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=5) as r:
            file_url = r.read().decode().strip()
        src = Path(urllib.request.url2pathname(urllib.parse.urlparse(file_url).path))
        if src.is_file():
            shutil.copyfile(src, dest)
            return
        errors.append("local API path not found")
    except (urllib.error.URLError, OSError, ValueError) as e:
        errors.append(f"local API: {getattr(e, 'reason', e)}")
    # 2. Zotero data directory: storage/<attachmentKey>/<file>.
    if cfg.get("data_dir"):
        folder = Path(cfg["data_dir"]) / "storage" / att
        files = [p for p in folder.glob("*") if p.is_file() and not p.name.startswith(".")] if folder.is_dir() else []
        if files:
            ext = Path(loc.get("_file", "")).suffix.lower()
            files.sort(key=lambda p: (p.suffix.lower() != ext, p.name))
            shutil.copyfile(files[0], dest)
            return
        errors.append("not in data_dir storage")
    # 3. Zotero Web API (synced file storage, e.g. a shared group library).
    if cfg.get("api_key") and not library.endswith("/0"):
        try:
            http_get(f"{ZOTERO_WEB}/{library}/items/{att}/file", dest,
                     {"Zotero-API-Key": cfg["api_key"], "Zotero-API-Version": "3"})
            return
        except (urllib.error.URLError, OSError) as e:
            errors.append(f"web API: {getattr(e, 'reason', e)}")
    raise Fail("; ".join(errors) or "no Zotero route configured")


def try_locator(w, entry, version, loc, local, tmp):
    loc = {**loc, "_sha": version["sha256"], "_file": version.get("file") or entry["file"]}
    ext = Path(loc["_file"]).suffix
    resolve(w, loc, tmp, ext, local)
    if not plausible(tmp, ext):
        raise Fail(f"downloaded content is not a {ext or 'valid'} file")
    return sha256_file(tmp)


# ---------------------------------------------------------------- commands

def file_state(w, sid):
    """('ok vN' | 'unverified' | 'missing', path, sha). 'unverified' = a raw file matching no recorded version."""
    entry = w.sources[sid]
    path = w.raw_path(entry["file"])
    present = [w.raw_path(v["file"]) for v in entry["versions"] if v.get("file")] + [path]
    for p in present:
        if p.is_file():
            h = sha256_file(p)
            v = known_hashes(entry).get(h)
            return (f"ok {v['id']}" if v else "unverified"), p, h
    return "missing", path, None


def pending(w, sid, cands=None):
    """The staged candidate awaiting approval for <sid>, if its file is still there."""
    c = (w.candidates() if cands is None else cands).get(sid)
    if c and (w.staging / c["file"]).is_file():
        return c
    return None


def cmd_status(w, a):
    pages = w.source_pages()
    rows = []
    for sid in a.ids or sorted(w.sources):
        entry = w.entry(sid)
        state, path, _ = file_state(w, sid)
        locs = [l for v in entry["versions"] for l in v.get("locators", [])]
        avail = ("unobtainable" if not locs else "committed" if all("repo" in l for l in locs)
                 else "public" if has_public(entry) else "private-only")
        if pending(w, sid):
            state += " +candidate"
        rows.append({"id": sid, "file": entry["file"], "state": state,
                     "pinned": w.pinned_version(sid, pages), "versions": [v["id"] for v in entry["versions"]],
                     "availability": avail})
    if a.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['id']:32} {r['state']:12} pinned={r['pinned'] or '-':4} {r['availability']:13} {r['file']}")
        print(f"\n{len(rows)} source(s)")
    return 1 if any(r["state"] == "missing" or "candidate" in r["state"] or r["state"] == "unverified"
                    for r in rows) else 0


def candidate_report(w, sid, path, sha, loc):
    entry = w.sources[sid]
    latest = entry["versions"][-1]
    pages = pdf_pages(path)
    return {"id": sid, "file": str(path.relative_to(w.root).as_posix()), "locator": describe(loc),
            "known": [{"version": v["id"], "sha256": v["sha256"][:12], "size": v.get("size"),
                       "pages": v.get("pages")} for v in entry["versions"]],
            "new": {"sha256": sha[:12], "size": path.stat().st_size, "pages": pages},
            "size_change": (path.stat().st_size - latest["size"]) if latest.get("size") else None,
            "page_change": (pages - latest["pages"]) if pages and latest.get("pages") else None,
            "cited_by": w.citing_pages(sid)}


def cmd_fetch(w, a):
    local, cands, pages = w.local(), w.candidates(), w.source_pages()
    w.raw.mkdir(parents=True, exist_ok=True)  # git doesn't keep empty folders: a fresh clone may have no raw/
    ids = a.ids or sorted(w.sources)
    results = []
    for sid in ids:
        entry = w.entry(sid)
        state, path, h = file_state(w, sid)
        if not a.force and state != "missing":
            if state.startswith("ok"):
                results.append({"id": sid, "result": "present", "state": state})
            else:
                results.append({"id": sid, "result": "unverified-local", "state": state,
                                "detail": f"{path.name} matches no recorded version; approve it with "
                                          f"'approve {sid} --file <path>' or delete it and fetch again"})
            continue
        c = pending(w, sid, cands)
        if c and not a.force:
            results.append({"id": sid, "result": "candidate-pending",
                            "candidate": candidate_report(w, sid, w.staging / c["file"], c["sha256"],
                                                          c.get("locator", {}))})
            continue
        pinned = w.pinned_version(sid, pages)
        target = next((v for v in entry["versions"] if v["id"] == pinned), entry["versions"][-1])
        # Try the pinned version's locators first, then the others newest-first.
        order = sorted(entry["versions"], key=lambda v: (v is not target, -entry["versions"].index(v)))
        known, attempts, cand, other, done = known_hashes(entry), [], None, None, None

        def keep(tmp, kv, loc):
            dest = w.file_for(sid, kv)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, dest)
            w.log(id=sid, version=kv["id"], locator=describe(loc), result="ok")
            return {"id": sid, "result": "fetched", "version": kv["id"], "locator": describe(loc),
                    "pinned": pinned}

        for v in order:
            for loc in v.get("locators", []):
                fd, tmp = tempfile.mkstemp(prefix=f".{sid}.", suffix=".part", dir=w.raw)
                os.close(fd)
                tmp = Path(tmp)
                try:
                    got = try_locator(w, entry, v, loc, local, tmp)
                except (Fail, urllib.error.URLError, OSError, ValueError) as e:
                    msg = str(getattr(e, "reason", e))
                    attempts.append(f"{describe(loc)} → {msg}")
                    w.log(id=sid, version=v["id"], locator=describe(loc), result="fail", detail=msg)
                    tmp.unlink(missing_ok=True)
                    continue
                if got == target["sha256"]:
                    done = keep(tmp, target, loc)
                    break
                if got in known and other is None:
                    other = (tmp, known[got], loc)  # a recorded version, but not the pinned one: keep looking
                    attempts.append(f"{describe(loc)} → recorded version {known[got]['id']}, not the pinned one")
                    continue
                if got not in known:
                    w.log(id=sid, version=v["id"], locator=describe(loc), result="hash-mismatch", sha256=got)
                    attempts.append(f"{describe(loc)} → different bytes ({got[:12]})")
                    if cand is None:
                        cand = (tmp, got, loc, v)
                        continue
                tmp.unlink(missing_ok=True)
            if done:
                break
        if not done and other and not state.startswith("ok"):
            done = keep(*other)  # nothing verified locally: a recorded (non-pinned) version beats nothing
            other = None
        for held in (cand, other) if done else (other,):
            if held:
                held[0].unlink(missing_ok=True)
        if done:
            results.append(done)
        elif cand:
            # Stage outside raw/: a verified local file (forced fetch) is never replaced by unapproved bytes.
            tmp, got, loc, v = cand
            staged = w.staged_path(sid, v.get("file") or entry["file"])
            os.replace(tmp, staged)
            cands[sid] = {"sha256": got, "locator": loc, "file": staged.name}
            results.append({"id": sid, "result": "candidate", "attempts": attempts, "kept_local": state,
                            "candidate": candidate_report(w, sid, staged, got, loc)})
        else:
            manual = [l["manual"] for v in entry["versions"] for l in v.get("locators", []) if "manual" in l]
            results.append({"id": sid, "result": "present" if state.startswith("ok") else "failed",
                            "state": state, "attempts": attempts, "manual": manual,
                            "note": entry.get("note") or next((v.get("note") for v in entry["versions"]
                                                               if v.get("note")), None)})
    w.save_candidates(cands)
    if a.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            line = f"{r['id']:32} {r['result']}"
            if r.get("version"):
                line += f" {r['version']} via {r['locator']}"
            print(line)
            if r.get("detail"):
                print(f"    {r['detail']}")
            for t in r.get("attempts", []) if r["result"] != "fetched" else []:
                print(f"    tried {t}")
            for m in r.get("manual", []):
                print(f"    manual: {m}")
            if r.get("candidate"):
                c = r["candidate"]
                print(f"    candidate from {c['locator']} staged at {c['file']}: sha {c['new']['sha256']}, "
                      f"size {c['new']['size']}, pages {c['new']['pages']} "
                      f"(size change {c['size_change']}, page change {c['page_change']})")
                print(f"    known: {', '.join(k['version'] + '=' + k['sha256'] for k in c['known'])}; "
                      f"cited by: {', '.join(c['cited_by']) or 'none'}")
                print(f"    → approve: wiki_sources.py approve {r['id']} --relation mirror|alternate-format|revision"
                      f"   or reject: wiki_sources.py reject {r['id']}")
    return 1 if any(r["result"] in ("candidate", "candidate-pending", "failed", "unverified-local")
                    for r in results) else 0


def hint_fields(entry, a):
    for f in ("title", "year", "venue", "kind", "note"):
        val = getattr(a, f, None)
        if val is not None:
            entry[f] = int(val) if f == "year" and str(val).isdigit() else val
    if getattr(a, "author", None):
        entry["authors"] = a.author


def cmd_add(w, a):
    src = Path(a.file).resolve()
    if not src.is_file():
        raise SystemExit(f"error: no such file {a.file}")
    if not ID_RE.match(a.id):
        raise SystemExit(f"error: id '{a.id}' must match {ID_RE.pattern}")
    w.raw.mkdir(parents=True, exist_ok=True)
    if a.committed:
        try:
            rel = src.relative_to(w.raw.resolve()).as_posix()
        except ValueError:
            raise SystemExit("error: --committed files must already be inside llm-wiki/raw/")
        if rel.split("/")[0] not in COMMITTED_DIRS:
            raise SystemExit(f"error: committed raw files must live in raw/{' or raw/'.join(COMMITTED_DIRS)}/ "
                             f"(everything else in raw/ is gitignored); move it to raw/notes/ first")
        if git_ignored(w, src):
            raise SystemExit(f"error: git ignores {src.relative_to(w.root).as_posix()}, so it would never be "
                             "committed; fix llm-wiki/.gitignore or move the file")
        dest = w.raw_path(rel)
    else:
        rel = f"{a.id}{src.suffix.lower()}"
        dest = w.raw_path(rel)
    clash = [s for s, e in w.sources.items() if s != a.id and Path(e["file"]).name.lower() == Path(rel).name.lower()]
    if clash:
        raise SystemExit(f"error: file name {Path(rel).name} already used by '{clash[0]}'")
    sha = sha256_file(src)
    if a.id in w.sources:
        if sha in known_hashes(w.sources[a.id]):
            print(json.dumps({"id": a.id, "result": "already-registered"}))
            return 0
        raise SystemExit(f"error: '{a.id}' exists with different content; use fetch/approve for new versions")
    if dest != src:
        if dest.exists() and sha256_file(dest) != sha:
            raise SystemExit(f"error: {dest.name} exists with different content")
        (shutil.move if a.move else shutil.copyfile)(src, dest)
    locs = [{"repo": True}] if a.committed else []
    locs += [parse_locator(l) for l in a.locator or []]
    version = {"id": "v1", "sha256": sha, "size": dest.stat().st_size, "added": date.today().isoformat(),
               "locators": locs}
    if pdf_pages(dest):
        version["pages"] = pdf_pages(dest)
    entry = {"file": rel, "versions": [version]}
    if a.committed:
        entry["kind"] = "session" if rel.startswith("sessions/") else "note"
        entry["kind"] = a.kind or entry["kind"]
    hint_fields(entry, a)
    w.sources[a.id] = entry
    w.save()
    out = {"id": a.id, "result": "added", "file": f"llm-wiki/raw/{rel}", "sha256": sha,
           "public_locator": has_public(entry), "link": f"[[{Path(rel).name}]]", "raw_version": "v1"}
    print(json.dumps(out, indent=2))
    return 0


def cmd_locate(w, a):
    entry = w.entry(a.id)
    v = next((v for v in entry["versions"] if v["id"] == a.version), None) if a.version else entry["versions"][-1]
    if v is None:
        raise SystemExit(f"error: '{a.id}' has no version {a.version}")
    if a.unobtainable:
        if not a.note:
            raise SystemExit("error: --unobtainable needs --note explaining why")
        v["locators"] = [l for l in v["locators"] if kind(l) == "repo"]
    for text in a.locator or []:
        loc = parse_locator(text)
        if loc not in v["locators"]:
            v["locators"].append(loc)
    hint_fields(entry, a)
    w.save()
    print(json.dumps({"id": a.id, "version": v["id"], "locators": [describe(l) for l in sort_locators(v["locators"])],
                      "public_locator": has_public(entry)}, indent=2))
    return 0


def cmd_approve(w, a):
    """Record a new version: the staged candidate (re-hashed: it must be the bytes that were reviewed),
    or a file given with --file. The candidate's bytes go into raw/ only if no verified file is there."""
    entry = w.entry(a.id)
    cands = w.candidates()
    cand = None
    if a.file:
        path = Path(a.file).resolve()
        if not path.is_file():
            raise SystemExit(f"error: no file at {path}")
        sha = sha256_file(path)
    else:
        cand = pending(w, a.id, cands)
        if not cand:
            raise SystemExit(f"error: '{a.id}' has no staged candidate (run fetch, or pass --file)")
        path = w.staging / cand["file"]
        sha = sha256_file(path)
        if sha != cand["sha256"]:
            raise SystemExit(f"error: the staged candidate changed since it was fetched "
                             f"(expected {cand['sha256'][:12]}, found {sha[:12]}); reject it and fetch again")
    if sha in known_hashes(entry):
        raise SystemExit(f"error: that file is already version {known_hashes(entry)[sha]['id']}")
    locs = [parse_locator(l) for l in a.locator or []]
    if cand and cand.get("locator") and cand["locator"] not in locs:
        locs.append(cand["locator"])
    n = 1 + max(int(m.group(1)) for v in entry["versions"] if (m := re.match(r"v(\d+)$", v["id"])))
    version = {"id": f"v{n}", "sha256": sha, "size": path.stat().st_size, "added": date.today().isoformat(),
               "approved": date.today().isoformat(), "relation": a.relation, "locators": locs}
    if a.note:
        version["note"] = a.note
    if pdf_pages(path):
        version["pages"] = pdf_pages(path)
    if path.suffix.lower() != Path(entry["file"]).suffix.lower():
        version["file"] = f"{a.id}{path.suffix.lower()}"
    state, local_path, _ = file_state(w, a.id)
    dest = w.file_for(a.id, version)
    if (not state.startswith("ok") and path.resolve() != dest.resolve()
            and local_path.is_file() and local_path.resolve() == dest.resolve()):
        raise SystemExit(f"error: {dest.name} holds unverified bytes; approve that file with --file or delete it")
    entry["versions"].append(version)
    w.save()
    installed = False
    if state.startswith("ok"):
        kept = state.split()[1]  # keep the verified local file; the new version is recorded and fetchable
    elif path.resolve() == dest.resolve():
        kept, installed = version["id"], True
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
        kept, installed = version["id"], True
    if cand:
        (w.staging / cand["file"]).unlink(missing_ok=True)
        cands.pop(a.id, None)
        w.save_candidates(cands)
    print(json.dumps({"id": a.id, "approved": version["id"], "relation": a.relation,
                      "locators": [describe(l) for l in locs], "local_file": kept, "installed": installed,
                      "pages_to_review": w.citing_pages(a.id) if a.relation != "mirror" else []}, indent=2))
    return 0


def cmd_reject(w, a):
    """Discard the staged candidate. The file in raw/ is never touched."""
    w.entry(a.id)
    cands = w.candidates()
    cand = pending(w, a.id, cands)
    if not cand:
        raise SystemExit(f"error: '{a.id}' has no staged candidate")
    (w.staging / cand["file"]).unlink()
    cands.pop(a.id, None)
    w.save_candidates(cands)
    w.log(id=a.id, result="rejected", sha256=cand["sha256"])
    print(json.dumps({"id": a.id, "rejected": cand["sha256"][:12]}))
    return 0


def cmd_push(w, a):
    local = w.local()
    alias = a.store or local.get("default_store")
    if not alias:
        raise SystemExit("error: no --store given and no default_store in .sources.local.json")
    cfg = (local.get("stores") or {}).get(alias)
    if not cfg:
        raise SystemExit(f"error: store alias '{alias}' not defined in .sources.local.json")
    mode = "all" if a.all else local.get("push", "private")
    ids = a.ids or [s for s, e in sorted(w.sources.items())
                    if not any("repo" in l for v in e["versions"] for l in v["locators"])
                    and (mode == "all" or not has_public(e))]
    out = []
    for sid in ids:
        entry = w.entry(sid)
        state, path, sha = file_state(w, sid)
        if not state.startswith("ok"):
            out.append({"id": sid, "result": f"skipped ({state})"})
            continue
        v = known_hashes(entry)[sha]
        key = store_key(sha, path.suffix.lower())
        if cfg.get("path"):
            dest = Path(cfg["path"]) / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copyfile(path, dest)
        elif cfg.get("rclone"):
            r = subprocess.run(["rclone", "copyto", str(path), f"{cfg['rclone'].rstrip('/')}/{key}"],
                               capture_output=True, text=True)
            if r.returncode:
                out.append({"id": sid, "result": f"failed: {r.stderr.strip()[:200]}"})
                continue
        if {"store": alias} not in v["locators"]:
            v["locators"].append({"store": alias})
        out.append({"id": sid, "result": "pushed", "version": v["id"]})
    w.save()
    print(json.dumps(out, indent=2))
    return 1 if any(o["result"].startswith("failed") for o in out) else 0


def cmd_wayback(w, a):
    entry = w.entry(a.id)
    v = entry["versions"][-1]
    added = []
    for loc in [l for l in v["locators"] if "url" in l]:
        q = urllib.parse.urlencode({"url": loc["url"], "timestamp": v.get("added", "").replace("-", "")})
        fd, tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            http_get(f"https://archive.org/wayback/available?{q}", tmp, timeout=30)
            snap = json.loads(Path(tmp).read_text(encoding="utf-8")).get("archived_snapshots", {}).get("closest")
        finally:
            os.unlink(tmp)
        if snap and snap.get("available"):
            new = {"wayback": snap["url"].replace("http://", "https://", 1)}
            if new not in v["locators"]:
                v["locators"].append(new)
                added.append(new["wayback"])
    w.save()
    print(json.dumps({"id": a.id, "added": added,
                      "note": None if added else "no snapshot found; save one at https://web.archive.org/save"}))
    return 0 if added else 1


def cmd_check_public(w, a):
    """Download the public copy and compare it; a differing copy is staged like a fetch candidate."""
    entry = w.entry(a.id)
    local, cands = w.local(), w.candidates()
    w.staging.mkdir(parents=True, exist_ok=True)
    known = known_hashes(entry)
    tried = []
    for v in reversed(entry["versions"]):
        for loc in [l for l in v["locators"] if kind(l) in PUBLIC]:
            fd, tmp = tempfile.mkstemp(prefix=f".{a.id}.", suffix=".part", dir=w.staging)
            os.close(fd)
            tmp = Path(tmp)
            try:
                sha = try_locator(w, entry, v, loc, local, tmp)
            except (Fail, urllib.error.URLError, OSError, ValueError) as e:
                tried.append(f"{describe(loc)} → {getattr(e, 'reason', e)}")
                tmp.unlink(missing_ok=True)
                continue
            if sha in known:
                tmp.unlink()
                print(json.dumps({"id": a.id, "result": "identical", "version": known[sha]["id"],
                                  "locator": describe(loc)}))
                return 0
            staged = w.staged_path(a.id, v.get("file") or entry["file"])
            os.replace(tmp, staged)
            cands[a.id] = {"sha256": sha, "locator": loc, "file": staged.name}
            w.save_candidates(cands)
            rep = candidate_report(w, a.id, staged, sha, loc)
            rep["result"] = "differs"
            rep["approve"] = f"wiki_sources.py approve {a.id} --relation mirror|alternate-format|revision"
            rep["reject"] = f"wiki_sources.py reject {a.id}"
            print(json.dumps(rep, indent=2))
            return 1
    print(json.dumps({"id": a.id, "result": "no public copy", "tried": tried}, indent=2))
    return 1


# ---------------------------------------------------------------- migrate

GITIGNORE_LINES = ["raw/*", "!raw/sessions/", "!raw/notes/", "!raw/assets/", ".candidates/", ".sources.local.json", ".fetch-log.jsonl",
                   ".candidates.json", ".check-public/", ".migrate-removed-paths.txt", "scripts/"]
# Committed raw files are hashed, so git must never rewrite their line endings.
GITATTRIBUTES_LINE = "raw/** -text"


def slug_id(stem):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")
    return s or "source"


def set_raw_version(page, version):
    text = page.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return False
    end = text.find("\n---", 3)
    block = text[:end]
    if re.search(r"^raw_version:", block, re.M):
        return False
    m = re.search(r"^raw:.*$", block, re.M)
    if not m:
        return False
    page.write_text(text[:m.end()] + f"\nraw_version: {version}" + text[m.end():], encoding="utf-8")
    return True


def git(w, *args):
    try:
        return subprocess.run(["git", "-C", str(w.root), *args], capture_output=True, text=True)
    except FileNotFoundError:
        return None


def git_ignored(w, path):
    """True when git would ignore <path> (False when git or a repo is unavailable)."""
    r = git(w, "check-ignore", "-q", "--no-index", str(path))
    return r is not None and r.returncode == 0


def cmd_migrate(w, a):
    """Plan (default) or apply the conversion of committed raw files to manifest entries.

    Safety: no destination may be the current path of any other raw file (compared case-insensitively),
    every source is hashed before anything moves, and wikilinks are rewritten in one pass from the
    original names, so renames can neither overwrite a file nor chain into each other."""
    if not w.raw.is_dir():
        raise SystemExit("error: no llm-wiki/raw/ folder")
    raw = w.raw.resolve()
    in_manifest = {w.raw_path(e["file"]).resolve() for e in w.sources.values()}
    id_map = json.loads(Path(a.map).read_text(encoding="utf-8")) if a.map else {}
    files = sorted(x for x in w.raw.rglob("*") if x.is_file() and not x.name.endswith((".part", ".tmp")))
    occupied = {x.resolve().relative_to(raw).as_posix().lower() for x in files}
    occupied |= {Path(e["file"]).as_posix().lower() for e in w.sources.values()}
    names = {Path(e["file"]).name.lower() for e in w.sources.values()}  # bare names must stay unique too
    plan = []
    for p in files:
        rel = p.relative_to(w.raw)
        if rel.parts[0] == "assets" or p.resolve() in in_manifest:
            continue
        spec = id_map.get(rel.as_posix()) or id_map.get(p.name) or {}
        spec = {"id": spec} if isinstance(spec, str) else spec
        committed = rel.parts[0] in COMMITTED_DIRS or bool(spec.get("committed"))
        sid = spec.get("id") or slug_id(p.stem)
        if not ID_RE.match(sid):
            raise SystemExit(f"error: id '{sid}' for {rel.as_posix()} must match {ID_RE.pattern}")
        own = rel.as_posix().lower()

        def target(i):
            if rel.parts[0] in COMMITTED_DIRS:
                return rel.as_posix()  # already in a committed folder: keep its name
            return f"notes/{i}{p.suffix.lower()}" if committed else f"{i}{p.suffix.lower()}"

        base, n = sid, 2
        while (sid in w.sources or any(x["id"] == sid for x in plan)
               or (target(sid).lower() != own and (target(sid).lower() in occupied
                                                    or Path(target(sid)).name.lower() in names))):
            sid, n = f"{base}-{n}", n + 1
        new_rel = target(sid)
        occupied.add(new_rel.lower())
        names.add(Path(new_rel).name.lower())
        plan.append({"id": sid, "old": rel.as_posix(), "new": new_rel, "committed": committed,
                     "renamed": new_rel != rel.as_posix(),
                     # text at the raw/ root may be a pasted note (commit it) or a saved web page (fetch it)
                     "review": (not committed and p.suffix.lower() in (".md", ".txt") and len(rel.parts) == 1)})
    if not a.apply:
        print(json.dumps({"plan": plan, "note": "re-run with --apply to perform it. Items with review: true are "
                          "text files: map them to {\"id\": …, \"committed\": true} if they are notes you wrote."},
                         indent=2))
        return 0
    # Preflight: destinations are distinct and free (or the file's own path).
    dests = [x["new"].lower() for x in plan]
    if len(set(dests)) != len(dests):
        raise SystemExit("error: migrate plan has duplicate destinations; nothing was changed")
    for x in plan:
        d = w.raw_path(x["new"])
        if x["renamed"] and d.exists() and d.resolve() != (w.raw / x["old"]).resolve():
            raise SystemExit(f"error: destination {x['new']} already exists; nothing was changed")
    pages = w.source_pages()
    for x in plan:  # hash before anything moves
        src = w.raw / x["old"]
        x["sha256"], x["size"], x["pages"] = sha256_file(src), src.stat().st_size, pdf_pages(src)
    for x in plan:
        if x["renamed"]:
            dest = w.raw_path(x["new"])
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(w.raw / x["old"], dest)
            if sha256_file(dest) != x["sha256"]:
                raise SystemExit(f"error: {x['new']} changed while moving; stop and check raw/")
    # One-pass link rewrite from the original names (no chained renames).
    renames = {Path(x["old"]).name: Path(x["new"]).name for x in plan
               if Path(x["old"]).name != Path(x["new"]).name}
    if renames and w.wiki.is_dir():
        pat = re.compile(r"(\[\[)(" + "|".join(re.escape(k) for k in sorted(renames, key=len, reverse=True))
                         + r")(?=[\]#|])")
        for page in sorted(w.wiki.rglob("*.md")):
            text = page.read_text(encoding="utf-8")
            new = pat.sub(lambda m: m.group(1) + renames[m.group(2)], text)
            if new != text:
                page.write_text(new, encoding="utf-8")
    untracked = []
    for x in plan:
        version = {"id": "v1", "sha256": x["sha256"], "size": x["size"], "added": date.today().isoformat(),
                   "locators": [{"repo": True}] if x["committed"] else []}
        if x["pages"]:
            version["pages"] = x["pages"]
        entry = {"file": x["new"], "versions": [version]}
        if x["committed"]:
            entry["kind"] = "session" if x["new"].startswith("sessions/") else "note"
        w.sources[x["id"]] = entry
        hit = pages.get(Path(x["old"]).name.lower())
        if hit:
            set_raw_version(hit[0], "v1")
        if x["renamed"] or not x["committed"]:
            untracked.append(f"llm-wiki/raw/{x['old']}")
    w.save()
    gi = w.home / ".gitignore"
    lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    missing = [l for l in GITIGNORE_LINES if l not in lines]
    if missing:
        gi.write_text("\n".join(lines + ["", "# llm-wiki+: raw sources are fetched, not committed"] + missing) + "\n",
                      encoding="utf-8")
    ga = w.home / ".gitattributes"
    ga_lines = ga.read_text(encoding="utf-8").splitlines() if ga.exists() else []
    if GITATTRIBUTES_LINE not in ga_lines:
        ga.write_text("\n".join(ga_lines + [GITATTRIBUTES_LINE]) + "\n", encoding="utf-8")
    removed = []
    for path in untracked:
        r = git(w, "rm", "--cached", "--quiet", "--ignore-unmatch", path)
        if r is not None and r.returncode == 0:
            removed.append(path)
    # The scripts are copied in by the skill, not versioned with the wiki: stop tracking any committed copies.
    r = git(w, "ls-files", "--", "llm-wiki/scripts")
    for path in (r.stdout.splitlines() if r is not None and r.returncode == 0 else []):
        r = git(w, "rm", "--cached", "--quiet", "--ignore-unmatch", path)
        if r is not None and r.returncode == 0:
            removed.append(path)
    external = [f"llm-wiki/raw/{x['old']}" for x in plan if not x["committed"]]
    hist = w.home / ".migrate-removed-paths.txt"
    if external:
        hist.write_text("\n".join(external) + "\n", encoding="utf-8")
    print(json.dumps({
        "migrated": len(plan), "renamed": [f"{x['old']} -> {x['new']}" for x in plan if x["renamed"]],
        "untracked_from_git": removed,
        "to_commit": [f"llm-wiki/raw/{x['new']}" for x in plan if x["committed"] and x["renamed"]],
        "needs_locators": [x["id"] for x in plan if not x["committed"]],
        "history": ("Old commits still contain these files. To purge them (rewrites history, breaks existing "
                    "clones): git filter-repo --invert-paths --paths-from-file "
                    f"{hist.relative_to(w.root).as_posix()}") if external else None}, indent=2))
    return 0


# ---------------------------------------------------------------- cli

def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="wiki_sources.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", help="repo root containing llm-wiki/")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    def hints(sp):
        sp.add_argument("--title")
        sp.add_argument("--author", action="append", help="repeat for each author")
        sp.add_argument("--year")
        sp.add_argument("--venue")
        sp.add_argument("--kind", help="article, book, report, web, session, note, other")
        sp.add_argument("--note")

    s = sub.add_parser("status"); s.add_argument("ids", nargs="*")
    s = sub.add_parser("fetch"); s.add_argument("ids", nargs="*"); s.add_argument("--force", action="store_true")
    s = sub.add_parser("add"); s.add_argument("file"); s.add_argument("--id", required=True)
    s.add_argument("--locator", action="append"); s.add_argument("--committed", action="store_true")
    s.add_argument("--move", action="store_true"); hints(s)
    s = sub.add_parser("locate"); s.add_argument("id"); s.add_argument("--version")
    s.add_argument("--locator", action="append"); s.add_argument("--unobtainable", action="store_true"); hints(s)
    s = sub.add_parser("approve"); s.add_argument("id"); s.add_argument("--relation", required=True, choices=RELATIONS)
    s.add_argument("--note"); s.add_argument("--file"); s.add_argument("--locator", action="append")
    s = sub.add_parser("reject"); s.add_argument("id")
    s = sub.add_parser("push"); s.add_argument("ids", nargs="*"); s.add_argument("--store")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("wayback"); s.add_argument("id")
    s = sub.add_parser("check-public"); s.add_argument("id")
    s = sub.add_parser("migrate"); s.add_argument("--apply", action="store_true")
    s.add_argument("--map", help='JSON file mapping raw file name (or raw/-relative path) to an id, or to '
                                 '{"id": ..., "committed": true} for notes you wrote (moved to raw/notes/)')

    a = p.parse_args(argv)
    w = Wiki(find_root(a.root))
    if a.cmd not in ("migrate", "add") and not w.manifest_path.exists():
        raise SystemExit(f"error: {w.manifest_path} not found (run migrate, or init the wiki with llm-wiki+)")
    return {"status": cmd_status, "fetch": cmd_fetch, "add": cmd_add, "locate": cmd_locate,
            "approve": cmd_approve, "reject": cmd_reject, "push": cmd_push, "wayback": cmd_wayback,
            "check-public": cmd_check_public, "migrate": cmd_migrate}[a.cmd](w, a)


if __name__ == "__main__":
    sys.exit(main())
