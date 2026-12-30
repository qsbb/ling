"""媒体证据必须真正喂进上下文——而且推断不能伪装成事实。

第 34 轮把描述写进了库，但**没有任何人读它**：`fact_descriptions()` 无调用方，
`described_in_window()` 也还没被上下文用上。本轮把它接上。

四条硬约束：

1. 模型推断进上下文，但**标注为不确定**，`origin=model_inference`
2. 混合（有人说的也有推断的）取**较弱**保证：整块按推断标注
3. 别的窗口的证据不串进来（媒体是 window_private）
4. 推断仍然**不进** `fact_descriptions`——上下文里出现过不等于成为事实
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.consent.service import ConsentService
from ling.domains.media.service import (
    INBOUND_SCOPE,
    ORIGIN_HUMAN,
    ORIGIN_MODEL,
    MediaEvidenceService,
)
from ling.infra.db import session_scope
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import TestEnv, dialogue_config

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"


def subject_of(env: TestEnv) -> str:
    """窗口归属与授权都必须用**登录者**的 subject，否则 get_window 会 404。"""
    return env.subject_id

INFERRED = "桌上有一只橘猫（推断）"
STATED = "这是我家的猫"


async def _clean() -> None:
    from sqlalchemy import delete

    from ling.infra.models import ConsentRule, MediaEvidenceRow

    async with session_scope() as session:
        await session.execute(
            delete(MediaEvidenceRow).where(MediaEvidenceRow.actor_id == ACTOR)
        )
        await session.execute(
            delete(ConsentRule).where(ConsentRule.subject_id.like("subj_media_ctx%"))
        )


@pytest.fixture(autouse=True)
async def _reset(logged_in: TestEnv) -> None:  # noqa: ARG001
    await _clean()
    yield
    await _clean()


async def _window(env: TestEnv, title: str = "media") -> str:
    r = await env.client.post("/v1/sessions", json={"title": title})
    return r.json()["session_id"]


async def _evidence(
    *,
    subject: str,
    window_id: str,
    description: str,
    origin: str = ORIGIN_MODEL,
    ref: str = "obj/pic.jpg",
    expires_in: int | None = None,
) -> str:
    async with session_scope() as session:
        consent = ConsentService(session)
        if not (await consent.get(subject, INBOUND_SCOPE)).granted:
            await consent.grant(subject_id=subject, scope=INBOUND_SCOPE)
        svc = MediaEvidenceService(session, actor_id=ACTOR)
        view = await svc.record(
            subject_id=subject,
            window_id=window_id,
            media_ref=ref,
            expires_at=(
                datetime.now(UTC) + timedelta(minutes=expires_in)
                if expires_in is not None
                else None
            ),
        )
        await svc.describe(
            view.evidence_id,
            window_id=window_id,
            description=description,
            description_origin=origin,
        )
        return view.evidence_id


def _lane(compiled: object, name: str):  # noqa: ANN202
    for contribution in compiled.contributions:  # type: ignore[attr-defined]
        if contribution.lane == name:
            return contribution
    return None


async def _compile(subject: str, window_id: str, text: str = "这图是什么"):  # noqa: ANN202
    async with session_scope() as session:
        return await ContextCompiler(session, actor_id=ACTOR).compile(
            subject_id=subject, window_id=window_id, user_text=text
        )


# ---------------------------------------------------------------- 注入


async def test_inferred_description_enters_context_labeled(logged_in: TestEnv) -> None:
    """推断进上下文，但必须标成不确定、且 origin=model_inference。"""
    window_id = await _window(logged_in)
    await _evidence(subject=logged_in.subject_id, window_id=window_id, description=INFERRED, origin=ORIGIN_MODEL)

    compiled = await _compile(logged_in.subject_id, window_id)
    media = _lane(compiled, "media")
    assert media is not None, "媒体证据没进上下文"
    assert INFERRED in media.text
    # 断言**紧跟在描述后面**的那条标注，而不是全文里出现过"推断"二字——
    # 末尾的说明句本身就含"推断"，只查包含关系的话，
    # 把每条的具体标注删掉测试依然是绿的（实测过）。
    # 标注必须**按实际 kind** 说清"她是从什么东西推断的"（图片/视频/语音），
    # 且必须保留「推断」二字——丢了它，这条标注就退化成一句免责声明，
    # 她可能把自己的猜测当成对方说过的话。
    assert f"{INFERRED}（你自己看图片推断的，不确定）" in media.text, (
        f"推断没有被逐条标注：{media.text}"
    )
    assert "不要当成对方告诉过你的事实" in media.text
    assert media.origin.value == "model_inference"
    assert media.visibility.value == "window_private"


async def test_stated_description_enters_as_user_statement(logged_in: TestEnv) -> None:
    """人给的描述按用户陈述进上下文——这是推断的对照组。"""
    window_id = await _window(logged_in)
    await _evidence(subject=logged_in.subject_id, window_id=window_id, description=STATED, origin=ORIGIN_HUMAN)

    compiled = await _compile(logged_in.subject_id, window_id)
    media = _lane(compiled, "media")
    assert media is not None
    assert STATED in media.text
    assert media.origin.value == "user_statement"
    assert "不确定" not in media.text


async def test_mixed_takes_weaker_guarantee(logged_in: TestEnv) -> None:
    """只要有一张是推断的，整块按推断标注。

    不能因为"其余是人说的"就放宽——那样模型会把推断那部分一起当事实。
    """
    window_id = await _window(logged_in)
    await _evidence(subject=logged_in.subject_id, window_id=window_id, description=STATED, origin=ORIGIN_HUMAN, ref="a.jpg")
    await _evidence(subject=logged_in.subject_id, window_id=window_id, description=INFERRED, origin=ORIGIN_MODEL, ref="b.jpg")

    compiled = await _compile(logged_in.subject_id, window_id)
    media = _lane(compiled, "media")
    assert media is not None
    assert media.origin.value == "model_inference", "混合时取了较强保证"
    assert STATED in media.text and INFERRED in media.text


# ---------------------------------------------------------------- 边界


async def test_other_window_media_does_not_leak(logged_in: TestEnv) -> None:
    """媒体是 window_private：别的窗口的证据不能串进来。"""
    mine = await _window(logged_in, "mine")
    other = await _window(logged_in, "other")
    await _evidence(subject=logged_in.subject_id, window_id=other, description="别人的猫", origin=ORIGIN_MODEL)

    compiled = await _compile(logged_in.subject_id, mine)
    assert _lane(compiled, "media") is None, "别的窗口的媒体泄漏了"


async def test_expired_media_is_not_injected(logged_in: TestEnv) -> None:
    """过期证据不进上下文。

    注意构造顺序：不能先建一条已过期的再描述——`describe` 会（正确地）
    拒绝过期证据。所以先正常建+描述，再把 expires_at 拨到过去，
    这样测的是**读取侧**的门，而不是创建侧的门。
    """
    from ling.infra.models import MediaEvidenceRow

    window_id = await _window(logged_in)
    evidence_id = await _evidence(
        subject=logged_in.subject_id,
        window_id=window_id,
        description=INFERRED,
        origin=ORIGIN_MODEL,
    )
    async with session_scope() as session:
        row = await session.get(MediaEvidenceRow, evidence_id)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)

    compiled = await _compile(logged_in.subject_id, window_id)
    assert _lane(compiled, "media") is None, "过期证据进了上下文"


async def test_no_media_no_lane(logged_in: TestEnv) -> None:
    window_id = await _window(logged_in)
    compiled = await _compile(logged_in.subject_id, window_id)
    assert _lane(compiled, "media") is None


# ---------------------------------------------------------------- 事实边界


async def test_inference_in_context_is_still_not_fact(logged_in: TestEnv) -> None:
    """上下文里出现过 ≠ 成为事实。这是整条设计成立的前提。"""
    window_id = await _window(logged_in)
    evidence_id = await _evidence(
        subject=logged_in.subject_id,
        window_id=window_id, description=INFERRED, origin=ORIGIN_MODEL
    )

    compiled = await _compile(logged_in.subject_id, window_id)
    assert _lane(compiled, "media") is not None, "前置条件：确实进了上下文"

    async with session_scope() as session:
        svc = MediaEvidenceService(session, actor_id=ACTOR)
        view = await svc.get(evidence_id, window_id=window_id)
        assert view is not None
        assert view.fact_eligible is False
        assert await svc.fact_descriptions(window_id=window_id) == [], (
            "推断在进了上下文之后变成了事实"
        )


async def test_uploaded_draft_needs_a_visible_message_even_after_description(logged_in: TestEnv) -> None:
    from ling.domains.conversation.service import ConversationService
    from ling.infra.models import Message
    from tests.integration.test_web_media_upload import _grant, _tiny_png, _upload

    await _grant(logged_in)
    window = await _window(logged_in)
    eid = (await _upload(logged_in, window, _tiny_png(), "image/png")).json()["evidence_id"]
    async with session_scope() as db:
        await MediaEvidenceService(db, actor_id=ACTOR).describe(
            eid, window_id=window, description=INFERRED, description_origin=ORIGIN_MODEL,
        )
    assert not _lane(await _compile(logged_in.subject_id, window), "media")
    async with session_scope() as db:
        message = await ConversationService(db, actor_id=ACTOR).add_message(
            window, role="user", text="这张图", sender_subject_id=logged_in.subject_id,
            attachments_json=[{"kind": "image", "evidence_id": eid}],
        )
    media = _lane(await _compile(logged_in.subject_id, window), "media")
    assert INFERRED in media.text and "不是**这一轮" not in media.text
    async with session_scope() as db:
        row = await db.get(Message, message.message_id)
        assert row
        row.retracted_at = datetime.now(UTC)
    assert not _lane(await _compile(logged_in.subject_id, window), "media")


@pytest.mark.parametrize("tokens,manual", [(None, False), (32768, False), (None, True), (4096, False)])
async def test_full_description_survives_storage_even_when_the_prompt_needs_excerpts(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, tokens: int | None, manual: bool,
) -> None:
    from ling.kernel.context import DEFAULT_BUDGETS
    from ling.models.request_limits import estimate_input_tokens, input_capacity

    if manual:
        monkeypatch.setenv("LING_CONTEXT_BUDGET_SCALE", "1")
    else:
        monkeypatch.delenv("LING_CONTEXT_BUDGET_SCALE", raising=False)
    config = dialogue_config(tokens)
    available, _ = input_capacity(config.providers["p"], "m")

    window = await _window(logged_in)
    texts = ["描述开端" + "沿着湖岸" * 1700 + "实际是模型的猜想", "短片中有一把伞"]
    ids = []
    for i, text in enumerate(reversed(texts)):
        ids.append(await _evidence(subject=logged_in.subject_id, window_id=window, description=text, ref=f"obj/{i}.png"))
    async with session_scope() as db:
        stored = await MediaEvidenceService(db, actor_id=ACTOR).get(ids[-1], window_id=window)
        assert stored and stored.description == texts[0]
    async with session_scope() as db:
        answer = await ContextCompiler(db, actor_id=ACTOR, model_config=config).compile(
            subject_id=logged_in.subject_id, window_id=window, user_text="这图是什么", dialogue_profile="dialogue.fast",
        )
    media = _lane(answer, "media")
    assert media and any(media.text in message.content for message in answer.messages)
    if available is not None:
        assert estimate_input_tokens(answer.messages) <= available
    if manual:
        assert len(media.text) <= DEFAULT_BUDGETS["media"] * 2
    assert "描述开端" in media.text and "实际是模型的猜想（你自己看图片推断的，不确定）" in media.text
    if manual or tokens == 4096:
        assert "中间省略" in media.text
    else:
        assert texts[0] in media.text
    assert texts[1] in media.text
    assert set(media.source_event_ids) == set(ids)


@pytest.mark.parametrize("coalesce", [True, False])
@pytest.mark.parametrize("tokens", [4096, 32768])
async def test_handoff_and_attachments_share_the_budget_with_the_current_question(logged_in, coalesce, tokens):
    from ling.kernel.handoff import HandoffService
    from ling.models.request_limits import estimate_input_tokens, input_capacity

    env = logged_in
    await env.client.put("/v1/consents", json={"scope": "memory.cross_device", "granted": True})
    source, window = await _window(env), await _window(env)
    topic = "河堤集合。" + "沿途说明。" * 2000 + "更正，改走北门。"
    async with session_scope() as db:
        await HandoffService(db).create(subject_id=env.subject_id, source_window_id=source, recent_topic=topic)
    inferred = "岸边的灯。" + "☔" * 3600 + "桥下有水。"
    a = await _evidence(subject=env.subject_id, window_id=window, description=inferred)
    b = await _evidence(
        subject=env.subject_id, window_id=window, ref="obj/map.png", description="手绘地图", origin=ORIGIN_HUMAN,
    )
    config = dialogue_config(tokens)
    question = "接着聊吧。" + "行李标签编号 ABC27。" * 48 + "我该在哪儿等？"
    async with session_scope() as db:
        answer = await ContextCompiler(db, actor_id=ACTOR, model_config=config, coalesce_system=coalesce).compile(
            subject_id=env.subject_id, window_id=window, user_text=question, dialogue_profile="dialogue.fast",
        )
    available, _ = input_capacity(config.providers["p"], "m")
    assert available and estimate_input_tokens(answer.messages) <= available
    assert answer.messages[-1].content == question
    prompt = "\n".join(m.content for m in answer.messages)
    assert "河堤集合" in prompt and "更正，改走北门" in prompt and "只沿用核验过的这一段" in prompt
    assert "岸边的灯" in prompt and "桥下有水。（你自己看图片推断的，不确定）" in prompt
    assert "手绘地图（对方说的）" in prompt
    assert {f"media:{a}", f"media:{b}"} <= answer.context_sources
    if tokens == 4096:
        assert prompt.count("中间省略") == 2
    else:
        assert topic in prompt and inferred in prompt and not answer.meta.get("budget_overruns")


async def test_a_new_media_grant_does_not_reintroduce_descriptions_from_the_old_grant(logged_in: TestEnv):
    window = await _window(logged_in)
    previous = await _evidence(subject=logged_in.subject_id, window_id=window, description="旧授权下的蓝色画板")
    async with session_scope() as db:
        consent = ConsentService(db)
        await consent.revoke(subject_id=logged_in.subject_id, scope=INBOUND_SCOPE)
        await consent.grant(subject_id=logged_in.subject_id, scope=INBOUND_SCOPE)
    latest = await _evidence(
        subject=logged_in.subject_id, window_id=window, description="新授权下的织布机", ref="obj/new.png",
    )
    media = _lane(await _compile(logged_in.subject_id, window), "media")
    assert media and "新授权下的织布机" in media.text and "蓝色画板" not in media.text
    assert latest in media.source_event_ids and previous not in media.source_event_ids
