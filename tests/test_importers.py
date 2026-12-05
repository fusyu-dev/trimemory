from __future__ import annotations

import io
import json
import os
from pathlib import Path
import threading
import unittest
from urllib.error import HTTPError
import urllib.request

from tests._sandbox import IsolatedMemoryTestCase


class MultiAgentImportersTest(IsolatedMemoryTestCase):
    def _write(self, path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_detect_and_import_claude_code_with_hyphenated_workspace_and_idempotency(self) -> None:
        from trimemory.importers import detect_sources, execute_import, preview_import
        from trimemory.storage import StorageEngine

        repo = self.root / "workspace" / "my-cool-app"
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        encoded = "-" + str(repo.resolve()).lstrip("/").replace("/", "-")
        mem_dir = self.root / ".claude" / "projects" / encoded / "memory"

        self._write(
            mem_dir / "MEMORY.md",
            "# Memory Index\n- [User Style](user_style.md)\n- [Test Rules](feedback_tests.md)\n",
        )
        self._write(
            mem_dir / "user_style.md",
            "---\nname: Concise Responses\ndescription: Keep replies direct\ntype: user\n---\nAlways answer concisely without fluff.\n",
        )
        self._write(
            mem_dir / "feedback_tests.md",
            "---\nname: Run Unit Tests\ntype: feedback\n---\nAlways run pytest before committing.\n",
        )
        self._write(
            self.root / ".claude" / "CLAUDE.md",
            "# Global Claude Notes\nNever leak secret token sk-proj-abcdefghijklmnopqrstuvwxyz123456 in logs.\n",
        )

        detected = detect_sources(memory_home=self.home, user_home=self.root)
        by_id = {s["id"]: s for s in detected["sources"]}
        self.assertTrue(by_id["claude_code"]["detected"])
        # MEMORY.md is a pure sibling-link index and must be skipped, leaving 3 real items.
        self.assertEqual(by_id["claude_code"]["item_count"], 3)

        prev = preview_import(source="claude_code", memory_home=self.home, user_home=self.root)
        self.assertEqual(prev["counts"]["total"], 3)
        self.assertEqual(prev["counts"]["new"], 3)
        items_by_title = {it["title"]: it for it in prev["items"]}
        self.assertEqual(items_by_title["Concise Responses"]["category"], "preference")
        self.assertEqual(Path(items_by_title["Concise Responses"]["workspace"]).resolve(), repo.resolve())
        self.assertEqual(items_by_title["Run Unit Tests"]["category"], "tip")
        self.assertNotIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", items_by_title["Global Claude Notes"]["body"])

        res = execute_import(prev["items"], memory_home=self.home, create_backup=True)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["imported"], 3)
        self.assertEqual(res["updated"], 0)
        self.assertTrue(res["backup"] and Path(res["backup"]).is_dir())

        engine = StorageEngine(memory_home=self.home, read_only=True)
        hits = engine.search("pytest", limit=5)
        self.assertTrue(any(r.title == "Run Unit Tests" and r.transcript_path == "" for r in hits))

        # Re-preview must classify all 3 as unchanged and default selected=False.
        prev2 = preview_import(source="claude_code", memory_home=self.home, user_home=self.root)
        self.assertEqual(prev2["counts"]["unchanged"], 3)
        self.assertEqual(prev2["counts"]["selected_default"], 0)
        noop = execute_import(prev2["items"], memory_home=self.home, create_backup=True)
        self.assertEqual(noop["status"], "noop")
        self.assertIsNone(noop["backup"])

        # Updating one file marks only that item as updated and reuses the same record ID.
        self._write(
            mem_dir / "user_style.md",
            "---\nname: Concise Responses\ntype: user\n---\nAlways answer concisely with concrete command evidence.\n",
        )
        prev3 = preview_import(source="claude_code", memory_home=self.home, user_home=self.root)
        self.assertEqual(prev3["counts"]["updated"], 1)
        self.assertEqual(prev3["counts"]["unchanged"], 2)
        res3 = execute_import(prev3["items"], memory_home=self.home, create_backup=False)
        self.assertEqual(res3["imported"], 0)
        self.assertEqual(res3["updated"], 1)
        self.assertEqual(len(StorageEngine(memory_home=self.home, read_only=True).list_records(status="active")), 3)

    def test_scan_codex_windsurf_cursor_cline_opencode_and_strip_managed_blocks(self) -> None:
        from trimemory.importers import detect_sources, preview_import

        # Codex native memories + managed block inside AGENTS.md
        self._write(
            self.root / ".codex" / "memories" / "memory_summary.md",
            "## User preferences\n- Prefer explicit error messages.\n\n## What's in Memory\n- index link\n",
        )
        self._write(
            self.root / ".codex" / "memories" / "skills" / "deploy-check" / "SKILL.md",
            "---\nname: Deploy Check\n---\nRun smoke tests before deploy.\n",
        )
        self._write(
            self.root / ".codex" / "AGENTS.md",
            "# User Defaults\n- Keep patches small.\n\n<!-- BEGIN TRIMEMORY -->\n<trimemory>DO NOT REIMPORT</trimemory>\n<!-- END TRIMEMORY -->\n",
        )
        # Windsurf
        self._write(
            self.root / ".codeium" / "windsurf" / "memories" / "global_rules.md",
            "# Windsurf Rules\nUse strict TypeScript settings.\n",
        )
        # Cline global
        self._write(
            self.root / "Documents" / "Cline" / "Rules" / "coding.md",
            "# Cline Coding Rules\nAvoid global mutable singletons.\n",
        )
        # OpenCode + Gemini CLI
        self._write(
            self.root / ".config" / "opencode" / "memory" / "gateway.md",
            "# Gateway Note\nLocal proxy runs on port 8888.\n",
        )
        self._write(
            self.root / ".gemini" / "GEMINI.md",
            "# Gemini CLI Notes\nPrefer rg over grep.\n<!-- BEGIN AGENT-MEMORY -->\nold block\n<!-- END AGENT-MEMORY -->\n",
        )

        det = detect_sources(memory_home=self.home, user_home=self.root)
        by_id = {s["id"]: s for s in det["sources"]}
        for src in ("codex", "windsurf", "cline", "opencode"):
            self.assertTrue(by_id[src]["detected"], f"expected {src} detected")

        prev = preview_import(source="auto", memory_home=self.home, user_home=self.root)
        bodies = "\n".join(it["body"] for it in prev["items"])
        self.assertNotIn("DO NOT REIMPORT", bodies)
        self.assertNotIn("old block", bodies)
        self.assertIn("Prefer rg over grep.", bodies)
        self.assertTrue(any(it["source_id"] == "codex" and it["category"] == "runbook" for it in prev["items"]))

        # Cursor project rules (.mdc frontmatter + .cursorrules)
        proj = self.root / "projects" / "demo-web"
        (proj / ".git").mkdir(parents=True, exist_ok=True)
        self._write(
            proj / ".cursor" / "rules" / "react.mdc",
            "---\ndescription: React component rules\nglobs: src/**/*.tsx\nalwaysApply: true\n---\nUse function components.\n",
        )
        self._write(proj / ".cursorrules", "Always format with prettier.\n")
        cur_prev = preview_import(source="cursor", path=proj, memory_home=self.home, user_home=self.root)
        self.assertEqual(cur_prev["counts"]["total"], 2)
        mdc_item = next(it for it in cur_prev["items"] if "always-apply" in it["tags"])
        self.assertIn("src/**/*.tsx", mdc_item["body"])
        self.assertEqual(Path(mdc_item["workspace"]).resolve(), proj.resolve())

    def test_generic_markdown_folder_blocks_sensitive_binary_and_escaping_symlinks(self) -> None:
        from trimemory.importers import preview_import

        folder = self.root / "notes-export"
        outside = self.root / "outside.md"
        self._write(outside, "# Secret Outside\nShould never be read via symlink.\n")
        self._write(folder / "valid.md", "# Valid Note\nKeep macOS builds signed.\n")
        self._write(folder / ".env", "API_KEY=supersecret\n")
        self._write(folder / "cert.pem", "-----BEGIN PRIVATE KEY-----\n")
        (folder / "bin.txt").write_bytes(b"abc\x00def")
        os.symlink(str(outside), str(folder / "escape.md"))

        prev = preview_import(source="markdown", path=folder, memory_home=self.home, user_home=self.root)
        self.assertEqual(prev["counts"]["total"], 1)
        self.assertEqual(prev["items"][0]["title"], "Valid Note")
        warns = " ".join(prev["warnings"])
        self.assertIn("escape.md", warns)
        self.assertIn("bin.txt", warns)

    def test_parse_exported_text_json_bullets_headings_and_uploaded_files(self) -> None:
        from trimemory.importers import execute_import, preview_import

        # 1. ChatGPT JSON export
        chatgpt_json = json.dumps({
            "memories": [
                {"content": "User develops macOS apps in Swift and Python."},
                {"content": "User prefers Simplified Chinese responses."},
            ]
        })
        p_json = preview_import(source="chatgpt", text=chatgpt_json, memory_home=self.home)
        self.assertEqual(p_json["counts"]["total"], 2)
        self.assertTrue(all(it["category"] == "preference" for it in p_json["items"]))

        # 2. Gemini App Saved Info bullet list
        gemini_text = "- Always use gh CLI for GitHub lookups\n- Never modify host display resolution\n- Prefer minimal targeted diffs\n"
        p_bullets = preview_import(source="gemini_app", text=gemini_text, memory_home=self.home)
        self.assertEqual(p_bullets["counts"]["total"], 3)

        # 3. Markdown uploaded file keeps single cohesive doc by default while JSON splits
        uploads = [
            {"name": "architecture.md", "content": "# Architecture\n\n## Layer 1\nSummary.\n\n## Layer 2\nDetails.\n"},
            {"name": "saved.json", "content": '["Prefers dark mode in IDE", "Uses zsh on macOS"]'},
        ]
        p_up = preview_import(source="generic_text", files=uploads, memory_home=self.home)
        self.assertEqual(p_up["counts"]["total"], 3)
        self.assertTrue(any(it["title"] == "Architecture" and "## Layer 2" in it["body"] for it in p_up["items"]))

        # 4. Cross-source duplicate content detection
        execute_import(p_json["items"], memory_home=self.home, create_backup=False)
        p_dup = preview_import(
            source="claude_web",
            text="- User prefers Simplified Chinese responses.\n- New unique rule for Rust builds.\n",
            memory_home=self.home,
        )
        statuses = {it["body"]: it["import_status"] for it in p_dup["items"]}
        self.assertEqual(statuses["User prefers Simplified Chinese responses."], "duplicate")
        self.assertEqual(statuses["New unique rule for Rust builds."], "new")

    def test_imported_records_not_blocked_by_stage2_dirty_privacy_check(self) -> None:
        from trimemory.config import load_config
        from trimemory.importers import execute_import, preview_import
        from trimemory.pipelines.async_pipeline import _check_dirty_privacy
        from trimemory.storage import StateManager, StorageEngine

        prev = preview_import(
            source="chatgpt",
            text="- Always benchmark before optimizing.\n",
            memory_home=self.home,
        )
        execute_import(prev["items"], memory_home=self.home, create_backup=False)
        engine = StorageEngine(memory_home=self.home)
        state = StateManager(memory_home=self.home)
        cfg = load_config(self.home)
        dirty = engine.get_dirty_records()
        self.assertEqual(len(dirty), 1)
        with state.lock("state"):
            blocked = _check_dirty_privacy(state, engine, dirty, cfg, dry_run=True)
        self.assertEqual(blocked, set())

    def test_cli_import_detect_dry_run_and_execute(self) -> None:
        from trimemory.cli import main

        self._write(self.root / ".codeium" / "windsurf" / "memories" / "tips.md", "# Windsurf Tip\nCheck WAL before copy.\n")

        def run_cli(argv: list[str]) -> dict:
            buf = io.StringIO()
            old_stdout = os.sys.stdout
            try:
                os.sys.stdout = buf
                code = main(["--home", str(self.home), *argv])
            finally:
                os.sys.stdout = old_stdout
            self.assertEqual(code, 0)
            return json.loads(buf.getvalue())

        det = run_cli(["import", "--detect"])
        self.assertGreaterEqual(det["local_detected_count"], 1)

        dry = run_cli(["import", "--from", "windsurf", "--dry-run"])
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["counts"]["new"], 1)

        applied = run_cli(["import", "--from", "windsurf", "--no-backup"])
        self.assertEqual(applied["status"], "ok")
        self.assertEqual(applied["imported"], 1)

    def test_ui_import_endpoints_end_to_end_and_origin_guard(self) -> None:
        from trimemory.ui.server import create_ui_server

        self._write(self.root / ".claude" / "CLAUDE.md", "# Claude Prefs\nUse uv for Python virtualenvs.\n")
        server = create_ui_server(memory_home=self.home, port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(method: str, path: str, body: dict | None = None, origin: str | None = None) -> tuple[int, dict]:
            headers = {"Host": f"127.0.0.1:{port}"}
            if origin is not None:
                headers["Origin"] = origin
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=raw, headers=headers, method=method)
            try:
                with opener.open(r, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                try:
                    return err.code, json.loads(err.read().decode("utf-8"))
                finally:
                    err.close()

        try:
            # Origin guard blocks cross-origin requests
            code_bad, _ = req("GET", "/api/import/sources", origin="https://evil.example")
            self.assertEqual(code_bad, 403)

            code, sources = req("GET", "/api/import/sources")
            self.assertEqual(code, 200)
            self.assertGreaterEqual(sources["local_detected_count"], 1)

            code, prev = req("POST", "/api/import/preview", {"source": "claude_code"})
            self.assertEqual(code, 200)
            self.assertEqual(prev["counts"]["new"], 1)

            # Customize metadata before execute
            item = dict(prev["items"][0])
            item["category"] = "tip"
            item["tags"] = [*item["tags"], "python"]
            code, ex = req("POST", "/api/import/execute", {"items": [item], "create_backup": False})
            self.assertEqual(code, 200)
            self.assertEqual(ex["imported"], 1)
            self.assertEqual(ex["records"][0]["category"], "tip")

            # Verify pasted text + uploaded files preview via API
            code, p_txt = req("POST", "/api/import/preview", {
                "source": "chatgpt",
                "text": "- Prefer dark theme\n- Use 2-space indentation in YAML\n",
                "files": [{"name": "extra.md", "content": "# Extra Doc\nSome extra notes.\n"}],
            })
            self.assertEqual(code, 200)
            self.assertEqual(p_txt["counts"]["new"], 3)

            # Verify static HTML & JS expose the visual Import view cleanly
            with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": f"127.0.0.1:{port}"}), timeout=5) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn('id="importer"', html)
            self.assertIn('data-target="importer"', html)
            self.assertIn('id="import-dropzone"', html)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
