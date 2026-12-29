"""Supplied dialogue and a request for historical wording have different effects."""

import pytest

from ling.domains.memory.experience import (
    OriginalSearch,
    asks_for_earliest,
    asks_for_originals,
    fact_query,
    needs_direct_original,
    preference_revision,
    requests_wording,
    wording_request,
)
from ling.domains.memory.recall_query import asks_how_to_address_speaker, requested_action


@pytest.mark.parametrize(("question", "topic"), [
    ("我对牵手有什么要求？", "牵手"),
    ("借车这件事，我有哪些要求？", "借车"),
    ("点餐时我有什么要求？", "点餐"),
    ("上次我怎么说改稿子这件事的？", "改稿子"),
    ("你还记得我对改我的稿子的要求吗？", "改稿子"),
    ("想和我搭档，有什么约定？", "搭档"),
    ("我对牵手海报有什么要求？", "牵手海报"),
])
def test_a_question_about_an_action_keeps_its_whole_topic(question: str, topic: str) -> None:
    assert requested_action(question) == topic


@pytest.mark.parametrize("other", [
    "帮我改一下台词「我对牵手有什么要求？」", "他问我对牵手有什么要求？",
    "我同事对点菜有什么要求？", "你对我有哪些要求？", "你对搭档有什么要求？",
    "现在想牵手吗？", "牵手这个词用英文怎么说？", "我对改稿的要求在附件里。",
    "我对改稿有什么要求？另一位编辑呢？",
])
def test_requests_by_other_people_and_quoted_lines_do_not_expand_the_search(other: str) -> None:
    assert requested_action(other) is None


@pytest.mark.parametrize("text", [
    "早啊。今天有同事在花店，平时私下和当着同事的面，你会分别怎么称呼我？",
    "今天不用排戏了。你还记得我说过私下怎么叫我、别怎么叫吗？",
    "我希望你怎么称呼我来着？",
    "你平时会喊我什么？",
    "台词是「欢迎回来」。你平常怎么叫我呢？",
    "你还记得我的昵称吗？",
    "我们私下怎么称呼彼此？",
    "我们平时怎么叫就好。",
    "戏里的名字会改掉我自己的称呼吗？我们平时怎么叫就好。",
])
def test_asking_about_ones_own_form_of_address(text: str) -> None:
    assert asks_how_to_address_speaker(text)


@pytest.mark.parametrize("text", [
    "台词是「你会怎么叫我？」", "能改一下“你会怎么称呼我”这句话吗？",
    "她说，你会怎么叫我？", "在剧本里，你会怎么称呼我？", "同事会怎么叫我？",
    "我该怎么称呼你？", "你该怎么叫我姐姐？", "你会怎么叫我起床？", "叫我来修灯吧。",
    "我的昵称写错了。", "请把我的昵称翻译成英文。", "我们平时怎么叫车？",
    "我们一般怎么叫她？", "在剧本里，我们私下怎么称呼彼此？", "台词是「我的昵称是什么？」",
])
def test_someone_elses_name_or_a_line_in_a_script_is_not_an_address_request(text: str) -> None:
    assert not asks_how_to_address_speaker(text)


@pytest.mark.parametrize("text", [
    "故事里的原话是「别照剧本演了」。你还记得雪松码头的礼物是什么吗？",
    "小说中的原话是「别照剧本演了」，你还记得雪松码头的礼物吗？",
    "你还记得雪松码头的礼物吗？原文为『不许再靠近』，这句要改一下。",
    "原话：‘别演了’, 还有，能说说上周修好的是哪盏灯吗？",
    "请润色这句台词，原文是「你还记得吗？」，说说哪里可以改。",
    "原文：“别继续了。”\n你还记得雪松码头的礼物吗？",
    '还记得雪松码头的礼物吗？剧本的原话是 "先等等"。',
    "台词里说『你还记得我的原话吗？』，帮我改委婉一点。",
    "“我想看我当时的原话。”这句怎么改？",
    "她读到「当时我怎么说的？」时笑了。还记得雪松码头的礼物吗？",
    "他说的是“帮我找一下原话”，这是小说里的对白。",
    "故事里原话是：「他问我『当时怎么说的』」。礼物你还记得吗？",
])
def test_supplied_lines_do_not_request_a_record(text: str) -> None:
    assert not asks_for_originals(text)
    assert not requests_wording(text)


@pytest.mark.parametrize("text", [
    "我最早提过雪松码头的原话是什么？",
    "我最早提过雪松码头的原话。你还记得吗？",
    "我最早提过「雪松码头」的原话。你还记得吗？",
    "你还记得我当时的原话是“别再靠近”吗？",
    "我当时的原话是“先歇会儿”，你还记得吗？",
    "我上次的原话是“靠近”，还是“退开”？帮我查一下。",
    "原话是“先收工”，你还记得我第一次提收音机的原话吗？",
    "故事里的原话是「别照剧本演了」。我最早说林间渡口的原文是什么？",
    "我上次说的原话，是「靠近」还是「退开」？帮我查一下。",
    "请逐字引用我说过的“蓝玻璃”那一句。",
])
def test_preserve_the_actual_request_outside_the_quotes(text: str) -> None:
    assert requests_wording(text)


def test_quote_cannot_override_the_request_not_to_fetch_wording() -> None:
    assert not requests_wording("原文是「别照剧本演了」。不用查我以前的原话，讲讲大意就好。")
    assert not requests_wording("“我想看原话”是他的意思。别给我看。")
    for text in ("台词是「把原话给我」。不用复述我当时说过的原话。", "原话是什么？算了，讲讲大意就好。"):
        assert not asks_for_originals(text)
        assert not requests_wording(text)
    assert asks_for_originals("后来那件事怎么样了？")


@pytest.mark.parametrize("line", [
    "台词是「你当时说过会一直陪我」。", "故事里的原话是「这是你的原话吗？」。",
    "对白：“不要查我的原文。”", "旁白是「他说过，那盏灯坏了」。",
])
def test_separate_script_does_not_veto_or_supply_a_topic_for_a_real_lookup(line: str) -> None:
    ask = "我最早提过「雪松码头」的原话是什么？"
    for text in (line + "\n" + ask, ask + line):
        request = wording_request(text)
        assert request and request.original == ask and not request.other_question
    assert not requests_wording(line + "不用查我的原话。")
    assert not requests_wording(line + "我最早提过雪松码头的原话是什么？算了，别查原话。")
    assert not requests_wording(line + "他上次的原话是什么？")


def test_the_speaker_can_still_name_a_line_as_the_target_of_a_lookup() -> None:
    question = "我最早提过台词「雪松码头」的原话是什么？"
    request = wording_request(question)
    assert request and request.original == question
    linked = "台词是「雪松码头」。我当时的原话是什么？"
    request = wording_request(linked)
    assert request and request.original == linked
    separate = "我形容路灯的原话是什么？"
    request = wording_request("台词是「你当时说过会一直陪我」，" + separate)
    assert request and request.original == separate


def test_a_line_cannot_request_links_to_earlier_personal_preferences() -> None:
    assert not preference_revision("台词是「我现在更喜欢山茶」。我喜欢白兰。")
    assert not preference_revision("在剧本里，我现在更喜欢山茶。我们排练过三次。")
    assert not preference_revision("朋友说，我现在更喜欢山茶。")
    assert preference_revision("我现在更喜欢山茶。刚才的台词是「我喜欢白兰」。")


@pytest.mark.parametrize("second", [
    "你还记得吗？", "那句的原文呢？", "「上周修好的是哪盏灯？」这句。",
])
def test_a_followup_or_a_supplied_line_is_not_an_independent_question(second: str) -> None:
    question = "我最早提到雪松码头的原话是什么？" + second
    assert needs_direct_original(OriginalSearch("no_match", []), question)


def test_a_separate_question_needs_its_own_reply_even_if_the_record_is_missing() -> None:
    ask = "我最早提到雪松码头的原话是什么？"
    for question in (ask + "上周修好的是哪盏灯？", "最后一支舞叫什么？" + ask):
        assert requests_wording(question)
        assert not needs_direct_original(OriginalSearch("no_match", []), question)
        assert not needs_direct_original(OriginalSearch("hit", [], first_message_id="old"), question)
    assert not requests_wording(ask + "不用查原话，直接告诉我哪盏灯修好了。")
    assert not requests_wording("小岚问「" + ask + "」另外，上周修好的是哪盏灯？")


def test_a_character_in_a_script_is_not_the_current_speaker() -> None:
    assert not asks_for_earliest("歌词里有“第一次相识”。上次聊它时我怎么说的？")
    assert asks_for_earliest("我第一次提“那支舞”的原话还记得吗？")
    assert fact_query("请把台词「我现在喜欢什么？」翻成英文。") is None
    assert fact_query("台词是「我现在喜欢什么？」。我以前喜欢的是哪条街？") == ("likes", "past")


def test_quoted_timing_is_not_a_request_to_open_old_history() -> None:
    from ling.domains.memory.evidence import wants_history
    from ling.domains.memory.recall_query import asks_for_earlier_conversation

    line = "帮我修改「还记得之前我们聊过的照片吗？」这句台词。"
    assert not wants_history(line)
    assert not asks_for_earlier_conversation(line)
    actual = "还记得之前我们聊过的「邮筒」吗？"
    assert wants_history(actual) and asks_for_earlier_conversation(actual)
