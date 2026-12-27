"""A real private file and syntax observation drive decisions, without running the file."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.intent.service import IntentService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, Message
from ling.kernel import independent_activity as lane
from tests.integration.test_tool_discovery import names, proposal
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401


@pytest.mark.parametrize("ending", ["finish", "stop"])
async def test_native_workshop_can_end_on_the_verified_read(logged_in, endpoint, ending):
    await _bind_model(logged_in, enabled=True)
    settings = logged_in.settings
    root = settings.data_dir / "actor-workspaces" / settings.actor_id
    root.mkdir(parents=True)
    file = "work-" + "a" * 24 + ".md"
    (root / file).write_text("旧作里有只松鼠。")
    async with session_scope() as db:
        intent = await IntentService(db, actor_id=settings.actor_id).propose(
            source_kind="event",
            source_ref="synthetic:read",
            goal="想打开旧作，看看里面有什么小动物",
            kind="act",
            visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aid = await db.scalar(
            select(ActivityRow.id).where(ActivityRow.intent_id == intent.intent_id)
        )
    endpoint.script = [
        proposal(("open", "activity_open_work", {"file": file})),
        proposal(("end", "activity_" + ending, {})),
    ]
    for revision in range(2):
        await lane.step(
            settings,
            logged_in.app.state.router,
            activity_id=aid,
            revision=revision,
            clock=lambda: datetime.now(UTC),
        )
    first, second = endpoint.requests
    assert "activity_finish" not in names(first)
    assert {"activity_finish", "activity_stop", "activity_save_work"} <= names(second)
    assert "松鼠" in second["messages"][-1]["content"]
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == ("completed" if ending == "finish" else "cancelled")
        assert bool(row.completion_evidence) == (ending == "finish")
    assert list(root.iterdir()) == [root / file]


@pytest.mark.parametrize("revise", [True, False])
async def test_save_check_revise_from_private_intent(logged_in, monkeypatch, tmp_path, revise):
    settings = logged_in.settings
    root = settings.data_dir / "actor-workspaces" / settings.actor_id
    root.mkdir(parents=True)
    marker = tmp_path / "must-not-exist"
    content = f"open({str(marker)!r}, 'w').close()"
    async with session_scope() as s:
        intent = await IntentService(s, actor_id=settings.actor_id).propose(
            source_kind="event",
            source_ref="synthetic:workshop",
            goal="试写自己的作品",
            kind="act",
            visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as s:
        row = (
            await s.scalars(select(ActivityRow).where(ActivityRow.intent_id == intent.intent_id))
        ).one()
        aid = row.id
    inputs = []

    async def choose(_settings, _router, _prompt, data, *, profile):
        assert profile == "life.action"
        inputs.append(data)
        if len(inputs) == 1:
            assert "save_work" in data["工具"] and "open_work" not in data["工具"]
            assert "check_python" not in data["工具"]
            return {"action": "save_work", "text": "def bad(", "format": "py"}
        last = data["上一步真实结果"]
        if len(inputs) in {2, 4}:
            assert (root / last["file"]).is_file()
            assert {"open_work","check_python"} <= set(data["工具"])
            assert "finish" in data["作品进展"] and "save_work" in data["作品进展"]
            return {"action": "check_python", "file": last["file"]}
        if len(inputs) == 3:
            assert last["syntax_ok"] is False
            if not revise:
                return {"action": "finish"}
            return {"action": "save_work", "format": "py", "text": content}
        assert last["syntax_ok"] is True
        return {"action": "finish"}

    monkeypatch.setattr(lane, "_decision", choose)
    total = 5 if revise else 3
    for i in range(total):
        await lane.step(
            settings, None, activity_id=aid, revision=i, clock=lambda: datetime.now(UTC)
        )
    assert len(inputs) == total
    assert not marker.exists()
    assert {f.read_text() for f in root.iterdir()} == ({"def bad(", content} if revise else {"def bad("})
    async with session_scope() as s:
        row = await s.get(ActivityRow, aid)
        if not revise:
            assert row.state == "failed" and not row.completion_evidence
            assert row.checkpoint["outcome"] == "syntax_check_failed"
            return
        assert row.state == "completed"
        assert row.completion_evidence == "kind=observed;Python 语法检查通过，没有运行程序或测试"
        assert not list(await s.scalars(select(Message)))


@pytest.mark.parametrize("change", ["none", "last_character", "format", "shorter"])
async def test_consecutive_saves_compare_the_full_version_before_writing(logged_in, monkeypatch, change):
    settings = logged_in.settings
    root = settings.data_dir / "actor-workspaces" / settings.actor_id
    root.mkdir(parents=True)
    async with session_scope() as db:
        intent = await IntentService(db, actor_id=settings.actor_id).propose(
            source_kind="event",
            source_ref="synthetic:twilight",
            goal="写下晚霞的样子，看看读回来的版本",
            kind="act",
            visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aid = (await db.scalars(select(ActivityRow.id).where(ActivityRow.intent_id == intent.intent_id))).one()

    # A change at the end is invisible in both the model view and the persisted excerpt.
    original = "#" * 2401 + "晚霞"
    updated = {"last_character": original[:-1] + "风", "shorter": original[:240]}.get(change, original)
    form = "py" if change == "format" else "md"

    async def choose(_settings, _router, _prompt, data, **options):
        if not (previous := data["上一步真实结果"]):
            return {"action": "save_work", "format": "md", "text": original}
        assert previous["truncated"] and previous["text"] == original[:240]
        return {"action": "save_work", "format": form, "text": updated}

    monkeypatch.setattr(lane, "_decision", choose)
    for step in range(2):
        await lane.step(settings, None, activity_id=aid, revision=step, clock=lambda: datetime.now(UTC))
    entries = sorted((f.suffix, f.read_text()) for f in root.iterdir())
    async with session_scope() as db:
        activity = await db.get_one(ActivityRow, aid)
        assert not activity.completion_evidence
        if change == "none":
            assert entries == [(".md", original)]
            assert activity.state == "paused" and activity.checkpoint["outcome"] == "no_new_observation"
            assert activity.checkpoint["step"] == 1
        else:
            assert entries == sorted([(".md", original), ("." + form, updated)])
            assert activity.checkpoint["step"] == 2
            assert (root / activity.checkpoint["observation"]["file"]).read_text() == updated


@pytest.mark.parametrize("extra", [None, "md", "py"])
async def test_available_readers_follow_the_open_version(logged_in, extra):
    from tests.integration.test_computer_activity import Planner

    settings = logged_in.settings
    root = settings.data_dir / "actor-workspaces" / settings.actor_id
    root.mkdir(parents=True)
    script = "work-" + "a" * 24 + ".py"
    (root / script).write_text("answer = 42")
    if extra:
        (root / ("work-" + "b" * 24 + "." + extra)).write_text("other = 2")
    async with session_scope() as db:
        intent = await IntentService(db, actor_id=settings.actor_id).propose(
            source_kind="event",
            source_ref="synthetic:readers",
            goal="打开小程序，看看语法对不对",
            kind="act",
            visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aid = (
            await db.scalars(
                select(ActivityRow.id).where(ActivityRow.intent_id == intent.intent_id)
            )
        ).one()

    async def choose(revision, action):
        plan = Planner({"action": action, **({"file": script} if action != "finish" else {})})
        await lane.step(
            settings, plan, activity_id=aid, revision=revision, clock=lambda: datetime.now(UTC)
        )
        assert len(plan.menus) == 1
        return plan.menus[0]

    initial = await choose(0, "open_work")
    assert {"open_work", "check_python", "save_work"} <= set(initial["工具"])
    opened = await choose(1, "check_python")
    assert opened["上一步真实结果"]["text"] == "answer = 42"
    assert "check_python" in opened["作品进展"]
    assert script in opened["自己的作品"]
    assert ("open_work" in opened["工具"]) == (extra is not None)
    assert {"check_python", "save_work"} <= set(opened["工具"])
    checked = await choose(2, "finish")
    assert checked["上一步真实结果"]["syntax_ok"] is True
    assert "作品进展" not in checked
    assert ("check_python" in checked["工具"]) == (extra == "py")
    assert {"open_work", "save_work"} <= set(checked["工具"])
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == "completed" and "语法检查通过" in row.completion_evidence
