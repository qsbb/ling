"""A standalone source withdrawal and a request to rewrite a draft have different effects."""

import pytest

from ling.domains.memory.forget_source import ForgetRequest, parse_forget_request


@pytest.mark.parametrize("text", [
    "忘掉前一版剧本。写句新台词，把最后一支舞和上周修好的灯都用上。",
    "请忘掉上一版，帮我把这句对白改得委婉些。",
    "忘掉前一版的台词，给我写个更委婉的版本。",
    "忘掉之前的分镜，按新剧情重画吧。",
    "忘记刚才的台词，换个开头。",
    "忘记带钥匙了，怎么办。",
    "忘记问你了，今天还排戏吗。",
    "忘记了，那首曲子叫什么？",
    "忘记了。",
    "忘记了，最后一支舞叫什么来着。",
    "忘记跟你说了，今天演出取消了。",
    "忘记回你消息了，抱歉。",
    "台词是「请忘记我的地址」。",
    "“请忘掉那个”这句听起来怎么样？",
])
def test_drafts_and_everyday_lapses_use_normal_dialogue(text: str) -> None:
    assert parse_forget_request(text) is None


@pytest.mark.parametrize("text", [
    "忘掉那个。", "请帮我忘记这件事！", "请忘掉我说过的那段经历。",
    "忘掉我的地址，之后不要提了。", "忘掉我给你看的那份私人手稿。",
    "忘记『台词草稿』和『旧版本』。", "忘掉之前的分镜这条记忆。",
    "请忘记我说的事了。", "忘记了我的住址。", "忘记我叫过的那个名字。",
])
def test_ambiguous_personal_withdrawal_still_clarifies(text: str) -> None:
    assert parse_forget_request(text) == ForgetRequest()


def test_exact_source_is_actionable_even_when_its_contents_discuss_drafts() -> None:
    text = "请忘掉我在这里说过的『忘掉前一版剧本。写句新台词。』这条记忆。"
    assert parse_forget_request(text) == ForgetRequest(quote="忘掉前一版剧本。写句新台词。")
    assert parse_forget_request("请忘记我的地址。") == ForgetRequest(slot="lives_in")
    assert parse_forget_request("忘掉工作单位") == ForgetRequest(slot="works_at")
