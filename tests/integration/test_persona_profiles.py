"""Exercise authored and imported persona data through the production entry points."""

import asyncio
import io
import json
import zipfile
from contextlib import asynccontextmanager
from dataclasses import replace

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
    from ling.infra.db import session_scope
    from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, utcnow
    from tests.integration.test_proactive_draft_binding import _seed

    client = logged_in.client
    path, draft = await _draft(client, display_name="岚")
    draft = await _save(client, path, draft, [
        {"id": "story", "text": "她等有具体缘由才开口，同时在意守约。"},
        {"id": "voice", "text": "平时用短句。", "section": "expression"},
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
            yield ModelChunk(done=True), StreamOutcome(text=text)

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
        row.not_before = utcnow() - timedelta(seconds=1)
    answer = "draft"
    await worker.handle_proactive_draft({})
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, opportunity_id)
        assert row.state == "bound_candidate" and row.draft_text == "答复要晚一些。"
        binding = await session.get(ProactiveDraftBinding, opportunity_id)
        assert binding.snapshot["persona_revision"] == publication["revision"]
    assert calls[0] == calls[1] and "平时用短句" in calls[2]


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
        allowed[:] = [item["video_id"] for item in json.loads(messages[-1].content)]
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
