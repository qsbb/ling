"""A choice of wording is useful in a live drafting task, never a permanent quote."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.memory.gist_proposal import validate_proposal
from ling.domains.memory.gist_store import projections_current
from ling.infra.db import session_scope
from ling.infra.models import MemoryGistBatch, Message, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_memory_gists import Router, latest, proposal, submit
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
LEFT, RIGHT = "把夜色拧小一点", "把夜色调暗一点"
PAIR = f"“{LEFT}”和“{RIGHT}”"
LINE = f"电台片头用{PAIR}，哪句念出来更像悄悄话？放在门房的伞是红的。"
TOPIC = f"对方在比较电台片头的{PAIR}，想读得亲切些。"
QUESTION = "刚才那两句片头，哪句更自然？"


def draft() -> dict:
    return {"events": [], "recent": {
        "topic": {"text": TOPIC, "refs": ["a"]},
        "open_questions": [{"text": "怎么说更有低语的感觉？", "refs": ["a"]}],
    }}


def test_comparison_cannot_unlock_a_story_or_an_unrelated_quote() -> None:
    assert validate_proposal(draft(), {"a": LINE}, set()).recent is not None
    with pytest.raises(ValueError, match="copied source"):
        validate_proposal(proposal(TOPIC), {"a": LINE}, set())
    for statement in (
        f"我分别在信里看到了{PAIR}，读完就回家了。",
        f"我今天试了{PAIR}。他拿走了哪句名言的手稿？",
        f"喜欢“{RIGHT}”还是“别的台词”？两句里你选哪个？",
    ):
        with pytest.raises(ValueError, match="copied source"):
            validate_proposal(draft(), {"a": statement}, set())
    extended = draft()
    extended["recent"]["topic"]["text"] += "还说“放在门房的伞是红的”。"
    with pytest.raises(ValueError, match="copied source"):
        validate_proposal(extended, {"a": LINE}, set())


@pytest.mark.parametrize("position", ["topic", "both", "question", "straight", "full_width"])
async def test_pair_is_private_question_specific_and_expires(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, position: str,
) -> None:
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    window = await _new_session(logged_in)
    line = LINE
    if position == "straight":
        line = LINE.replace("“", "'").replace("”", "'")
    elif position == "full_width":
        line = LINE.replace("“", "＂").replace("”", "＂")
    await submit(logged_in, window, line)
    router = Router()
    router.result = draft()
    recent = router.result["recent"]
    if position != "topic":
        recent["open_questions"][0]["text"] = f"‘{LEFT}’还是‘{RIGHT}’听起来像低语？"
        recent["topic"]["text"] = (
            "想选好电台片头的说法。" if position == "question"
            else TOPIC.replace("“", "‘").replace("”", "’")
        )
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        state = (await db.scalars(select(MemoryGistBatch))).one()
        recorded = json.dumps(state.recent, ensure_ascii=False)
        assert "电台片头" in recorded and LEFT not in recorded and RIGHT not in recorded
        assert state.recent["choice"] in state.message_ids
        assert "候选甲" in recorded and "候选乙" in recorded
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    for path in (BASE, "/v1/memory/graph?part=events"):
        response = await logged_in.client.get(path)
        assert response.status_code == 200 and LEFT not in response.text and RIGHT not in response.text
    other = await _new_session(logged_in)
    for target, question in (
        (other, QUESTION), (window, "还记得电台片头的事吗？"),
        (window, "电台片头那两句哪句更好不用再说了。"), (window, "诗集封面那两句，哪句更好？"),
    ):
        _, prompt = await render(logged_in, target, question)
        assert LEFT not in prompt and RIGHT not in prompt, question
    selected, prompt = await render(logged_in, window, QUESTION)
    assert selected.meta["recent_selected"] == 1 and LEFT in prompt and RIGHT in prompt
    assert "门房" not in prompt and line not in prompt
    assert prompt.count(LEFT) == prompt.count(RIGHT) == 1
    async with session_scope() as db:
        params = dict(subject_id=logged_in.subject_id, window_id=window, sources=selected.context_sources)
        assert await projections_current(db, **params)
        await db.execute(update(MemoryGistBatch).values(recent_until=utcnow() - timedelta(minutes=1)))
        assert not await projections_current(db, **params)
    _, expired = await render(logged_in, window, QUESTION)
    assert LEFT not in expired and RIGHT not in expired


def test_do_not_bind_unrelated_choices_to_a_single_question() -> None:
    data = draft()
    other = "封面想选‘横排’还是‘竖排’，哪个更合适？"
    data["recent"]["open_questions"][0] = {"text": "封面在‘横排’和‘竖排’中如何挑？", "refs": ["b"]}
    with pytest.raises(ValueError, match="comparison source"):
        validate_proposal(data, {"a": LINE, "b": other}, set())


def test_alternative_labels_are_not_a_general_quote_exception() -> None:
    data = draft()
    data["recent"]["open_questions"][0]["text"] = f"要保留‘{LEFT}’吗？"
    with pytest.raises(ValueError, match="copied source"):
        validate_proposal(data, {"a": LINE}, set())
