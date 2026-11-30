"""角色自述台账（Self-Canon）与工作区备份/校验/恢复工具的单元测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from scripts.backup_workspace import (
    MANIFEST_FILENAME,
    BackupVerificationError,
    create_backup,
    prune_backups,
    restore_backup,
    verify_backup,
)
from scripts.backup_workspace import (
    main as backup_cli_main,
)

from ling.domains.persona.self_canon import (
    SELF_CANON_FILENAME,
    SelfCanonEntry,
    SelfCanonStore,
    extract_self_statements,
    reconcile_with_agenda,
    render_self_canon_hint,
)


class TestExtractSelfStatements:
    def test_extracts_first_person_facts_across_categories(self) -> None:
        reply = (
            "我今天吃了拉面，味道还不错。"
            "我刚才去了书店逛了一圈。"
            "我周末打算去看展。"
            "我比较喜欢喝拿铁，但我不太喜欢吃香菜。"
            "我以前去过京都。"
        )
        entries = extract_self_statements(
            reply,
            actor_id="ling",
            subject_id="u_alice",
            is_group=False,
        )
        by_category = {e.category: [x.statement for x in entries if x.category == e.category] for e in entries}

        assert any("吃了拉面" in s for s in by_category.get("meal", []))
        assert any("去了书店" in s for s in by_category.get("activity", []))
        assert any("打算去看展" in s for s in by_category.get("plan", []))
        assert any("喜欢喝拿铁" in s for s in by_category.get("preference", []))
        assert any("去过京都" in s for s in by_category.get("experience", []))

        assert all(e.actor_id == "ling" for e in entries)
        assert all(e.source == "reply" for e in entries)
        assert all(e.visibility == "subject_private" for e in entries)
        assert all(e.subject_id == "u_alice" for e in entries)

    def test_group_extraction_is_actor_public_without_subject_id(self) -> None:
        entries = extract_self_statements(
            "我今天吃了咖喱饭，晚点打算散步。",
            actor_id="ling",
            subject_id="u_bob",
            is_group=True,
        )
        assert len(entries) >= 1
        assert all(e.visibility == "actor_public" for e in entries)
        assert all(e.subject_id is None for e in entries)

    @pytest.mark.parametrize(
        "text",
        [
            "我今天吃了拉面吗？",
            "我周末打算去哪儿?",
            "我是不是比较喜欢喝咖啡？",
            "如果我今天吃了拉面，晚上就不吃了。",
            "要是明天不下雨，我就打算去公园。",
            "假如我以前去过北海道就好了。",
            "本来想周末去看展，结果下雨了。",
            "你今天吃了拉面，他周末打算去看展。",
            "你说我喜欢喝奶茶，其实不是。",
            "我们今天吃了火锅。",
        ],
    )
    def test_rejects_questions_hypotheticals_and_non_self(self, text: str) -> None:
        entries = extract_self_statements(
            text,
            actor_id="ling",
            subject_id="u_alice",
            is_group=False,
        )
        assert entries == []


class TestSelfCanonStore:
    def test_add_dedups_active_and_allows_readd_after_supersede(self, tmp_path: Path) -> None:
        store = SelfCanonStore(tmp_path / SELF_CANON_FILENAME)
        now = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)

        e1 = SelfCanonEntry(
            entry_id="sc_1",
            actor_id="ling",
            category="meal",
            statement="我今天吃了拉面",
            source="reply",
            visibility="actor_public",
            subject_id=None,
            created_at=now,
        )
        e2_dup = SelfCanonEntry(
            entry_id="sc_2",
            actor_id="ling",
            category="meal",
            statement="我今天吃了拉面。",
            source="reply",
            visibility="actor_public",
            subject_id=None,
            created_at=now + timedelta(minutes=5),
        )

        saved1 = store.add_entry(e1)
        saved2 = store.add_entry(e2_dup)
        assert saved1.entry_id == "sc_1"
        assert saved2.entry_id == "sc_1"
        assert len(store.list_active("ling", now=now + timedelta(minutes=10))) == 1

        assert store.supersede_entry("sc_1") is True
        assert store.supersede_entry("sc_1") is False
        assert store.supersede_entry("sc_missing") is False
        assert store.list_active("ling", now=now + timedelta(minutes=10)) == []

        e3_readd = SelfCanonEntry(
            entry_id="sc_3",
            actor_id="ling",
            category="meal",
            statement="我今天吃了拉面",
            source="reply",
            visibility="actor_public",
            subject_id=None,
            created_at=now + timedelta(minutes=15),
        )
        saved3 = store.add_entry(e3_readd)
        assert saved3.entry_id == "sc_3"
        assert [e.entry_id for e in store.list_active("ling", now=now + timedelta(minutes=20))] == ["sc_3"]

    def test_group_privacy_isolation_and_expiration_and_limit(self, tmp_path: Path) -> None:
        store = SelfCanonStore(tmp_path)
        assert store.path == tmp_path / SELF_CANON_FILENAME
        base = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)

        store.add_entry(
            SelfCanonEntry(
                entry_id="pub_1",
                actor_id="ling",
                category="activity",
                statement="我刚才去了书店",
                source="reply",
                visibility="actor_public",
                subject_id=None,
                created_at=base,
            )
        )
        store.add_entry(
            SelfCanonEntry(
                entry_id="priv_alice",
                actor_id="ling",
                category="preference",
                statement="我其实很喜欢熬夜看漫画",
                source="reply",
                visibility="subject_private",
                subject_id="u_alice",
                created_at=base + timedelta(minutes=1),
            )
        )
        store.add_entry(
            SelfCanonEntry(
                entry_id="priv_bob",
                actor_id="ling",
                category="plan",
                statement="我明天打算去海边",
                source="reply",
                visibility="subject_private",
                subject_id="u_bob",
                created_at=base + timedelta(minutes=2),
            )
        )
        store.add_entry(
            SelfCanonEntry(
                entry_id="expired_pub",
                actor_id="ling",
                category="meal",
                statement="我昨天吃了寿司",
                source="diary",
                visibility="actor_public",
                subject_id=None,
                created_at=base - timedelta(days=2),
                expires_at=base - timedelta(hours=1),
            )
        )

        # 群聊：即使显式传入 subject_id，也绝不泄露任何 subject_private 条目。
        group_entries = store.list_active("ling", subject_id="u_alice", is_group=True, now=base + timedelta(minutes=5))
        assert [e.entry_id for e in group_entries] == ["pub_1"]

        # 私聊 u_alice：能看到 actor_public 与 u_alice 自己的 subject_private，绝不泄露 u_bob。
        alice_entries = store.list_active("ling", subject_id="u_alice", is_group=False, now=base + timedelta(minutes=5))
        assert [e.entry_id for e in alice_entries] == ["priv_alice", "pub_1"]

        # limit 生效且按时间倒序。
        limited = store.list_active("ling", subject_id="u_alice", is_group=False, now=base + timedelta(minutes=5), limit=1)
        assert [e.entry_id for e in limited] == ["priv_alice"]

    def test_purge_subject_physically_deletes_from_disk(self, tmp_path: Path) -> None:
        path = tmp_path / SELF_CANON_FILENAME
        store = SelfCanonStore(path)
        now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

        store.add_entry(
            SelfCanonEntry("pub_1", "ling", "meal", "我今天吃了拉面", "reply", "actor_public", None, now)
        )
        store.add_entry(
            SelfCanonEntry("a_1", "ling", "plan", "我周末打算去看展", "reply", "subject_private", "u_alice", now)
        )
        store.add_entry(
            SelfCanonEntry("a_2", "ling", "preference", "我喜欢喝乌龙茶", "diary", "subject_private", "u_alice", now)
        )
        store.add_entry(
            SelfCanonEntry("b_1", "ling", "activity", "我刚才去了健身房", "reply", "subject_private", "u_bob", now)
        )

        removed = store.purge_subject("u_alice")
        assert removed == 2
        assert store.purge_subject("u_alice") == 0

        raw = json.loads(path.read_text(encoding="utf-8"))
        remaining_ids = [item["entry_id"] for item in raw["entries"]]
        assert remaining_ids == ["pub_1", "b_1"]
        assert "u_alice" not in path.read_text(encoding="utf-8")


class TestReconcileAndRender:
    def test_reconcile_detects_indoor_outdoor_and_meal_clashes(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
        entries = [
            SelfCanonEntry("c1", "ling", "activity", "我今天在家休息", "reply", "actor_public", None, now),
            SelfCanonEntry("c2", "ling", "meal", "我中午吃了拉面", "reply", "actor_public", None, now),
            SelfCanonEntry(
                "c3", "ling", "activity", "我在家睡觉", "reply", "actor_public", None, now, superseded=True
            ),
        ]

        indoor_warnings = reconcile_with_agenda(entries, "下午出门逛街买衣服")
        assert len(indoor_warnings) == 1
        assert "在家休息" in indoor_warnings[0]
        assert "出门逛街" in indoor_warnings[0]

        meal_warnings = reconcile_with_agenda(entries, "午饭准备吃火锅")
        assert len(meal_warnings) == 1
        assert "拉面" in meal_warnings[0]

        dup_meal_warnings = reconcile_with_agenda(
            [SelfCanonEntry("c4", "ling", "meal", "我刚刚吃了午饭", "reply", "actor_public", None, now)],
            "12:30 吃午饭",
        )
        assert len(dup_meal_warnings) == 1
        assert "午饭" in dup_meal_warnings[0] or "午餐" in dup_meal_warnings[0]

        consistent_warnings = reconcile_with_agenda(
            [SelfCanonEntry("c5", "ling", "activity", "我今天在家休息", "reply", "actor_public", None, now)],
            "下午在家看书休息",
        )
        assert consistent_warnings == []

    def test_render_self_canon_hint(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
        assert render_self_canon_hint([]) == ""
        assert (
            render_self_canon_hint(
                [SelfCanonEntry("s1", "ling", "meal", "我吃了拉面", "reply", "actor_public", None, now, superseded=True)]
            )
            == ""
        )

        hint = render_self_canon_hint(
            [
                SelfCanonEntry("c1", "ling", "meal", "我今天吃了拉面", "reply", "actor_public", None, now),
                SelfCanonEntry("c2", "ling", "plan", "我周末打算去看展", "reply", "actor_public", None, now),
            ]
        )
        assert "我最近提过关于自己的事" in hint
        assert "我今天吃了拉面" in hint
        assert "我周末打算去看展" in hint


class TestBackupWorkspace:
    def test_create_verify_tamper_fail_closed_restore_and_prune(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "data"
        (data_dir / "nested").mkdir(parents=True)
        (data_dir / "self_canon.json").write_text('{"entries": ["拉面"]}\n', encoding="utf-8")
        (data_dir / "nested" / "living_state.json").write_text('{"battery": 0.8}\n', encoding="utf-8")
        # 临时/锁文件不应被打包。
        (data_dir / ".self_canon.json.lock").write_text("", encoding="utf-8")

        pg_dump = tmp_path / "ling.sql"
        pg_dump.write_text("-- pg dump\nSELECT 1;\n", encoding="utf-8")

        backups_root = tmp_path / "backups"
        backup_dir = create_backup(
            data_dir,
            backups_root,
            pg_dump_file=pg_dump,
            timestamp="20261130T010000Z",
        )
        assert (backup_dir / MANIFEST_FILENAME).is_file()

        ok_res = verify_backup(backup_dir)
        assert ok_res.ok is True
        assert ok_res.checked_files == 3
        assert ok_res.mismatched == []
        assert ok_res.missing == []

        # 正常恢复到全新目标目录（含可选 PG 转储）。
        restore_dir = tmp_path / "restored_data"
        restored_pg = tmp_path / "restored_ling.sql"
        restore_res = restore_backup(backup_dir, restore_dir, target_pg_dump_path=restored_pg)
        assert restore_res.ok is True
        assert (restore_dir / "self_canon.json").read_text(encoding="utf-8") == '{"entries": ["拉面"]}\n'
        assert (restore_dir / "nested" / "living_state.json").read_text(encoding="utf-8") == '{"battery": 0.8}\n'
        assert restored_pg.read_text(encoding="utf-8") == "-- pg dump\nSELECT 1;\n"

        # 篡改单个字节 -> verify_backup 必须检出，restore_backup 必须 fail-closed 且不破坏目标目录。
        tampered_file = backup_dir / "data" / "self_canon.json"
        tampered_file.write_text('{"entries": ["篡改"]}\n', encoding="utf-8")

        bad_res = verify_backup(backup_dir)
        assert bad_res.ok is False
        assert bad_res.mismatched == ["data/self_canon.json"]
        assert bad_res.missing == []

        protected_target = tmp_path / "protected_target"
        protected_target.mkdir()
        sentinel = protected_target / "self_canon.json"
        sentinel.write_text('{"original": true}\n', encoding="utf-8")

        with pytest.raises(BackupVerificationError):
            restore_backup(backup_dir, protected_target)
        assert sentinel.read_text(encoding="utf-8") == '{"original": true}\n'

        # 缺失文件 -> missing 必须记录。
        (backup_dir / "pg" / "ling.sql").unlink()
        missing_res = verify_backup(backup_dir)
        assert missing_res.ok is False
        assert missing_res.missing == ["pg/ling.sql"]

        # 缺失 manifest.json -> 失败且不崩溃。
        (backup_dir / MANIFEST_FILENAME).unlink()
        no_manifest = verify_backup(backup_dir)
        assert no_manifest.ok is False
        assert no_manifest.missing == [MANIFEST_FILENAME]

    def test_prune_backups_keeps_newest_and_cli_roundtrip(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "state.json").write_text('{"v": 1}\n', encoding="utf-8")
        backups_root = tmp_path / "backups"

        created: list[Path] = []
        for idx in range(5):
            bdir = create_backup(data_dir, backups_root, timestamp=f"20261130T0{idx}0000Z")
            # 显式写入递增的 created_at，避免快速连续创建时排序依赖文件系统时间戳。
            manifest_path = bdir / MANIFEST_FILENAME
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["created_at"] = f"2026-11-30T0{idx}:00:00+00:00"
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            created.append(bdir)

        deleted = prune_backups(backups_root, keep_count=2)
        assert [p.name for p in deleted] == [p.name for p in created[:3]]
        remaining = sorted(p.name for p in backups_root.iterdir() if p.is_dir())
        assert remaining == [p.name for p in created[3:]]

        # CLI 端到端 smoke test。
        assert backup_cli_main(["verify", str(created[-1])]) == 0
        target_cli = tmp_path / "cli_restored"
        assert backup_cli_main(["restore", str(created[-1]), "--target-data-dir", str(target_cli)]) == 0
        assert (target_cli / "state.json").read_text(encoding="utf-8") == '{"v": 1}\n'
