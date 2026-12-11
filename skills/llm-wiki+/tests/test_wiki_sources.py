#!/usr/bin/env python3
"""Regression tests for llm-wiki+ scripts. Standard library only.

Run: python skills/llm-wiki+/tests/test_wiki_sources.py   (or python -m unittest discover -s tests)

Each test builds a throwaway git repo with an llm-wiki/ folder, runs the scripts as a fork
would (subprocess), and serves "public" files from a local HTTP server.
"""
import functools
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL / "scripts"
TEMPLATE = SKILL / "templates" / "llm-wiki"
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "NO_PROXY": "*",
       "no_proxy": "*", "PYTHONIOENCODING": "utf-8"}
for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    ENV.pop(k, None)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pdf(body, pages=1):
    return f"%PDF-1.4\n1 0 obj << /Type /Pages /Count {pages} >> endobj\n{body}\n%%EOF\n".encode()


class Server:
    """Local HTTP server standing in for arXiv/DOI/publisher URLs."""

    def __init__(self, folder):
        handler = functools.partial(QuietHandler, directory=str(folder))
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class WikiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="llmwikiplus-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.make_repo(self.tmp / "repo")

    # -- helpers
    def make_repo(self, root, manifest=True):
        home = root / "llm-wiki"
        (home / "scripts").mkdir(parents=True)
        (home / "wiki" / "sources").mkdir(parents=True)
        for f in SCRIPTS.glob("*.py"):
            shutil.copy(f, home / "scripts" / f.name)
        for f in (".gitignore", ".gitattributes", "wiki-models.json"):
            shutil.copy(TEMPLATE / f, home / f)
        if manifest:
            shutil.copy(TEMPLATE / "sources.json", home / "sources.json")
        self.git(root, "init", "-q", ".", cwd_create=True)
        return root

    def install_scripts(self, root):
        """What the skill does in a clone: scripts are gitignored, so a clone starts without them."""
        self.assertFalse((root / "llm-wiki" / "scripts" / "wiki_fetch.py").exists(), "scripts reached the clone")
        (root / "llm-wiki" / "scripts").mkdir(parents=True, exist_ok=True)
        for f in SCRIPTS.glob("*.py"):
            shutil.copy(f, root / "llm-wiki" / "scripts" / f.name)

    def tracked_scripts(self, root=None):
        return self.git(root or self.root, "ls-files", "llm-wiki/scripts").stdout.split()

    def git(self, root, *args, cwd_create=False, check=True):
        root.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=ENV)
        if check and r.returncode:
            raise AssertionError(f"git {args} failed: {r.stderr}")
        return r

    def run_script(self, root, script, *args):
        return subprocess.run([sys.executable, str(root / "llm-wiki" / "scripts" / script), *args],
                              cwd=root, capture_output=True, text=True, env=ENV)

    def ws(self, *args, root=None, ok=True):
        r = self.run_script(root or self.root, "wiki_sources.py", *args)
        if ok is True and r.returncode:
            raise AssertionError(f"wiki_sources {args} exit {r.returncode}\n{r.stdout}\n{r.stderr}")
        return r

    def manifest(self, root=None):
        return json.loads(((root or self.root) / "llm-wiki" / "sources.json").read_text(encoding="utf-8"))

    def write_manifest(self, data, root=None):
        ((root or self.root) / "llm-wiki" / "sources.json").write_text(json.dumps(data, indent=2), encoding="utf-8")

    def raw(self, rel, root=None):
        return (root or self.root) / "llm-wiki" / "raw" / rel

    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def source_page(self, stem, raw_name, root=None):
        page = (root or self.root) / "llm-wiki" / "wiki" / "sources" / f"{stem}.md"
        page.write_text(f'---\ntype: source\ntitle: {stem}\ntags: [wiki/source]\nraw: "[[{raw_name}]]"\n'
                        f"updated: 2026-01-01\n---\nClaim [[{raw_name}#page=2|p. 2]].\n", encoding="utf-8")
        return page

    def raw_link(self, page):
        text = page.read_text(encoding="utf-8")
        return text.split('raw: "[[', 1)[1].split("]]", 1)[0]

    def local_config(self, data, root=None):
        ((root or self.root) / "llm-wiki" / ".sources.local.json").write_text(json.dumps(data), encoding="utf-8")


class MigrateTests(WikiTest):
    """Finding 1: migrate must never overwrite a source before processing it."""

    def commit_raw(self, files):
        for name, data in files.items():
            self.put(self.raw(name), data)
        self.git(self.root, "add", "-A", "-f")
        self.git(self.root, "commit", "-qm", "wiki with committed raw files")

    def assert_contents_preserved(self, page_to_bytes):
        for page, data in page_to_bytes.items():
            name = self.raw_link(page)
            self.assertTrue(self.raw(name).is_file(), f"{page.name} links to missing {name}")
            self.assertEqual(self.raw(name).read_bytes(), data, f"{page.name} now points at other bytes")
            self.assertIn(f"[[{name}#page=2", page.read_text(encoding="utf-8"))
        recorded = {v["sha256"] for e in self.manifest()["sources"].values() for v in e["versions"]}
        self.assertEqual(recorded, {sha(d) for d in page_to_bytes.values()})

    def test_generated_destination_equal_to_another_files_path(self):
        a, b = pdf("AAA"), pdf("BBB")
        self.commit_raw({"a b.pdf": a, "a-b.pdf": b})  # "a b" slugs to "a-b", which is b's path
        pa, pb = self.source_page("pa", "a b.pdf"), self.source_page("pb", "a-b.pdf")
        self.ws("migrate", "--apply")
        self.assert_contents_preserved({pa: a, pb: b})

    def test_mapped_chain_and_case_insensitive_collision(self):
        files = {"a.pdf": pdf("A"), "b.pdf": pdf("B"), "Q.pdf": pdf("Q"), "R.pdf": pdf("R")}
        self.commit_raw(files)
        pages = {self.source_page(f"p{n[0].lower()}", n): d for n, d in files.items()}
        mapping = self.tmp / "map.json"
        # a -> b and b -> c chain; Q -> r collides case-insensitively with R.pdf's own path
        mapping.write_text(json.dumps({"a.pdf": "b", "b.pdf": "c", "Q.pdf": "r"}), encoding="utf-8")
        self.ws("migrate", "--apply", "--map", str(mapping))
        self.assert_contents_preserved(pages)
        self.assertEqual(self.raw("R.pdf").read_bytes(), files["R.pdf"])

    def test_text_at_raw_root_is_flagged_and_can_be_kept_as_note(self):
        note = b"# my pasted note\n"
        self.commit_raw({"2026-01-01-pasted.md": note})
        page = self.source_page("pasted", "2026-01-01-pasted.md")
        plan = json.loads(self.ws("migrate").stdout)["plan"]
        self.assertTrue(plan[0]["review"])
        mapping = self.tmp / "map.json"
        mapping.write_text(json.dumps({"2026-01-01-pasted.md": {"id": "2026-01-01-pasted", "committed": True}}))
        self.ws("migrate", "--apply", "--map", str(mapping))
        self.assertEqual(self.raw("notes/2026-01-01-pasted.md").read_bytes(), note)
        self.assertEqual(self.raw_link(page), "2026-01-01-pasted.md")
        self.assertEqual(self.git(self.root, "check-ignore", "-q", "llm-wiki/raw/notes/2026-01-01-pasted.md",
                                  check=False).returncode, 1, "note must not be gitignored")


class FetchTests(WikiTest):
    def register(self, sid, data, locators, ext=".pdf"):
        src = self.tmp / f"in-{sid}{ext}"
        src.write_bytes(data)
        args = ["add", str(src), "--id", sid]
        for loc in locators:
            args += ["--locator", json.dumps(loc)]
        self.ws(*args)
        self.source_page(sid, f"{sid}{ext}")

    def test_forced_fetch_never_replaces_verified_copy(self):
        """Finding 2: a candidate is staged outside raw/; reject keeps the verified file."""
        share = self.tmp / "share"
        v1, changed = pdf("original"), pdf("changed upstream", pages=2)
        self.put(share / "paper.pdf", v1)
        self.local_config({"folders": {"share": str(share)}})
        self.register("paper", v1, [{"folder": "share", "path": "paper.pdf"}])
        self.put(share / "paper.pdf", changed)

        r = json.loads(self.ws("--json", "fetch", "--force", "paper", ok=False).stdout)[0]
        self.assertEqual(r["result"], "candidate")
        self.assertEqual(self.raw("paper.pdf").read_bytes(), v1, "verified copy was replaced")
        self.ws("reject", "paper")
        self.assertEqual(self.raw("paper.pdf").read_bytes(), v1, "reject deleted the verified copy")

        # Approve re-checks the staged bytes: tampering after review is refused.
        self.ws("fetch", "--force", "paper", ok=False)
        staged = self.root / "llm-wiki" / ".candidates" / "paper.pdf"
        staged.write_bytes(pdf("tampered"))
        r = self.ws("approve", "paper", "--relation", "revision", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("changed since it was fetched", r.stderr)
        self.assertEqual(len(self.manifest()["sources"]["paper"]["versions"]), 1)
        self.ws("reject", "paper")

        # Approving a genuine candidate records it and still keeps the verified local file.
        self.ws("fetch", "--force", "paper", ok=False)
        out = json.loads(self.ws("approve", "paper", "--relation", "revision").stdout)
        self.assertEqual(out["approved"], "v2")
        self.assertEqual(out["local_file"], "v1")
        self.assertEqual(self.raw("paper.pdf").read_bytes(), v1)
        self.assertEqual(self.manifest()["sources"]["paper"]["versions"][1]["sha256"], sha(changed))
        self.assertFalse(staged.exists())

    def test_candidate_for_missing_file_is_installed_only_on_approval(self):
        share = self.tmp / "share"
        v1, changed = pdf("original"), pdf("revised")
        self.local_config({"folders": {"share": str(share)}})
        self.put(share / "paper.pdf", v1)
        self.register("paper", v1, [{"folder": "share", "path": "paper.pdf"}])
        self.raw("paper.pdf").unlink()
        self.put(share / "paper.pdf", changed)
        r = json.loads(self.ws("--json", "fetch", "paper", ok=False).stdout)[0]
        self.assertEqual(r["result"], "candidate")
        self.assertFalse(self.raw("paper.pdf").exists(), "unapproved bytes landed in raw/")
        self.ws("approve", "paper", "--relation", "revision")
        self.assertEqual(self.raw("paper.pdf").read_bytes(), changed)

    def test_fetch_in_clean_clone_without_raw_dir(self):
        """Finding 4: git drops empty folders, so a fork may have no raw/ at all."""
        public = self.tmp / "public"
        data = pdf("public paper")
        self.put(public / "p.pdf", data)
        server = Server(public)
        self.addCleanup(server.close)
        self.register("paper", data, [{"url": f"{server.url}/p.pdf"}])
        self.git(self.root, "add", "-A")
        self.git(self.root, "commit", "-qm", "wiki")
        fork = self.tmp / "fork"
        self.git(self.tmp, "clone", "-q", str(self.root), str(fork))
        self.assertFalse((fork / "llm-wiki" / "raw").exists(), "test needs a clone without raw/")
        self.install_scripts(fork)
        r = self.run_script(fork, "wiki_fetch.py")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((fork / "llm-wiki" / "raw" / "paper.pdf").read_bytes(), data)


class UnsafeManifestTests(WikiTest):
    """Finding 3: a fork's manifest must not make fetch read or write outside raw/."""

    def setUp(self):
        super().setUp()
        self.payload = b"attacker-controlled bytes"
        public = self.tmp / "public"
        self.put(public / "x", self.payload)
        self.server = Server(public)
        self.addCleanup(self.server.close)

    def entry(self, file="ok.txt", version_file=None, locator=None):
        v = {"id": "v1", "sha256": sha(self.payload), "locators": [locator or {"url": f"{self.server.url}/x"}]}
        if version_file:
            v["file"] = version_file
        return {"format": 1, "sources": {"evil": {"file": file, "versions": [v]}}}

    def assert_refused(self, manifest, escaped=None):
        self.write_manifest(manifest)
        for args in (["fetch"], ["status"], ["fetch", "--force", "evil"]):
            r = self.ws(*args, ok=False)
            self.assertNotEqual(r.returncode, 0, f"{args} accepted {manifest}")
            self.assertIn("safety checks", r.stderr)
        if escaped:
            self.assertFalse(escaped.exists(), f"fetch wrote outside raw/: {escaped}")
        lint = self.run_script(self.root, "wiki_lint.py", str(self.root), "--json")
        checks = {f["check"] for f in json.loads(lint.stdout)["findings"]}
        self.assertTrue(checks & {"manifest_unsafe", "manifest_schema", "manifest_privacy"}, checks)

    def test_parent_traversal(self):
        self.assert_refused(self.entry(file="../../escaped.txt"), self.root / "escaped.txt")

    def test_nested_traversal(self):
        self.assert_refused(self.entry(file="sub/../../escaped.txt"), self.root / "llm-wiki" / "escaped.txt")

    def test_absolute_and_drive_paths(self):
        target = self.tmp / "abs-escaped.txt"
        self.assert_refused(self.entry(file=target.as_posix()), target)
        self.assert_refused(self.entry(file="/tmp/escaped.txt"))
        self.assert_refused(self.entry(file="C:escaped.txt"))
        self.assert_refused(self.entry(file="..\\escaped.txt"))

    def test_version_file_override(self):
        self.assert_refused(self.entry(version_file="../escaped.txt"), self.root / "llm-wiki" / "escaped.txt")

    def test_unsafe_locators(self):
        self.assert_refused(self.entry(locator={"url": (self.tmp / "secret").as_uri()}))
        self.assert_refused(self.entry(locator={"folder": "share", "path": "../secret"}))
        self.assert_refused(self.entry(locator={"zotero": "personal", "attachment": "../../x"}))
        self.assert_refused(self.entry(locator={"store": "../store"}))

    def test_bad_id(self):
        m = self.entry()
        m["sources"]["../evil"] = m["sources"].pop("evil")
        self.write_manifest(m)
        r = self.ws("fetch", ok=False)
        self.assertIn("safety checks", r.stderr)

    def test_raw_symlink_outside_wiki(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        try:
            os.symlink(outside, self.root / "llm-wiki" / "raw", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not permitted here")
        self.write_manifest(self.entry())
        r = self.ws("fetch", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((outside / "ok.txt").exists())

    def test_safe_manifest_still_fetches(self):
        self.write_manifest(self.entry(file="ok.txt"))
        self.ws("fetch")
        self.assertEqual(self.raw("ok.txt").read_bytes(), self.payload)


class CommittedNoteTests(WikiTest):
    """Finding 5: a note registered as committed must actually be committable."""

    def test_add_committed_refuses_ignored_locations(self):
        self.put(self.raw("2026-01-01-note.md"), b"# note\n")
        r = self.ws("add", str(self.raw("2026-01-01-note.md")), "--id", "2026-01-01-note", "--committed", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("raw/notes", r.stderr)
        self.assertEqual(self.manifest()["sources"], {})

    def test_add_committed_refuses_when_gitignore_hides_notes(self):
        gi = self.root / "llm-wiki" / ".gitignore"
        gi.write_text(gi.read_text(encoding="utf-8") + "raw/notes/*.md\n", encoding="utf-8")
        self.put(self.raw("notes/n.md"), b"# note\n")
        r = self.ws("add", str(self.raw("notes/n.md")), "--id", "n", "--committed", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("git ignores", r.stderr)

    def test_committed_note_reaches_a_clone(self):
        note = b"# pasted note\nfacts\n"
        self.put(self.raw("notes/2026-01-01-note.md"), note)
        self.ws("add", str(self.raw("notes/2026-01-01-note.md")), "--id", "2026-01-01-note", "--committed")
        self.source_page("note", "2026-01-01-note.md")
        self.git(self.root, "add", "-A")
        self.git(self.root, "commit", "-qm", "note")
        fork = self.tmp / "fork"
        self.git(self.tmp, "clone", "-q", str(self.root), str(fork))
        self.assertEqual((fork / "llm-wiki" / "raw" / "notes" / "2026-01-01-note.md").read_bytes(), note)
        self.install_scripts(fork)
        self.assertEqual(self.run_script(fork, "wiki_fetch.py").returncode, 0)
        lint = json.loads(self.run_script(fork, "wiki_lint.py", str(fork), "--json").stdout)
        self.assertNotIn("ignored_committed", {f["check"] for f in lint["findings"]})

    def test_lint_flags_repo_locator_on_ignored_path(self):
        self.put(self.raw("loose.md"), b"x")
        self.write_manifest({"format": 1, "sources": {"loose": {"file": "loose.md", "versions": [
            {"id": "v1", "sha256": sha(b"x"), "locators": [{"repo": True}]}]}}})
        lint = json.loads(self.run_script(self.root, "wiki_lint.py", str(self.root), "--json").stdout)
        self.assertIn("ignored_committed", {f["check"] for f in lint["findings"]})



class ScriptTrackingTests(WikiTest):
    """The wiki's scripts are copied in by the skill and never committed."""

    def test_template_gitignore_keeps_scripts_out(self):
        self.git(self.root, "add", "-A")
        self.assertEqual(self.tracked_scripts(), [])

    def test_migrate_untracks_committed_scripts(self):
        self.put(self.raw("paper.pdf"), pdf("P"))
        self.source_page("paper", "paper.pdf")
        (self.root / "llm-wiki" / ".gitignore").write_text(".obsidian/workspace*.json\n", encoding="utf-8")
        (self.root / "llm-wiki" / "sources.json").unlink()
        self.git(self.root, "add", "-A")
        self.git(self.root, "commit", "-qm", "old llm-wiki with committed scripts")
        self.assertIn("llm-wiki/scripts/wiki_lint.py", self.tracked_scripts())
        out = json.loads(self.ws("--json", "migrate", "--apply").stdout)
        self.assertEqual(self.tracked_scripts(), [])
        self.assertIn("llm-wiki/scripts/wiki_lint.py", out["untracked_from_git"])
        for f in SCRIPTS.glob("*.py"):
            self.assertTrue((self.root / "llm-wiki" / "scripts" / f.name).is_file(), f"{f.name} deleted from disk")
        self.git(self.root, "add", "-A")
        self.assertEqual(self.tracked_scripts(), [], "scripts would be re-added by git add -A")
        lint = json.loads(self.run_script(self.root, "wiki_lint.py", str(self.root), "--json").stdout)
        self.assertNotIn("tracked_script", {f["check"] for f in lint["findings"]})

    def test_lint_flags_tracked_script(self):
        self.git(self.root, "add", "-f", "llm-wiki/scripts/wiki_fetch.py")
        lint = json.loads(self.run_script(self.root, "wiki_lint.py", str(self.root), "--json").stdout)
        hits = [f for f in lint["findings"] if f["check"] == "tracked_script"]
        self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
