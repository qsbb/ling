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
    assert "有时投稿" in rendered and "仅限邀请" in rendered and "每天都投稿" not in rendered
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


def test_real_tool_definitions_and_pinned_model_count_before_persona_selection():
    import json

    from ling.kernel import life_persona
    from ling.models.request_limits import estimate_input_tokens, tool_tokens
    from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel
    from ling.ports.model import ChatMessageIn, ModelTarget, ToolDefinition

    original = {
        "本次选择": "做一步或放下",
        "适用设定": ["只在晴天散步", "喜欢在河边坐" + "等" * 560 + "\n但不下水"],
        "个人边界": ["不出借私人物品"], "刚开始的时段": "看看天气",
    }
    cfg = EffectiveConfig(
        revision=9, test_mode=True, providers={"p": ProviderConfig("p", "fake", models=(
            ProviderModel("big", context_window_tokens=16384), ProviderModel("little", context_window_tokens=1200),
        ))},
        profiles={"life.action": ProfileBinding("life.action", "p", "big")},
    )
    target = ModelTarget("p", "little", "life.action", 9, True)
    tools = (ToolDefinition(name="check", description="返回当前准确状态" * 50),)
    full = life_persona.fit(cfg, "life.action", "选一步", original, tools=tools)
    assert "但不下水" in full["适用设定"] and "人设范围" not in full
    small = life_persona.fit(cfg, "life.action", "选一步", original, target=target, compact=True)
    assert "但不下水" in small["适用设定"]
    reduced = life_persona.fit(cfg, "life.action", "选一步", original, target=target, tools=tools, compact=True)
    assert reduced["适用设定"] == "只在晴天散步"
    assert reduced["个人边界"] == original["个人边界"] and "人设范围" in reduced
    assert next(iter(reduced)) == "本次选择" and list(reduced)[-1] == "刚开始的时段"
    packet = json.dumps(reduced, ensure_ascii=False, separators=(",", ":"))
    tokens = estimate_input_tokens((ChatMessageIn("system", "选一步"), ChatMessageIn("user", packet)))
    assert tokens + tool_tokens(tools, parallel=False) <= 900
    assert "但不下水" in original["适用设定"][1]


def test_tight_role_projection_cannot_make_required_evidence_larger_or_guess_an_exception():
    from ling.kernel import life_persona
    from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel

    cfg = EffectiveConfig(
        revision=9, test_mode=True, providers={"p": ProviderConfig("p", "fake", models=(
            ProviderModel("little", context_window_tokens=256),
        ))},
        profiles={"life.action": ProfileBinding("life.action", "p", "little")},
    )
    text = "我喜欢雨天去河边。" + "天" * 3000 + "\n但河面上涨时不去。"
    mandatory = {"个人边界": ["不靠近危险的地方"], "实际记录": "旧" * 251}
    reduced = life_persona.fit(cfg, "life.action", "选一步", {**mandatory, "角色": text})
    assert reduced == mandatory
