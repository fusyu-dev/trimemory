from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trimemory import output_link_audit
from trimemory.config import AppConfig
from trimemory.hierarchy import parse_l1_groups, resolve_superseded_records, validate_l1_narratives
from trimemory.models import ConsolidationPatch, MemoryRecord, SafetyGateError
from trimemory.pipelines import run_consolidate, run_remember, run_scan
from trimemory.pipelines.async_pipeline import purge_session_dirty
from trimemory.storage import StateManager, StorageEngine
from trimemory.storage.state import resolve_record_session
from trimemory.strategies import get_strategy
from trimemory.ui import create_ui_server


def extraction(summary="new rule", *, workspace="", category="preference", superseded=()):
    return dict(should_retain=True, title=summary, slug="new-rule", category=category, workspace=workspace,
                scope="project" if workspace else "global", applicability="universal", tags=[],
                rollout_summary=summary, extracted_preferences=[summary] if category == "preference" and not workspace else [],
                extracted_tips=[summary] if category == "tip" and not workspace else [],
                superseded_slugs=list(superseded), revoked_rules=[])


def consolidation(l1="", l0="## User preferences\n\n## General Tips\n"):
    return dict(updated_l0_summary=l0, updated_l0_agy=l0, updated_l0_codex=l0,
                updated_l1_handbook=l1, tips_list=[], preferences_list=[], changelog="sandbox")


def group(title, workspace, body, refs=""):
    return (f"# Task Group: {title}\n[workspace: {workspace}]\n[applicability: universal]\n\n"
            + body + "\n\n## 关联 L2 档案\n" + refs + "\n")


class Provider:
    def __init__(self, response, callback=None):
        self.response, self.callback, self.calls = response, callback, []

    def generate_structured(self, **kwargs):
        self.calls.append(kwargs)
        if self.callback:
            self.callback()
        return self.response


class Sandbox(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="trimemory-review-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "memory"
        env = patch.dict(os.environ, {"HOME": str(self.root), "TRIMEMORY_HOME": str(self.home),
                                     "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "brain"),
                                     "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
                                     "TRIMEMORY_INTERNAL": "0", "AGY_MEMORY_INTERNAL": "0",
                                     "TRIMEMORY_TEST_REAL_TRANSCRIPTS": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = AppConfig(instruction_targets=[])
        self.cfg.ingest.enabled_adapters = ["agy"]
        self.cfg.ingest.idle_seconds = 0
        self.cfg.ingest.agy_brain_dir = str(self.root / "brain")
        self.engine, self.state = StorageEngine(self.home), StateManager(self.home)

    def record(self, rid, *, summary=None, workspace="", category="note", slug=None, data=None, source_agent="manual", **kwargs):
        return self.engine.upsert_record(MemoryRecord(
            id=rid, slug=slug or rid, source_agent=source_agent, title=rid, summary=summary or rid,
            workspace=workspace, category=category, raw_memory=json.dumps(data) if data is not None else "", **kwargs))

    def transcript(self, key="conversation", content="verified finding"):
        path = self.root / "brain" / key / ".system_generated/logs/transcript_full.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.append_turn(path, content)
        return path

    def append_turn(self, path, content):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "USER_INPUT", "content": content, "created_at": time.time()}) + "\n")

    def batch(self, provider=None):
        return run_consolidate(memory_home=self.home, config=self.cfg,
                               provider_override=provider or Provider(consolidation()), sync_targets=False)


class IdentityAndPrivacyTests(Sandbox):
    def legacy_note(self, *, ignored=False, content="verified finding"):
        path = self.transcript("legacy", content)
        record = self.record("migrated-note-uuid", source_file="notes/migrated.md")
        self.state.save({"conversations": {"legacy": {"source_agent": "agy", "source_path": str(path),
                                                     "lastNoteFile": "migrated.md", "ignored": ignored}}})
        return record, path

    def test_legacy_file_mapping_backfills_without_changing_markdown(self):
        record, path = self.legacy_note()
        before = (self.home / record.source_file).read_bytes()
        reopened = StorageEngine(self.home)
        self.assertEqual(reopened.get_record(record.id).transcript_path, str(path))
        self.assertEqual((self.home / record.source_file).read_bytes(), before)

    def test_unified_resolver_ids_versions_files_and_transcripts(self):
        sessions = [{"session_key": "legacy", "source_agent": "agy", "record_id": "uuid",
                     "transcriptPath": "/tmp/transcript", "lastNoteFile": "doc.md"}]
        cases = [dict(id="uuid"), dict(id="legacy"), dict(id="agy:legacy"), dict(id="agy:legacy@part"),
                 dict(id="other", source_file="./notes/doc.md"), dict(id="other", source_file="rollouts/doc.md"),
                 dict(id="other", transcript_path="/tmp/transcript")]
        for value in cases:
            with self.subTest(value=value):
                self.assertEqual(resolve_record_session(value, sessions, self.home)["session_key"], "legacy")
        ambiguous = sessions + [{"session_key": "another", "source_path": "/tmp/another", "source_file": "doc.md"}]
        self.assertIsNone(resolve_record_session(dict(id="other", source_file="notes/doc.md"), ambiguous))
        self.assertEqual(resolve_record_session(dict(id="uuid", source_file="notes/doc.md"), ambiguous)["session_key"], "legacy")

    def test_ignored_migrated_dirty_note_is_purged_before_llm(self):
        record, _ = self.legacy_note(ignored=True)
        provider = Provider(consolidation())
        self.assertEqual(purge_session_dirty(self.state, self.engine, "agy:legacy"), 1)
        self.assertIsNone(self.engine.get_record(record.id))
        self.assertEqual(self.batch(provider)["status"], "skipped_clean")
        self.assertFalse(provider.calls)

    def test_migrated_note_nomem_is_filtered_using_legacy_file_mapping(self):
        record, _ = self.legacy_note(content="#nomem")
        provider = Provider(consolidation())
        self.assertEqual(self.batch(provider)["status"], "skipped_clean")
        self.assertFalse(provider.calls)
        self.assertIsNone(self.engine.get_record(record.id))
        self.assertTrue(self.state.get_session_state("legacy")["ignored"])

    def test_transcript_path_alone_checks_privacy_without_session_state(self):
        path = self.transcript(content="#nomem")
        record = self.record("orphan-uuid", transcript_path=str(path), source_file="notes/orphan.md", source_agent="agy")
        provider = Provider(consolidation())
        self.batch(provider)
        self.assertFalse(provider.calls)
        self.assertIsNone(self.engine.get_record(record.id))

    def test_nomem_added_during_stage2_never_publishes_or_consolidates(self):
        path = self.transcript()
        run_scan(memory_home=self.home, config=self.cfg, provider_override=Provider(extraction(category="rollout")))
        provider = Provider(consolidation(group("Private", "", "private leaked material")),
                            lambda: self.append_turn(path, "#nomem"))
        self.assertEqual(self.batch(provider)["status"], "skipped_privacy_changed")
        self.assertIsNone(self.engine.get_record("agy:conversation"))
        self.assertEqual(self.engine.read_l1_handbook(), "")
        self.assertTrue(self.state.get_session_state("agy:conversation")["ignored"])

    def test_mixed_batch_discards_whole_contaminated_patch_but_keeps_valid_dirty(self):
        path = self.transcript()
        run_scan(memory_home=self.home, config=self.cfg, provider_override=Provider(extraction(category="rollout")))
        valid = self.record("valid", summary="safe finding")
        before = (self.engine.read_l0_summary(), self.engine.read_l1_handbook())
        provider = Provider(consolidation(group("Mixed", "", "private and safe")), lambda: self.append_turn(path, "#nomem"))
        result = self.batch(provider)
        self.assertEqual(result["processed_count"], 0)
        self.assertIsNone(self.engine.get_record("agy:conversation"))
        self.assertIsNone(self.engine.get_record(valid.id).consolidated_at)
        self.assertEqual((self.engine.read_l0_summary(), self.engine.read_l1_handbook()), before)

    def test_ignore_state_changed_during_stage2_is_rechecked(self):
        self.transcript()
        run_scan(memory_home=self.home, config=self.cfg, provider_override=Provider(extraction(category="rollout")))
        provider = Provider(consolidation(), lambda: self.state.set_ignored("agy:conversation", ignored=True))
        self.assertEqual(self.batch(provider)["status"], "skipped_privacy_changed")
        self.assertIsNone(self.engine.get_record("agy:conversation"))

    def test_migrated_identity_is_rechecked_after_stage2(self):
        record, path = self.legacy_note()
        provider = Provider(consolidation(group("Private", "", "private material")),
                            lambda: self.append_turn(path, "#nomem"))
        self.assertEqual(self.batch(provider)["status"], "skipped_privacy_changed")
        self.assertIsNone(self.engine.get_record(record.id))
        self.assertTrue(self.state.get_session_state("legacy")["ignored"])


class SectionConsolidationTests(Sandbox):
    def strategy(self, old, proposed, records=(), superseded=(), allow_shrink=False):
        provider = Provider(consolidation(proposed))
        result = get_strategy("three_tier").run_consolidation(
            provider=provider, dirty_records=list(records), superseded_records=list(superseded),
            current_l0_summary="## General Tips\n", current_l1_handbook=old, allow_shrink=allow_shrink)
        return result, provider

    def test_prompt_scopes_body_and_keeps_complete_catalog_and_untouched_bytes(self):
        a = group("Alpha", "/projects/alpha", "old alpha conclusion")
        b = group("Beta", "/projects/beta", "unrelated-secret-detail " * 20)
        old = "# Handbook\n\nOriginal preface.\n\n" + a + "\n" + b + "\n# Appendix\nUnchanged appendix.\n"
        record = MemoryRecord(id="n", slug="alpha-fix", source_agent="manual", category="note", title="Alpha fix", workspace="/projects/alpha")
        result, provider = self.strategy(old, group("alpha", "/projects/alpha", "new alpha conclusion"), [record])
        self.assertIn("Alpha", provider.calls[0]["user_prompt"])
        self.assertIn('"title": "Beta"', provider.calls[0]["user_prompt"])
        self.assertNotIn("unrelated-secret-detail", provider.calls[0]["user_prompt"])
        self.assertIn(b, result.updated_l1_handbook)
        self.assertIn("# Appendix\nUnchanged appendix.\n", result.updated_l1_handbook)
        self.assertIn("# Task Group: Alpha\n", result.updated_l1_handbook)
        self.assertIn("new alpha conclusion", result.updated_l1_handbook)

    def test_global_rule_empty_delta_keeps_entire_l1_identical(self):
        old = "# Handbook\n\n" + group("Beta", "/projects/beta", "keep every byte") + "\n# Appendix\nStay.\n"
        record = MemoryRecord(id="remember-global", slug="global", category="preference", source_agent="manual", title="Global preference")
        result, _ = self.strategy(old, "", [record])
        self.assertEqual(result.updated_l1_handbook, old)

    def test_full_legacy_output_merges_in_place_and_appends_new_group(self):
        a = group("Alpha", "/projects/alpha", "old alpha")
        b = group("Beta", "/projects/beta", "old beta")
        record = MemoryRecord(id="n", slug="alpha", title="alpha", source_agent="manual", category="note", workspace="/projects/alpha")
        proposed = "# Rewritten preface\n" + group("Alpha", "/projects/alpha", "new alpha") + b + group("Gamma", "/projects/gamma", "new gamma")
        result, _ = self.strategy("# Original preface\n" + a + b, proposed, [record])
        self.assertTrue(result.updated_l1_handbook.startswith("# Original preface\n"))
        self.assertIn("new alpha", result.updated_l1_handbook)
        self.assertIn(b, result.updated_l1_handbook)
        self.assertTrue(result.updated_l1_handbook.index("Alpha") < result.updated_l1_handbook.index("Beta") < result.updated_l1_handbook.index("Gamma"))

    def test_full_legacy_output_cannot_rewrite_unaffected_group(self):
        old = group("Alpha", "/projects/alpha", "old alpha") + group("Beta", "/projects/beta", "unrelated body " * 30)
        record = MemoryRecord(id="n", slug="alpha", title="alpha", source_agent="manual", category="note", workspace="/projects/alpha")
        proposed = group("Alpha", "/projects/alpha", "new alpha") + group("Beta", "/projects/beta", "short")
        result, _ = self.strategy(old, proposed, [record])
        self.assertIn(group("Beta", "/projects/beta", "unrelated body " * 30), result.updated_l1_handbook)

    def test_explicit_reference_routes_workspace_free_record(self):
        old = group("Evidence", "", "old verified fact", "- `evidence-id`")
        record = MemoryRecord(id="evidence-id", slug="generic", title="generic", category="rollout", source_agent="manual")
        result, provider = self.strategy(old, group("Evidence", "", "updated verified fact"), [record])
        self.assertIn("old verified fact", provider.calls[0]["user_prompt"])
        self.assertIn("updated verified fact", result.updated_l1_handbook)

    def test_metadata_and_links_cannot_mask_empty_narrative(self):
        old = group("Alpha", "/projects/alpha", "Important deployment invariant", "- `old-id`")
        record = MemoryRecord(id="n", slug="alpha", title="Alpha", category="note", source_agent="manual", workspace="/projects/alpha")
        with self.assertRaises(SafetyGateError):
            self.strategy(old, group("Alpha", "/projects/alpha", "", "- `old-id`"), [record])

    def test_catastrophic_shrink_rejects_before_marking_dirty_clean(self):
        old = group("Alpha", "/projects/alpha", "Critical invariant. " * 20)
        self.engine.apply_consolidation_patch(ConsolidationPatch("## General Tips\n", old))
        record = self.record("n", workspace="/projects/alpha", summary="alpha")
        with self.assertRaises(SafetyGateError):
            self.batch(Provider(consolidation(group("Alpha", "/projects/alpha", "short replacement"))))
        self.assertEqual(self.engine.read_l1_handbook(), old)
        self.assertIsNone(self.engine.get_record(record.id).consolidated_at)

    def test_same_group_explicit_supersession_allows_reduced_nonempty_narrative(self):
        old = group("Alpha", "/projects/alpha", "Obsolete fact. " * 30, "- `old-id`")
        prior = MemoryRecord(id="old-id", slug="old", source_agent="manual", category="note", title="old", workspace="/projects/alpha")
        data = extraction("correct fact", workspace="/projects/alpha", category="note", superseded=[prior.id])
        record = MemoryRecord(id="remember-new", slug="new", source_agent="manual", category="note", title="new", workspace="/projects/alpha", raw_memory=json.dumps(data))
        result, _ = self.strategy(old, group("Alpha", "/projects/alpha", "Correct replacement fact."), [record], [prior])
        self.assertIn("Correct replacement fact.", result.updated_l1_handbook)
        self.assertEqual(result.revoked_l1_groups, ["Alpha"])

    def test_storage_gate_rejects_empty_existing_group_and_allow_shrink_is_explicit(self):
        old = group("Alpha", "/projects/alpha", "Critical fact. " * 20)
        self.engine.apply_consolidation_patch(ConsolidationPatch("", old))
        new = group("Alpha", "/projects/alpha", "")
        with self.assertRaises(SafetyGateError):
            self.engine.apply_consolidation_patch(ConsolidationPatch("", new))
        self.assertEqual(self.engine.read_l1_handbook(), old)
        self.engine.apply_consolidation_patch(ConsolidationPatch("", new), allow_shrink=True)
        self.assertEqual(self.engine.read_l1_handbook(), new)

    def test_section_replacement_without_trailing_newline_keeps_next_heading_active(self):
        a = group("Alpha", "/projects/alpha", "old alpha")
        b = group("Beta", "/projects/beta", "beta stays active")
        old = a + "\n" + b
        self.engine.apply_consolidation_patch(ConsolidationPatch("## General Tips\n", old))
        record = self.record("n", workspace="/projects/alpha", summary="alpha update")
        no_trailing_nl = group("Alpha", "/projects/alpha", "updated alpha").rstrip("\r\n")
        self.batch(Provider(consolidation(no_trailing_nl)))
        merged = self.engine.read_l1_handbook()
        self.assertIn("\n# Task Group: Beta\n", merged)
        beta_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "task_group:Beta"))
        self.assertEqual(self.engine.get_record(beta_id).is_active, 1)

    def test_narrative_gate_rejects_dropped_active_group_when_required(self):
        old = group("Alpha", "/projects/alpha", "alpha") + "\n" + group("Beta", "/projects/beta", "beta")
        with self.assertRaises(SafetyGateError):
            validate_l1_narratives(old, group("Alpha", "/projects/alpha", "alpha"), require_all_active=True)

    def test_allow_shrink_passes_full_l1_context_and_full_output_contract(self):
        a = group("Alpha", "/projects/alpha", "alpha detail")
        b = group("Beta", "/projects/beta", "untouched-beta-full-text")
        old = a + "\n" + b
        record = MemoryRecord(id="n", slug="alpha", title="Alpha", category="note", source_agent="manual", workspace="/projects/alpha")
        result, provider = self.strategy(old, old, [record], allow_shrink=True)
        self.assertIn("untouched-beta-full-text", provider.calls[0]["user_prompt"])
        self.assertIn("allow_shrink full-handbook compaction mode", provider.calls[0]["system_prompt"])
        self.assertNotIn("L1 uses section-scoped incremental merge", provider.calls[0]["system_prompt"])
        self.assertIn("untouched-beta-full-text", result.updated_l1_handbook)


class SupersessionAndReindexTests(Sandbox):
    def remember_record(self, rid, summary, superseded=(), **kwargs):
        return self.record(rid, summary=summary, category="preference", data=extraction(summary, superseded=superseded), **kwargs)

    def test_same_batch_explicit_dirty_supersession_retires_old_rule(self):
        self.remember_record("remember-old", "old rule")
        self.remember_record("remember-new", "new rule", ["remember-old"])
        self.batch()
        self.assertFalse(self.engine.get_record("remember-old").is_active)
        self.assertTrue(self.engine.get_record("remember-new").is_active)
        self.assertNotIn("old rule", self.engine.read_l0_summary())
        self.assertIn("new rule", self.engine.read_l0_summary())
        self.assertEqual(self.engine.count_dirty_records(), 0)

    def test_same_batch_explicit_chain_and_cycles(self):
        self.remember_record("remember-a", "rule a")
        self.remember_record("remember-b", "rule b", ["remember-a"])
        self.remember_record("remember-c", "rule c", ["remember-b"])
        self.remember_record("remember-x", "rule x", ["remember-y"])
        self.remember_record("remember-y", "rule y", ["remember-x"])
        self.batch()
        for rid in ("remember-a", "remember-b"):
            self.assertFalse(self.engine.get_record(rid).is_active)
        for rid in ("remember-c", "remember-x", "remember-y"):
            self.assertTrue(self.engine.get_record(rid).is_active)
        self.assertNotIn("rule a", self.engine.read_l0_summary())
        self.assertNotIn("rule b", self.engine.read_l0_summary())

    def test_same_batch_supersession_cannot_retire_newer_record(self):
        future = int(time.time()) + 20
        self.remember_record("remember-future", "future rule", updated_at=future)
        self.remember_record("remember-past", "past rule", ["remember-future"])
        self.batch()
        self.assertTrue(self.engine.get_record("remember-future").is_active)

    def test_active_project_slug_never_deactivates_other_project(self):
        a = self.record("a", slug="shared-name", workspace="/projects/a")
        b = self.record("b", slug="shared-name", workspace="/projects/b")
        run_remember(instruction="update project a", workspace="/projects/a", memory_home=self.home,
                     config=self.cfg, sync_targets=False,
                     stage1_provider_override=Provider(extraction(workspace="/projects/a", category="note", superseded=["shared-name"])),
                     stage2_provider_override=Provider(consolidation()))
        self.assertFalse(self.engine.get_record(a.id).is_active)
        self.assertTrue(self.engine.get_record(b.id).is_active)

    def test_ambiguous_parent_workspace_slug_is_rejected_but_exact_id_wins(self):
        a = self.record("a", slug="same", workspace="/projects/a")
        b = self.record("b", slug="same", workspace="/projects/b")
        source = MemoryRecord(id="new", source_agent="manual", slug="new", category="note", title="new", workspace="/projects")
        self.assertEqual(resolve_superseded_records(source, ["same"], [a, b]), [])
        self.assertEqual([r.id for r in resolve_superseded_records(source, [a.id], [a, b])], [a.id])
        source.workspace = ""
        self.assertEqual(resolve_superseded_records(source, ["same"], [a, b]), [])

    def test_canonical_id_deactivation_does_not_match_another_records_slug(self):
        self.record("exact-id")
        self.record("unrelated", slug="exact-id")
        self.assertEqual(self.engine.deactivate_by_slugs(["exact-id"]), 1)
        self.assertTrue(self.engine.get_record("unrelated").is_active)

    def test_reindex_clears_stale_extracted_fields_and_is_idempotent(self):
        record = self.remember_record("remember-edit", "old rule")
        self.engine.mark_consolidated([record.id])
        path = self.home / record.source_file
        path.write_text(path.read_text().replace("\nold rule\n", "\nnew rule\n"))
        self.engine.reindex_from_markdown()
        current = self.engine.get_record(record.id)
        data = json.loads(current.raw_memory)
        self.assertEqual(data["rollout_summary"], "new rule")
        self.assertEqual(data["extracted_preferences"], [])
        self.assertEqual(data["extracted_tips"], [])
        self.engine.reindex_from_markdown()
        self.assertEqual(self.engine.get_record(record.id).raw_memory, current.raw_memory)
        self.batch()
        self.assertNotIn("old rule", self.engine.read_l0_summary())

    def test_reindex_accepts_explicit_replacement_fields_from_frontmatter(self):
        record = self.remember_record("remember-edit", "old rule")
        path = self.home / record.source_file
        text = path.read_text().replace("\nold rule\n", "\nnew rule\n")
        text = text.replace("\n---\n", '\nextracted_preferences: ["new rule"]\n---\n', 1)
        path.write_text(text)
        self.engine.reindex_from_markdown()
        self.assertEqual(json.loads(self.engine.get_record(record.id).raw_memory)["extracted_preferences"], ["new rule"])


class UIAndSyncTests(Sandbox):
    def start_server(self):
        server = create_ui_server(memory_home=self.home, config=self.cfg)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        def close():
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()
        self.addCleanup(close)
        self.base = "http://127.0.0.1:" + str(server.server_address[1])

    def http(self, path, method="GET", data=None):
        request = urllib.request.Request(self.base + "/api/" + path, method=method,
                                         data=json.dumps(data).encode() if data is not None else None,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.load(exc)
            finally:
                exc.close()

    def test_stale_rules_return_409_without_overwriting_new_rule(self):
        self.engine.save_rules(tips=["initial"], preferences=[])
        self.start_server()
        _, old = self.http("rules")
        run_remember(instruction="new invariant", memory_home=self.home, config=self.cfg,
                     stage1_provider_override=Provider(extraction("new invariant", category="tip")))
        status, message = self.http("rules", "PUT", {"tips": ["initial", "manual"], "preferences": [], "expected_version": old["version"]})
        self.assertEqual(status, 409)
        self.assertIn("刷新", message["error"])
        self.assertIn("new invariant", self.engine.read_l0_summary())
        _, fresh = self.http("rules")
        self.assertEqual(self.http("rules", "PUT", {"tips": fresh["tips"], "preferences": [], "expected_version": fresh["version"]})[0], 200)

    def test_document_version_detects_same_second_and_external_file_edits(self):
        record = self.record("doc", summary="original")
        self.start_server()
        _, payload = self.http("memories/doc")
        version = payload["record"]["version"]
        record.summary = "concurrent edit"
        self.engine.upsert_record(record)
        self.assertEqual(self.http("memories/doc", "PUT", {"body": "stale overwrite", "expected_version": version})[0], 409)
        _, fresh = self.http("memories/doc")
        path = self.home / record.source_file
        path.write_text(path.read_text() + "external edit\n")
        self.assertEqual(self.http("memories/doc", "PUT", {"body": "stale", "expected_version": fresh["record"]["version"]})[0], 409)

    def test_fresh_document_put_returns_new_version_and_recall_does_not_conflict(self):
        self.record("doc", summary="original")
        self.start_server()
        _, payload = self.http("memories/doc")
        version = payload["record"]["version"]
        self.engine.get_record("doc", bump_recall=True)
        status, saved = self.http("memories/doc", "PUT", {"body": "changed", "expected_version": version})
        self.assertEqual(status, 200)
        self.assertNotEqual(saved["record"]["version"], version)
        self.assertEqual(self.http("memories/doc", "PUT", {"body": "again", "expected_version": saved["record"]["version"]})[0], 200)
        self.assertEqual(self.http("memories/doc", "PUT", {"body": "legacy client"})[0], 200)

    def bad_sync_target(self):
        target = self.root / "AGENTS.md"
        target.write_text("<!-- BEGIN TRIMEMORY -->\ninvalid markers")
        self.cfg.instruction_targets = [str(target)]
        return target

    def retry_without_llm(self, target):
        self.assertTrue(self.state.load()["instruction_sync_pending"])
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(self.state.load()["instruction_sync_failures"][0]["status"], "invalid_markers")
        target.write_text("Host instructions\n")
        with patch("trimemory.providers.create_provider", side_effect=AssertionError("retry must not initialize LLM")):
            result = run_consolidate(memory_home=self.home, config=self.cfg)
        self.assertEqual(result["status"], "sync_retried")
        self.assertFalse(self.state.load()["instruction_sync_pending"])
        self.assertIn("<!-- END TRIMEMORY -->", target.read_text())

    def test_failed_batch_sync_retries_on_clean_next_run(self):
        target = self.bad_sync_target()
        self.record("n")
        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=Provider(consolidation()))
        self.retry_without_llm(target)

    def test_failed_fast_remember_sync_retries_on_clean_next_run(self):
        target = self.bad_sync_target()
        run_remember(instruction="remember", memory_home=self.home, config=self.cfg,
                     stage1_provider_override=Provider(extraction()))
        self.retry_without_llm(target)

    def test_failed_ui_rule_sync_retries_on_clean_next_run(self):
        target = self.bad_sync_target()
        self.start_server()
        self.assertEqual(self.http("rules", "PUT", {"tips": ["rule"], "preferences": []})[0], 200)
        self.retry_without_llm(target)

    def test_all_non_success_sync_results_remain_pending(self):
        for status in ("error", "invalid_markers", "skipped_missing_dir"):
            self.state.record_instruction_sync([{"status": status, "target": "sandbox"}])
            self.assertTrue(self.state.load()["instruction_sync_pending"])
        self.state.record_instruction_sync([{"status": "updated"}, {"status": "unchanged"}])
        self.assertFalse(self.state.load()["instruction_sync_pending"])

    def test_privacy_purge_to_clean_still_retries_pending_sync_without_llm(self):
        target = self.bad_sync_target()
        target.write_text("Host instructions\n")
        self.state.record_instruction_sync([{"status": "error"}])
        self.record("agy:ignored")
        self.state.set_ignored("agy:ignored", ignored=True)
        with patch("trimemory.providers.create_provider", side_effect=AssertionError("no LLM")):
            result = run_consolidate(memory_home=self.home, config=self.cfg)
        self.assertEqual(result["status"], "sync_retried")
        self.assertFalse(self.state.load()["instruction_sync_pending"])

    def test_search_only_orphans_are_browsable_separately_from_attachable(self):
        self.engine.apply_consolidation_patch(ConsolidationPatch("", group("Alpha", "/projects/alpha", "Alpha facts")))
        for rid, ws in (("alpha-fix", "/projects/alpha"), ("unscoped", ""), ("other-topic", "/projects/other")):
            record = self.record(rid, workspace=ws)
            self.engine.mark_consolidated([record.id])
        report = self.engine.audit_hierarchy()
        self.assertEqual(report["attachable_orphan_count"], 1)
        self.assertEqual(report["search_only_orphan_count"], 2)
        self.assertEqual({r["id"] for r in report["search_only_orphan_records"]}, {"unscoped", "other-topic"})
        self.start_server()
        self.assertEqual(self.http("audit")[1]["search_only_orphan_count"], 2)


class HookAndInstallTests(Sandbox):
    def test_many_links_open_large_file_once_and_detect_last_dead_link(self):
        target = self.root / "large source.py"
        target.write_text("# source line\n" * 20000)
        transcript = self.root / "transcript.jsonl"
        content = "\n".join([f"[source]({target.as_uri()}#L12000)"] * 40 + [f"[missing]({(self.root / 'missing.py').as_uri()})"])
        transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": content}) + "\n")
        opens = []
        original = Path.open
        def opened(path, *args, **kwargs):
            if path == target:
                opens.append(path)
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", opened), patch("trimemory.output_link_audit.tempfile.gettempdir", return_value=str(self.root)):
            result = output_link_audit.verify_output({"conversationId": "large-links", "transcriptPath": str(transcript),
                                                      "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        self.assertEqual(result["decision"], "continue")
        self.assertIn("missing.py", result["reason"])
        self.assertEqual(len(opens), 1)

    def test_installer_deploys_identical_hook_and_skill_in_sandbox(self):
        config = self.root / ".gemini/config"
        codex_dir = self.root / ".codex"
        config.mkdir(parents=True)
        codex_dir.mkdir(parents=True)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([str(ROOT / "install.sh")], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((config / "scripts/verify_final_output.py").read_bytes(), (ROOT / "src/trimemory/output_link_audit.py").read_bytes())
        self.assertEqual((config / "skills/trimemory/SKILL.md").read_bytes(), (ROOT / "skills/trimemory/SKILL.md").read_bytes())
        self.assertEqual((config / "skills/trimemory/SKILL.zh-CN.md").read_bytes(), (ROOT / "skills/trimemory/SKILL.zh-CN.md").read_bytes())
        self.assertEqual((codex_dir / "skills/trimemory/SKILL.md").read_bytes(), (ROOT / "skills/trimemory/SKILL.md").read_bytes())
        self.assertEqual((codex_dir / "skills/trimemory/SKILL.zh-CN.md").read_bytes(), (ROOT / "skills/trimemory/SKILL.zh-CN.md").read_bytes())
        self.assertIn("trimemory search", (config / "skills/trimemory/SKILL.md").read_text())
        self.assertIn("trimemory search", (config / "skills/trimemory/SKILL.zh-CN.md").read_text())


if __name__ == "__main__":
    unittest.main()
