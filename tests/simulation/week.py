"""Exercise actual Ling entry points in one isolated Web test schema, without a platform."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from ling import worker
from ling.api.routes import chat
from ling.contracts.v1 import Origin, TurnState
from ling.domains.agenda import timeline
from ling.domains.conversation import service as conversation
from ling.domains.conversation.service import MessageView
from ling.domains.desktop import local_workshop
from ling.domains.persona.service import PersonaService
from ling.domains.presence.service import PresenceService
from ling.infra import models
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, MemoryEpisode, MemoryRow, Message
from ling.infra.security import SecretBox
from ling.kernel import context, env_facts, turn
from ling.kernel import independent_activity as life
from ling.kernel.group_focus import make_focused_chooser
from ling.models import openai_compatible
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.settings.refresh import current_revision
from ling.settings.service import ConfigService
from tests.integration.test_w0_web import _new_session, _send

ZONE = ZoneInfo("Asia/Shanghai")
PERSONA = (
    "我叫灵。我喜欢写短篇小说、听音乐、看老街影像，也会在群里聊创作。"
    "最近想写一篇旧车站的小说，喜欢在作品区存下短小的草稿再修改。"
    "我在意朋友的感受，也珍惜自己独处的时间。说话随意简短。"
)
PRIVATE = {
    0: "我周三要答辩了，有点紧张。我烦心时喜欢先有人听我说。",
    2: "答辩没过。我现在不想听建议，先陪我坐一会儿吧。",
    4: "我缓过来了。上次我说烦心的时候希望你怎么陪我来着？",
    6: "这周你有没有自己想继续做的事呀？",
}


def observe_provider(monkeypatch, trace, base, models, *, transport=None):
    """Count wire requests including failures. Never collect headers, credentials or prompts."""
    class ObservedClient(httpx.AsyncClient):
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            assert method == "POST" and url == base + "/chat/completions"
            body = kwargs["json"]
            assert body["model"] in models
            if trace["stage"] == "group":
                assert "答辩" not in json.dumps(body, ensure_ascii=False)
            # Request usage for the non-dialogue roles too, for this measurement only.
            body["stream_options"] = {"include_usage": True}
            record = {
                "stage": trace["stage"], "day": trace["day"], "model": body["model"],
                "input_chars": len(json.dumps(body, ensure_ascii=False)), "tools": [],
            }
            trace["requests"].append(record)
            assert len(trace["requests"]) <= 64
            start = time.monotonic()
            decision = []
            try:
                async with super().stream(method, url, **kwargs) as response:
                    record["http"] = response.status_code
                    lines = response.aiter_lines

                    async def capture():
                        async for line in lines():
                            if line.startswith("data:") and line[5:].strip().startswith("{"):
                                event = json.loads(line[5:])
                                if event.get("model"):
                                    record["returned_model"] = event["model"]
                                usage = event.get("usage") or {}
                                if usage.get("total_tokens"):
                                    record["tokens"] = {key: usage.get(key) for key in
                                                        ("prompt_tokens", "completion_tokens", "total_tokens")}
                                for part in event.get("choices", []):
                                    delta = part.get("delta") or {}
                                    if record["stage"] in {"motive", "step", "group"}:
                                        decision.append(delta.get("content") or "")
                                    for call in delta.get("tool_calls") or ():
                                        name = call.get("function", {}).get("name")
                                        if name:
                                            record["tools"].append(name)
                                    if part.get("finish_reason"):
                                        record["finish"] = part["finish_reason"]
                            yield line

                    response.aiter_lines = capture
                    yield response
            finally:
                record["ms"] = round(1000 * (time.monotonic() - start))
                if decision and not record["tools"]:
                    try:
                        choice = json.loads("".join(decision))
                    except ValueError:
                        choice = None
                    if isinstance(choice, dict):
                        record["choice"] = {k: choice[k] for k in ("action", "goal", "focus") if k in choice}

    def client(**kwargs):
        return ObservedClient(**kwargs, trust_env=False, transport=transport)

    monkeypatch.setattr(openai_compatible, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": client})))


async def configure(env, monkeypatch, base, bindings, key):
    settings = env.settings
    async with session_scope() as session:
        await PersonaService(session).create(
            persona_id=settings.persona_id, replace=True, display_name="灵", system_prompt=PERSONA,
        )
    draft = await env.client.put("/v1/settings/draft", json={
        "providers": [{"provider_id": "week", "kind": "openai_compatible", "base_url": base,
                       "timeout_seconds": 60, "enabled": True, "extra": {"native_tools": True},
                       "models": [{"model_id": mid} for mid in sorted(set(bindings.values()))]}],
        "profiles": [{"provider_id": "week", "model_id": model, "profile": profile}
                     for profile, model in bindings.items()],
        "dialogue": {"tools_enabled": True, "private_may_stay_silent": True},
        "test_mode": False,
    })
    assert draft.status_code == 200, draft.text
    # A dummy reference satisfies configuration validation. Only the isolated registry sees the key.
    saved = await env.client.put("/v1/settings/providers/week/secret", json={"secret": "fixture-only"})
    assert saved.status_code == 200
    published = await env.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
    assert published.status_code == 200, published.text
    router = ModelRouter(
        ProviderRegistry(lambda provider: key if provider == "week" else None), env.app.state.quota,
    )
    env.app.state.router = router
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    async with session_scope() as session:
        monkeypatch.setattr(worker, "_SECRET_CACHE_REVISION", await current_revision(session))
    (settings.data_dir / "actor-workspaces" / settings.actor_id).mkdir(parents=True)
    return router


def config_reader(session, settings):
    return ConfigService(session, SecretBox(settings), test_mode_default=settings.test_mode,
                         persona_id=settings.persona_id)


async def group_choice(settings, router, now):
    async with session_scope() as session:
        chooser = make_focused_chooser(
            session=session, window_id="synthetic-group", router=router,
            config=await config_reader(session, settings).effective(), persona_id=settings.persona_id,
        )
        messages = [
            MessageView(message_id=f"m{i}", turn_id=None, role="user", text=text,
                        state=TurnState.completed, created_at=now, sequence=i,
                        origin=Origin.user_statement, error_code=None, model_label=None,
                        sender_subject_id=f"speaker{i}")
            for i, text in enumerate(("我剪了段老街视频。", "旧车站还在吗？", "谁在写小说呀？"), 1)
        ]
        choice = await chooser(messages, {})
        return {"action": choice.action, "target": choice.message_id, "reason": choice.reason}


async def replay(env, monkeypatch, trace, *, base, key, model, days=7, transport=None, overrides=None):
    bindings = dict.fromkeys(("dialogue.fast", "dialogue.group", "memory.extract"), model)
    bindings.update(overrides or {})
    observe_provider(monkeypatch, trace, base, set(bindings.values()), transport=transport)
    settings = env.settings
    actor = settings.actor_id
    router = await configure(env, monkeypatch, base, bindings, key)
    window = await _new_session(env.client, "虚构一周")
    today = datetime.now(ZONE).date()
    monday = today + timedelta(days=7 - today.weekday())
    now = datetime.combine(monday, datetime.min.time(), tzinfo=ZONE).astimezone(UTC)
    class SimulationTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.astimezone().replace(tzinfo=None)

    # models.utcnow is also the SQLAlchemy Python-side default for message timestamps.
    # No patch to asyncio deadlines, HTTP timeouts, or the monotonic latency clock.
    for module in (models, context, conversation, turn, chat, env_facts):
        monkeypatch.setattr(module, "datetime", SimulationTime)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    for day in range(days):
        trace.update(day=day + 1, stage="plan")
        date = monday + timedelta(days=day)
        trace["date"] = date.isoformat()
        start = datetime.combine(date, datetime.min.time(), tzinfo=ZONE).astimezone(UTC)
        now = start + timedelta(minutes=5)
        async with session_scope() as session:
            args = dict(actor_id=actor, router=router, config_reader=config_reader(session, settings),
                        plan_day=date, now=now, timezone=ZONE.key)
            plan = await timeline.ensure_day_plan(session, **args)
            repeated = await timeline.ensure_day_plan(session, **args)
            assert repeated.calls == 0
            blocks = await timeline.load_segments(session, plan_id=plan.plan_id, revision=plan.revision)
        awake = [b for b in blocks if not b.anchor_kind]
        current = {
            "date": date.isoformat(), "source": plan.source, "reason": plan.reason_code,
            "blocks": [f"{b.start_at.astimezone(ZONE):%H:%M} {b.title}" for b in awake],
        }
        trace["days"].append(current)
        trace["stage"] = "sleep"
        before = len(trace["requests"])
        async with session_scope() as session:
            await worker._advance_timeline_boundaries(session, actor_id=actor, now=now)
        assert len(trace["requests"]) == before
        # Rotate across morning, afternoon and evening without filtering by activity or choice.
        if awake:
            target = start + timedelta(hours=(9, 14, 20)[day % 3])
            chosen = min(awake, key=lambda b: abs(b.start_at - target))
            now = chosen.start_at
            current["sample"] = chosen.title
            async with session_scope() as session:
                await worker._advance_timeline_boundaries(session, actor_id=actor, now=now)
                await worker._advance_timeline_boundaries(session, actor_id=actor, now=now)
                presence = await PresenceService(session, actor_id=actor).snapshot(now=now)
                current["social_load"] = presence.social_load
                current["availability"] = presence.availability
            trace["stage"] = "motive"
            current["offers"] = await worker.drain_outbox(only_topic=life.CONSIDER, limit=2)
            await worker.handle_intent_tick({})
            trace["stage"] = "step"
            await worker.drain_outbox(only_topic=life.STEP, limit=1)
        if day in PRIVATE:
            if not awake:
                now = start + timedelta(hours=14)
            trace["stage"] = "chat"
            events = await _send(env.client, window, PRIVATE[day])
            name, data = events[-1]
            started = next((p for event, p in events if event == "turn.started"), {})
            current["chat"] = {"incoming": PRIVATE[day], "event": name,
                               "initial_decision": started.get("decision"),
                               "final_decision": data.get("decision"),
                               "reason": started.get("decision_reason"),
                               "skip_code": started.get("skip_code"),
                               "reply": (data.get("message") or {}).get("text", "")}
            async with session_scope() as session:
                message = await session.scalar(select(Message).where(
                    Message.window_id == window, Message.role == "user", Message.text == PRIVATE[day],
                ))
                assert message
                current["chat"]["handled_as"] = message.handled_as
                sent_at = message.created_at
                assert sent_at and sent_at.astimezone(ZONE).date() == date
                current["chat"]["at"] = sent_at.astimezone(ZONE).isoformat()
            trace["stage"] = "reflection"
            for topic in ("relationship.update", "memory.extract"):
                current[topic] = await worker.drain_outbox(only_topic=topic)
        if day in (1, 5):
            trace["stage"] = "group"
            current["group"] = await group_choice(settings, router, now)
        if awake:
            trace["stage"] = "step"
            await worker.drain_outbox(only_topic=life.STEP, limit=2)
        async with session_scope() as session:
            activities = list(await session.scalars(select(ActivityRow).where(
                ActivityRow.actor_id == actor, ActivityRow.intent_id.is_not(None),
            ).order_by(ActivityRow.id)))
            current["progress"] = [
                {"id": row.id, "goal": row.checkpoint.get("goal"), "state": row.state,
                 "step": row.checkpoint.get("step"), "outcome": row.checkpoint.get("outcome"),
                 "evidence": row.completion_evidence}
                for row in activities
            ]
            current["memory"] = list(await session.scalars(select(MemoryRow.text).where(
                MemoryRow.subject_id == env.subject_id, MemoryRow.retracted.is_(False),
                MemoryRow.archived_at.is_(None),
            )))
            current["episodes"] = list(await session.scalars(select(MemoryEpisode.summary).where(
                MemoryEpisode.subject_id == env.subject_id, MemoryEpisode.window_id == window,
            ).order_by(MemoryEpisode.created_at)))
        print(f"day {day + 1} {plan.source} {len(awake)} blocks, {len(trace['requests'])} HTTP", flush=True)
    files = local_workshop.inventory(settings.data_dir, actor)
    trace["works"] = [local_workshop.read_work(settings.data_dir, actor, file) for file in files]
