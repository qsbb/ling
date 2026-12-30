from dataclasses import replace

import pytest

from ling.domains.media.feed import FeedCandidate, rank_candidates
from ling.domains.persona.profile import (
    PersonaProfile,
    ProfileEntry,
    TopicPreference,
    fit_entries,
    legacy_narrative,
    render_entries,
    topic_preferences,
    visible_entries,
)
from ling.domains.persona.service import empty_persona_view


@pytest.mark.parametrize(("audience", "group_old", "private_old"), [
    ("shared", False, False), ("private", True, False), ("owner", True, True),
])
def test_replacement_precedes_phase_but_follows_visibility(audience, group_old, private_old):
    voice = ProfileEntry(id="a", section="expression", text="新句", replaces="旧句", audience=audience)
    view = replace(empty_persona_view(), system_prompt="旧句\n保留", profile=PersonaProfile(entries=(voice,)))
    for audience_name, old in (("private", private_old), ("group", group_old)):
        decision = view.decision_context(audience=audience_name)
        reply = view.decision_context(audience=audience_name, decision=False)
        assert "保留" in decision and "保留" in reply
        assert ("旧句" in decision) == old and ("旧句" in reply) == old
        assert "新句" not in decision and ("新句" in reply) != old


def test_replacements_use_the_original_even_when_removals_create_a_unique_match():
    author = "先喝水。晚饭后喝水。"
    first = ProfileEntry(id="a", text="等一等", replaces="先喝水。")
    ambiguous = ProfileEntry(id="b", text="散步", replaces="喝水。")
    for entries in [(first, ambiguous), (ambiguous, first)]:
        assert legacy_narrative(author, entries) == "晚饭后喝水。"
    overlap = ProfileEntry(id="c", text="稍后", replaces="先喝水")
    assert legacy_narrative(author, [overlap, first]) == "晚饭后喝水。"
    assert legacy_narrative("哈哈哈", [first.model_copy(update={"replaces": "哈哈"})]) == "哈哈哈"


def test_whole_entry_or_nothing_and_keep_looking():
    entry = ProfileEntry(id="a", text="可以分享", condition="作者同意后", replaces="总是分享")
    short = ProfileEntry(id="b", text="读书")
    whole = render_entries([entry])
    assert whole.endswith("作者同意后）")
    original = entry.model_copy(update={"text": "作者同意后才可以分享"})
    assert render_entries([original]).count("作者同意后") == 1
    assert render_entries([entry], limit=len(whole)) == whole
    assert render_entries([entry, short], limit=len(whole) - 1) == render_entries([short])
    role = replace(empty_persona_view(), system_prompt="总是分享\n保留", profile=PersonaProfile(entries=(entry, short)))
    full = role.decision_context(limit=2 * (len(whole) - 1))
    assert whole in full and full.startswith("保留") and len(full) <= 2 * (len(whole) - 1)
    assert render_entries([short, entry], limit=len(whole)) == whole
    assert render_entries([short, entry]) == render_entries([short]) + "\n" + whole


def test_relationship_preference_keeps_scope_and_choice_together():
    view = empty_persona_view()
    entry = ProfileEntry(
        id="late", section="relationships", kind="preference", condition="已经很晚了。",
        text="我愿意陪他聊一会儿，今晚不排戏。",
    )
    text, fitted = fit_entries((entry,))
    assert text.index(entry.condition) < text.index(entry.text) and "。。" not in text
    assert view.dialogue_guidance(fitted, group=False)
    assert "在场" in view.dialogue_guidance(fitted, group=True)
    short, omitted = fit_entries((entry,), limit=len(text) - 1)
    assert not short and not omitted and not view.dialogue_guidance(omitted, group=False)
    for kind in ("narrative", "example"):
        other = entry.model_copy(update={"kind": kind})
        assert not view.dialogue_guidance((other,), group=False)


def test_examples_are_visible_as_examples_but_never_add_votes():
    photo = TopicPreference(name="胶片")
    film = ProfileEntry(id="a", text="翻到旧照片", section="interests", kind="example", topic=photo)
    duplicate = film.model_copy(update={"id": "b"})
    taste = ProfileEntry(id="c", text="喜欢底片", section="interests", kind="preference", topic=photo)
    other = taste.model_copy(update={"id": "d", "topic": TopicPreference(name="胶片", aliases=("底片",))})
    conditional = taste.model_copy(update={"id": "e", "condition": "只在下雨时"})
    examples = PersonaProfile(entries=(film, duplicate, conditional))
    assert not topic_preferences(examples, [], audience="background")
    profile = PersonaProfile(entries=(*examples.entries, taste, other))
    decision = visible_entries(profile, purpose="dialogue", audience="group", decision=True)
    assert taste in decision and film not in decision
    assert "仅作示例" in render_entries([film]) and "翻到旧照片" in render_entries([film])
    topics = topic_preferences(profile, ["胶片", "地图", "地图"], audience="background")
    ranked = rank_candidates([FeedCandidate("film", "", ("胶片", "底片")),
                              FeedCandidate("old", "", ("地图",))], topics, blocked_topics=("地图",))
    assert [r.score for r in ranked] == [1, 1] and [r.blocked for r in ranked] == [False, True]
    assert topics[0].terms == {"胶片", "底片"}


def test_shared_private_choice_excludes_only_visible_examples():
    from types import SimpleNamespace

    from ling.kernel.private_interaction import can_share_dialogue
    from ling.ports.config import ProfileBinding
    from tests.unit.test_chain_model_routing import _config

    config = _config(ProfileBinding("dialogue.fast", "p", "reply"))

    def available(entry):
        profile = PersonaProfile(entries=(entry,))
        persona = SimpleNamespace(view=replace(empty_persona_view(), profile=profile))
        return can_share_dialogue(SimpleNamespace(config=config, persona=persona), "你听说了吗")

    line = ProfileEntry(id="a", text="有时这么说", section="relationships", kind="example")
    assert not available(line)
    assert available(line.model_copy(update={"kind": "preference"}))
    assert available(line.model_copy(update={"audience": "owner"}))


def test_scoped_and_conditional_preferences_replace_old_aliases_only_where_visible():
    topic = TopicPreference(name="胶片", aliases=("底片",), preference="avoid")
    rule = ProfileEntry(id="private", text="这件事我会绕开", condition="只在雨天",
                        topic=topic, section="interests", audience="private")
    profile = PersonaProfile(entries=(rule,))
    legacy = ["底片", "陶艺", "陶艺"]
    view = replace(empty_persona_view(), traits={"interests": legacy}, profile=profile)
    for decision in (True, False):
        private = view.decision_context("private", decision=decision)
        group = view.decision_context("group_unaddressed", decision=decision)
        assert "只在雨天" in private and "底片" not in private and "陶艺" in private
        assert "底片" in group and "只在雨天" not in group
    assert [p.name for p in topic_preferences(profile, legacy, audience="private")] == ["陶艺"]
    assert [p.name for p in topic_preferences(profile, legacy, audience="group")] == ["底片", "陶艺"]
    assert view.traits["interests"] == ["底片", "陶艺", "陶艺"]


@pytest.mark.parametrize("long_list", [False, True])
def test_prose_interest_inheritance_does_not_create_a_ranking_keyword(long_list):
    from ling.domains.persona.profile import media_material

    prose = "我喜欢在河边坐坐。" + "把沿途见到的木船画下来，留意水面泛起的波纹。" * 4 + "下雨就留在家里看书。"
    assert len(prose) > 80
    legacy = ["旧地图", prose, "陶艺", prose] if long_list else prose
    maps = ProfileEntry(id="map", section="interests", text="地图一般", topic=TopicPreference(
        name="地图", aliases=("旧地图",), preference="neutral",
    ))
    for inherit in (False, True):
        profile = PersonaProfile(entries=(maps,), inherit_interests=inherit)
        source = replace(empty_persona_view(), traits={"interests": legacy}, profile=profile)
        text, _ = media_material(profile, legacy, audience="background")
        for material in (source.decision_context("private"), text):
            assert material.count(prose) == int(inherit)
            assert "旧地图" not in material
            assert material.count("陶艺") == int(inherit and long_list)
        topics = topic_preferences(profile, legacy, audience="background")
        assert [topic.name for topic in topics] == (["地图", "陶艺"] if inherit and long_list else ["地图"])
        assert source.traits["interests"] == legacy


def test_video_request_carries_only_applicable_interests():
    from ling.domains.persona.profile import media_material

    maps = ProfileEntry(id="maps", text="以前收藏过地图", section="interests",
                        topic=TopicPreference(name="地图", preference="neutral"))
    legacy = ["地图", "木工", "木工"]
    for inherit in (False, True):
        profile = PersonaProfile(entries=(maps,), inherit_interests=inherit)
        text, entries = media_material(profile, legacy, audience="background")
        assert entries == (maps,) and "一般：地图" in text and "沿用的兴趣】地图" not in text
        assert text.count("木工") == int(inherit)
