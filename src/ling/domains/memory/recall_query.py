"""对话上下文的自动召回准入。"""

import re
from collections.abc import Collection
from typing import NamedTuple
from unicodedata import normalize

from ling.domains.personal_facts import describes_scene, reported_speech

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
_QUESTION_CUE = re.compile(r"[?？]|哪|什么|怎样|怎么|如何|几号|几点|多少|\b(?:what|where|when|who|how)\b", re.I)
_EARLIER_CONVERSATION = re.compile(
    r"(?:还记得|记不记得|接着[聊说]).{0,12}(?:昨天|前天|上次|那天|上[周回]|以前|之前)|"
    r"(?:还记得|记不记得).{0,24}(?:聊过|说过|告诉过)|"
    r"(?<![他她])(?<![他她]们)(?:昨天|前天|上次|那天|上[周回]|以前|之前)(?:我们|你|我)?(?:分别|特别)?"
    r"(?:聊|说|提|谈|讨论|那个)|(?:最早|一开始)(?:我们)?(?:聊|说|谈)|"
    r"(?:那次|那回|那件事|上次|上回|那天|当时)[^。.!?\n]{0,24}"
    r"(?:我们?|你)(?:当时|后来|那时)?是?怎么(?:解释|说|回应|澄清|答复|回复)(?:的|过|来着)"
)

_QUOTATION = r'「[^「」]*」|『[^『』]*』|“[^“”]*”|‘[^‘’]*’|"[^"]*"'
QUOTED_TEXT = re.compile(_QUOTATION)
_LINE_BODY = rf"[ \t]*(?:是|为)?[ \t]*[：:]?[ \t]*(?:{_QUOTATION})"
_SCRIPT_LINE = rf"(?:台词|对白|旁白){_LINE_BODY}"
_LINE_DIRECTION = re.compile(
    rf"(?:^|(?<=[。！？!?；;\n]))[ \t]*(?:（[^（）\n]*）|\([^()\n]*\))\s*(?={_SCRIPT_LINE})"
)
_STANDALONE_LINE = re.compile(
    rf"(?:^|(?<=[。！？!?；;\n]))[ \t]*(?:{_SCRIPT_LINE}|"
    rf"(?:剧本|故事|小说|戏|剧情)[里中]的?(?:原话|原文|台词|对白|旁白){_LINE_BODY})"
    r"[ \t]*(?:[。！!；;，,\n]|$)"
)
_SUPPLIED_LINE = re.compile(
    # “原话是「…」，还记得那份礼物吗？” supplies the wording. An alternative
    # or a bare “还记得吗？” can instead ask us to verify that very quote.
    rf"原(?:话|文)[ \t]*(?:[是为](?:[ \t]*[：:])?|[：:])[ \t]*(?:{_QUOTATION})"
    r"(?=[ \t]*(?:[。！!；;\n]|$|[，,](?![ \t]*(?:还是|(?:你)?还?记得(?:[吗么呢？?]|$)))))"
    rf"|{_SCRIPT_LINE}"
    rf"|{_QUOTATION}"
)


def without_standalone_lines(text: str) -> str:
    """Keep quoted search terms. Only a separately introduced script line is out of scope."""
    return _STANDALONE_LINE.sub("", text)


def without_line_directions(text: str) -> str:
    """Only drop a parenthetical attached to an explicitly supplied script line."""
    return _LINE_DIRECTION.sub("", text)


def speaker_request(text: str) -> str:
    """Only interpret the speaker's request. Retain the full text for retrieval and dialogue."""
    # “原话是「…」。” supplies a line. “原话是「…」吗？” asks to check one.
    # Keep distances intact for bounded patterns and allow requests to span sentences.
    def mask(match: re.Match[str]) -> str:
        return "\n".join("□" * len(line) for line in match[0].split("\n"))

    return _SUPPLIED_LINE.sub(mask, text)


# 引用或交给角色处理的材料不代表本人的回顾请求。
_SUPPLIED = re.compile(r"(?:这|以下|下面|下)(?:一)?(?:段|句|篇|条)(?:原文|文字|话|内容|材料)?")
_DECLINE_HISTORY = re.compile(
    r"(?:不用|不要|不必|无[须需]|(?<![分特])别|不想|不需要)(?:再|帮我|你|继续|去)*"
    r"(?:回查|查|翻(?!译)|找|提|回顾|回忆|追问|复述|引用|重复|说|聊|知道)"
)
_LOCATION = re.compile(
    r"(?<![他她])(?<![他她]们)(?:(?:昨天|前天|上次|那天|那次|上[周回]|以前|之前|当时|最初|最早)"
    r"(?:我们?|我俩|你|咱们)?是?|(?:我们?|我俩|你|咱们)是)"
    r"(?:在哪(?:里|儿|个(?:群|窗口|会话|频道|地方))?(?:聊|说|提到?|谈|讨论)(?:过|的)"
    r"|(?:具体|到底)(?:聊|说|提到?|谈|讨论)[了过](?:什么|啥))"
)


def request_frame(text: str, *, keep_request: re.Pattern[str] | None = None) -> str:
    frame = speaker_request(text)
    parts = re.split(r"[：:\n]", frame, maxsplit=1)
    if len(parts) > 1 and _SUPPLIED.search(parts[0]):
        return parts[0] if keep_request and keep_request.search(parts[0]) else ""
    return frame


def _plain(text: str) -> str:
    return normalize("NFKC", text).strip().casefold().rstrip(" \t\r\n.!?。~")


def opens_new_topic(text: str) -> bool:
    plain = _plain(text)
    return plain in _GREETINGS or _TOPIC_CHANGE.match(plain) is not None


def has_question_cue(text: str) -> bool:
    return bool(_QUESTION_CUE.search(text))


def question_after_topic_change(text: str) -> str:
    """A new question can refer to a memory without continuing the old conversation."""
    line = text.lstrip()
    change = _TOPIC_CHANGE.match(line)
    if not change:
        return ""
    question = line[change.end():].strip()
    request = speaker_request(question)
    if not has_question_cue(request) or needs_recent_topic(request) or should_skip_automatic_recall(request):
        return ""
    return question


def asks_for_earlier_conversation(text: str) -> bool:
    frame = _plain(request_frame(text))
    if not frame or _DECLINE_HISTORY.search(frame):
        return False
    return bool(_EARLIER_CONVERSATION.search(frame) or _LOCATION.search(frame))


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


# Resolve only a single, direct question. Free-form and multi-person turns
# retain the user's original wording for entity, vector and model lookup.
_PRELUDE = re.compile(
    r"^(?:(?:对了|话说|请问|那(?=我)|问一下)[, ]*)?(?:(?:你)?(?:还记得|记不记得|记得|知道)[, ]*)?"
)
_PAST = r"以前|当年|从前|之前|原先|原来|过去|曾经|搬家前|搬家之前|换工作前|换工作之前"
_TIME = re.compile(rf"^(?:({_PAST})|(现在|如今|目前))[, ]*")
_ASK = r"(?:(?:叫|是)(?:什么|啥)(?:名字)?|在哪(?:儿|里)?|是哪(?:儿|里|一家|个|家)?)?"
_PERSONAL = {
    "lives_in": re.compile(
        rf"住(?:在)?哪(?:儿|里|个城市)?|的?(?:住址|居住地|住所|落脚处|家庭地址){_ASK}"
    ),
    "works_at": re.compile(
        rf"(?:在)?哪(?:儿|里|家公司|个单位)?(?:上班|工作)|的?(?:工作单位|工作地点|单位|任职单位){_ASK}"
    ),
    "name": re.compile(r"叫什么(?:名字)?|的?(?:姓名|名字|全名)(?:是|叫)?(?:什么)?"),
    "birthday": re.compile(
        r"的?生日(?:是)?(?:哪(?:一)?天|什么时候|几月几(?:号|日)|几号)?|"
        r"是?(?:哪天|几月几(?:号|日)|什么时候)(?:出生的?|过生日|吹蜡烛)"
    ),
    "has_pet": re.compile(
        r"(?:家里?)?养了?(?:什么|啥|一只什么)?(?:宠物|小动物)|养的(?:宠物|小动物)是(?:什么|啥)|"
        r"家那只(?:宠物|毛孩子)(?:是什么|是什么动物)?"
    ),
    "ongoing_project": re.compile(
        r"(?:正在|在|手头在|最近在)(?:做|忙|跟进)(?:的)?(?:什么|哪[个项份])(?:项目|工程)"
    ),
}


def question_body(text: str) -> str:
    """Drop conversational framing for lexical matching only."""
    return _PRELUDE.sub("", _plain(text)).rstrip("呀啊呢嘛吗吧 ").removesuffix("来着")


_ADDRESS_QUESTION = re.compile(
    r"(?:我(?:说过|提过|希望))?"
    r"(?:你|平时|平常|一般|通常|当众|私下|以后|现在|会|应该|该|要|可以|分别|都)*"
    r"(?:(?:怎么|如何|怎样)(?:叫|喊|称呼)我|(?:叫|喊)我(?:什么|啥)(?:名字|昵称|小名)?)"
    r"|(?:我们|咱们)(?:平时|平常|私下|当众|一般|通常)?(?:怎么|如何|怎样)(?:叫|喊|称呼)(?:彼此|对方|就好)?"
    r"|我(?:自己)?的(?:昵称|小名|称呼)(?:(?:是|叫)?(?:什么|啥))?"
)


def asks_how_to_address_speaker(text: str) -> bool:
    """Identify a question about addressing this speaker, outside dialogue or reported speech."""
    for sentence in re.split(r"[。.！!？?；;\n]", speaker_request(text)):
        if describes_scene(sentence.strip()) or reported_speech(sentence):
            continue
        if any(_ADDRESS_QUESTION.fullmatch(question_body(c)) for c in re.split("[，,、]", sentence)):
            return True
    return False


_OWN_REQUEST = re.compile(
    r"(?:我(?:们)?(?:平时)?对(?:于)?|(?:想|要)?(?:和|跟)我)?"
    r"(?P<topic>[一-鿿]+?)(?:这件事|这事|时)?[, ]*(?:我(?:们)?(?:平时)?)?"
    r"(?:有(?:什么|哪些|啥)|的)(?:要求|约定)"
    r"|(?:上次|之前|以前|那天|上回)我是?怎么(?:说|讲)(?P<past>[一-鿿]+?)(?:这件事|这事)的"
)


def requested_action(text: str) -> str | None:
    """Extract the named action only in a question about the speaker's own request."""
    request = speaker_request(text).strip()
    if "我" not in request or describes_scene(request) or reported_speech(request):
        return None
    if not has_question_cue(request) and "记得" not in request:
        return None
    match = _OWN_REQUEST.fullmatch(question_body(request))
    if not match:
        return None
    topic = (match["topic"] or match["past"]).replace("我的", "")
    if topic.startswith(("你", "我", "他", "她")):
        return None
    return topic if len(topic) >= 2 else None


class PersonalFact(NamedTuple):
    slot: str
    past: bool


def personal_fact_question(text: str) -> PersonalFact | None:
    """Return the speaker's requested field and whether it has ended."""
    body = question_body(text)
    before = _TIME.match(body)
    if before:
        body = body[before.end():]
    if not body.startswith("我"):
        return None
    body = body[1:]
    after = _TIME.match(body)
    if after:
        if before:
            return None
        body = body[after.end():]
    # "我的生日" could be the start of a statement. Require a question cue
    # for noun-only forms. The time of a different event is not a fact date.
    if not re.search(r"[?？]|哪|什么|几号|几月|啥|记得|知道|吗|呢", text):
        return None
    for slot, pattern in _PERSONAL.items():
        if pattern.fullmatch(body):
            when = before or after
            return PersonalFact(slot, bool(when and when[1]))
    return None


def current_fact_slot(text: str) -> str | None:
    question = personal_fact_question(text)
    return question.slot if question and not question.past else None


_OTHER_QUESTION = re.compile(
    r"(?P<who>(?:(?:我们?|你)的)?[^,。！？?\s的]+?)(?:现在|正在|目前|最近|以前|当年|之前)?"
    r"(?:的(?!话|意思)|生日|住哪|住在哪|叫什么|养了?什么|养的|哪(?:儿|里)工作|"
    r"在哪|给哪|做哪|和[^,。！？?\s和]+常去).*"
)
_RELATION = re.compile(r"^(?:我们?的?|你(?:的)?)?(?:同事|同学|朋友|室友|邻居|老师|表姐|哥哥|妹妹|弟弟|姐姐)")


def other_person_anchor(text: str, *, known_people: Collection[str] = ()) -> str | None:
    """Identify a single non-speaker question, never an identity or a grant."""
    if not re.search(r"[?？]|哪|什么|几号|几月|啥|记得|吗", text):
        return None
    body = _TIME.sub("", question_body(text))
    if re.search(r"[,。！？?\n]", body) or "和我" in body or "跟我" in body:
        return None
    match = _OTHER_QUESTION.fullmatch(body)
    if not match:
        return None
    who = match["who"]
    if who not in {"我", "我们", "本人"}:
        for name in (who, re.sub(r"^我们?的?", "", who)):
            if name and name in known_people:
                return name
    relation = _RELATION.match(who)
    if relation:
        return who[relation.end():] or re.sub(r"^(?:我们?|你)的?", "", who)
    if who in {"她", "他", "你", "对方"}:
        return who
    if who.startswith(("小", "老", "阿")) and len(who) in (2, 3):
        return who
    return None
