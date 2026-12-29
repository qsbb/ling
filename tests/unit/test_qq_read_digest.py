"""The reading adapter distinguishes observed extent from model-generated digest."""

from __future__ import annotations

import json

import pytest

from ling.kernel import qq_forward_continuity as cache


def observation(kind, body, **kwargs):
    return cache._observation(
        message_id="source", attachment_id=f"att-{kind}",
        receiver="123", instance="onebot-test", kind=kind, body=body, **kwargs,
    )


@pytest.mark.parametrize(("kind", "body"), [
    ("link", "这是打开后看到的网页正文。"),
    ("audio", "语音转写：我们明天上午见。"),
    ("file", "这是读完文本后的实际记录。"),
])
def test_observed_body_is_transport_only(kind, body):
    entry = observation(kind, body)
    assert entry is not None and entry.body == body
    stored = cache._metadata(entry)
    assert body not in json.dumps(stored, ensure_ascii=False)
    restored = cache._from_metadata(stored)
    assert restored is not None and not restored.body
    assert restored.kind == kind and restored.signature == entry.signature and restored.coverage == entry.coverage


def test_video_needs_a_real_observation_and_marks_partial_coverage():
    assert observation("video", "已有视频描述（不是本轮观看证明）：网页的标题。") is None
    body = "按需视频预览（可能只是抽帧）：\n抽取三帧"
    entry = observation("video", body, offset=72, total_chars=len(body) + 200)
    assert entry is not None and entry.coverage.partial
    assert entry.coverage.offset == 72 and entry.coverage.length == len(body)
    assert "不代表看完或听到音轨" in entry.coverage.label("video")


@pytest.mark.parametrize("valid", [True, False])
def test_digest_requires_source_evidence(valid):
    body = "现场讨论：约好周六早上见。" * 100
    proposal = json.dumps({
        "gist": "文档在讨论下一次集合。",
        "key_points": [{"point": "周六早上见。", "evidence": "约好周六早上见" if valid else "周日上午改期"}],
    })
    result = cache._validated_digest(proposal, body)
    if valid:
        assert result is not None and "周六早上见。" in result
        assert cache._validated_digest('{"gist":"不同的意思",' + proposal[1:], body) is None
    else:
        assert result is None


def test_duplicate_evidence_and_visibility_are_not_permissions():
    from ling.domains.memory.group_jargon import parse_jargon
    from ling.kernel.qq_browse_aftercare import _grounded_fact

    observed = "集合时间已经改为早上八点。"
    fact = '{"fact":"八点集合","evidence":"改为早上八点"}'
    assert _grounded_fact(fact, observed) == "八点集合"
    assert _grounded_fact('{"evidence":"其他话题",' + fact[1:], observed) is None
    term = '{"term":"琥珀叶","meaning":"纪念书签","visibility":"group_only"}'
    assert parse_jargon(f"[{term}]", ["换一张琥珀叶"])["琥珀叶"]["visibility"] == "group_only"
    with pytest.raises(ValueError):
        parse_jargon("[" + term[:-1] + ',"visibility":"cross_group_ok"}]', ["换一张琥珀叶"])


@pytest.mark.parametrize("ending", ["", "。", "！"])
def test_short_group_fact_does_not_depend_on_final_punctuation(ending):
    from ling.kernel.qq_browse_aftercare import _grounded_fact

    raw = json.dumps({"fact": "群友说，明早九点集合", "evidence": "明早九点集合"})
    observed = "明早九点集合" + ending
    assert _grounded_fact(raw, observed) == "群友说，明早九点集合"
    assert _grounded_fact(raw, observed, attachment=True) is None
    assert _grounded_fact(raw, "明早十点集合" + ending) is None
