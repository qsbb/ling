"""Opt-in headless Chromium + real HTTP/API/PostgreSQL archive-path rehearsal."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import text

from ling.api.routes import memory_import
from ling.capabilities import channels
from ling.infra.db import session_scope
from tests.integration.conftest import TestEnv
from tests.integration.test_astrbot_import_scale import _generate
from tests.integration.test_astrbot_memory_import import HEADERS, PREFIX, _archive, _bind, _record


@pytest.mark.skipif(os.environ.get("LING_RUN_IMPORT_BROWSER") != "1", reason="opt-in loopback browser rehearsal")
async def test_chromium_real_app(
    logged_in: TestEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    dist = Path(__file__).resolve().parents[2] / "clients" / "web-console" / "dist" / "index.html"
    assert dist.is_file(), "Build clients/web-console (npm run build) before running this probe"
    await _bind(logged_in)
    seed = tmp_path / 'synthetic-db-seed.jsonl'
    _generate(seed, 28_879, 5_390, 'seed')
    data = seed.read_bytes()
    p = await logged_in.client.post(PREFIX + '/preview?include_group=true', content=data, headers=HEADERS)
    assert p.status_code == 200 and p.json()['accepted'] == 28_879
    c = await logged_in.client.post(PREFIX + '/commit?include_group=true', content=data,
        headers={**HEADERS, 'X-Ling-Import-Token':p.json()['confirmation_token']})
    assert c.status_code == 200 and c.json()['speaker_links'] == 34_269
    async with session_scope() as session:
        for table in ("memories", "memory_entities", "entities"):
            await session.execute(text(f"ANALYZE {table}"))

    # Real detail router, but substitute a known connector delay (no external I/O).
    chan = channels.channel_connectivity
    async def held(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202 - pass through the real probe
        await asyncio.sleep(.9)
        return await chan(*args, **kwargs)
    monkeypatch.setattr(channels, 'channel_connectivity', held)

    path = tmp_path / 'large-synthetic.jsonl'
    path.write_bytes(_archive(*[_record(f'local-upload-{i}', content='单机浏览器合成导入段子' * 100) for i in range(960)]))
    before = len(caplog.records)
    caplog.set_level(logging.INFO, logger=memory_import.__name__)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(logged_in.app, lifespan='off', log_config=None, access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(8):
                while not server.started:
                    await asyncio.sleep(.01)
            proc = await asyncio.create_subprocess_exec(
                'node', str(Path(__file__).with_name('memory_import_browser.mjs')),url, str(path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            try:
                async with asyncio.timeout(135):
                    captured, _ = await proc.communicate()
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            print(captured.decode(), flush=True)
            assert proc.returncode == 0
            logs = [r.attributes for r in caplog.records[before:]
                    if getattr(r, "event_name", "") == "memory_archive_import_timing"]
            assert [(event["phase"], event["received_bytes"]) for event in logs] == [
                ("preview", path.stat().st_size), ("commit", path.stat().st_size),
            ]
            print("SERVER-STAGES",json.dumps(logs),flush=True)
        finally:
            server.should_exit = True
            await task
