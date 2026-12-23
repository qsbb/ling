"""Failures must keep their stage and never expose model output or private data."""

import errno
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ling.domains.desktop import local_workshop
from ling.models import siliconflow_asr
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from ling.settings.service import ConfigService
from tests.integration.test_action_tests import URL, prepare_slot, run
from tests.integration.test_tools_turn_wiring import _draft, _publish

pytestmark = pytest.mark.w0_web


async def test_permission_lost_during_save_is_specific_without_paths(logged_in, monkeypatch):
    env = logged_in
    await prepare_slot(env, monkeypatch)
    root = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    root.mkdir(parents=True, exist_ok=True)

    async def stream(config, **kwargs):
        raw = json.dumps({"action": "save_work", "format": "md", "text": "测试正文"})
        yield ModelChunk(delta=raw), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=raw)

    def deny(*args, **kwargs):
        raise PermissionError(errno.EACCES, "private path", "/private/workspace")

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    monkeypatch.setattr(local_workshop, "perform", deny)
    result = await run(env, "save_work")
    assert result["status"] == "failed" and "权限" in result["summary"]
    reread = (await env.client.get(URL + f"/results/{1:032x}")).json()
    assert reread["summary"] == result["summary"]
    assert "private" not in str([result, reread]) and "测试正文" not in str(reread)
    assert not list(root.iterdir())


async def test_readonly_workshop_does_not_block_drafts_or_old_works(logged_in, monkeypatch):
    env = logged_in
    await prepare_slot(env, monkeypatch)
    root = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    root.mkdir(parents=True, exist_ok=True)
    local_workshop.perform(
        env.settings.data_dir,
        env.settings.actor_id,
        "old",
        1,
        {"action": "save_work", "format": "md", "text": "原稿"},
    )
    monkeypatch.setattr(
        local_workshop,
        "os",
        SimpleNamespace(
            **(
                vars(local_workshop.os)
                | {"fstatvfs": lambda fd: SimpleNamespace(f_flag=local_workshop.os.ST_RDONLY)}
            )
        ),
    )
    items = (await env.client.get(URL)).json()["items"]
    problems = {item["id"]: item.get("blocked") for item in items}
    assert "只读" in problems["save_work"]
    assert not problems["open_work"] and not problems["creative_draft"]
    assert (await run(env, "save_work"))["summary"] == problems["save_work"]
    assert (await env.client.get(URL + "/works")).json()[0]["text"] == "原稿"


@pytest.mark.parametrize("model", ["file-model", "qwen-realtime"])
async def test_asr_bound_file_interface_and_realtime_mismatch(logged_in, monkeypatch, model):
    env = logged_in
    await _publish(
        env,
        await _draft(
            env,
            {
                "providers": [
                    {
                        "provider_id": "asrfixture",
                        "kind": "siliconflow_asr",
                        "enabled": True,
                        "base_url": "https://asr.example.test/v1",
                        "models": [{"model_id": model}],
                    }
                ],
                "profiles": [
                    {"profile": "speech.asr", "provider_id": "asrfixture", "model_id": model}
                ],
            },
        ),
    )
    monkeypatch.setattr(ConfigService, "read_secret", AsyncMock(return_value="fixture"))
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="private body")
        return httpx.Response(200, json={"text": "无关内容"})

    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(
        siliconflow_asr, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": factory}))
    )
    result = await run(env, "asr")
    if model == "qwen-realtime":
        assert result["status"] == "blocked" and "文件" in result["summary"]
        assert not calls
    else:
        assert result["status"] == "failed" and "限流" in result["summary"]
        assert "private body" not in str(result)
        assert (await run(env, "asr", 2))["status"] == "ok"
        assert len(calls) == 2
        assert all(
            r.url.path.endswith("/audio/transcriptions") and model.encode() in r.content
            for r in calls
        )
