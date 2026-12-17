"""对话上下文的自动召回准入。"""

import re
from unicodedata import normalize

_GREETINGS = frozenset({
    "你好", "您好", "嗨", "哈喽", "早", "早呀", "早安", "早上好", "上午好",
    "中午好", "下午好", "晚上好", "晚安",
    "hi", "hey", "hello", "good morning", "good afternoon", "good evening", "good night",
})

_STANDALONE_REPLIES = frozenset({
    "",
    "嗯", "嗯嗯", "哦", "好", "好的", "对", "对啊", "是啊", "没错", "就这个", "就这样", "谢谢",
    "在吗", "你在吗", "在不在", "你在不在", "哈哈", "哈哈哈",
    "ok", "okay", "thanks", "thank you", "are you there",
})

_TOPIC_FOLLOWUP = re.compile(
    r"后来呢|然后呢|之后呢|刚结束了?|哪家(?:公司)?|哪一次|哪一天|几号|几点|"
    r"原话(?:是什么)?|具体(?:是什么|怎么说的)"
)
_TOPIC_CHANGE = re.compile(
    r"^(?:我们)?(?:换个话题吧?|换一个话题吧?|聊个别的吧?|先不聊这个了|"
    r"(?:算了[，,、 ]*)?不说这个了)(?:$|[\s,，。.!?？！：:])"
)
_EARLIER_CONVERSATION = re.compile(
    r"(?:还记得|记不记得|接着[聊说]).{0,12}(?:昨天|前天|上次|那天|上[周回]|以前|之前)|"
    r"(?:还记得|记不记得).{0,24}(?:聊过|说过|告诉过)|"
    r"(?:昨天|前天|上次|那天|上[周回]|以前|之前)(?:我们|你|我)?"
    r"(?:聊|说|提|谈|讨论|那个)|(?:最早|一开始)(?:我们)?(?:聊|说|谈)"
)

def _plain(text: str) -> str:
    return normalize("NFKC", text).strip().casefold().rstrip(" \t\r\n.!?。~")


def opens_new_topic(text: str) -> bool:
    plain = _plain(text)
    return plain in _GREETINGS or _TOPIC_CHANGE.match(plain) is not None


def asks_for_earlier_conversation(text: str) -> bool:
    return _EARLIER_CONVERSATION.search(_plain(text)) is not None


def should_skip_automatic_recall(text: str) -> bool:
    """按整条消息匹配寒暄、简短应答和在线确认，保留带话题的短问句。"""
    plain = _plain(text)
    return plain in _STANDALONE_REPLIES or plain in _GREETINGS


def needs_recent_topic(text: str) -> bool:
    plain = normalize("NFKC", text).strip().rstrip(".!?。~")
    return _TOPIC_FOLLOWUP.fullmatch(plain) is not None


# A progress update with no named subject refers back only to a local
# conversation. Keep explicit subjects on the ordinary topical path.
_PROGRESS = re.compile(
    r"(?:到现在|目前|这边)?(?:还是|一直|仍然|还|仍|依旧)?(?:没(?:有|等到|收到)?)"
    r"(?:任何|什么|新)?(?:消息|答复|进展|动静|通知|回音|回复|结果|音讯)(?:呢|啊|呀)?"
)
# A bare update does not identify a subject. Only use an affirmative,
# single pending thread. A title or a question about past results isn't one.
_NEWS = r"(?:消息|答复|进展|通知|回音|回复|结果|音讯)"
_PENDING = r"(?:等(?:待)?(?!到|了|过)|静待|尚未|仍未|还没|没(?:有)?(?:收到|等到|得到))"
_PROGRESS_TOPIC = re.compile(
    rf"{_PENDING}[^，。！？；]{{0,16}}{_NEWS}|{_NEWS}[^，。！？；]{{0,8}}{_PENDING}"
)
_ENDED = re.compile(
    r"不(?:打算|想|用|必|再|准备)?(?:再|继续)?等|无需等|放弃|撤回|取消|作罢|办妥|办完|"
    r"(?:已经?|终于|后来|最终|刚刚?|现已|刚才)(?:也|都)?(?:收|等|拿|得)到|"
    r"(?<!没)(?<!未)(?:收到|等到|拿到|得到)了|(?:已经?|终于|后来|最终|刚刚?|都)(?:有|来|出)了|"
    rf"{_NEWS}(?:已经?|终于|刚刚?|也|都)?(?:来了|出来了|到了|下来了|公布了|出来啦|出了)"
)
_SEVERAL = re.compile(
    r"各自|分别|两(?:个|边|份|家|种|处|所|项|场)|不同的?|多个|好几|、|另外|另一个|"
    rf"(?:和|还有|以及|或|及|跟|与)[^，。！？；]{{1,14}}{_NEWS}"
)


def is_progress_update(text: str) -> bool:
    return _PROGRESS.fullmatch(_plain(text)) is not None


def has_progress_topic(text: str, *, title: str = "") -> bool:
    # A title may disambiguate the subject but cannot open a closed event.
    combined = f"{title} {text}"
    return (
        _PROGRESS_TOPIC.search(text) is not None
        and len(re.findall(_NEWS, text)) == 1
        and not _ENDED.search(combined)
        and not _SEVERAL.search(combined)
    )


def current_fact_slot(text: str) -> str | None:
    """Recognize direct questions about the speaker's current state."""
    text = _plain(text)
    if re.fullmatch(r"(?:你还记得)?我(?:现在|目前)?住(?:在)?哪(?:儿|里|个城市)?吗?", text):
        return "lives_in"
    if re.fullmatch(r"(?:你还记得)?我(?:现在|目前)?(?:在)?哪(?:儿|里|家公司)?(?:上班|工作)吗?", text):
        return "works_at"
    if re.fullmatch(r"(?:你还记得)?(?:我叫什么(?:名字)?|我的名字(?:是|叫)什么)吗?", text):
        return "name"
    if re.fullmatch(r"(?:你还记得)?我(?:的)?生日(?:是)?(?:哪(?:一)?天|什么时候|几月几号|几号)吗?", text):
        return "birthday"
    if re.fullmatch(r"(?:你还记得)?我(?:现在|目前)?养了?(?:什么|啥|一只什么)?宠物吗?", text):
        return "has_pet"
    return None
