"""Owner review of ambiguous subjects, rewritten claims and stage-specific materials."""
import json

import pytest

from ling.api.routes import persona_profiles
from ling.domains.role_inheritance.extraction import InheritanceError
from tests.integration.test_persona_profiles import _draft, _save

pytestmark = pytest.mark.w0_web


async def test_focus_resumes_unread_tail_and_requires_owner_selection(logged_in, monkeypatch):
    client = logged_in.client
    url, draft = await _draft(client, display_name="小禾")
    source = "小禾不爱接梗。\n" + ("没有提到人物。" * 40 + "\n") * 24 + "小夏爱接梗。"
    info = (await client.get("/v1/role-inheritance/model?purpose=extract")).json()
    scans = []
    extracted = []
    failed = False

    async def model(router, config, profile, system, message):
        nonlocal failed
        if "唯一明确描述的主角" in system:
            if "小禾" in message:
                scans.append("first")
                return '{"focus":"小禾"}'
            assert "小夏" in message
            scans.append("last")
            if not failed:
                failed = True
                raise InheritanceError("model_timeout")
            return '{"focus":"小夏"}'
        packet = json.loads(message)
        extracted.append(packet["focus"])
        claims = []
        for span in packet["spans"]:
            if span["text"].startswith("小禾"):
                for text in ("小禾不爱接梗。", "小禾很爱接梗。"):
                    claims.append(dict(subject="小禾", text=text, support="explicit",
                                       evidence=[dict(span_id=span["id"], quote=span["text"])]))
        return json.dumps({"claims": claims}, ensure_ascii=False)

    monkeypatch.setattr(persona_profiles, "_complete", model)

    async def run(previous, focus=""):
        result = await client.post(url + "/import", data={
            "focus": focus, "model_ref": info["model_ref"], "expected_revision": previous["revision"],
        }, files={"text": (None, source)})
        assert result.status_code == 200, result.text
        return result.json()

    partial = await run(draft)
    assert partial["import_state"]["needs_focus"]
    assert partial["import_state"]["focus_parts"]["1"]["status"] == "model_timeout"
    multiple = await run(partial)
    assert multiple["import_state"]["focus_options"] == ["小禾", "小夏"]
    assert not multiple["profile"]["entries"] and not extracted
    selected = await run(multiple, "小禾")
    assert scans == ["first", "last", "last"] and extracted == ["小禾", "小禾"]
    [entry] = selected["profile"]["entries"]
    assert entry["text"] == "小禾不爱接梗。" and entry["audience"] == "owner"
    claims = list(selected["import_state"]["candidates"].values())
    [rewrite] = [item for item in claims if item["rewritten"]]
    assert not rewrite["prefill"] and rewrite["entry"]["text"] == "小禾很爱接梗。"
    assert rewrite["evidence"][0]["quote"] == entry["text"]


async def test_preview_separates_choice_expression_and_ambiguous_replacements(logged_in, monkeypatch):
    client = logged_in.client
    base = await client.post("/v1/personas", json={
        "display_name": "来客", "system_prompt": "抢着说。保留句。重复句。重复句。",
        "scenario_prompts": {"group_unaddressed": "留意对话对象", "group_mentioned": "先听清问题"},
    })
    assert base.status_code == 201, base.text
    url, draft = await _draft(client, persona_id=base.json()["persona_id"])
    saved = await _save(client, url, draft, [
        dict(id="new", text="换成短问句", section="expression", replaces="抢着说。"),
        dict(id="bad", text="喜欢晴天", replaces="重复句。"),
        dict(id="hidden", text="作者秘密", audience="owner"),
        dict(id="example", text="某次说过", section="interests", kind="example"),
    ])
    params = dict(expected_revision=saved["revision"], purpose="dialogue", audience="group")
    res = await client.post(url + "/preview", json=params)
    assert res.status_code == 200 and "作者秘密" not in res.text, res.status_code
    data = res.json()
    assert data["counts"] == dict(unmatched=1, filtered=1, omitted=0, expression_only=2)
    assert "换成短问句" in data["profile_text"] and "某次说过" in data["profile_text"]
    assert "抢着说" not in data["profile_text"]
    for key, text in data["decision_text"].items():
        assert "保留句" in text and "喜欢晴天" in text and text.count("重复句") == 2
        assert "抢着说" not in text and "换成短问句" not in text and "某次说过" not in text
        assert ("先听清问题" in text) == (key == "group_mentioned")
        assert ("留意对话对象" in text) == (key == "group_unaddressed")
    assert len(data["decision_text"]) == 2
    model = (await client.get("/v1/role-inheritance/model?purpose=trial")).json()

    async def wait(router, config, profile, system, message):
        assert "作者秘密" not in system and "换成短问句" in system
        return "<<等待>>"

    monkeypatch.setattr(persona_profiles, "_complete", wait)
    response = await client.post(url + "/preview", json={**params, "model_ref": model["model_ref"], "message": "来吗"})
    assert response.status_code == 200, response.text
    assert response.json()["waiting"] and response.json()["reply"] == ""


async def test_replacement_stays_whole_across_entry_and_purpose_limits(logged_in):
    client = logged_in.client
    old = "每周去买邮票。"
    new = "改去图书馆整理素描本。"
    base = await client.post("/v1/personas", json={"display_name": "新雨", "system_prompt": old})
    url, draft = await _draft(client, persona_id=base.json()["persona_id"])
    saved = await _save(client, url, draft, [
        dict(id="long", text="雨" * 12_000),
        dict(id="change", text=new, condition="除非闭馆", replaces=old),
        dict(id="last", text="喜静"),
        dict(id="hidden", text="本人保留", audience="owner"),
    ])
    for purpose in ("dialogue", "media"):
        params = dict(expected_revision=saved["revision"], purpose=purpose, audience="private")
        response = await client.post(url + "/preview", json=params)
        assert response.is_success and "本人保留" not in response.text
        data = response.json()
        assert data["omitted_entry_ids"] == (["long"] if purpose == "media" else [])
        for text in (data["profile_text"], *data["decision_text"].values()):
            assert (("雨" * 12_000) in text) == (purpose == "dialogue")
            assert new in text and "除非闭馆" in text and old not in text and "喜静" in text
