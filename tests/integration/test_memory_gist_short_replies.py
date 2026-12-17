"""Short user sentences are shown only by the deliberate source lookup."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import Router, latest, submit
from tests.integration.test_memory_policy import _new_session, _publish
from tests.unit.test_memory_gist_short_replies import GIST, RAW, TITLE, draft

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("where", ["title", "gist", "both", "refused", "copy_again"])
async def test_rewrite_only_the_matching_candidate(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    env = logged_in
    await _publish(env, {"memory": {"gist_mode": "active"}})
    await submit(env, await _new_session(env), RAW)
    first = draft(title=TITLE if where == "gist" else RAW, gist=RAW if where in {"gist", "both"} else GIST)

    class Rewrite(Router):
        async def stream(self, *args, **kwargs):
            if not self.calls:
                self.result = first
            elif where == "refused":
                self.result = {}
            else:
                text = GIST if where == "gist" or len(self.calls) == 2 else TITLE
                self.result = {"回忆": RAW if where == "copy_again" else text, "依据": ["a"]}
            async for item in super().stream(*args, **kwargs):
                yield item

    model = Rewrite()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    payload = await latest()
    if where == "copy_again":
        with pytest.raises(RuntimeError, match="校验"):
            await worker.handle_memory_gist(payload)
    else:
        await worker.handle_memory_gist(payload)
    assert len(model.calls) == (3 if where == "both" else 2)
    for call in model.calls[1:]:
        assert [(m["id"], m["text"]) for m in call["messages"]] == [("a", RAW)]
    if where in {"copy_again", "refused"}:
        async with session_scope() as session:
            assert await session.scalar(select(MemoryGist)) is None
        return
    graph = await env.client.get("/v1/memory/graph?part=events")
    assert graph.status_code == 200 and TITLE in graph.text and "我怕打雷" not in graph.text
    item, = (await env.client.get(BASE)).json()["items"]
    url = BASE + "/" + item["id"]
    detail = await env.client.get(url + "?revision=1")
    assert detail.status_code == 200 and GIST in detail.text and "我怕打雷" not in detail.text
    assert (await env.client.get(url + "/source/0?revision=1")).json()["text"] == RAW
