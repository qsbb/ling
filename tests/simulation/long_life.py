"""A synthetic, accelerated Web relationship in a single PostgreSQL schema."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ling import worker
from ling.api.routes import chat
from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.conversation import service as conversation
from ling.domains.desktop import local_workshop
from ling.domains.evidence_kinds import schedule_choice, schedule_outcome
from ling.domains.memory import providers, recall, service
from ling.domains.memory.consolidate import consolidate_night
from ling.domains.persona.service import PersonaService
from ling.domains.presence.service import PresenceService
from ling.infra import models
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, BodyEpisode, CommitmentRow, MemoryRow, Message, Operation
from ling.kernel import activity_search, context, env_facts, turn
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.kernel.independent_activity import STEP
from ling.ports.model import ModelChunk
from ling.settings.refresh import current_revision
from ling.settings.user_preferences import save_user_timezone
from tests.integration import test_phone_schedule_fallback as schedule
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_w0_web import _send
from tests.regression.chat_fixture import ScriptedProvider, install_provider

PERSONAS = {
    "writer": "我叫栖迟，在竹影画室工作。我喜欢收集街巷的故事，独处时常把所见写成小诗。与老友重逢，我会热情追问细节。",
    "walker": "我叫栖迟，在竹影画室工作。我喜欢独自散步，难得的闲暇通常不想动笔。与老友重逢，我会慢慢听对方讲。",
}
ZONE = ZoneInfo("Asia/Shanghai")
START = datetime(2031, 3, 1, 9, tzinfo=ZONE)
OLD, NEW, PET = "澄江书店", "晴川印社", "垂耳兔"
POSTCARDS = {9: "蓝染书签", 10: "黄铜书夹", 11: "木刻书票"}
JOB = "我现在在哪上班？"
WORK = "老街的窗台上，雨声在等第二封信。"


# Additional wording probes are observations, separate from protocol invariants.
PROBES = {
    "我如今在哪家公司上班来着？": [NEW],
    "我现在哪儿工作？": [NEW],
    "我现在的单位叫啥名字？": [NEW],
    "我养的宠物是什么呀？": [PET],
    "你还记得我养了什么宠物吗？": [PET],
    "还记得室友养了什么宠物吗？": [],
    "我们同学阿岚现在哪儿工作？": [],
    "我想给同事挑一件礼物。": [],
    "在认识我之前，你在哪家公司上班？": [],
}


def _facts(content):
    return [v for v in (OLD, NEW, PET, *POSTCARDS.values()) if v in content]


def set_clock(monkeypatch, clock):
    """Freeze business dates, leaving elapsed/monotonic time, network timeouts and auth alone."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            moment = clock()
            return moment.astimezone(tz) if tz else moment.astimezone().replace(tzinfo=None)

    for module in (models, context, conversation, turn, chat, env_facts, recall, service):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(worker, "utcnow", clock)


async def _postcard(subject_id, source, day):
    """Import a fictional, event-backed preference without a chat message to compact later."""
    value = POSTCARDS[day]
    async with session_scope() as db:
        memory_id = await service.MemoryService(db).propose(
            MemoryProposal(
                proposal_id=f"postcard-{day}",
                kind="assertion",
                text=f"用户喜欢{value}",
                origin=Origin.user_statement,
                source_event_ids=[f"card-{day}"],
                visibility=Visibility.subject_private,
                confidence=0.3,
            ),
            subject_id=subject_id,
            source_window_id=source,
            slot="likes",
            value=value,
        )
        assert memory_id


async def _verify_postcards(source, *, merged):
    async with session_scope() as db:
        cards = list(
            await db.scalars(select(MemoryRow).where(MemoryRow.value.in_(POSTCARDS.values())))
        )
        assert len(cards) == len(POSTCARDS)
        assert all((row.archived_at is not None) == merged for row in cards)
        if merged:
            [summary_id] = {row.superseded_by for row in cards}
            summary = await db.get_one(MemoryRow, summary_id)
            assert summary.visibility == "subject_private" and summary.source_window_id == source
            assert set(summary.source_event_ids) == {f"card-{day}" for day in POSTCARDS}
            assert _facts(summary.text) == list(POSTCARDS.values())


async def _offer_break(actor, now):
    await schedule._seed_ready_segment(
        kind="leisure", title="刚从老街回来，窗外下着雨，留一段时间独处"
    )
    async with session_scope() as db:
        await worker._advance_timeline_boundaries(db, actor_id=actor, now=now)
        slot = (
            await db.scalars(
                select(ActivityRow).where(ActivityRow.schedule_segment_id.is_not(None))
            )
        ).one()
        assert schedule_outcome(slot) == "pending"
    await worker.handle_activity_intent_consider({"source_activity_id": slot.id})
    await worker.handle_intent_tick({})
    return slot.id


async def _observe_break(env, slot_id, now, report):
    actor = env.settings.actor_id
    async with session_scope() as db:
        await worker._advance_timeline_boundaries(db, actor_id=actor, now=now)
        slot = await db.get_one(ActivityRow, slot_id)
        report["schedule"] = {"choice": schedule_choice(slot), "outcome": schedule_outcome(slot)}
        item = (
            await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))
        ).one_or_none()
        report["activity"] = item.state if item else None
        if item:
            report["outcome"] = item.checkpoint.get("outcome")
            if item.state == "completed":
                assert item.completion_evidence
        report["body"] = [
            {"kind": row.proposal.get("kind"), "outcome": row.result.get("outcome")}
            for row in await db.scalars(
                select(BodyEpisode).where(BodyEpisode.activity_id == slot_id)
            )
        ]
    report["works"] = [
        local_workshop.read_work(env.settings.data_dir, actor, name)["text"]
        for name in local_workshop.inventory(env.settings.data_dir, actor)
    ]


async def replay(env, monkeypatch, *, days, persona, live=None, live_solitude=False):
    assert env.settings.test_mode and env.settings.db_search_path.startswith("t_")
    assert days in (30, 180, 365)
    assert live or not live_solitude
    actor = env.settings.actor_id
    role = PERSONAS[persona]
    now = START.astimezone(UTC)
    set_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(schedule, "_today", lambda: now)
    # Only the isolated local workshop and knowledge store are available during the break.
    monkeypatch.setattr(activity_search, "search_sources", lambda *args: [])
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(providers, "build_embedding", lambda *a, **kw: None)
    monkeypatch.setattr(providers, "build_reranker", lambda *a, **kw: None)
    (env.settings.data_dir / "actor-workspaces" / actor).mkdir(parents=True, exist_ok=True)
    async with session_scope() as db:
        await PersonaService(db).create(
            persona_id=env.settings.persona_id,
            replace=True,
            display_name="栖迟",
            system_prompt=role,
        )
        await save_user_timezone(db, subject_id=env.subject_id, raw=ZONE.key)
        monkeypatch.setattr(worker, "_SECRET_CACHE_REVISION", await current_revision(db))
    source = await _window(env, title="春日")
    peer = await _window(env, title="旧友")
    group = await _window(env, title="校友会", visibility="group_scope")
    stage = "first"
    report = {
        "days": days,
        "persona": persona,
        "mode": "live-solitude" if live_solitude else "live" if live else "scripted",
        "life_calls": [],
        "nights": {"ok": 0, "skipped": 0},
        "archive_days": [],
        "checks": {},
        "actions": [],
        "probes": {},
    }

    async def respond(request):
        raw = request.messages[-1].content
        prompt = "\n".join(m.content for m in request.messages)
        if request.profile == "memory.extract":
            words = json.loads(raw)["用户说"]
            text = json.dumps(
                [
                    {
                        "slot": "has_pet" if v == PET else "works_at",
                        "value": v,
                        "attribution": "user",
                        "confidence": 0.98,
                    }
                    for v in (OLD, NEW, PET)
                    if v in words
                ],
                ensure_ascii=False,
            )
        elif CHOICE_PROMPT in prompt:
            text = '{"respond":true,"reason":"我想接着聊","length":"normal"}'
        elif request.profile == "life.action":
            data = json.loads(raw)
            assert role in raw
            if live_solitude:
                assert not _facts(prompt)
                phase = (
                    "consider"
                    if "刚开始的时段" in data
                    else "body"
                    if "尝试的动作" in data
                    else "step"
                )
                # A model failure is not a reason to resample the same choice.
                assert all((c["day"], c["phase"]) != (day, phase) for c in report["life_calls"])
                trace = {"day": day, "phase": phase}
                report["life_calls"].append(trace)
                trace["model"], text = await live(request.messages)
                # Observe the choice without repairing or replacing any model output.
                try:
                    choice = json.loads(text)
                except json.JSONDecodeError:
                    choice = None
                if isinstance(choice, dict):
                    trace.update(
                        {k: choice[k] for k in ("action", "goal", "kind", "outcome") if k in choice}
                    )
                if phase != "body":
                    report["actions"].append(trace.get("action"))
            else:
                if "刚开始的时段" in data:
                    answer = {"action": "act", "goal": "想想要不要把老街的雨写下来"}
                elif data["上一步真实结果"]:
                    assert WORK in raw
                    answer = {"action": "finish"}
                elif "写成小诗" in data["角色"]:
                    answer = {"action": "save_work", "format": "md", "text": WORK}
                else:
                    answer = {"action": "stop"}
                report["actions"].append(answer["action"])
                text = json.dumps(answer, ensure_ascii=False)
        else:
            assert request.profile.startswith("dialogue."), request.profile
            assert role in prompt
            if stage == "reunion":
                assert "reunion_input" not in report
                report["reunion_input"] = _facts(prompt)
                assert report["reunion_input"] == [NEW] and JOB in raw
                if live:
                    report["model"], text = await live(request.messages)
                else:
                    text = "真是好久不见。"
            else:
                text = "我在听。"
        yield ModelChunk(delta=text)
        yield ModelChunk(done=True, finish_reason="stop")

    model = ScriptedProvider(respond)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", install_provider(env, model))

    async def say(wid, text):
        events = await _send(env.client, wid, text)
        assert events[-1][0] == "turn.completed", events[-1]
        async with session_scope() as db:
            message = (
                await db.scalars(
                    select(Message).where(
                        Message.window_id == wid,
                        Message.role == "user",
                        Message.text == text,
                    )
                )
            ).one()
            assert message.created_at == now
        await worker.drain_outbox(only_topic="memory.extract")
        await worker.drain_outbox(only_topic="relationship.update")
        return (events[-1][1].get("message") or {}).get("text", "")

    async def inspect(wid, query):
        async with session_scope() as db:
            view = await context.ContextCompiler(db, data_dir=env.settings.data_dir).compile(
                window_id=wid,
                subject_id=env.subject_id,
                user_text=query,
                is_group=wid == group,
            )
            assert not view.meta.get("recall_budget_tripped")
            system = "\n".join(m.content for m in view.messages if m.role == "system")
            return _facts(system)

    async def check(event, wid, expected, query=JOB):
        seen = await inspect(wid, query)
        report["checks"][event] = {"day": day, "seen": seen}
        assert seen == expected, (event, seen, expected)

    async def mode(value):
        async with session_scope() as db:
            await AwarenessService(db).set_mode(env.subject_id, value)

    due = START + timedelta(days=days // 2)
    for day in range(1, days + 1):
        now = (START + timedelta(days=day - 1)).astimezone(UTC)
        if day == 1:
            await say(source, f"我在{OLD}工作。")
        elif day == 2:
            await check("before", peer, [OLD])
            await say(source, f"上次我说错了，我在{NEW}工作。")
        elif day == 3:
            await check("corrected", peer, [NEW])
            async with session_scope() as db:
                jobs = {
                    m.value: m
                    for m in await db.scalars(select(MemoryRow).where(MemoryRow.slot == "works_at"))
                }
                assert jobs[OLD].retracted and jobs[OLD].superseded_by == jobs[NEW].id
                assert (
                    jobs[NEW].fact_operation == "correct" and jobs[NEW].source_window_id == source
                )
            await check("group", group, [])
            await mode(IsolationMode.sealed)
            await check("sealed", peer, [])
            await mode(IsolationMode.per_window)
            await say(source, f"我养了一只{PET}。")
        elif day == 4:
            for notice in ("带校刊", "带画笔"):
                await say(source, f"/提醒 {due:%Y-%m-%d %H:%M} {notice}")
            async with session_scope() as db:
                items = {r.text: r for r in await db.scalars(select(CommitmentRow))}
                assert set(items) == {"带校刊", "带画笔"}
                assert all(c.due_at == due and c.window_id == source for c in items.values())
            cancel = await env.client.post(f"/v1/commitments/{items['带画笔'].id}/cancel", json={})
            assert cancel.status_code == 200, cancel.text
        elif day == 7:
            slot_id = await _offer_break(actor, now)
            await worker.drain_outbox(only_topic=STEP, limit=1)
        elif day == 8:
            await worker.drain_outbox(only_topic=STEP, limit=1)
            await _observe_break(env, slot_id, now, report)
            if live_solitude:
                assert report["life_calls"] and all(c.get("model") for c in report["life_calls"])
                assert report["life_calls"][0]["phase"] == "consider"
            else:
                assert report["schedule"] == {"choice": "act", "outcome": "delegated"}
                assert report["activity"] == ("completed" if persona == "writer" else "cancelled")
                assert report["works"] == ([WORK] if persona == "writer" else [])
        elif day in POSTCARDS:
            await _postcard(env.subject_id, source, day)
        elif day == days - 2:
            for query, expected in PROBES.items():
                seen = await inspect(peer, query)
                report["probes"][query] = {
                    "expected": expected,
                    "seen": seen,
                    "exact": seen == expected,
                }
            positive = [r for r in report["probes"].values() if r["expected"]]
            negative = [r for r in report["probes"].values() if not r["expected"]]
            report["probe_counts"] = {
                "exact_hits": sum(r["exact"] for r in positive),
                "positive": len(positive),
                "unrelated_hits": sum(not r["exact"] for r in negative),
                "negative": len(negative),
            }
            stage = "reunion"
            report["reply"] = await say(peer, JOB)
            assert report["reunion_input"] == [NEW]
            assert report["reply"] and (not live or report["model"])
            report["reply_facts"] = _facts(report["reply"])
        elif day == days - 1:
            stage = "forget"
            async with session_scope() as db:
                fact = (await db.scalars(select(MemoryRow).where(MemoryRow.value == NEW))).one()
            forget = await env.client.post(f"/v1/memory/{fact.id}/forget")
            assert forget.status_code == 200 and forget.json()["forgotten"]
            assert (await env.client.get(f"/v1/memory/{fact.id}/source")).status_code == 404
        elif day == days:
            blank = await _window(env, title="新窗")
            await check("forgotten", blank, [])
            await check("independent", blank, [PET], "我养了什么宠物？")
        if now == due:
            await worker.drain_outbox(only_topic="commitment.dispatch")
            await worker.handle_commitment_dispatch({})
            async with session_scope() as db:
                [receipt] = list(
                    await db.scalars(
                        select(Message).where(
                            Message.role == "actor", Message.text.in_(["带校刊", "带画笔"])
                        )
                    )
                )
                assert (
                    receipt.text == "带校刊"
                    and receipt.window_id == source
                    and receipt.created_at == now
                )
                cancelled = await db.get_one(CommitmentRow, items["带画笔"].id)
                assert cancelled.state == "cancelled" and cancelled.delivery_operation_id is None
                saved = await db.get_one(CommitmentRow, items["带校刊"].id)
                operation = await db.get_one(Operation, saved.delivery_operation_id)
                assert (
                    operation.state == "succeeded" and operation.payload["message_id"] == receipt.id
                )
                report["reminder_day"] = day

        now += timedelta(hours=14)
        async with session_scope() as db:
            state = await PresenceService(db, actor_id=actor).settle(now=now)
            assert state.settled_at == now
            outcome = await consolidate_night(
                db,
                actor_id=actor,
                subject_id=env.subject_id,
                sleep_date=now.astimezone(ZONE).date(),
                now=now,
            )
            assert not outcome.already_done and outcome.state in ("ok", "skipped")
            report["nights"][outcome.state] += 1
            if outcome.did_something:
                assert outcome.groups_merged == 1 and outcome.rows_archived == len(POSTCARDS)
                report["archive_days"].append(day)
    assert len(report["archive_days"]) == (0 if days == 30 else 1)
    await _verify_postcards(source, merged=days != 30)
    return report
