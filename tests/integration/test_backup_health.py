"""镜像部署只让 API 接触更新器，Worker 读取复核后的备份状态。"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ling import worker
from ling.api import backup_health
from ling.ops import notify
from tests.integration.test_ops_status import _ops

pytestmark = pytest.mark.w0_web


@pytest.fixture
def image_backup(tmp_path, monkeypatch, request):
    now = datetime.now(UTC).replace(microsecond=0)

    def stamp(hours):
        return (now - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")

    age, changes = request.param
    gate = dict(
        restore_point=True,
        complete=True,
        backup_id="private-backup-id",
        media_state="present",
        tombstones_state="ok",
        keys_root="present",
        keys_env_set="false",
        reason="ok",
        checked_at=stamp(0),
        manifest_at=stamp(age),
        backup_kind="release",
        path="private-path",
    )
    gate.update(changes)
    path = tmp_path / "status.json"
    path.write_text(json.dumps(dict(schema=1, protocol=1, backup_gate=gate)))
    monkeypatch.setenv("LING_APP_IMAGE", "fixture")
    monkeypatch.setenv("LING_UPDATE_STATUS_DIR", str(tmp_path))
    monkeypatch.setenv("LING_BACKUP_DIR", str(tmp_path / "unmounted"))
    return path


async def _item(env):
    return next(i for i in (await _ops(env))["items"] if i["name"] == "backup_age_hours")


@pytest.mark.parametrize("image_backup", [(3, {}), (49, {"backup_kind": "root"})], indirect=True)
async def test_image_backup_api_and_worker_share_only_checked_metadata(
    image_backup,
    logged_in,
    monkeypatch,
):
    gate = json.loads(image_backup.read_text())["backup_gate"]
    item = await _item(logged_in)
    age = 3 if gate["backup_kind"] == "release" else 49
    assert item["value"] == age
    assert item["severity"] == ("ok" if age == 3 else "warn")
    assert item["backup_kind"] == gate["backup_kind"]
    if age == 49:
        assert "48" in item["action"]
    marker = json.loads((logged_in.settings.data_dir / "backup-health.json").read_text())
    assert marker == {key: gate[key] for key in ("checked_at", "manifest_at", "backup_kind")}

    # Worker 没有更新通道，也没有备份目录。捕获实际传给告警函数的检查结果。
    image_backup.unlink()
    monkeypatch.delenv("LING_UPDATE_STATUS_DIR")
    seen = []

    async def capture(session, *, status, **kwargs):
        seen.extend(i for i in status["items"] if i["name"] == "backup_age_hours")
        return {}

    monkeypatch.setattr(notify, "notify_if_needed", capture)
    settings = replace(logged_in.settings, alert_webhook_url="https://unit.invalid")
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    await worker.check_and_notify_alerts()
    assert seen == [item]


@pytest.mark.parametrize(
    "image_backup",
    [
        (1, {"complete": False}),
        (1, {"media_state": "partial"}),
        (1, {"keys_root": "absent"}),
        (1, {"checked_at": "2000-01-01T00:00:00Z"}),
        (1, {"manifest_at": None}),
        (-1, {}),
    ],
    indirect=True,
)
async def test_image_backup_without_reliable_age_is_unknown(image_backup, logged_in):
    item = await _item(logged_in)
    assert item["value"] is None and item["severity"] == "warn"
    assert "备份" in item["action"] and "48" not in item["action"]


async def test_direct_backup_still_uses_local_dump(logged_in, tmp_path, monkeypatch):
    monkeypatch.delenv("LING_APP_IMAGE", raising=False)
    monkeypatch.setenv("LING_BACKUP_DIR", str(tmp_path))
    dump = tmp_path / "ling-test.dump"
    dump.write_bytes(b"fixture")
    for age in (1, 49):
        then = (datetime.now(UTC) - timedelta(hours=age)).timestamp()
        os.utime(dump, (then, then))
        item = await _item(logged_in)
        assert item["value"] == age
        assert item["severity"] == ("ok" if age == 1 else "warn")


@pytest.mark.parametrize("image_backup", [(3, {})], indirect=True)
async def test_refresh_drops_old_success_when_status_disappears(
    image_backup,
    logged_in,
    monkeypatch,
):
    # 用短轮询测试实际同步循环，确认状态失效及恢复，无须等待真实的一分钟。
    monkeypatch.setattr(backup_health, "_REFRESH_SECONDS", 0.02)
    original = image_backup.read_text()

    async def wait_for(reason):
        async with asyncio.timeout(3):
            while (await _item(logged_in))["reason"] != reason:
                await asyncio.sleep(0.02)

    async with backup_health.publish_backup_health(logged_in.settings):
        assert (await _item(logged_in))["severity"] == "ok"
        image_backup.unlink()
        await wait_for("unavailable")
        image_backup.write_text(original)
        await wait_for(None)


def test_expired_marker_never_hides_a_monitor_outage(tmp_path, monkeypatch):
    monkeypatch.setenv("LING_APP_IMAGE", "fixture")
    now = datetime(2026, 1, 3, tzinfo=UTC)
    marker = dict(
        checked_at="2026-01-02T23:54:00Z", manifest_at="2026-01-02T23:00:00Z", backup_kind="root"
    )
    (tmp_path / "backup-health.json").write_text(json.dumps(marker))
    item = backup_health.backup_check(tmp_path, now)
    assert item["value"] is None and item["reason"] == "stale_status"


def test_backup_threshold_uses_age_before_rounding(tmp_path, monkeypatch):
    monkeypatch.setenv("LING_APP_IMAGE", "fixture")
    now = datetime(2026, 1, 3, tzinfo=UTC)
    for seconds, expected in ((1, "ok"), (0, "warn")):
        marker = dict(
            checked_at="2026-01-03T00:00:00Z",
            backup_kind="root",
            manifest_at=f"2026-01-01T00:00:0{seconds}Z",
        )
        (tmp_path / "backup-health.json").write_text(json.dumps(marker))
        assert backup_health.backup_check(tmp_path, now)["severity"] == expected
