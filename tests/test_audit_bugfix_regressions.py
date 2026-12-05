from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from _sandbox import IsolatedMemoryTestCase

from trimemory.adapters.agy import AGYAdapter
from trimemory.adapters.base import has_nomem_in_text, iter_jsonl
from trimemory.cli import main as cli_main
from trimemory.config import AppConfig, ProviderConfig, save_config
from trimemory.eval_harness import run_offline_eval
from trimemory.hierarchy import (
    L2RefItem,
    append_items_to_group_refs,
    merge_and_validate_compact_group,
    parse_l1_groups,
    repoint_l0_group_references,
)
from trimemory.models import MemoryRecord, ProviderError, SafetyGateError
from trimemory.output_link_audit import _extract_symbol_name, _iter_file_links, verify_output
from trimemory.pipelines.active_pipeline import run_promote_to_runbook, run_remember
from trimemory.pipelines.async_pipeline import _check_dirty_privacy, run_consolidate
from trimemory.providers.agy_cli import _extract_conversation_id, cleanup_stale_agy_cli_brains
from trimemory.providers.base import LLMProvider, is_transient_cli_failure, post_json, record_provider_telemetry
from trimemory.providers.cli_generic import ClaudeCLIProvider
from trimemory.providers.openai_chat import OpenAIChatProvider
from trimemory.providers.openai_responses import OpenAIResponsesProvider
from trimemory.rules import dedupe_l0_escaped_variants
from trimemory.storage.engine import StorageEngine
from trimemory.storage.state import StateManager, has_nomem_marker, resolve_record_session
from trimemory.strategies.three_tier import ThreeTierStrategy
from trimemory.sync_targets import _InsufficientSpaceError, build_managed_block, infer_target_view
from trimemory.ui.server import create_ui_server


class _DummyProvider(LLMProvider):
    def __init__(self, response_fn):
        super().__init__(ProviderConfig())
        self._fn = response_fn
        self.calls = 0
        self.prompts: list[str] = []

    def generate_structured(self, *, system_prompt, user_prompt, json_schema, schema_name, timeout_sec=None):
        self.calls += 1
        self.prompts.append(user_prompt)
        return self._fn(self.calls, user_prompt)


class AuditBugfixRegressionTests(IsolatedMemoryTestCase):
    def _base_cfg(self) -> AppConfig:
        cfg = AppConfig()
        cfg.instruction_targets = []
        cfg.target_views = {}
        cfg.ingest.agy_brain_dir = str(self.agy_brain_dir)
        cfg.ingest.codex_home_dir = str(self.codex_home_dir)
        return cfg

    # C#1: purge_legacy_noise_and_calibrate must not self-deadlock on disk-backed noise rollouts
    def test_purge_legacy_noise_with_disk_file_no_self_deadlock(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        now = int(time.time())
        rec = MemoryRecord(
            id="codex:noise-1",
            source_agent="codex",
            slug="hello-world-automation-demo",
            category="rollout",
            title="Hello World Noise",
            summary="Noise summary",
            raw_memory="{}",
            source_file="rollouts/hello-world-automation-demo.md",
            created_at=now,
            updated_at=now,
            consolidated_at=now,
            valid_from=now,
            is_active=1,
            clean_status="active",
        )
        engine.upsert_record(rec, write_markdown=True, mark_consolidated=True)
        self.assertTrue((self.home / "rollouts/hello-world-automation-demo.md").is_file())

        res = engine.purge_legacy_noise_and_calibrate(dry_run=False)
        self.assertEqual(res["archived_noise_count"], 1)
        after = engine.get_record("codex:noise-1")
        self.assertIsNotNone(after)
        self.assertEqual(after.is_active, 0)
        self.assertEqual(after.clean_status, "archived")

    # C#2: cleanup_stale_agy_cli_brains protects user sessions and long-running active dirs
    def test_cleanup_stale_agy_cli_brains_protects_user_and_active_dirs(self) -> None:
        cli_brain = self.root / ".gemini" / "antigravity-cli" / "brain"
        cli_brain.mkdir(parents=True)
        old_ts = time.time() - 7200

        internal_stale = cli_brain / "internal_stale_1"
        user_stale = cli_brain / "user_session_1"
        active_internal = cli_brain / "active_internal_1"
        for d in (internal_stale, user_stale, active_internal):
            (d / ".system_generated" / "logs").mkdir(parents=True)
        (internal_stale / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            '{"type":"USER_INPUT","content":"#nomem\\n<!-- trimemory-internal -->\\n"}\n', encoding="utf-8"
        )
        (user_stale / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            '{"type":"USER_INPUT","content":"normal user cli task"}\n', encoding="utf-8"
        )
        (active_internal / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            '{"type":"USER_INPUT","content":"#nomem\\n<!-- trimemory-internal -->\\n"}\n', encoding="utf-8"
        )
        for p in (
            internal_stale / ".system_generated" / "logs" / "transcript.jsonl",
            internal_stale / ".system_generated" / "logs",
            internal_stale / ".system_generated",
            internal_stale,
            user_stale / ".system_generated" / "logs" / "transcript.jsonl",
            user_stale / ".system_generated" / "logs",
            user_stale / ".system_generated",
            user_stale,
            active_internal,
        ):
            os.utime(p, (old_ts, old_ts))

        removed = cleanup_stale_agy_cli_brains(cli_brain, max_age_sec=3600)
        self.assertEqual(removed, 1)
        self.assertFalse(internal_stale.exists())
        self.assertTrue(user_stale.is_dir())
        self.assertTrue(active_internal.is_dir())

        # _extract_conversation_id must not grab a conversation_id embedded inside structured_output text
        nested_json = json.dumps({"structured_output": {"summary": 'ref "conversation_id": "user_conv_99999999"'}})
        self.assertEqual(_extract_conversation_id(nested_json), "")

    # H#3: ignore(purge_deferred) -> unignore must still block pre-unignore stale dirty record
    def test_ignore_purge_deferred_then_unignore_blocks_stale_dirty_record(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        state = StateManager(memory_home=self.home)
        cfg = self._base_cfg()
        log_path = self.codex_home_dir / "sessions/2026/11/21/rollout-2026-11-21T00-00-00-s1.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            json.dumps({"timestamp": "2026-11-21T00:00:00Z", "type": "session_meta", "payload": {"id": "s1", "cwd": "/tmp"}}) + "\n"
            + json.dumps({"timestamp": "2026-11-21T00:01:00Z", "type": "event_msg", "payload": {"type": "user_message", "message": "secret #nomem"}}) + "\n",
            encoding="utf-8",
        )
        t_old = int(time.time()) - 100
        rec = MemoryRecord(
            id="codex:s1",
            source_agent="codex",
            slug="s1",
            category="rollout",
            title="Secret",
            summary="secret summary",
            raw_memory="{}",
            transcript_path=str(log_path),
            created_at=t_old,
            updated_at=t_old,
            consolidated_at=None,
            valid_from=t_old,
            is_active=1,
            clean_status="active",
        )
        engine.upsert_record(rec, write_markdown=False, mark_consolidated=False)
        state.set_ignored("codex:s1", ignored=True, reason="cli", source_agent="codex", source_path=str(log_path))
        state.set_ignored("codex:s1", ignored=False, reason="cli", source_agent="codex", source_path=str(log_path))

        with state.lock("state"):
            blocked = _check_dirty_privacy(state, engine, [rec], cfg, dry_run=False)
        self.assertIn("codex:s1", blocked)
        self.assertIsNone(engine.get_record("codex:s1"))

    # H#4: eval_harness must scrub deferred-purge ignored dirty records and isolate ingest dirs
    def test_eval_harness_scrubs_ignored_dirty_and_isolates_ingest_paths(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        state = StateManager(memory_home=self.home)
        cfg = self._base_cfg()
        secret_log = self.codex_home_dir / "sessions/2026/11/21/rollout-2026-11-21T00-00-00-sec.jsonl"
        secret_log.parent.mkdir(parents=True, exist_ok=True)
        secret_log.write_text(
            json.dumps({"timestamp": "2026-11-21T00:00:00Z", "type": "session_meta", "payload": {"id": "sec", "cwd": "/tmp"}}) + "\n"
            + json.dumps({"timestamp": "2026-11-21T00:01:00Z", "type": "event_msg", "payload": {"type": "user_message", "message": "normal text"}}) + "\n",
            encoding="utf-8",
        )
        now = int(time.time())
        engine.upsert_record(
            MemoryRecord(
                id="codex:sec",
                source_agent="codex",
                slug="sec",
                category="rollout",
                title="PRIVATE_TITLE",
                summary="TOP_SECRET_IGNORED_DATA",
                raw_memory=json.dumps({"rollout_summary": "TOP_SECRET_IGNORED_DATA"}),
                transcript_path=str(secret_log),
                created_at=now,
                updated_at=now,
                consolidated_at=None,
                valid_from=now,
                is_active=1,
                clean_status="active",
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        engine.upsert_record(
            MemoryRecord(
                id="codex:ok",
                source_agent="codex",
                slug="ok",
                category="rollout",
                title="Public",
                summary="public note",
                raw_memory=json.dumps({"rollout_summary": "public note"}),
                transcript_path="",
                created_at=now,
                updated_at=now,
                consolidated_at=now,
                valid_from=now,
                is_active=1,
                clean_status="active",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        state.set_ignored("codex:sec", ignored=True, reason="cli", source_agent="codex", source_path=str(secret_log))

        prov = _DummyProvider(
            lambda _c, _p: {
                "updated_l0_summary": "## User Profile\nU\n\n## User preferences\n- P\n\n## General Tips\n- T\n\n## What's in Memory\n- `# Task Group: Demo`\n",
                "updated_l1_handbook": "# Task Group: Demo\n\nBody text kept.\n\n## 关联 L2 档案\n- `ok` (`codex:ok`)\n",
                "tips_list": ["T"],
                "preferences_list": ["P"],
                "changelog": "ok",
            }
        )
        res = run_offline_eval(cfg, memory_home=self.home, sample_limit=1, provider_override=prov)
        self.assertEqual(res["status"], "ok")
        self.assertFalse(any("TOP_SECRET_IGNORED_DATA" in p for p in prov.prompts))

    # H#5: CommonMark triple-backtick inline code #nomem + multi-alias resolve_record_session
    def test_nomem_inline_triple_backticks_and_resolve_record_session_aliases(self) -> None:
        msg = "```secret_cmd``` #nomem"
        self.assertTrue(has_nomem_in_text(msg))
        self.assertTrue(has_nomem_marker(msg))
        self.assertFalse(has_nomem_in_text("```python\n#nomem\n```"))
        self.assertFalse(has_nomem_marker("```python\n#nomem\n```"))

        # Multi-alias: legacy bare key (with source_path) + prefixed ignored entry (empty source_path)
        sessions = [
            {"session_key": "abc123", "source_agent": "agy", "source_path": "/tmp/a.jsonl", "ignored": False},
            {"session_key": "agy:abc123", "source_agent": "agy", "source_path": "", "ignored": True},
        ]
        resolved = resolve_record_session({"id": "agy:abc123@w0", "source_agent": "agy"}, sessions)
        self.assertIsNotNone(resolved)
        self.assertTrue(resolved["ignored"])
        self.assertEqual(resolved["source_path"], "/tmp/a.jsonl")

        # Bare ignored entry without source_agent still matches windowed agy:<id>@w0
        bare_sessions = [{"session_key": "xyz789", "source_agent": "", "source_path": "", "ignored": True}]
        resolved2 = resolve_record_session({"id": "agy:xyz789@w0", "source_agent": "agy"}, bare_sessions)
        self.assertIsNotNone(resolved2)
        self.assertTrue(resolved2["ignored"])

        # StateManager._key must not collide across different source_agent
        convs = {"sameid": {"source_agent": "codex", "ignored": False}}
        self.assertEqual(StateManager._key(convs, "agy:sameid"), "agy:sameid")
        self.assertEqual(StateManager._key(convs, "codex:sameid"), "sameid")

    # H#6: dedupe_l0_escaped_variants must not corrupt rules with trailing spaces
    def test_dedupe_l0_escaped_variants_preserves_trailing_spaces(self) -> None:
        doc = "## General Tips\n- foo   \n- bar\n"
        cleaned, removed = dedupe_l0_escaped_variants(doc)
        self.assertEqual(removed, 0)
        self.assertIn("- foo\n", cleaned)
        self.assertNotIn("foofoo", cleaned)

    # H#7 & H#9: Fence-aware L1 group parsing, UUID consistency, reindex hardening
    def test_fence_aware_l1_groups_and_reindex_hardening(self) -> None:
        handbook = (
            "# Task Group: Demo  \n\n"
            "Intro paragraph.\n\n"
            "```bash\n"
            "# shell comment that must not split the group\n"
            "echo hi\n"
            "```\n\n"
            "After code block.\n\n"
            "## 关联 L2 档案\n"
            "- 磁盘复盘：`rollouts/r1.md`\n\n"
            "# Task Group: Second\n\n"
            "Second body.\n"
        )
        groups = parse_l1_groups(handbook)
        self.assertEqual([g.title for g in groups], ["Demo", "Second"])
        self.assertIn("After code block.", groups[0].narrative_body)
        self.assertEqual([it.primary for it in groups[0].ref_items], ["rollouts/r1.md"])

        # Reindex: invalid int frontmatter, exact ID lookup, retire deleted task_group
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        (self.home / "knowledge_base/memory.md").write_text(handbook, encoding="utf-8")
        note_path = self.home / "notes/iso-date-note.md"
        note_path.write_text(
            "---\n"
            'id: "note-iso"\n'
            'created_at: "2026-11-21T00:00:00Z"\n'
            'valid_from: ""\n'
            'recall_count: "bad"\n'
            "---\n\n"
            "# ISO Note\n\nBody.\n",
            encoding="utf-8",
        )
        counts = engine.reindex_from_markdown()
        self.assertEqual(counts["task_group"], 2)
        self.assertIsNotNone(engine.get_record("note-iso"))

        # Remove Second from handbook and reindex -> old task_group must be deactivated
        (self.home / "knowledge_base/memory.md").write_text("# Task Group: Demo\n\nOnly Demo.\n", encoding="utf-8")
        engine.reindex_from_markdown()
        active_tgs = [r.title for r in engine.list_records(category="task_group", status="active")]
        self.assertEqual(active_tgs, ["Demo"])

    # H#10: Head-of-line starvation prevented when old blocked record exceeds 80k chars
    def test_blocked_old_dirty_record_does_not_starve_newer_records(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        cfg = self._base_cfg()
        now = int(time.time())
        engine.upsert_record(
            MemoryRecord(
                id="codex:blocked-huge",
                source_agent="codex",
                slug="blocked-huge",
                category="rollout",
                title="Blocked",
                summary="x" * 100,
                raw_memory=json.dumps({"rollout_summary": "A" * 85000}),
                transcript_path=str(self.root / "missing.jsonl"),
                created_at=now - 100,
                updated_at=now - 100,
                consolidated_at=None,
                valid_from=now - 100,
                is_active=1,
                clean_status="active",
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        engine.upsert_record(
            MemoryRecord(
                id="remember-good-1",
                source_agent="agy",
                slug="good-1",
                category="note",
                title="Good",
                summary="valid note",
                raw_memory=json.dumps({"rollout_summary": "valid note"}),
                transcript_path="",
                created_at=now,
                updated_at=now,
                consolidated_at=None,
                valid_from=now,
                is_active=1,
                clean_status="active",
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        prov = _DummyProvider(
            lambda _c, _p: {
                "updated_l0_summary": "## User Profile\nU\n\n## User preferences\n- P\n\n## General Tips\n- T\n\n## What's in Memory\n- `# Task Group: G`\n",
                "updated_l1_handbook": "# Task Group: G\n\nValid body.\n\n## 关联 L2 档案\n- `good-1` (`remember-good-1`)\n",
                "tips_list": ["T"],
                "preferences_list": ["P"],
                "changelog": "ok",
            }
        )
        res = run_consolidate(cfg=cfg, memory_home=self.home, if_dirty=True, sync_targets=False, provider_override=prov)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(prov.calls, 1)
        self.assertEqual(res["processed_count"], 1)

    # H#11: pending_consolidations(sync_required=1) + sync_targets=False must not waste 2 calls & abort
    def test_pending_consolidations_sync_false_succeeds_in_one_call(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        cfg = self._base_cfg()
        now = int(time.time())
        engine.upsert_record(
            MemoryRecord(
                id="remember-p1",
                source_agent="agy",
                slug="p1",
                category="note",
                title="P1",
                summary="pending test",
                raw_memory=json.dumps({"rollout_summary": "pending test"}),
                transcript_path="",
                created_at=now,
                updated_at=now,
                consolidated_at=None,
                valid_from=now,
                is_active=1,
                clean_status="active",
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        with engine._connect() as conn:
            conn.execute("INSERT INTO pending_consolidations(id, superseded_ids, sync_required) VALUES (?, '[]', 1)", ("pend-1",))
            conn.commit()
        prov = _DummyProvider(
            lambda _c, _p: {
                "updated_l0_summary": "## User Profile\nU\n\n## User preferences\n- P\n\n## General Tips\n- T\n\n## What's in Memory\n- `# Task Group: G`\n",
                "updated_l1_handbook": "# Task Group: G\n\nPending body.\n\n## 关联 L2 档案\n- `p1` (`remember-p1`)\n",
                "tips_list": ["T"],
                "preferences_list": ["P"],
                "changelog": "ok",
            }
        )
        res = run_consolidate(cfg=cfg, memory_home=self.home, if_dirty=True, sync_targets=False, provider_override=prov)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(prov.calls, 1)

    # H#12: run_remember slow path detects concurrent consolidation and preserves concurrent edit
    def test_remember_slow_path_detects_concurrent_consolidation(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        cfg = self._base_cfg()
        s1 = _DummyProvider(
            lambda _c, _p: {
                "should_retain": True,
                "title": "Project Note",
                "slug": "proj-note",
                "category": "note",
                "scope": "project",
                "workspace": "/proj/a",
                "applicability": "universal",
                "tags": ["proj"],
                "rollout_summary": "Project details.",
                "extracted_tips": [],
                "extracted_preferences": [],
                "superseded_slugs": [],
                "revoked_rules": [],
            }
        )

        def s2_fn(_calls, _prompt):
            # Simulate concurrent consolidate marking the remember record consolidated during LLM call
            recs = [r for r in engine.list_records(status="active") if r.id.startswith("remember-")]
            self.assertEqual(len(recs), 1)
            engine.mark_consolidated([recs[0].id], timestamp=recs[0].updated_at + 5)
            return {
                "updated_l0_summary": engine.read_l0_summary(),
                "updated_l1_handbook": engine.read_l1_handbook(),
                "tips_list": [],
                "preferences_list": [],
                "changelog": "noop",
            }

        s2 = _DummyProvider(s2_fn)
        res = run_remember(
            instruction="Project details.",
            workspace="/proj/a",
            source_agent="agy",
            memory_home=self.home,
            config=cfg,
            stage1_provider_override=s1,
            stage2_provider_override=s2,
            sync_targets=False,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(s2.calls, 1)

    # H#13, H#14, H#15: UI symlink guard, GET /api/memories version alignment, POST /api/rules/dedupe promotion
    def test_ui_security_version_alignment_and_rules_dedupe(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        cfg = self._base_cfg()
        save_config(cfg, self.home)

        outside_secret = self.root / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_OUTSIDE_MEMORY", encoding="utf-8")

        rb_dir = self.home / "runbooks" / "demo-rb"
        rb_dir.mkdir(parents=True)
        (rb_dir / "SKILL.md").write_text("# Demo RB\n\nBody.\n", encoding="utf-8")
        (rb_dir / "leak.txt").symlink_to(outside_secret)
        (rb_dir / "safe.sh").write_text("echo safe\n", encoding="utf-8")

        now = int(time.time())
        engine.upsert_record(
            MemoryRecord(
                id="runbook-demo-rb",
                source_agent="stage2",
                slug="demo-rb",
                category="runbook",
                title="Demo RB",
                summary="Body.",
                raw_memory=json.dumps({"brief": "b", "promoted_from": ["r1"]}),
                source_file="runbooks/demo-rb/SKILL.md",
                created_at=now,
                updated_at=now,
                consolidated_at=now,
                valid_from=now,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        note_rec = engine.upsert_record(
            MemoryRecord(
                id="note-ver-1",
                source_agent="manual",
                slug="ver-1",
                category="note",
                title="Ver Note",
                summary="Initial body",
                raw_memory="Initial body",
                created_at=now,
                updated_at=now,
            ),
            write_markdown=True,
            mark_consolidated=False,
        )
        engine.save_rules(tips=["Deploy safely via install.sh always"], preferences=[], view="shared")
        engine.save_rules(tips=["Deploy safely via install.sh always!"], preferences=[], view="agy_only")

        server = create_ui_server(memory_home=self.home, port=0, config=cfg)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        import threading
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            def _req(path: str, method: str = "GET", body: dict | None = None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Origin": base}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                r = urllib.request.Request(base + path, data=data, method=method, headers=headers)
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            # H#13: symlink helper must not be read or leaked
            _, tree = _req("/api/tree")
            rbs = tree["l2"]["runbooks"]
            self.assertEqual(len(rbs), 1)
            helper_paths = [h["rel_to_pkg"] for h in rbs[0]["helper_details"]]
            self.assertEqual(helper_paths, ["safe.sh"])
            self.assertNotIn("TOP_SECRET_OUTSIDE_MEMORY", json.dumps(tree))

            # H#15a: GET /api/memories version must match PUT /api/memories/<id> without 409
            _, mem_list = _req("/api/memories")
            listed = next(m for m in mem_list["memories"] if m["id"] == note_rec.id)
            st, updated = _req(
                f"/api/memories/{note_rec.id}",
                method="PUT",
                body={
                    "title": "Ver Note",
                    "category": "note",
                    "applicability": listed["applicability"],
                    "workspace": "",
                    "tags": [],
                    "raw_memory": "Updated body",
                    "expected_version": listed["version"],
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(updated["record"]["summary"], "Updated body")

            # Editing promoted runbook preserves promoted_from provenance metadata
            listed_rb = next(m for m in mem_list["memories"] if m["id"] == "runbook-demo-rb")
            st_rb, upd_rb = _req(
                "/api/memories/runbook-demo-rb",
                method="PUT",
                body={
                    "title": "Demo RB",
                    "category": "runbook",
                    "applicability": listed_rb["applicability"],
                    "workspace": "",
                    "tags": [],
                    "raw_memory": "New runbook steps.",
                    "expected_version": listed_rb["version"],
                },
            )
            self.assertEqual(st_rb, 200)
            self.assertEqual(upd_rb["record"]["summary"], "New runbook steps.")
            self.assertIn("promoted_from", upd_rb["record"]["raw_memory"])

            # H#14: Cross-view dedupe removing shared rule in favor of agy_only rule promotes kept rule to shared
            st_d, res_d = _req(
                "/api/rules/dedupe",
                method="POST",
                body={
                    "section": "tips",
                    "view": "mixed_agy",
                    "remove_rule": "Deploy safely via install.sh always",
                    "keep_rule": "Deploy safely via install.sh always!",
                    "sync": False,
                },
            )
            self.assertEqual(st_d, 200)
            self.assertTrue(res_d["promoted_to_shared"])
            self.assertIn("Deploy safely via install.sh always!", engine.get_rules("shared")["tips"])
            self.assertIn("Deploy safely via install.sh always!", engine.get_rules("codex")["tips"])
        finally:
            server.shutdown()
            server.server_close()

    # H#17 & H#18: iter_jsonl UTF-8 tolerance + Provider edge cases
    def test_iter_jsonl_utf8_and_provider_hardening(self) -> None:
        bad_jsonl = self.root / "bad.jsonl"
        bad_jsonl.write_bytes(b'{"ok": 1}\n{"broken": "\xe4\xb8"}\n{"ok": 2}\n')
        items = list(iter_jsonl(bad_jsonl))
        self.assertEqual(len(items), 3)

        # post_json catches http.client.HTTPException as retryable ProviderError
        pcfg = ProviderConfig(type="openai-responses", base_url="http://127.0.0.1:9", model="m")
        with patch("trimemory.providers.base.request.urlopen", side_effect=http.client.IncompleteRead(b"part")):
            with self.assertRaises(ProviderError) as cm:
                post_json(pcfg, "/responses", {}, 5)
            self.assertTrue(cm.exception.retryable)

        # OpenAIResponsesProvider falls back to output parts when output_text is empty string
        resp_body = json.dumps({
            "output_text": "",
            "output": [{"content": [{"type": "output_text", "text": '{"a": 1}'}]}],
        })
        with patch("trimemory.providers.openai_responses.post_json", return_value=(resp_body, "application/json")):
            out = OpenAIResponsesProvider(pcfg).generate_structured(
                system_prompt="s", user_prompt="u", json_schema={"type": "object", "required": ["a"]}, schema_name="t"
            )
            self.assertEqual(out, {"a": 1})

        # OpenAIResponsesProvider checks non-stream incomplete status
        inc_body = json.dumps({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": []})
        with patch("trimemory.providers.openai_responses.post_json", return_value=(inc_body, "application/json")):
            with self.assertRaises(ProviderError) as cm2:
                OpenAIResponsesProvider(pcfg).generate_structured(
                    system_prompt="s", user_prompt="u", json_schema={"type": "object"}, schema_name="t"
                )
            self.assertTrue(cm2.exception.retryable)

        # ClaudeCLIProvider falls back to result when structured_output is null
        claude_stdout = json.dumps({"structured_output": None, "result": '{"ok": true}'})
        with patch(
            "trimemory.providers.cli_generic.run_cli",
            return_value=subprocess.CompletedProcess(["claude"], 0, claude_stdout, ""),
        ):
            c_out = ClaudeCLIProvider(ProviderConfig(type="claude-cli", model="c")).generate_structured(
                system_prompt="s", user_prompt="u", json_schema={"type": "object", "required": ["ok"]}, schema_name="t"
            )
            self.assertEqual(c_out, {"ok": True})

        # OpenAIChatProvider handles HTTP 200 error envelope and refusal
        chat_err = json.dumps({"error": {"code": "rate_limit_exceeded", "message": "slow down"}})
        with patch("trimemory.providers.openai_chat.post_json", return_value=(chat_err, "application/json")):
            with self.assertRaises(ProviderError) as cm3:
                OpenAIChatProvider(ProviderConfig(type="openai-chat", base_url="http://x", model="m")).generate_structured(
                    system_prompt="s", user_prompt="u", json_schema={"type": "object"}, schema_name="t"
                )
            self.assertTrue(cm3.exception.retryable)

        # is_transient_cli_failure ignores float .503 and token count 429
        self.assertFalse(is_transient_cli_failure(0, '{"duration_seconds": 1.503, "input_tokens": 429}', ""))
        self.assertTrue(is_transient_cli_failure(1, "", "HTTP 503 Service Unavailable"))

        # record_provider_telemetry sanitizes secrets in error_text
        record_provider_telemetry(
            pcfg,
            provider_type="openai-responses",
            model="m",
            status="error",
            error_text="api_key=sk-supersecret12345 failed",
            memory_home=self.home,
        )
        tel_text = (self.home / "sync/logs/provider_telemetry.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("sk-supersecret12345", tel_text)
        self.assertIn("[REDACTED]", tel_text)

    # Medium: --compact-group split retaining original name + paired ref conservation + workspace inheritance
    def test_compact_group_split_retaining_original_name_and_paired_ref_conservation(self) -> None:
        old_l0 = "## User Profile\nU\n\n## User preferences\n- P1\n\n## General Tips\n- T1\n\n## What's in Memory\n- `# Task Group: Alpha`\n"
        old_l1 = (
            "# Task Group: Alpha\n"
            "[workspace: /proj/alpha]\n\n"
            + ("Alpha narrative. " * 30)
            + "\n\n## 关联 L2 档案\n- 磁盘复盘：`rollouts/a1.md`、`rollouts/a2.md`\n"
        )
        prov = _DummyProvider(
            lambda _c, _p: {
                "updated_l0_summary": old_l0,
                "updated_l1_handbook": (
                    "# Task Group: Alpha\n"
                    + ("Alpha core details. " * 20)
                    + "\n\n## 关联 L2 档案\n- 磁盘复盘：`rollouts/a1.md`\n\n"
                    + "# Task Group: Alpha Sub\n"
                    + ("Alpha sub details. " * 20)
                    + "\n\n## 关联 L2 档案\n- 磁盘复盘：`rollouts/a2.md`\n"
                ),
                "tips_list": ["T1"],
                "preferences_list": ["P1"],
                "changelog": "split",
            }
        )
        patch_res = ThreeTierStrategy().run_consolidation(
            provider=prov,
            dirty_records=[],
            current_l0_summary=old_l0,
            current_l1_handbook=old_l1,
            mode="batch_daily",
            compact_group="Alpha",
        )
        self.assertEqual(patch_res.updated_l1_handbook.count("rollouts/a2.md"), 1)
        self.assertIn("# Task Group: Alpha Sub", patch_res.updated_l0_summary)
        self.assertEqual(patch_res.updated_l1_handbook.count("[workspace: /proj/alpha]"), 2)

        # Paired ref conservation must reject swapping `slug` (`id1`) -> `slug` (`id2`)
        paired_l1 = (
            "# Task Group: Beta\n"
            + ("Beta details. " * 30)
            + "\n\n## 关联 L2 档案\n- SQLite 复盘：`shared-slug` (`id-1`)\n"
        )
        bad_proposed = (
            "# Task Group: Beta\n"
            + ("Beta compact details. " * 20)
            + "\n\n## 关联 L2 档案\n- SQLite 复盘：`shared-slug` (`id-2`)\n"
        )
        with self.assertRaises(SafetyGateError):
            merge_and_validate_compact_group(paired_l1, bad_proposed, "Beta")

    # Medium: promote cross-project same-slug protection + dry-run zero-write
    def test_promote_runbook_cross_project_slug_isolation_and_dry_run_readonly(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        cfg = self._base_cfg()
        now = int(time.time())
        r_a = MemoryRecord(
            id="rec-a",
            source_agent="agy",
            slug="deploy-fix",
            category="troubleshooting",
            title="Fix A",
            workspace="/proj/a",
            summary="Fix A steps",
            raw_memory="Fix A steps",
            created_at=now,
            updated_at=now,
            consolidated_at=now,
            valid_from=now,
        )
        r_b = MemoryRecord(
            id="rec-b",
            source_agent="agy",
            slug="deploy-fix",
            category="troubleshooting",
            title="Fix B",
            workspace="/proj/b",
            summary="Fix B steps",
            raw_memory="Fix B steps",
            created_at=now,
            updated_at=now,
            consolidated_at=now,
            valid_from=now,
        )
        engine.upsert_record(r_a, write_markdown=False, mark_consolidated=True)
        engine.upsert_record(r_b, write_markdown=False, mark_consolidated=True)
        l1_doc = (
            "# Task Group: Project B\n[workspace: /proj/b]\n\nBody B.\n\n## 关联 L2 档案\n- SQLite 复盘：`deploy-fix`\n\n"
            "# Task Group: Project A\n[workspace: /proj/a]\n\nBody A.\n\n## 关联 L2 档案\n- SQLite 复盘：`deploy-fix` (`rec-a`)\n"
        )
        (self.home / "knowledge_base/memory.md").write_text(l1_doc, encoding="utf-8")

        prov = _DummyProvider(
            lambda _c, _p: {
                "slug": "deploy-a-runbook",
                "title": "Deploy A Runbook",
                "summary": "Brief A",
                "tags": ["deploy"],
                "workspace": "/proj/a",
                "applicability": "universal",
                "runbook_markdown": "## Steps\n1. Do A\n",
            }
        )
        res = run_promote_to_runbook(
            ["rec-a"],
            supersede_sources=True,
            memory_home=self.home,
            config=cfg,
            provider_override=prov,
        )
        self.assertEqual(res["attached_group"], "Project A")
        after_l1 = engine.read_l1_handbook()
        groups_after = {g.title: g for g in parse_l1_groups(after_l1)}
        # Project B's bare `deploy-fix` reference to r_b MUST remain intact
        self.assertIn("deploy-fix", [it.primary for it in groups_after["Project B"].ref_items])
        self.assertNotIn("runbooks/deploy-a-runbook/SKILL.md", [it.primary for it in groups_after["Project B"].ref_items])

    # Medium/Low: format_record_view empty summary, CRLF frontmatter, sync_targets, output_link_audit, CLI show/eval
    def test_misc_medium_low_fixes(self) -> None:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        now = int(time.time())

        # format_record_view keeps rollout_summary when summary is empty
        rec_empty = MemoryRecord(
            id="rec-empty-sum",
            source_agent="agy",
            slug="empty-sum",
            category="rollout",
            title="Empty",
            summary="",
            raw_memory=json.dumps({"rollout_summary": "Keep me"}),
            created_at=now,
            updated_at=now,
        )
        view = engine.format_record_view(rec_empty)
        self.assertIn("Keep me", view["raw_memory"])

        # CRLF frontmatter must not duplicate frontmatter on archive_record
        crlf_path = self.home / "notes/crlf-note.md"
        crlf_path.write_bytes(b'---\r\nid: "crlf-1"\r\nis_active: 1\r\n---\r\n\r\n# CRLF\r\n\r\nBody\r\n')
        engine.reindex_from_markdown()
        engine.archive_record("crlf-1", active=False)
        after_crlf = crlf_path.read_text(encoding="utf-8")
        self.assertEqual(after_crlf.count("---\n"), 2)

        # infer_target_view expands ~ in target_views keys
        self.assertEqual(
            infer_target_view(str(self.root / "custom/AGENTS.md"), {"~/custom/AGENTS.md": "agy"}),
            "agy",
        )

        # build_managed_block refuses empty shell when compact body cannot fit
        l0_path = self.home / "index/summary_shared.md"
        big_l0 = "## User Profile\n" + ("超长单行内容" * 400) + "\n"
        l0_path.write_text("different content", encoding="utf-8")
        with self.assertRaises(_InsufficientSpaceError):
            build_managed_block(big_l0, self.home, full_l0_path=l0_path, max_bytes=1200)

        # output_link_audit: extensionless Dockerfile is not treated as code symbol; parens & titles work
        dockerfile = self.root / "dir(1)" / "Dockerfile"
        dockerfile.parent.mkdir()
        dockerfile.write_text("FROM alpine\n", encoding="utf-8")
        self.assertIsNone(_extract_symbol_name("`Dockerfile`", dockerfile))
        links = list(_iter_file_links(f'[`Dockerfile`]({dockerfile.as_uri()} "build file")'))
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0][1], dockerfile.as_uri())

        # CLI show failure must not bump recall_count
        rec_cli = engine.upsert_record(
            MemoryRecord(
                id="rec-cli-show",
                source_agent="manual",
                slug="cli-show",
                category="note",
                title="CLI Show",
                summary="Line 1\nLine 2\n",
                raw_memory="Line 1\nLine 2\n",
                created_at=now,
                updated_at=now,
            ),
            write_markdown=True,
            mark_consolidated=True,
        )
        buf_err = io.StringIO()
        with patch("sys.stderr", buf_err):
            rc = cli_main(["--home", str(self.home), "show", rec_cli.id, "--lines", "bad-range"])
        self.assertEqual(rc, 1)
        self.assertEqual(engine.get_record(rec_cli.id).recall_count, 0)

        # CLI eval --mode search --sample-limit 3 must respect 3 (not overwrite to 30)
        buf_out = io.StringIO()
        with patch("trimemory.eval_harness.run_search_eval", return_value={"status": "ok", "query_count": 3}) as mock_se:
            with patch("sys.stdout", buf_out):
                rc2 = cli_main(["--home", str(self.home), "eval", "--mode", "search", "--sample-limit", "3"])
        self.assertEqual(rc2, 0)
        self.assertEqual(mock_se.call_args.kwargs["sample_limit"], 3)

    def test_second_audit_edge_regressions(self) -> None:
        import re
        from trimemory.cli import _session_key
        from trimemory.providers.agy_cli import _cleanup_agy_cli_brain_dir
        from trimemory.strategies.three_tier import _preserve_group_metadata_tags

        # #1: Space-containing --home path matching (and non-prefix false match exclusion)
        spaced = "/tmp/my memory home"
        cmdline_ok = f"/usr/bin/python3 -m trimemory.cli --home {spaced} ui --port 18930 --no-open"
        cmdline_other = f"/usr/bin/python3 -m trimemory.cli --home {spaced}-2 ui --port 18930 --no-open"
        pat = r"(?:^|\s)--home[ =]" + re.escape(spaced) + r"(?:\s|$)"
        self.assertIsNotNone(re.search(pat, cmdline_ok))
        self.assertIsNone(re.search(pat, cmdline_other))

        # #2: repoint_l0_group_references must not leave dangling old_title when renamed & new title already present
        l0_doc = "## What's in Memory\n- `# Task Group: Alpha Core`\n- 旧行：`# Task Group: Alpha`\n"
        repointed = repoint_l0_group_references(l0_doc, "Alpha", ["Alpha Core", "Alpha Sub"])
        self.assertNotIn("`# Task Group: Alpha`", repointed)
        self.assertIn("`# Task Group: Alpha Sub`", repointed)
        l0_doc2 = "## What's in Memory\n- `# Task Group: Alpha Core`、`# Task Group: Alpha Sub`\n- 旧行：`# Task Group: Alpha`\n"
        repointed2 = repoint_l0_group_references(l0_doc2, "Alpha", ["Alpha Core", "Alpha Sub"])
        self.assertNotIn("`# Task Group: Alpha`", repointed2)

        # #3: _cleanup_agy_cli_brain_dir refuses to delete non-internal user session dir
        cli_brain = self.root / ".gemini" / "antigravity-cli" / "brain"
        user_dir = cli_brain / "user_conv_12345678"
        (user_dir / ".system_generated" / "logs").mkdir(parents=True)
        (user_dir / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            '{"type":"USER_INPUT","content":"user task"}\n', encoding="utf-8"
        )
        self.assertFalse(_cleanup_agy_cli_brain_dir("user_conv_12345678", brain_root=cli_brain))
        self.assertTrue(user_dir.is_dir())

        # #4: task_group frontmatter with boolean is_active: false stays archived on reindex
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        import uuid
        tg_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "task_group:ArchivedGroup"))
        (self.home / "knowledge_base/memory.md").write_text(
            "---\n"
            f'trimemory_task_groups: {{"{tg_id}": {{"is_active": false, "clean_status": "archived", "valid_to": 1700000000}}}}\n'
            "---\n\n"
            "# Task Group: ArchivedGroup\n\nArchived body.\n",
            encoding="utf-8",
        )
        engine.reindex_from_markdown()
        rec_tg = engine.get_record(tg_id)
        self.assertIsNotNone(rec_tg)
        self.assertEqual(rec_tg.is_active, 0)

        # #6: _preserve_group_metadata_tags and compact_group respect code fences
        old_l1 = "# Task Group: Fenced\n[workspace: /real/ws]\n\n" + ("Real narrative. " * 25) + "\n"
        prop_with_fence = (
            "# Task Group: Fenced\n\n```bash\n# shell comment\n[workspace: /example]\n```\n\n"
            "[workspace: /real/ws]\n\n" + ("Real narrative. " * 25) + "\n"
        )
        preserved = _preserve_group_metadata_tags(old_l1, prop_with_fence)
        self.assertEqual(preserved.count("[workspace: /real/ws]"), 1)

        prop_missing_real_ws = (
            "# Task Group: Fenced\n\n```bash\n[workspace: /example]\n```\n\n"
            + ("Real narrative compacted. " * 20) + "\n"
        )
        merged_compact, _, _ = merge_and_validate_compact_group(old_l1, prop_missing_real_ws, "Fenced")
        self.assertIn("[workspace: /real/ws]", merged_compact)

        # #9: _session_key disambiguates bare + prefixed entries when --agent is given
        state = StateManager(memory_home=self.home)
        sdata = state.load()
        sdata["conversations"]["dup1"] = {"session_key": "dup1", "source_agent": ""}
        sdata["conversations"]["codex:dup1"] = {"session_key": "codex:dup1", "source_agent": "codex"}
        state.save(sdata)
        self.assertEqual(_session_key(state, "dup1", "codex"), "codex:dup1")

        # #11: escaped backslash before closing title quote in output_link_audit
        f_doc = self.root / "note.txt"
        f_doc.write_text("hello\n", encoding="utf-8")
        parsed_links = list(_iter_file_links(f'[note]({f_doc.as_uri()} "ends with \\\\")'))
        self.assertEqual(len(parsed_links), 1)
        self.assertEqual(parsed_links[0][1], f_doc.as_uri())


if __name__ == "__main__":
    unittest.main()
