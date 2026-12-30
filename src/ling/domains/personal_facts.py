"""个人事实的共同证据要求，供记忆与跨窗背景派生使用。"""

import re

# 从句级个人事实门控规则（按优先级依次校验）
# “游戏中” describes a setting. “游戏中心” can be a real workplace.
_SCENE = r"(?:剧本|故事|小说|剧情|戏|剧|游戏)(?:里(?:面)?|中(?!心))"
_ROLE_PLAY_RE = re.compile(
    r"假设我是|如果我是|假如我是|扮演|cosplay|\bcos\b|当我是|演一个|人设是|"
    # “我在戏里叫…” and “剧本里的主角…” locate the assertion in a
    # scene. A reference inside an ordinary preference can be its object.
    rf"^(?:(?:[我你他她]们?)?在)?{_SCENE}|{_SCENE}\s*(?:的?[我你他她]|[，,：:]|$)|"
    r"(?:台词|对白|旁白)(?:是|为|说|改[成为]|[：:])|"
    r"(?:^|改写?|写|念)(?:这句)?(?:台词|对白|旁白)(?:\s|$)",
    re.IGNORECASE,
)
_ROLE_PLAY_HOBBY = re.compile(
    r"(?:我(?:很|更|也)?(?:喜欢|爱|讨厌)|我的爱好是)(?:玩)?(?:角色扮演(?:类?游戏)?|cosplay)[。.!！]?",
    re.IGNORECASE,
)
_OWN_FACT_RESET = re.compile(r"^(?:但(?:是)?|不过|事实上|实际上|其实|我(?:其实|实际|本人)|(?:在)?现实[中里]|戏外)")
_REPORTED_SPEECH_RE = re.compile(
    r"(?:朋友|同事|同学|室友|闺蜜|家人|妈妈|爸爸|我妈|我爸|老板|老师|别人|网友|有人|对方|[他她]们?)说"
    r"|(?:对|跟|向)[我你他她]说|(?:说|写道)[：:「“\"]|听说|听人说|据说"
)
_TEMPORARY_STATE_RE = re.compile(
    r"(?:今天有点|此刻|刚才|刚刚|这会儿|今天好|现在好|有点累|好饿|好困|好渴|发烧了|头疼|今天心情)"
)
_UNFULFILLED_INTENT_RE = re.compile(
    r"(?:打算以后|想改天|准备试试|打算去|准备去|计划以后|计划明年|以后想|改天(?:去|再|试试)|准备学|有空(?:去|再|试试))"
)


def reported_speech(text: str) -> bool:
    return bool(_REPORTED_SPEECH_RE.search(text))


def describes_scene(clause: str) -> bool:
    return bool(_ROLE_PLAY_RE.search(clause) and not _ROLE_PLAY_HOBBY.fullmatch(clause))


def returns_to_speaker(clause: str) -> bool:
    return bool(_OWN_FACT_RESET.match(clause))


def clause_level_personal_fact_gate(source_clause: str) -> tuple[bool, str]:
    """针对引用的原始从句做个人事实准入校验。

    确定性拦截四类非稳定个人事实：
    - ``role_play``：角色扮演 / 假设情境
    - ``reported_speech``：转述他人说法
    - ``temporary_state``：瞬时 / 当日临时状态
    - ``unfulfilled_intent``：尚未履行的打算或意愿
    """
    clause = (source_clause or "").strip()
    if not clause:
        return False, "empty_clause"

    if describes_scene(clause):
        return False, "role_play"
    if reported_speech(clause):
        return False, "reported_speech"
    if _TEMPORARY_STATE_RE.search(clause):
        return False, "temporary_state"
    if _UNFULFILLED_INTENT_RE.search(clause):
        return False, "unfulfilled_intent"

    return True, "accepted"
