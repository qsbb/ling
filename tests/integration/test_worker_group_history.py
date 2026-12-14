"""The polling reply must use the current connector's proof, never local history alone."""

import pytest

from ling import worker
from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, IdempotencyKey, Message, Window
from ling.kernel.context import ContextCompiler
from tests.integration.test_attention_polling import _seed_unseen
from tests.integration.test_attention_reply_delivery import GROUP_REF, _group_window, _install


@pytest.mark.parametrize("proof", [
    "current", "known", "unknown", "unsupported", "other_account", "other_instance", "disabled", "stale",
    "missing_sender", "missing_origin", "switch_after_compile",
])
async def test_poll_reply_compiles_only_current_group_history(logged_in, monkeypatch, proof):
    draft = await logged_in.client.put("/v1/settings/draft", json={
        "memory": {"shared_events": "off" if proof == "disabled" else "enabled"},
        "dialogue": {"group_reply_delivery_enabled": True},
    })
    assert draft.is_success, draft.text
    published = await logged_in.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
    assert published.is_success, published.text

    router, connector = _install(monkeypatch)
    connector.instance_id = "onebot"
    connector.configured_account_id = "100200301" if proof == "other_account" else "100200300"
    if proof == "missing_sender":
        connector.configured_account_id = None
    group = await _group_window(logged_in)
    other = await _group_window(logged_in, title="onebot:group:77777")
    shared, local = await _seed_unseen(group, ["明天继续看书", "几点一起去？"])
    foreign, = await _seed_unseen(other, ["另一群的内容"])
    async with session_scope() as db:
        window = await db.get(Window, group)
        window.platform_account_ref = None if proof == "missing_origin" else "100200300"
        if proof in {"known", "other_instance"}:
            db.add(ConnectorInstance(scope="onebot", instance_id="test", display_name="群聊实例"))
            await db.flush()
            window.origin_status, window.origin_scope, window.origin_instance_id = "known", "onebot", "test"
            connector._ling_instance_key = ("onebot", "test" if proof == "known" else "other")

            async def resolve(channel, ref, *, instance_key=None):
                return connector if (channel, ref, instance_key) == ("onebot", GROUP_REF, ("onebot", "test")) else None

            monkeypatch.setattr(worker, "_group_reply_connector", resolve)
        (await db.get(Message, foreign)).attention_state = "seen"
        for mid, platform in ((shared, "101"), (local, "102"), (foreign, "103")):
            db.add(IdempotencyKey(id=f"key-{mid}", scope=PLATFORM_MESSAGE_ID_SCOPE, key=mid, result_ref=platform))

    refs = []
    compiled = []
    original = ContextCompiler.compile

    async def whole_group_history(window_ref):
        refs.append(window_ref)
        if proof == "stale":
            return frozenset({"old", "103"})
        return None if proof == "unknown" else frozenset({"101", "103"})

    async def capture(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        if kwargs.get("window_id") == group:
            compiled.append(result.snapshot.whole_group_source_ids)
            if proof == "switch_after_compile":
                connector.configured_account_id = "100200301"
        return result

    if proof != "unsupported":
        monkeypatch.setattr(connector, "whole_group_history", whole_group_history, raising=False)
    monkeypatch.setattr(ContextCompiler, "compile", capture)
    await worker.handle_attention_tick({})
    assert router.reply_calls
    if proof in {"other_instance", "other_account", "switch_after_compile"}:
        assert not connector.sent and connector.attempted == 0
    else:
        assert len(connector.sent) == 1 and connector.sent[0].window_ref == GROUP_REF
    readable = proof in {"current", "known", "switch_after_compile", "missing_origin"}
    assert compiled == [frozenset({shared}) if readable else frozenset()]
    assert refs == ([GROUP_REF] if readable or proof in {"unknown", "stale"} else [])
