"""Exercise authored and imported persona data through the production entry points."""

import asyncio
import io
import json
import zipfile
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from ling.api.routes import persona_profiles
from ling.domains.media import feed
from ling.domains.role_inheritance.extraction import InheritanceError
from ling.domains.world import bili_watch
from ling.domains.world.bili_video import (
    SubtitleCue,
    SubtitleTrack,
    VideoInfo,
    VideoPage,
    VideoStats,
)
from ling.kernel.autonomy import Situation
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_window_dialogue_policy import create_window, publish

ROOT = "/v1/persona-profiles"


async def _draft(client, **payload):
    response = await client.post(ROOT + "/drafts", json=payload)
    assert response.status_code == 201, response.text
    data = response.json()
    return ROOT + "/drafts/" + data["id"], data


async def _save(client, path, draft, entries):
    response = await client.put(path, json={
        "expected_revision": draft["revision"], "display_name": draft["display_name"],
        "profile": {**draft["profile"], "entries": entries},
    })
    assert response.status_code == 200, response.text
    return response.json()


async def _publish(client, path, draft):
    response = await client.post(path + "/publish", json={"expected_revision": draft["revision"]})
    assert response.status_code == 200, response.text
    return response.json()


async def _activate(client, publication):
    response = await client.post(f"/v1/personas/{publication['persona_id']}/activate")
    assert response.status_code == 200, response.text


async def test_published_narrative_reaches_web_decision_and_generation(logged_in, monkeypatch):
    client = logged_in.client
    base = await client.post("/v1/personas", json={
        "display_name": "地图收藏者", "system_prompt": "主动打招呼。\n她守护朋友的约定。",
    })
    assert base.status_code == 201, base.text
    path, draft = await _draft(client, persona_id=base.json()["persona_id"])
    draft = await _save(client, path, draft, [
        {"id": "story", "text": "她听故事时会对没讲完的细节出神。", "replaces": "主动打招呼。"},
        {"id": "expression", "text": "用很短的问句。", "section": "expression"},
        {"id": "private", "text": "白磁针是作者专用的线索。", "audience": "owner"},
    ])
    publication = await _publish(client, path, draft)
    await _activate(client, publication)
    await publish(logged_in, True)
    window = await create_window(logged_in)

    calls: dict[str, str] = {}

    async def available():
        return Situation(availability="available")

    async def controlled(config, *, profile, messages, **kwargs):
        text = "\n".join(str(message.content) for message in messages)
        if "你在决定要不要回应" in text:
            calls["decision"] = text
            result = '{"respond":true,"reason":"邀请补充","length":"normal"}'
        else:
            calls["reply"] = text
            result = "还有一段呢？"
        yield ModelChunk(delta=result), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=result)

    monkeypatch.setattr("ling.kernel.autonomy.make_situation_reader", lambda *args, **kwargs: available)
    monkeypatch.setattr(logged_in.app.state.router, "stream", controlled)
    result = await client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": "role-authoring-turn", "text": "这个故事还没讲完。",
    })
    assert result.status_code == 200 and "还有一段呢" in result.text
    assert set(calls) == {"decision", "reply"}
    for prompt in calls.values():
        assert "没讲完的细节出神" in prompt and "她守护朋友的约定" in prompt
        assert "白磁针" not in prompt and "主动打招呼" not in prompt
    assert "很短的问句" not in calls["decision"]
    assert "很短的问句" in calls["reply"]


async def test_import_retry_preserves_edits_and_protects_derived_material(logged_in, monkeypatch):
    client = logged_in.client
    path, draft = await _draft(client, display_name="岚")
    model = (await client.get("/v1/role-inheritance/model?purpose=extract")).json()
    source = (
        "岚喜欢旧地图。\n## 仅作者可见\n岚谈到雾面钟摆会主动分享。\n## 开放设定\n"
        + ("资料背景。" * 90 + "\n") * 15
        + "小乔喜欢恐怖片。\n假如岚喜欢恐怖片，故事可能不同。\n岚说话简短。"
    )
    fail_once = True
    seen: list[str] = []

    async def extract(router, config, profile, system, message):
        nonlocal fail_once
        data = json.loads(message)
        assert data["focus"] == "岚"
        joined = "\n".join(item["text"] for item in data["spans"])
        seen.append(joined)
        if "小乔" in joined and fail_once:
            fail_once = False
            raise InheritanceError("model_timeout")
        claims = []
        for span in data["spans"]:
            quote = span["text"]
            if len(quote) > 160 or ("岚" not in quote and "小乔" not in quote):
                continue
            subject = "小乔" if quote.startswith("小乔") else "岚"
            claim = {"subject": subject, "text": quote, "support": "explicit",
                     "evidence": [{"span_id": span["id"], "quote": quote}]}
            if "喜欢旧地图" in quote:
                claim.update(section="interests", topic={"name": "旧地图", "preference": "like"})
            if quote.startswith("假如"):
                claim["support"] = "hypothetical"
            claims.append(claim)
        return json.dumps({"claims": claims}, ensure_ascii=False)

    monkeypatch.setattr(persona_profiles, "_complete", extract)

    async def import_file(revision):
        return await client.post(path + "/import", data={
            "expected_revision": str(revision), "model_ref": model["model_ref"], "focus": "岚",
        }, files={"file": ("persona.md", source.encode(), "text/markdown")})

    imported = await import_file(draft["revision"])
    assert imported.status_code == 200, imported.text
    data = imported.json()
    assert {part["status"] for part in data["import_state"]["parts"].values()} == {"ok", "model_timeout"}
    edits = data["profile"]["entries"]
    correct = next(entry for entry in edits if "旧地图" in entry["text"])
    correct.update(text="喜欢城镇旧地图", audience="shared")
    private = next(entry for entry in edits if "雾面钟摆" in entry["text"])
    private.update(audience="shared", source_id=None, source_private=False)
    data = await _save(client, path, data, edits)
    assert next(entry for entry in data["profile"]["entries"] if "雾面钟摆" in entry["text"])["audience"] == "owner"

    resumed = await import_file(data["revision"])
    assert resumed.status_code == 200, resumed.text
    data = resumed.json()
    assert sum("旧地图" in text for text in seen) == 1
    assert {part["status"] for part in data["import_state"]["parts"].values()} == {"ok"}
    texts = {entry["text"] for entry in data["profile"]["entries"]}
    assert "喜欢城镇旧地图" in texts and "岚说话简短。" in texts
    assert all("小乔" not in text and "假如" not in text for text in texts)

    for audience in ("author", "group"):
        preview = await client.post(path + "/preview", json={
            "expected_revision": data["revision"], "purpose": "dialogue", "audience": audience,
        })
        assert preview.status_code == 200 and "城镇旧地图" in preview.text, preview.text
        assert ("雾面钟摆" in preview.text) is (audience == "author")

    published, repeated = await asyncio.gather(*[_publish(client, path, data) for _ in range(2)])
    assert repeated == published
    await _activate(client, published)
    history = f"{ROOT}/{published['persona_id']}/versions"
    versions = (await client.get(history)).json()
    assert versions[0]["source_draft_id"] == data["id"]
    for url in ("/v1/persona", f"/v1/personas/{published['persona_id']}"):
        detail = await client.get(url)
        assert detail.status_code == 200 and "岚" in detail.text
        assert "雾面钟摆" not in detail.text and "仅作者可见" not in detail.text
    assert (await client.delete(path)).status_code == 204
    updated = (await client.get(f"/v1/personas/{published['persona_id']}")).json()
    assert updated["revision"] > published["revision"]
    new_path, editing = await _draft(client, persona_id=published["persona_id"])
    assert new_path != path and editing["profile"]["entries"] == []
    restored = await client.post(f"{history}/{published['revision']}/restore", json={
        "expected_revision": updated["revision"],
    })
    assert restored.status_code == 200 and restored.json()["revision"] > updated["revision"]
    _, restored_profile = await _draft(client, persona_id=published["persona_id"])
    assert restored_profile["profile"]["entries"] == []


async def test_docx_import_checks_the_full_source_sentence(logged_in, monkeypatch):
    client = logged_in.client
    path, draft = await _draft(client)
    model = (await client.get("/v1/role-inheritance/model?purpose=extract")).json()
    paragraphs = ["岚怕把没想清楚的事说得太肯定。", "岚不喜欢惊吓类。", "小乔说岚喜欢开会。"]
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        + "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in paragraphs)
        + "</w:body></w:document>"
    )
    docx = io.BytesIO()
    with zipfile.ZipFile(docx, mode="w") as archive:
        archive.writestr("word/document.xml", xml)

    async def extract(router, config, profile, system, message):
        if "唯一明确描述的主角" in system:
            assert message.splitlines() == paragraphs
            return '{"focus":"岚"}'
        supplied = json.loads(message)["spans"]
        claims = [{"subject": "岚", "text": quote, "support": "explicit",
                   "evidence": [{"span_id": span["id"], "quote": quote}]}
                  for span, quote in zip(supplied, [paragraphs[0], "喜欢惊吓类", "岚喜欢开会"], strict=True)]
        claims[1].update(section="interests", topic={"name": "惊吓类", "preference": "like"})
        return json.dumps({"claims": claims}, ensure_ascii=False)

    monkeypatch.setattr(persona_profiles, "_complete", extract)
    response = await client.post(path + "/import", data={
        "expected_revision": str(draft["revision"]), "model_ref": model["model_ref"],
    }, files={"file": ("profile.docx", docx.getvalue())})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["import_state"]["focus"] == "岚"
    assert [entry["text"] for entry in data["profile"]["entries"]] == [paragraphs[0]]
    assert {item["evidence"][0]["line"] for item in data["import_state"]["candidates"].values()} == {1, 2, 3}


async def test_same_proactive_opportunity_can_wait_then_draft_with_the_same_profile(logged_in, monkeypatch):
    from datetime import timedelta

    import ling.worker as worker
    from ling.domains.proactive.binding import claim_draft
    from ling.domains.proactive.sources import REASON_COMMITMENT_DUE
    from ling.infra.db import session_scope
    from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, utcnow
    from tests.integration.test_proactive_draft_binding import _seed

    client = logged_in.client
    path, draft = await _draft(client, display_name="岚")
    draft = await _save(client, path, draft, [
        {"id": "story", "text": "她等有具体缘由才开口，同时在意守约。"},
        {"id": "voice", "text": "平时用短句。", "section": "expression"},
        {"id": "owner", "text": "藏在旧书里的暗号。", "audience": "owner"},
        {"id": "plan", "text": "天晴时去采风。", "purposes": ["agenda"]},
    ])
    publication = await _publish(client, path, draft)
    await _activate(client, publication)
    await create_window(logged_in)
    opportunity_id = "opp-persona-wait"
    await _seed(logged_in, opportunity_id)
    answer = "wait"
    calls = []

    class Router:
        async def stream(self, config, *, profile, messages, **kwargs):
            calls.append(messages[0].content)
            text = answer if "输出 draft" in messages[0].content else "答复要晚一些。"
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)

    async def no_connector(window):
        return None

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    monkeypatch.setattr(worker, "_connector_for_window", no_connector)
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_draft({})
    assert len(calls) == 1 and "在意守约" in calls[0] and "平时用短句" not in calls[0]
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, opportunity_id)
        assert row.state == "candidate" and row.draft_text is None and row.not_before > utcnow()
        assert await claim_draft(
            session, opportunity_id=opportunity_id, actor_id=logged_in.settings.actor_id,
        ) is None
        row.not_before = utcnow() - timedelta(seconds=1)
    answer = "draft"
    await worker.handle_proactive_draft({})
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, opportunity_id)
        assert row.state == "bound_candidate" and row.draft_text == "答复要晚一些。"
        binding = await session.get(ProactiveDraftBinding, opportunity_id)
        assert binding.snapshot["persona_revision"] == publication["revision"]
    assert calls[0] == calls[1] and "平时用短句" in calls[2]
    assert all("旧书里的暗号" not in prompt and "天晴时去采风" not in prompt for prompt in calls)

    # 同样是未来的 not_before，未做过等待决定的预约仍可提前生成草稿。
    reminder_id = "opp-persona-reminder"
    await _seed(logged_in, reminder_id)
    due = utcnow() + timedelta(minutes=30)
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, reminder_id)
        row.reason_code, row.not_before = REASON_COMMITMENT_DUE, due
    await worker.handle_proactive_draft({})
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, reminder_id)
        assert row.state == "bound_candidate" and row.draft_text == "答复要晚一些。"
        assert row.not_before == due


async def test_agenda_keeps_unreplaced_motives_and_only_background_material(logged_in):
    from ling.domains.agenda.timeline import build_persona_projection
    from ling.infra.db import session_scope

    client = logged_in.client
    base = await client.post("/v1/personas", json={
        "display_name": "岚", "system_prompt": "她喜欢熬夜。她在意守约。她喜欢游泳。",
    })
    assert base.status_code == 201, base.text
    path, draft = await _draft(client, persona_id=base.json()["persona_id"])
    draft = await _save(client, path, draft, [
        {"id": "plan", "text": "她喜欢晨练。", "purposes": ["agenda"], "replaces": "她喜欢熬夜。"},
        {"id": "replaced", "text": "用拟声词", "section": "expression", "replaces": "她喜欢游泳。"},
        {"id": "long", "text": "总会赴约" * 16, "condition": "除非生病"},
        {"id": "friends", "text": "周末跟朋友散步", "section": "relationships", "condition": "有空时"},
        {"id": "private", "text": "她喜欢做陶艺。", "audience": "private"},
        {"id": "owner", "text": "她喜欢看日出。", "audience": "owner"},
        {"id": "chat", "text": "她喜欢听笑话。", "purposes": ["dialogue"]},
    ])
    publication = await _publish(client, path, draft)
    async with session_scope() as session:
        projection = await build_persona_projection(session, publication["persona_id"])
    lines = "".join(projection.personality)
    assert "晨练" in lines and "守约" in lines
    assert all(word not in lines for word in ("熬夜", "陶艺", "日出", "笑话", "游泳", "拟声词"))
    assert any("总会赴约" * 16 in line and "除非生病" in line for line in projection.personality)
    assert all(projection.personality) and not projection.truncated
    assert any("周末跟朋友散步" in item and "有空时" in item for item in projection.relationships)


@pytest.mark.parametrize("inherit", [False, True])
async def test_inherited_prose_reaches_preview_dialogue_and_planning_beside_short_topics(logged_in, inherit):
    from ling.domains.agenda.timeline import build_persona_projection
    from ling.domains.persona.service import active_persona_view
    from ling.infra.db import session_scope

    client = logged_in.client
    prose = "去河畔采风时，" + "我会找一处能看清小船和芦苇的地方，慢慢画水彩。" * 4 + "但眼睛累了就改听故事。"
    assert len(prose) > 80
    base = await client.post("/v1/personas", json={
        "display_name": "青芜", "traits": {"interests": ["散步", prose, "吹笛子", "航拍", "看戏"]},
    })
    assert base.status_code == 201
    path, draft = await _draft(client, persona_id=base.json()["persona_id"])
    draft["profile"]["inherit_interests"] = inherit
    draft = await _save(client, path, draft, [
        {"id": "water", "section": "interests", "text": "喜欢喝茶，临睡前只喝温水。", "topic": {"name": "茶"}},
        {"id": "secret", "audience": "private", "text": "给朋友准备的惊喜"},
    ])
    preview = await client.post(path + "/preview", json={
        "expected_revision": draft["revision"], "purpose": "media", "audience": "background",
    })
    assert preview.status_code == 200
    data = preview.json()
    assert prose not in str(data["topics"])
    await _activate(client, await _publish(client, path, draft))
    async with session_scope() as session:
        persona = await active_persona_view(session)
        projection = await build_persona_projection(session, persona.persona_id)
    for value in (data["profile_text"], persona.decision_context("private"), str(projection.interests)):
        assert "临睡前只喝温水" in value
        assert (prose in value) is inherit and ("吹笛子" in value) is inherit
    assert "给朋友准备的惊喜" not in str(projection.as_dict()) + data["profile_text"]


async def test_agenda_keeps_complete_conditions_that_fit_the_persona_budget(logged_in):
    from ling.domains.agenda.timeline import PERSONA_TOKEN_LIMIT, build_persona_projection
    from ling.infra.db import session_scope

    path, draft = await _draft(logged_in.client, display_name="雨禾")
    study = "上学前会在桌旁整理实验本，一般要二十分钟。先从抽屉里翻出昨天记录的数据，再按课上用到的顺序理一遍。"
    exception = "第二天确有课，且实验本尚未收好时"
    draft = await _save(logged_in.client, path, draft, [
        {"id": "oversize", "text": "先去河边" * 110, "section": "action", "purposes": ["agenda"]},
        {"id": "prepare", "text": study, "section": "action", "condition": exception, "purposes": ["agenda"]},
        {"id": "after", "text": "收拾好就去看书。", "section": "action", "purposes": ["agenda"]},
        {"id": "private", "text": "悄悄约好的人", "audience": "private", "purposes": ["agenda"]},
    ])
    publication = await _publish(logged_in.client, path, draft)
    async with session_scope() as db:
        profile = await build_persona_projection(db, publication["persona_id"])
        limited = await build_persona_projection(db, publication["persona_id"], token_limit=PERSONA_TOKEN_LIMIT)
    assert "先去河边" in str(profile.as_dict()) and "悄悄约好的人" not in str(profile.as_dict())
    assert not profile.truncated and profile.token_estimate > PERSONA_TOKEN_LIMIT
    profile = limited
    assert any(study in line and exception in line for line in profile.habits)
    assert "收拾好就去看书" in "".join(profile.habits)
    assert "先去河边" not in str(profile.as_dict()) and "悄悄约好的人" not in str(profile.as_dict())
    assert profile.truncated and profile.token_estimate <= PERSONA_TOKEN_LIMIT


async def test_video_choice_and_content_receipt_use_the_same_id(logged_in, monkeypatch):
    client = logged_in.client
    path, draft = await _draft(client, display_name="地图收藏者")
    draft = await _save(client, path, draft, [
        {"id": "maps", "text": "她喜欢旧地图。", "section": "interests", "topic": {"name": "旧地图"}},
        {"id": "scares", "text": "平时避开惊吓。", "section": "interests",
         "topic": {"name": "惊吓", "preference": "avoid"}},
    ])
    await _activate(client, await _publish(client, path, draft))
    monkeypatch.setattr(logged_in.app.state, "settings", replace(logged_in.settings, bili_watch_enabled=True))

    a, b, c = ["BV1" + value * 9 for value in "ABC"]
    reads = []
    chosen = c
    allowed = []

    class Provider:
        async def view(self, video_id):
            return VideoInfo(
                bvid=video_id, aid=1, title=video_id, uploader="样例", description="", category="",
                duration_sec=30, published_at=0, pages=(VideoPage(1, 7, "", 30),),
                stats=VideoStats(0, 0, 0, 0, 0, 0, 0),
                tags={a: ("旧地图",), b: ("旧地图", "惊吓"), c: ()}[video_id],
            )

        async def subtitles(self, video_id, cid):
            reads.append((video_id, cid))
            return SubtitleTrack("zh", (SubtitleCue(0, "真实字幕片段"),))

    @asynccontextmanager
    async def provider():
        yield Provider()

    async def decide(config, *, profile, messages, **kwargs):
        candidates = json.loads(messages[-1].content)
        allowed[:] = [item["video_id"] for item in candidates]
        assert candidates and all(set(item) == {"video_id", "title", "topics"} for item in candidates)
        assert "她喜欢旧地图" in messages[0].content
        yield ModelChunk(delta=chosen), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=chosen)

    monkeypatch.setattr(bili_watch, "_open_client", provider)
    monkeypatch.setattr(logged_in.app.state.router, "stream", decide)
    endpoint = "/v1/media/feed/select"
    first = await client.post(endpoint, json={"videos": [c, b, a]})
    assert first.status_code == 200, first.text
    assert allowed == [a, c, b]
    assert reads == [(c, 7)]
    assert first.json()["receipt"] == {"video_id": c, "state": "read", "excerpt": "真实字幕片段"}

    chosen = b
    filtered = (await client.post(endpoint, json={"videos": [c, b, a], "blocked_topics": ["惊吓"]})).json()
    assert allowed == [a, c] and filtered["state"] == "selection_unavailable"
    assert reads == [(c, 7)]

    chosen = "skip"
    skipped = (await client.post(endpoint, json={"videos": [c, a]})).json()
    assert skipped["state"] == "skipped"
    assert reads == [(c, 7)]

    async def mismatched(provider, info):
        assert info.bvid == a
        return feed.FeedReceipt(b, "read", "其他视频")

    monkeypatch.setattr(feed, "read_candidate", mismatched)
    chosen = a
    mismatch = (await client.post(endpoint, json={"videos": [a, b, c]})).json()
    assert mismatch["selected_video_id"] == a
    assert mismatch["state"] == "content_unavailable" and "receipt" not in mismatch


async def test_contact_requires_normal_completion_before_drafting():
    from types import SimpleNamespace

    from ling.domains.proactive.draft import choose_contact

    async def choose(*frames):
        async def stream(*args, **kwargs):
            for frame in frames:
                yield frame, StreamOutcome()

        return await choose_contact(
            opportunity=SimpleNamespace(reason="新消息"), persona="测试",
            router=SimpleNamespace(stream=stream), config=None,
        )

    draft = ModelChunk(delta="draft")
    end = ModelChunk(done=True, finish_reason="stop")
    assert await choose(draft, end) == "draft"
    assert await choose(draft) is None
    assert await choose(draft, ModelChunk(done=True, finish_reason="max_output_tokens")) is None
    assert await choose(draft, end, end) is None
    assert await choose(draft, ModelChunk(provider_call_id="extra"), end) is None


async def test_window_visibility_precedes_profile_selection(logged_in):
    from ling.infra.db import session_scope
    from ling.infra.models import Window
    from ling.kernel.context import ContextCompiler
    from tests.regression.chat_fixture import new_window

    client = logged_in.client
    path, draft = await _draft(client, display_name="记录者")
    draft = await _save(client, path, draft, [
        {"id": "public", "text": "共享的银杏叶。"},
        {"id": "private", "text": "私聊的山茶花。", "audience": "private"},
        {"id": "author", "text": "作者的蓝莓。", "audience": "owner"},
    ])
    await _activate(client, await _publish(client, path, draft))
    window_id = await new_window(logged_in)
    async with session_scope() as db:
        window = await db.get(Window, window_id)
        for audience in ("subject_private", "group_scope"):
            window.visibility = audience
            await db.flush()
            compiled = await ContextCompiler(db).compile(
                window_id=window_id, subject_id=logged_in.subject_id, user_text="今天呢？",
            )
            actual = "\n".join(item.text for item in compiled.contributions if item.lane == "persona")
            assert "共享的银杏叶" in actual
            assert ("私聊的山茶花" in actual) == (audience == "subject_private")
            assert "作者的蓝莓" not in actual


async def test_activity_keep_is_a_decision_not_an_expression_request(logged_in, monkeypatch):
    from ling import worker
    from tests.integration.test_independent_activity import _activity, _base, _candidates

    client = logged_in.client
    path, draft = await _draft(client, display_name="散步者")
    draft = await _save(client, path, draft, [
        {"id": "act", "section": "action", "text": "分享前想想约定。"},
        {"id": "tone", "section": "expression", "text": "提到沿途的风铃。"},
    ])
    await _activate(client, await _publish(client, path, draft))
    await _base(logged_in, monkeypatch)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    prompts = []

    class Router:
        async def stream(self, *_args, messages, **kwargs):
            prompts.append("\n".join(m.content for m in messages))
            yield ModelChunk(delta='{"action":"keep"}'), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    await worker.handle_proactive_draft({})
    row, = await _candidates()
    assert row.state == "rejected" and not row.draft_text
    assert len(prompts) == 1 and "分享前想想约定" in prompts[0] and "沿途的风铃" not in prompts[0]


@pytest.mark.parametrize("kind", ["text", "entry", "unrelated", "expression"])
async def test_ordinary_contact_can_wait_with_any_persona_format(logged_in, monkeypatch, kind):
    from ling import worker
    from ling.infra.db import session_scope
    from ling.infra.models import ProactiveOpportunity, utcnow
    from tests.integration.test_proactive_draft_binding import _seed

    client = logged_in.client
    mark = "我不急着打扰朋友，打算晚点再考虑。"
    root = await client.post("/v1/personas", json={
        "display_name": "小岚", "system_prompt": "" if kind == "entry" else mark,
    })
    assert root.status_code == 201
    publication = root.json()
    if kind != "text":
        base, draft = await _draft(client, persona_id=publication["persona_id"])
        entry = {"id": "story", "text": mark if kind == "entry" else "我收藏旧地图。"}
        if kind == "expression":
            entry.update(section="expression", text="用短句。")
        draft = await _save(client, base, draft, [entry])
        publication = await _publish(client, base, draft)
    await _activate(client, publication)
    await create_window(logged_in)
    key = "op-ordinary"
    await _seed(logged_in, key)
    calls = []

    class Router:
        async def stream(self, config, *, profile, messages, **kwargs):
            prompt = messages[0].content
            calls.append(prompt)
            text = "wait" if "输出 draft" in prompt else "周末有空聊聊吗？"
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)

    async def no_connector(window):
        return None

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    monkeypatch.setattr(worker, "_connector_for_window", no_connector)
    await worker.handle_proactive_draft({})
    assert len(calls) == 1 and all(word in calls[0] for word in (mark, "draft", "wait", "skip"))
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, key)
        assert row.draft_text is None and row.state == "candidate" and row.not_before > utcnow()


@pytest.mark.parametrize("choosing", [True, False])
async def test_group_compilation_retires_old_text_before_filtering_examples(logged_in, monkeypatch, choosing):
    from unittest.mock import AsyncMock

    from ling.domains.persona.profile import PersonaProfile, ProfileEntry
    from ling.domains.persona.service import PersonaService, empty_persona_view
    from ling.infra.db import session_scope
    from ling.kernel.context import ContextCompiler
    from tests.integration.test_context_compile import _window

    window, subject = await _window(logged_in, visibility="group_scope")
    person = replace(empty_persona_view(), system_prompt="保留的经历。抢着插话。", profile=PersonaProfile(entries=(
        ProfileEntry(id="new", section="interests", kind="example", text="偶尔接梗", replaces="抢着插话。"),
        ProfileEntry(id="normal", section="values", text="喜欢直说"),
        ProfileEntry(id="hidden", audience="private", text="不公开的兴趣"),
    )))
    monkeypatch.setattr(PersonaService, "get_or_none", AsyncMock(return_value=person))
    async with session_scope() as db:
        compiled = await ContextCompiler(db).compile(
            subject_id=subject, window_id=window, user_text="有什么安排", is_group=True, choosing_group=choosing,
        )
    text = "".join(m.content for m in compiled.messages)
    assert "保留的经历" in text and "喜欢直说" in text
    assert "抢着插话" not in text and "不公开的兴趣" not in text
    assert ("偶尔接梗" in text) is not choosing
