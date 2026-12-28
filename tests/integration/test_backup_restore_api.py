"""Owner backup operations through the normal HTTP routes."""

import io
import json
import zipfile
from pathlib import Path

import pytest

from ling.backup_restore import FILES, FORMAT, write_channel_json
from tests.integration.conftest import TestEnv

BASE = "/v1/backup-restore"
pytestmark = pytest.mark.w0_web


@pytest.fixture
def backup_channel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("LING_UPDATE_REQUESTS_DIR", str(tmp_path))
    monkeypatch.setenv("LING_MAX_BODY_BYTES", "4096")
    channel = tmp_path / "backup-restore"
    (channel / "archives").mkdir(parents=True)
    (channel / "jobs").mkdir()
    write_channel_json(channel / "worker.json", {"status": "ready"})
    return channel


def archive_fixture() -> bytes:
    manifest = {
        "format": FORMAT,
        "files": dict.fromkeys(FILES, "a" * 64),
        "images": dict.fromkeys(("api", "db", "worker"), "sha256:" + "b" * 64),
        "version": "1.2.3",
        "commit": "fixture",
        "migration": "0001",
        "created_at": "2026-01-01T12:00:00Z",
    }
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name in FILES:
            archive.writestr(name, b"fixture-stream" * 512)
    return target.getvalue()


async def test_owner_import_download_and_queue_restore(
    backup_channel: Path, logged_in: TestEnv
) -> None:
    client = logged_in.client
    data = archive_fixture()
    over_limit = await client.post("/v1/settings/draft", content=data)
    assert over_limit.status_code == 413
    invalid = await client.post(f"{BASE}/upload", content=b"incomplete file")
    assert invalid.status_code == 422
    assert not list((backup_channel / "archives").iterdir())
    response = await client.post(f"{BASE}/upload", content=data)
    assert response.status_code == 201, response.text
    archive = response.json()
    assert archive["version"] == "1.2.3"
    assert archive["bytes"] == len(data)

    download = await client.get(f"{BASE}/archives/{archive['name']}")
    assert download.status_code == 200
    assert download.content == data
    restore = await client.post(f"{BASE}/jobs", json={"action": "restore", "name": archive["name"]})
    assert restore.status_code == 202, restore.text
    status = await client.get(f"{BASE}/status")
    assert status.json() == {
        "available": True, "archives": [archive], "jobs": [restore.json()],
        "schedule": {"enabled": False, "hour_utc": 3},
    }
    assert status.headers["cache-control"] == "no-store"


async def test_backup_actions_require_owner_and_active_host(
    backup_channel: Path, web_env: TestEnv
) -> None:
    client = web_env.client
    assert (await client.get(f"{BASE}/status")).status_code == 401
    assert (await client.post(f"{BASE}/upload", content=archive_fixture())).status_code == 401
    login = await client.post(
        "/v1/auth/login", json={"username": "tester", "password": "tester-password"}
    )
    assert login.status_code == 200
    assert (await client.get(f"{BASE}/status")).json()["available"]
    (backup_channel / "worker.json").unlink()
    response = await client.post(f"{BASE}/jobs", json={"action": "create"})
    assert response.status_code == 503
    assert not list((backup_channel / "jobs").iterdir())


async def test_backup_schedule_uses_the_host_jobs_channel(backup_channel, logged_in):
    from datetime import UTC, datetime

    from ling.backup_restore import lock_backup_jobs, queue_scheduled_backup

    now = datetime(2026, 11, 30, 6, tzinfo=UTC)
    with lock_backup_jobs(backup_channel):
        queue_scheduled_backup(backup_channel, now)
    assert not list((backup_channel / "jobs").glob("*.json"))

    response = await logged_in.client.put(f"{BASE}/schedule", json={"enabled": True, "hour_utc": 6})
    assert response.status_code == 200
    with lock_backup_jobs(backup_channel):
        queue_scheduled_backup(backup_channel, now)
        queue_scheduled_backup(backup_channel, now)
    status = (await logged_in.client.get(f"{BASE}/status")).json()
    assert status["schedule"] == {"enabled": True, "hour_utc": 6}
    job, = status["jobs"]
    assert job["id"] == "scheduled-2026-11-30"
    assert job["action"] == "create" and job["status"] == "queued"


async def test_same_request_keeps_original_job_after_lost_receipt_and_worker_exit(
    backup_channel: Path, logged_in: TestEnv
) -> None:
    client = logged_in.client
    archive = (await client.post(f"{BASE}/upload", content=archive_fixture())).json()
    assert archive["data_cutoff_at"] is None
    request = dict(action="restore", name=archive["name"], request_id="6"*32, archive_id=archive["archive_id"])
    rejected = await client.post(f"{BASE}/jobs", json={**request, "archive_id":"f"*64})
    assert rejected.status_code == 422
    first = await client.post(f"{BASE}/jobs", json=request)
    assert first.status_code==202
    duplicate = await client.post(f"{BASE}/jobs", json=request)
    assert duplicate.json()==first.json()
    record={**first.json(),"status":"succeeded"}
    write_channel_json(backup_channel/"jobs"/("6"*32+".json"), record)
    (backup_channel/"worker.json").unlink()
    assert (await client.post(f"{BASE}/jobs",json=request)).json()==record
    conflict = await client.post(f"{BASE}/jobs",json={"action":"create","request_id":"6"*32})
    assert conflict.status_code==409
    assert len(list((backup_channel/"jobs").glob("*.json")))==1


async def test_status_observes_only_local_verification_of_matching_archive(
    backup_channel: Path, logged_in: TestEnv
) -> None:
    client=logged_in.client
    archive=(await client.post(f"{BASE}/upload",content=archive_fixture())).json()
    assert not archive.get("verified_at")
    directory=backup_channel/"verified"
    directory.mkdir()
    path=directory/(archive["archive_id"]+".json")
    write_channel_json(path,dict(archive_id="a"*64,verified_at="2025-01-01T00:00:00Z"))
    result=(await client.get(f"{BASE}/status")).json()
    assert not result["archives"][0].get("verified_at")
    write_channel_json(path,dict(archive_id=archive["archive_id"],verified_at="2026-02-01T00:00:00Z"))
    assert (await client.get(f"{BASE}/status")).json()["archives"][0]["verified_at"]=="2026-02-01T00:00:00Z"
