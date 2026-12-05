from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase
from trimemory.models import ConsolidationPatch, MemoryRecord
from trimemory.output_link_audit import _LINK_RE, _link_error, _without_fences, verify_output
from trimemory.storage.engine import StorageEngine
from trimemory.sync_targets import sync_instruction_targets


class StorageGovernanceOptimizationsTests(IsolatedMemoryTestCase):
    def _record(
        self,
        rid: str,
        *,
        slug: str | None = None,
        title: str | None = None,
        category: str = "note",
        workspace: str = "/repo/alpha",
        applicability: str = "universal",
        summary: str = "summary text",
        raw_memory: str = "",
        tags: list[str] | None = None,
        is_active: int = 1,
        clean_status: str = "active",
        updated_at: int = 1700000000,
        valid_from: int = 1700000000,
        source_file: str | None = None,
    ) -> MemoryRecord:
        return MemoryRecord(
            id=rid,
            source_agent="codex",
            slug=slug or rid,
            category=category,
            title=title or f"Title {rid}",
            workspace=workspace,
            tags=tags if tags is not None else [],
            summary=summary,
            raw_memory=raw_memory,
            source_file=source_file,
            created_at=1700000000,
            updated_at=updated_at,
            valid_from=valid_from,
            is_active=is_active,
            clean_status=clean_status,
            applicability=applicability,
        )

    def test_compile_view_filters_client_specific_whats_in_memory_entries(self) -> None:
        shared_l0 = (
            "## User preferences\n"
            "- Always verify outputs.\n\n"
            "## General Tips\n"
            "- Use atomic restarts.\n\n"
            "## What's in Memory\n"
            "- 按需下钻：读取 `MEMORY.md`。\n\n"
            "### 多领域混合 (/repo/mixed)\n"
            "- L1 `MEMORY.md` → `# Task Group: NovaProxy 架构、上游同步`、`# Task Group: Antigravity 客户端汉化`（`agy_only`）、"
            "`# Task Group: Codex 自动化`（`codex_only`，含 `runbooks/codex-auto/SKILL.md`）、"
            "`# Task Group: 本地记忆中心 (trimemory)`\n"
            "- 核心 L2 手册：`runbooks/codex_only_rules.json`、`runbooks/shared-guide/SKILL.md`\n\n"
            "### Codex 专属领域 (/repo/codex-only)\n"
            "- L1 `MEMORY.md` → `# Task Group: Codex 专属` (`codex_only`)\n"
            "  - 补充细节：nested line\n"
            "- 核心 L2 手册：`runbooks/codex-helper/SKILL.md`（`codex_only`）\n\n"
            "### AGY 专属领域 (/repo/agy-only)\n"
            "- L1 `MEMORY.md` → `# Task Group: AGY 专属`（`agy_only`）\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            engine = StorageEngine(tmp)
            engine.ensure_seed_files()
            patch = ConsolidationPatch(
                updated_l0_summary=shared_l0,
                updated_l0_agy="",
                updated_l0_codex="",
                updated_l1_handbook="# Task Group: Placeholder\n- [workspace: /repo/mixed]\n\n## 关联 L2 档案\n",
                tips_list=["Use atomic restarts."],
                preferences_list=["Always verify outputs."],
                processed_ids=[],
                changelog="client routing filter test",
            )
            engine.apply_consolidation_patch(patch, allow_shrink=True)

            shared_view = engine.read_l0_summary("shared")
            agy_view = engine.read_l0_summary("agy")
            codex_view = engine.read_l0_summary("codex")

            self.assertIn("Antigravity 客户端汉化", shared_view)
            self.assertIn("Codex 自动化", shared_view)

            self.assertIn("NovaProxy 架构、上游同步", agy_view)
            self.assertIn("Antigravity 客户端汉化", agy_view)
            self.assertIn("本地记忆中心 (trimemory)", agy_view)
            self.assertIn("codex_only_rules.json", agy_view)
            self.assertNotIn("Codex 自动化", agy_view)
            self.assertNotIn("Codex 专属领域", agy_view)
            self.assertNotIn("补充细节：nested line", agy_view)
            self.assertNotIn("codex-helper/SKILL.md", agy_view)

            self.assertIn("NovaProxy 架构、上游同步", codex_view)
            self.assertIn("Codex 自动化", codex_view)
            self.assertIn("Codex 专属领域", codex_view)
            self.assertNotIn("Antigravity 客户端汉化", codex_view)
            self.assertNotIn("AGY 专属领域", codex_view)

            # Fallback read_l0_summary when compiled client view file is absent
            (engine.memory_home / "index/summary_agy.md").unlink()
            fallback_agy = engine.read_l0_summary("agy")
            self.assertNotIn("Codex 自动化", fallback_agy)
            self.assertIn("Antigravity 客户端汉化", fallback_agy)

            # save_rules also applies client filtering
            engine.save_rules(
                tips=["Only AGY tip"],
                preferences=["Only AGY pref"],
                view="agy_only",
            )
            saved_agy = engine.read_l0_summary("agy")
            self.assertIn("Only AGY tip", saved_agy)
            self.assertNotIn("Codex 自动化", saved_agy)

    def test_upsert_record_preserves_recall_count_last_recalled_at_and_valid_from(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = StorageEngine(tmp)
            rec = self._record(
                "rec-preserve-1",
                slug="preserve-slug",
                summary="initial summary",
                valid_from=1700000123,
            )
            engine.upsert_record(rec, write_markdown=True)
            with engine._connect() as conn:
                conn.execute(
                    "UPDATE memories SET recall_count=7, last_recalled_at=1700000999 WHERE id=?",
                    ("rec-preserve-1",),
                )
                conn.commit()

            # Simulate re-scan constructing a new MemoryRecord with default recall/valid_from
            rescan = MemoryRecord(
                id="rec-preserve-1",
                source_agent="codex",
                slug="preserve-slug",
                category="note",
                title="Updated Title",
                workspace="/repo/alpha",
                summary="updated summary on rescan",
                updated_at=1700001200,
                recall_count=0,
                last_recalled_at=None,
                valid_from=0,
            )
            stored = engine.upsert_record(rescan, write_markdown=True)
            self.assertEqual(stored.recall_count, 7)
            self.assertEqual(stored.last_recalled_at, 1700000999)
            self.assertEqual(stored.valid_from, 1700000123)
            self.assertEqual(stored.created_at, 1700000000)

            fetched = engine.get_record("rec-preserve-1")
            assert fetched is not None
            self.assertEqual(fetched.recall_count, 7)
            self.assertEqual(fetched.last_recalled_at, 1700000999)
            self.assertEqual(fetched.valid_from, 1700000123)

    def test_legacy_fts_triggers_upgrade_rebuild_and_exclude_json_raw_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db_dir = home / "storage"
            db_dir.mkdir(parents=True)
            db_path = db_dir / "memory.sqlite"
            # Seed legacy schema & triggers that blindly indexed raw_memory JSON blobs
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE memories (
                  id TEXT PRIMARY KEY, source_agent TEXT NOT NULL DEFAULT 'agy', slug TEXT NOT NULL,
                  category TEXT NOT NULL, title TEXT NOT NULL, workspace TEXT NOT NULL DEFAULT '',
                  tags TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL, raw_memory TEXT NOT NULL DEFAULT '',
                  source_file TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                  consolidated_at INTEGER, recall_count INTEGER NOT NULL DEFAULT 0, last_recalled_at INTEGER,
                  valid_from INTEGER NOT NULL, valid_to INTEGER, is_active INTEGER NOT NULL DEFAULT 1,
                  clean_status TEXT NOT NULL DEFAULT 'active',
                  applicability TEXT NOT NULL DEFAULT 'unknown', source_sha256 TEXT NOT NULL DEFAULT '',
                  transcript_path TEXT NOT NULL DEFAULT ''
                );
                CREATE VIRTUAL TABLE memories_fts USING fts5(
                  id UNINDEXED, slug, title, tags, workspace, summary, raw_memory, tokenize='trigram'
                );
                CREATE TRIGGER memories_ai AFTER INSERT ON memories
                WHEN new.is_active=1 AND new.clean_status='active' BEGIN
                  INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory)
                  VALUES(new.id,new.slug,new.title,new.tags,new.workspace,new.summary,new.raw_memory);
                END;
                CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN
                  DELETE FROM memories_fts WHERE id=old.id;
                  INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory)
                  SELECT new.id,new.slug,new.title,new.tags,new.workspace,new.summary,new.raw_memory
                  WHERE new.is_active=1 AND new.clean_status='active';
                END;
                CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
                  DELETE FROM memories_fts WHERE id=old.id;
                END;
                INSERT INTO memories(
                  id, source_agent, slug, category, title, workspace, tags, summary, raw_memory,
                  source_file, created_at, updated_at, valid_from, is_active, clean_status, applicability
                ) VALUES (
                  'legacy-json-1', 'codex', 'clean-deploy', 'note', 'Clean Deploy', '/repo/alpha', '[]',
                  'clean deployment checklist',
                  '{"superseded_slugs": ["legacy_secret_json_only_tok"], "rollout_summary": "clean deployment checklist"}',
                  NULL, 1700000000, 1700000000, 1700000000, 1, 'active', 'universal'
                );
                INSERT INTO memories(
                  id, source_agent, slug, category, title, workspace, tags, summary, raw_memory,
                  source_file, created_at, updated_at, valid_from, is_active, clean_status, applicability
                ) VALUES (
                  'legacy-prose-1', 'codex', 'prose-doc', 'note', 'Prose Doc', '/repo/alpha', '[]',
                  'short overview',
                  'Legacy prose body with prose_only_searchable_tok kept intact.',
                  NULL, 1700000000, 1700000000, 1700000000, 1, 'active', 'universal'
                );
                """
            )
            legacy_hits = conn.execute(
                "SELECT id FROM memories_fts WHERE memories_fts MATCH '\"legacy_secret_json_only_tok\"'"
            ).fetchall()
            self.assertEqual([row[0] for row in legacy_hits], ["legacy-json-1"])
            conn.close()

            engine = StorageEngine(home)
            self.assertEqual(engine.search("legacy_secret_json_only_tok"), [])
            self.assertEqual([r.id for r in engine.search("clean deployment checklist")], ["legacy-json-1"])
            prose_hits = engine.search("prose_only_searchable_tok")
            self.assertEqual([r.id for r in prose_hits], ["legacy-prose-1"])
            self.assertIn("prose_only_searchable_tok", prose_hits[0].matched_snippet)

            # New writes also exclude JSON raw_memory from FTS5
            engine.upsert_record(
                self._record(
                    "new-json-2",
                    summary="new clean summary",
                    raw_memory='{"extracted_tips": ["fresh_json_only_secret_tok"]}',
                ),
                write_markdown=False,
            )
            self.assertEqual(engine.search("fresh_json_only_secret_tok"), [])

            # Reopening a second StorageEngine preserves upgraded triggers cleanly
            engine2 = StorageEngine(home)
            with engine2._connect() as c2:
                trig_sql = {
                    row["name"]: row["sql"]
                    for row in c2.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ('memories_ai', 'memories_au')"
                    )
                }
            self.assertIn("substr(ltrim(new.raw_memory)", trig_sql["memories_ai"].lower())
            self.assertIn("substr(ltrim(new.raw_memory)", trig_sql["memories_au"].lower())

    def test_search_bm25_weights_zero_floor_and_and_to_or_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = StorageEngine(tmp)
            # 1. BM25 column weight ordering: title match should outrank prose raw_memory match
            engine.upsert_record(
                self._record(
                    "hit-raw",
                    slug="generic-doc",
                    title="Generic Title",
                    summary="general notes",
                    raw_memory="Details covering quantumbridge protocol configuration.",
                    workspace="",
                ),
                write_markdown=False,
            )
            engine.upsert_record(
                self._record(
                    "hit-title",
                    slug="another-doc",
                    title="Quantumbridge Protocol",
                    summary="unrelated brief",
                    raw_memory="",
                    workspace="",
                ),
                write_markdown=False,
            )
            weighted = engine.search("quantumbridge")
            self.assertEqual([r.id for r in weighted], ["hit-title", "hit-raw"])

            # 2. Sub-1e-6 BM25 scores are not flattened to a 1e-6 floor
            self.assertLess(weighted[1].score, 1e-6)
            self.assertGreater(weighted[1].score, 0.0)
            self.assertGreater(weighted[0].score, weighted[1].score)

            # 3. Strict AND first, OR fallback only when AND yields 0 FTS hits, penalized vs AND
            engine.upsert_record(
                self._record(
                    "exact-and",
                    slug="exact-slug",
                    title="Exact Hit",
                    summary="Contains alphatoken and betatoken together.",
                    raw_memory='{"superseded_slugs": ["gammatoken"]}',
                    workspace="/repo/other",
                ),
                write_markdown=False,
            )
            engine.upsert_record(
                self._record(
                    "partial-or",
                    slug="partial-slug",
                    title="Partial Hit",
                    summary="Contains alphatoken only here.",
                    workspace="/repo/alpha",
                ),
                write_markdown=False,
            )
            with engine._connect() as conn:
                conn.execute("UPDATE memories SET recall_count=20 WHERE id=?", ("partial-or",))
                conn.commit()

            strict_hits = engine.search("alphatoken betatoken", workspace="/repo/alpha")
            self.assertEqual([r.id for r in strict_hits], ["exact-and"])

            fallback_hits = engine.search("alphatoken missingtoken", workspace="/repo/alpha")
            self.assertEqual([r.id for r in fallback_hits], ["partial-or", "exact-and"])
            self.assertGreater(strict_hits[0].score, fallback_hits[0].score)

            # 4. matched_snippet prefers clean summary over JSON raw_memory even when first token isn't in summary
            snippet_hits = engine.search("gammatoken betatoken")
            # JSON token fails strict AND? Wait: gammatoken is only in JSON -> strict AND returns [],
            # fallback OR returns exact-and via betatoken!
            self.assertEqual([r.id for r in snippet_hits], ["exact-and"])
            self.assertIn("betatoken", snippet_hits[0].matched_snippet)
            self.assertNotIn("superseded_slugs", snippet_hits[0].matched_snippet)

    def test_audit_hierarchy_validates_bare_slug_workspace_applicability_and_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = StorageEngine(tmp)
            engine.ensure_seed_files()
            engine.upsert_record(
                MemoryRecord(
                    id="id-beta", source_agent="codex", slug="beta-slug", category="note",
                    title="Beta Note", workspace="/repo/beta", summary="beta", consolidated_at=1700000000,
                    applicability="universal",
                ),
                write_markdown=False,
            )
            engine.upsert_record(
                MemoryRecord(
                    id="id-agy", source_agent="agy", slug="agy-tool", category="note",
                    title="AGY Tool", workspace="/repo/shared", summary="agy", consolidated_at=1700000000,
                    applicability="agy_only",
                ),
                write_markdown=False,
            )
            engine.upsert_record(
                MemoryRecord(
                    id="id-dup-1", source_agent="codex", slug="dup-slug", category="note",
                    title="Dup One", workspace="/repo/alpha", summary="one", consolidated_at=1700000000,
                    applicability="universal",
                ),
                write_markdown=False,
            )
            engine.upsert_record(
                MemoryRecord(
                    id="id-dup-2", source_agent="codex", slug="dup-slug", category="note",
                    title="Dup Two", workspace="/repo/alpha/sub", summary="two", consolidated_at=1700000000,
                    applicability="universal",
                ),
                write_markdown=False,
            )
            engine.upsert_record(
                MemoryRecord(
                    id="id-ok", source_agent="codex", slug="ok-slug", category="note",
                    title="OK Note", workspace="/repo/alpha/sub", summary="ok", consolidated_at=1700000000,
                    applicability="agy_only",
                ),
                write_markdown=False,
            )

            l1_text = (
                "# Task Group: Alpha Group\n"
                "- [workspace: /repo/alpha]\n\n"
                "## 关联 L2 档案\n"
                "- SQLite 复盘：`beta-slug`、`dup-slug`、`ok-slug`、`dup-slug` (`id-dup-1`)\n\n"
                "# Task Group: Codex Group\n"
                "- [workspace: /repo/shared]\n"
                "- [applicability: codex_only]\n\n"
                "## 关联 L2 档案\n"
                "- SQLite 复盘：`agy-tool`\n"
            )
            (engine.memory_home / "knowledge_base/memory.md").write_text(l1_text, encoding="utf-8")

            audit = engine.audit_hierarchy()
            self.assertFalse(audit["healthy"])
            reasons_by_token = {
                (item["group"], item["auth_token"]): item["reason"]
                for item in audit["dangling_l1_refs"]
            }
            self.assertEqual(reasons_by_token[("Alpha Group", "beta-slug")], "workspace_mismatch")
            self.assertEqual(reasons_by_token[("Alpha Group", "dup-slug")], "ambiguous_slug")
            self.assertEqual(reasons_by_token[("Codex Group", "agy-tool")], "applicability_mismatch")
            self.assertNotIn(("Alpha Group", "ok-slug"), reasons_by_token)
            self.assertNotIn(("Alpha Group", "id-dup-1"), reasons_by_token)

    def test_repair_hierarchy_links_guards_non_superseded_and_older_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = StorageEngine(tmp)
            engine.ensure_seed_files()
            # Archived record must NOT hijack live record with same slug
            archived_old = self._record(
                "archived-1",
                slug="shared-slug",
                workspace="/repo/alpha",
                is_active=0,
                clean_status="archived",
                updated_at=1700000100,
            )
            live_unrelated = self._record(
                "live-unrelated",
                slug="shared-slug",
                workspace="/repo/alpha",
                is_active=1,
                clean_status="active",
                updated_at=1700000500,
            )
            # Superseded record whose live same-slug candidate is OLDER must NOT repoint
            sup_newer = self._record(
                "sup-newer",
                slug="older-cand-slug",
                workspace="/repo/alpha",
                is_active=0,
                clean_status="superseded",
                updated_at=1700001000,
            )
            live_older = self._record(
                "live-older",
                slug="older-cand-slug",
                workspace="/repo/alpha",
                is_active=1,
                clean_status="active",
                updated_at=1700000500,
            )
            # Superseded record whose live same-slug candidate is NEWER SHOULD repoint
            sup_valid = self._record(
                "sup-valid",
                slug="repoint-slug",
                workspace="/repo/alpha",
                is_active=0,
                clean_status="superseded",
                updated_at=1700001000,
            )
            live_newer = self._record(
                "live-newer",
                slug="repoint-slug",
                workspace="/repo/alpha",
                is_active=1,
                clean_status="active",
                updated_at=1700002000,
            )
            for rec in (archived_old, live_unrelated, sup_newer, live_older, sup_valid, live_newer):
                engine.upsert_record(rec, write_markdown=False, mark_consolidated=True)

            l1_text = (
                "# Task Group: Alpha Ops\n"
                "- [workspace: /repo/alpha]\n\n"
                "## 关联 L2 档案\n"
                "- SQLite 复盘：`shared-slug` (`archived-1`)、`older-cand-slug` (`sup-newer`)、`repoint-slug` (`sup-valid`)\n"
            )
            (engine.memory_home / "knowledge_base/memory.md").write_text(l1_text, encoding="utf-8")

            repair = engine.repair_hierarchy_links()
            self.assertTrue(repair["changed"])
            updated_l1 = engine.read_l1_handbook()
            self.assertNotIn("archived-1", updated_l1)
            self.assertNotIn("live-unrelated", updated_l1)
            self.assertNotIn("sup-newer", updated_l1)
            self.assertNotIn("live-older", updated_l1)
            self.assertNotIn("sup-valid", updated_l1)
            self.assertIn("live-newer", updated_l1)

    def test_restore_backup_marks_instruction_sync_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "mem"
            backup_dest = root / "backup-copy"
            engine = StorageEngine(home)
            engine.ensure_seed_files()
            engine._state.record_instruction_sync([{"target": "AGENTS.md", "status": "updated"}])
            self.assertFalse(engine._state.load()["instruction_sync_pending"])

            engine.create_backup(backup_dest)
            engine.restore_backup(backup_dest)
            self.assertTrue(engine._state.load()["instruction_sync_pending"])

    def test_backup_retention_keeps_latest_20_index_sets_and_sync_target_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "mem"
            engine = StorageEngine(home)
            engine.ensure_seed_files()

            # 1. Seed 24 timestamp sets in index/.backups/, then run consolidation (25th set)
            idx_bk = home / "index/.backups"
            idx_bk.mkdir(parents=True, exist_ok=True)
            for idx in range(1, 25):
                stamp = f"1000000000000000{idx:03d}"
                (idx_bk / f"memory_summary.{stamp}.bak.md").write_text(f"l0 {idx}", encoding="utf-8")
                (idx_bk / f"memory.{stamp}.bak.md").write_text(f"l1 {idx}", encoding="utf-8")
                (idx_bk / f"summary_shared.md.{stamp}.bak").write_text(f"s {idx}", encoding="utf-8")

            patch = ConsolidationPatch(
                updated_l0_summary="## User preferences\n\n## General Tips\n- keep\n\n## What's in Memory\n",
                updated_l0_agy="",
                updated_l0_codex="",
                updated_l1_handbook="# Task Group: G\n- [workspace: /repo/g]\n\n## 关联 L2 档案\n",
                tips_list=["keep"],
                preferences_list=[],
                processed_ids=[],
                changelog="retention check",
            )
            engine.apply_consolidation_patch(patch, allow_shrink=True)
            remaining_stamps = {
                name.split(".")[1] if name.startswith(("memory.", "memory_summary.")) else name.split(".")[2]
                for name in os.listdir(idx_bk)
            }
            self.assertEqual(len(remaining_stamps), 20)
            for evicted in range(1, 6):
                ev_stamp = f"1000000000000000{evicted:03d}"
                self.assertNotIn(ev_stamp, remaining_stamps)

            # 2. Seed 25 sync updates on target A and 3 on target B -> A capped at 20, B keeps 3
            target_a = root / "target_a" / "AGENTS.md"
            target_b = root / "target_b" / "AGENTS.md"
            target_a.parent.mkdir(parents=True)
            target_b.parent.mkdir(parents=True)
            target_a.write_text("prefix a", encoding="utf-8")
            target_b.write_text("prefix b", encoding="utf-8")

            for idx in range(3):
                sync_instruction_targets(
                    targets=[str(target_b)],
                    l0_summary=f"## General Tips\n- rule b{idx}\n",
                    memory_home=home,
                )
            for idx in range(25):
                sync_instruction_targets(
                    targets=[str(target_a)],
                    l0_summary=f"## General Tips\n- rule a{idx}\n",
                    memory_home=home,
                )

            sync_bk = home / "sync/backups"
            all_sync_baks = list(sync_bk.glob("*.bak"))
            by_prefix: dict[str, list[Path]] = {}
            for p in all_sync_baks:
                pref = p.name[:-4].rsplit(".", 1)[0]
                by_prefix.setdefault(pref, []).append(p)
            self.assertEqual(sorted(len(v) for v in by_prefix.values()), [3, 20])

            # 3. Also verify create_backup keeps rolling backups trimmed to 20
            engine.create_backup()
            self.assertEqual(
                len({
                    name.split(".")[1] if name.startswith(("memory.", "memory_summary.")) else name.split(".")[2]
                    for name in os.listdir(idx_bk)
                }),
                20,
            )

    def test_output_link_audit_without_fences_handles_nested_lengths_tilde_and_line_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_file = Path(tmp) / "real.py"
            real_file.write_text("def ok_fn():\n    return 1\n", encoding="utf-8")
            missing_url = f"file://{tmp}/does_not_exist.py#L1"
            real_url = f"file://{real_file}#L1-L2"

            # Outer 4-backtick fence wraps inner 3-backtick & tilde fences without prematurely closing
            sample = "\n".join([
                "Intro line",
                "````markdown",
                "```python",
                f"[ignored-inner-1]({missing_url})",
                "```",
                "~~~",
                f"[ignored-inner-2]({missing_url})",
                "~~~",
                f"[still-inside-4-backticks]({missing_url})",
                "````",
                "~~~info~with~tilde",
                "```",
                f"[ignored-inside-tilde]({missing_url})",
                "~~",
                "~~~~",
                f"Check [ok_fn]({real_url})",
                f"````inline```` and [caught-after-inline]({missing_url})",
            ])
            stripped = _without_fences(sample)
            self.assertEqual(len(stripped.splitlines()), len(sample.splitlines()))
            self.assertEqual(stripped.splitlines()[15], f"Check [ok_fn]({real_url})")

            audit_errors = [
                err
                for m in _LINK_RE.finditer(stripped)
                for err in (_link_error(m[1], m[2], 1e12),)
                if err
            ]
            self.assertEqual(len(audit_errors), 1)
            self.assertIn(missing_url, audit_errors[0])

            # Also verify end-to-end verify_output ignores nested/tilde fences cleanly
            with tempfile.TemporaryDirectory() as audit_tmp:
                transcript = Path(audit_tmp) / "transcript.jsonl"
                safe_sample = "\n".join([
                    "````markdown",
                    "```",
                    f"[bad]({missing_url})",
                    "```",
                    "~~~",
                    f"[bad2]({missing_url})",
                    "~~~",
                    "````",
                    "~~~",
                    "```",
                    f"[bad3]({missing_url})",
                    "~~~",
                    f"Valid [ok_fn]({real_url})",
                ])
                transcript.write_text(
                    json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": safe_sample}) + "\n",
                    encoding="utf-8",
                )
                decision = verify_output({
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "executionNum": 0,
                    "conversationId": "conv-nested-fence-pass-" + str(os.getpid()),
                    "transcriptPath": str(transcript),
                })
                self.assertEqual(decision, {})


if __name__ == "__main__":
    unittest.main()
