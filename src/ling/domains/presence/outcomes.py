"""Private simulation contracts. Neither a proposal nor a world response is a real-world fact."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class BodyProfile(Strict):
    traits: str = Field(default="", max_length=600)
    food: bool = True
    water: bool = True
    voice: bool = True
    sleep_stages: bool = True


class Proposal(Strict):
    action: Literal["body"]
    kind: Literal["eat", "drink", "sleep", "rest", "voice", "practice", "prepare", "notice"]
    movement: str = Field(min_length=1, max_length=72)
    region: str = Field(default="", max_length=32)
    method: str = Field(default="", max_length=64)
    minutes: int = Field(default=15, ge=1, le=960)
    meal: Literal["breakfast", "lunch", "dinner", "snack", "meal"] = "meal"
    sleep_kind: Literal["main", "nap", "doze", "catch_up"] | None = None
    resume: str = Field(default="", max_length=64)

    @model_validator(mode="after")
    def validate_action(self) -> Proposal:
        if self.sleep_kind and self.kind != "sleep":
            raise ValueError("仅在睡眠动作上说明睡眠用途")
        if self.kind == "practice" and not self.region:
            raise ValueError("局部练习需要说明作用部位")
        if self.resume and self.kind not in {"drink", "eat"}:
            raise ValueError("只可继续未用完的同一份")
        return self


class Result(Strict):
    subject: Literal["self", "other"]
    recipient: Literal["self", "other"]
    outcome: Literal["done", "partial", "blocked", "unknown"]
    # Fraction of the original portion actually consumed on THIS attempt.
    portion: int = Field(default=0, ge=0, le=100)
    sensation: str = Field(default="", max_length=100)
    condition: str = Field(default="", max_length=72)
    delay_minutes: int = Field(default=0, ge=0, le=10080)
    lasts_minutes: int = Field(default=60, ge=1, le=43200)
    interpretation: str = Field(default="", max_length=100)


BEDTIME = (
    "到了计划就寝时段。按自己的状态决定稍后再想、尝试入睡或小休。只返回一个 JSON 对象，不预填结果。\n"
    "可结合最近几次主睡、短睡和自己的感受考虑是否想补觉。没有记录的日子不能当成没睡。"
    "稍后再想时，action 填 wait，minutes 写再等多少分钟（1 到 480 的整数，省略为 15）。\n"
    "如果已经醒来并决定起床，可选 action=get_up，把这次就寝余下的时间留给别的事。"
    "尝试休息时，action 填 body，必须同时给出 kind 和 movement。"
    "kind 填 sleep（入睡）或 rest（小休），movement 用 1 到 72 字写自己打算做的具体动作。"
    "sleep 可注明 sleep_kind，主睡或接着睡填 main，小睡 nap，打盹 doze，补觉 catch_up。"
    "minutes 写想休息多少分钟（1 到 960 的整数，省略为 15），不会超过时段剩余时间。"
)
OPTIONS = (
    "rest 只表示略过机会。想在模拟生活中亲自做一个动作，可选 action=body，"
    "kind 选 prepare（仅准备）、eat、drink、rest（实际小休）、sleep（尝试入睡）、"
    "voice（实际用嗓）、practice（局部动作）或 notice（留意自己的感受）。"
    "movement 写具体动作，region 写部位和侧别（practice 必填），method 写尝试方法。"
    "sleep 可填 sleep_kind 说明是小睡 nap、打盹 doze、补觉 catch_up 或主睡 main。"
    "休息可填 minutes，进食可填 meal（breakfast/lunch/dinner/snack/meal），"
    "继续吃喝同一份可填 resume 为列出的原编号。不要预填结果。"
)
_OBSERVE = (
    "仅模拟虚构世界里这一次动作实际发生的第一段，按身体设定、可用条件和动作核对。"
    "不能把意愿当作完成，不能添加他人经历、诊断、现实操作、权限、聊天或台词。"
    "返回单个 JSON，subject 为实际行动者 self/other，recipient 为实际承受者 self/other。"
)
_SENSATION = (
    "可以无异常。"
    "可选 sensation 写局部感受，condition 写下次何种动作才会显露（填动作原名），"
    "delay_minutes 写延迟，lasts_minutes 写观察有效期。"
    "仅当下已察觉才可用 interpretation 写暂时的理解，不把推测当病因。"
)
REST_ONSET = (
    "仅模拟虚构世界中这次休息尝试的经过和结果。输入写的是想做的动作。"
    "从这个动作往后，结合她自己的身体状态、作息习惯和当下条件，模拟她这次有没有进入休息。"
    "不跳到醒来，不添加他人经历、诊断、现实操作、权限、聊天或台词。"
    "返回单个 JSON，subject 为实际行动者 self/other，recipient 为实际承受者 self/other。"
    "outcome 只选 done、blocked 或 unknown。"
    "这次模拟中确实睡着（sleep）或已开始小休（rest）用 done，仅代表开始。"
    "明确未能开始用 blocked，模拟后结果仍不明用 unknown。"
    + _SENSATION
    + "JSON 必填字段只有 subject、recipient、outcome。只给出结果，不要复述输入动作，不加代码块。"
)
SIMULATE = (
    _OBSERVE
    + "outcome 选 done、partial、blocked 或 unknown。只有实际吃喝才填 portion，"
    "表示这次新消耗的整份百分比整数，不能超过剩余。准备、给别人、没有入口均为零。"
    + _SENSATION
)


def intake_prompt(remaining: int) -> str:
    partial = (
        f"本人吃喝了一部分且仍有剩余时填 partial，portion 为 1 至 {remaining - 1}。"
        if remaining > 1 else "只剩最后 1%，没有可填的 partial 份量。"
    )
    return (
        SIMULATE
        + "\n本次只判断这一份。本人没吃喝或无法确认时填 blocked 或 unknown，portion 为 0。"
        + partial
        + f"若吃喝完最后的 {remaining}%，没有剩余，则填 done，portion 为 {remaining}。"
        "判断是否完成看最后还剩多少，不看之前已经吃喝了多少。"
    )
