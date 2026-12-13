"""Autonomous decisions get relevant evidence without a second copy of a draft."""

from ling.domains.persona.profile import PersonaProfile, ProfileEntry
from ling.domains.persona.service import PersonaView
from ling.kernel.independent_activity import _life_persona, _step_observation


def test_background_choice_preserves_exceptions_and_skips_private_and_voice_material():
    persona = PersonaView(
        persona_id="writer", revision=1, name="writer", display_name="星",
        system_prompt="我喜欢写故事。每天都投稿。", traits={"interests": ["旧爱好"], "style": "仔细"},
        boundaries=["不代替朋友投稿"],
        profile=PersonaProfile(inherit_interests=False, entries=(
            ProfileEntry(id="draft", text="投稿", condition="仅在写完后", replaces="每天都投稿。"),
            ProfileEntry(id="personal", text="私下的称呼", audience="private"),
            ProfileEntry(id="origin", text="未公开导入", source_private=True),
            ProfileEntry(id="voice", text="爱用拟声词", section="expression"),
            ProfileEntry(id="video", text="视频专属", purposes=("media",)),
        )),
    )
    rendered = str(_life_persona(persona))
    assert rendered.count("我喜欢写故事") == 1
    assert "仅在写完后" in rendered and "不代替朋友投稿" in rendered and "仔细" in rendered
    for text in ("私下的称呼", "未公开导入", "旧爱好", "爱用拟声词", "视频专属", "每天都投稿"):
        assert text not in rendered
    assert _life_persona(None) == {}


def test_partial_condition_never_becomes_an_unconditional_preference():
    persona = PersonaView(
        persona_id="artist", revision=2, name="artist", display_name="雪",
        system_prompt="平时画画。我每天都投稿。", traits={}, boundaries=["保留边界"],
        profile=PersonaProfile(entries=(
            ProfileEntry(id="long", text="有时投稿" + "画" * 1800, condition="仅限邀请",
                         replaces="我每天都投稿。"),
            ProfileEntry(id="short", text="准备画纸", condition="天气晴朗"),
        )),
    )
    rendered = str(_life_persona(persona))
    assert "有时投稿" not in rendered and "每天都投稿" not in rendered
    assert "准备画纸" in rendered and "天气晴朗" in rendered and "保留边界" in rendered


def test_save_receipt_is_small_but_explicit_reread_and_durable_proof_are_unchanged():
    saved = {"tool": "workshop", "action": "save_work", "sha256": "digest", "file": "draft.md",
             "summary": "逐字读回", "text": "一" * 1000 + "尾声", "truncated": False}
    compact = _step_observation(saved)
    assert compact and compact["truncated"] and compact["file"] == "draft.md"
    assert len(compact["text"]) < len(saved["text"]) and "sha256" not in compact
    assert saved["sha256"] == "digest" and not saved["truncated"]
    reopened = _step_observation({**saved, "action": "open_work"})
    assert reopened and reopened["text"].endswith("尾声") and not reopened["truncated"]
    assert _step_observation(None) is None
