"""Exercise the shipping console and API together, with no intercepted HTTP requests."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from contextlib import suppress

import httpx
import pytest
from connectors.desktop.computer import Journal, run

from tests.fixtures.computer_use.verify import verify
from tests.integration.test_computer_companion import CONSOLE, FIXTURES, Browser, FerryModel
from tests.integration.test_computer_reconnect import serve
from tests.integration.test_computer_use import DESK, Wire

pytestmark = pytest.mark.w0_web


@pytest.fixture(autouse=True)
def built_console(tmp_path, monkeypatch):
    """Mount a fresh, isolated build through the regular Ling static file handler."""
    vite = CONSOLE / "node_modules/vite/bin/vite.js"
    if (
        not shutil.which("node")
        or not vite.is_file()
        or not (CONSOLE / "node_modules/playwright").exists()
    ):
        pytest.skip("requires the console Vite, Playwright and headless Chromium")
    output = tmp_path / "web"
    subprocess.run(
        ["node", str(vite), "build", "--outDir", str(output)],
        cwd=CONSOLE,
        check=True,
        timeout=120,
    )
    monkeypatch.setenv("LING_WEB_DIST", str(output))


async def test_owner_console_drives_offline_window_and_checks_one_copy(logged_in, tmp_path):
    env = logged_in
    env.app.state.router = model = FerryModel()
    pair = await env.client.put(DESK + "/pair", json={"name": "离线演练"})
    token = pair.json()["token"]
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    surface = Browser(downloads, "reverse")
    wire = Wire(env, token, surface.scope.model_dump())
    try:
        async with serve(env.app) as url:
            peer = asyncio.create_task(run(url, token, surface, Journal(tmp_path / "journal.db")))
            try:
                await wire.until(lambda s: s["ready"] and s["paused"])
                origin = httpx.URL(url).copy_with(scheme="http", path="/")
                proc = await asyncio.create_subprocess_exec(
                    "node",
                    str(FIXTURES / "console.cjs"),
                    str(origin),
                )
                try:
                    assert await asyncio.wait_for(proc.wait(), 90) == 0
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                status = await wire.status()
                assert not status["grants"] and len(status["runs"]) == 1
                (row,) = status["runs"]
                assert row["outcome"] == "achieved" and row["seq"] == 3
                assert row["goal"] == "手动任务" and row["decision"] is None
                assert len(surface.actions) == len(model.requests) == 3
                assert not peer.done()
            finally:
                peer.cancel()
                with suppress(asyncio.CancelledError):
                    await peer
    finally:
        await asyncio.to_thread(surface.close)
    verify(downloads)
