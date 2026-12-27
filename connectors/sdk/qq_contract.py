"""Typed contract for a paired, operator-granted QQ user interface (not QQBot).

Control selectors and executable paths are never accepted from a dialogue or a job.
The companion reports semantic *readbacks*, not a self-assessed success flag.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, model_validator

QQNumber = Annotated[str, Field(pattern=r"^[1-9][0-9]{3,14}$")]
SmallID = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]
Setting = Literal["notification_sound", "message_preview"]
APPLY = "qq.membership.apply"
GROUP = "qq.client.find_group"
CONTACT = "qq.client.find_contact"
ADD = "qq.client.add_contact"
VOICE = "qq.client.voice_call"
VIDEO = "qq.client.video_call"
READ = "qq.client.read_setting"
SET = "qq.client.set_setting"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class FindGroup(Strict):
    group_number: QQNumber


class Apply(FindGroup):
    verification_answer: (
        Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1F\x7F]+$")] | None
    ) = None


class FindContact(Strict):
    contact_number: QQNumber


class AddContact(FindContact):
    verification_answer: (
        Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1F\x7F]+$")] | None
    ) = None


class ReadSetting(Strict):
    setting: Setting


class SetSetting(ReadSetting):
    enabled: StrictBool


ARGUMENTS: dict[str, tuple[str, type[Strict]]] = {
    APPLY: ("向准确群号申请加入；提交回执不表示已加入。", Apply),
    GROUP: ("在已授权 QQ 客户端查找准确群号，不申请。", FindGroup),
    CONTACT: ("在已授权 QQ 客户端查找准确联系人，不加好友。", FindContact),
    ADD: ("向准确号码发好友申请，只使用用户给的验证信息。", AddContact),
    VOICE: ("向已授权的准确联系人发起语音通话；响铃不表示接通。", FindContact),
    VIDEO: ("向已授权的准确联系人发起视频通话；响铃不表示接通。", FindContact),
    READ: ("查看本账号明确授权的通知偏好，不更改。", ReadSetting),
    SET: ("设置并回读本账号明确授权的通知偏好。", SetSetting),
}
CLIENT_ACTIONS = {k: (d, m.model_json_schema()) for k, (d, m) in ARGUMENTS.items() if k != APPLY}
READ_ACTIONS = frozenset((GROUP, CONTACT, READ))


OPEN_MINIAPP = "qq.client.open_miniapp"
GROUP_NAMES = "qq.client.find_groups_by_name"
CONTACT_NAMES = "qq.client.find_contacts_by_name"
CALL_INSPECT = "qq.call.inspect"
ANSWER, DECLINE, HANG = "qq.call.answer", "qq.call.decline", "qq.call.hang_up"
SEARCH = frozenset((GROUP_NAMES, CONTACT_NAMES))
CALL_WRITE = frozenset((ANSWER, DECLINE, HANG))
CALL_WORK = CALL_WRITE | {CALL_INSPECT}
PRIVATE_CLIENT = CALL_WORK | SEARCH | {OPEN_MINIAPP}
Name = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1F\x7F]+$")]
CallState = Literal["incoming", "connected", "declined", "ended"]
CallMedia = Literal["voice", "video"]


def _miniapp_name(name: str) -> str:
    if name.strip() != name or not name.isprintable() or re.search(r"[\\/:?#]", name):
        raise ValueError("请输入 QQ 内显示的小程序全名，不能使用启动地址")
    return name


MiniAppName = Annotated[Name, AfterValidator(_miniapp_name)]


class OpenMiniApp(Strict):
    miniapp_name: MiniAppName


class NameSearch(Strict):
    query: Name


class CallAction(FindContact):
    call_ref: Annotated[str, Field(pattern=r"^qr_[0-9a-f]{40}$")]


class Candidate(Strict):
    name: Name
    number: QQNumber


# Base v1 names remain a stable compatibility set; new effects are NEVER
# added to old grants. Only the expanded catalogue is used for new approvals.
ARGUMENTS.update(
    {
        OPEN_MINIAPP: (
            "在 QQ 内打开设备已授权的确切小程序名称。仅打开入口，不代为操作小程序内容。",
            OpenMiniApp,
        ),
        GROUP_NAMES: ("按获准名称在 QQ 客户端只读找群，返回有限候选，不选择或申请。", NameSearch),
        CONTACT_NAMES: ("在已授权客户端只读按名称找联系人，返回候选，不加好友。", NameSearch),
        CALL_INSPECT: ("只看指定联系人的当前来电或通话，返回短期会话句柄；不会接听。", FindContact),
        ANSWER: ("接听已确认的单个在响来电；与发起/拒接/挂断授权独立。", CallAction),
        DECLINE: ("拒绝已确认的单个在响来电；与挂断已接通会话不同。", CallAction),
        HANG: ("结束已确认且已接通的单个通话，不处理新来电。", CallAction),
    }
)
ALL_CLIENT_ACTIONS = {
    k: (d, m.model_json_schema()) for k, (d, m) in ARGUMENTS.items() if k != APPLY
}
READ_ACTIONS = READ_ACTIONS | SEARCH | {CALL_INSPECT}


def target_of(args: dict) -> str | None:
    return next(
        (
            args[k]
            for k in ("group_number", "contact_number", "setting", "query", "miniapp_name")
            if k in args
        ),
        None,
    )


def target_granted(g, capability, target):
    if capability == OPEN_MINIAPP:
        return target in g.get("miniapp_names", [])
    return target in (g.get("search_names", []) if capability in SEARCH else g.get("targets", []))


class Assignment(Strict):
    operation_id: SmallID
    capability_id: str
    receiver: QQNumber
    target: str = Field(min_length=1, max_length=64)
    args: dict
    ticket: SmallID
    mode: Literal["execute", "observe_only"] = "execute"
    call_session: SmallID | None = None
    call_media: CallMedia | None = None


class HostScope(Strict):
    # Pre-existing paired device grants never authorized a second phone.
    client_kind: Literal["windows_uia", "android_uiautomator2"] = "windows_uia"
    host_binding: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None

    @model_validator(mode="after")
    def exact_host(self):
        if (self.client_kind == "android_uiautomator2") != bool(self.host_binding):
            raise ValueError("Android 必须显式绑定已核准的设备合同；Windows 沿用原配对")
        return self


class Grant(HostScope):
    miniapp_names: list[MiniAppName] = Field(default_factory=list, max_length=32)
    search_names: list[Name] = Field(default_factory=list, max_length=32)
    instance_id: SmallID
    receiver: QQNumber
    window_id: SmallID
    subject_id: Annotated[str, Field(min_length=1, max_length=128)]
    actions: list[str] = Field(min_length=1, max_length=len(ARGUMENTS))
    targets: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=256
    )


class Heartbeat(HostScope):
    receiver: QQNumber | None = None
    capabilities: list[str] = Field(default_factory=list, max_length=len(ARGUMENTS))


class Ticket(Strict):
    operation_id: SmallID
    ticket: SmallID


class Reconcile(Strict):
    operation_id: SmallID
    group_number: QQNumber


class Proof(Ticket):
    candidates: list[Candidate] = Field(default_factory=list, max_length=6)
    truncated: bool = False
    call_state: CallState | None = None
    call_media: CallMedia | None = None
    question: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    record_ref: SmallID | None = None  # native record number; never model-facing
    code: str = Field(max_length=40)
    receiver: QQNumber | None = None
    target: str | None = Field(default=None, max_length=64)
    value: bool | None = None


# Evidence code verifies one specific outcome, never merely a click or HTTP 200.
@dataclass(frozen=True)
class Outcome:
    status: str
    summary: str
    actions: frozenset[str]


_ALL = frozenset(ARGUMENTS)
OUTCOMES = {
    "miniapp_opened": Outcome(
        "succeeded", "已在原账号的 QQ 窗口回读指定小程序的打开页面。", frozenset((OPEN_MINIAPP,))
    ),
    "miniapp_visible": Outcome(
        "observed", "该小程序已经打开，没有再次启动。", frozenset((OPEN_MINIAPP,))
    ),
    "matching_names": Outcome("observed", "仅查看与查询匹配的候选，未打开、添加或申请。", SEARCH),
    "live_call": Outcome(
        "observed", "已核对指定联系人的当前通话记录；未执行通话动作。", frozenset((CALL_INSPECT,))
    ),
    "call_answered": Outcome("succeeded", "已回读同一来电已接通。", frozenset((ANSWER,))),
    "call_declined": Outcome("succeeded", "已回读同一来电的明确拒接记录。", frozenset((DECLINE,))),
    "call_ended": Outcome("succeeded", "已回读原通话已结束。", frozenset((HANG,))),
    "group_found": Outcome("observed", "界面已查到并核对准确群号，未申请。", frozenset((GROUP,))),
    "contact_found": Outcome(
        "observed", "界面已查到并核对准确联系人，未加好友。", frozenset((CONTACT,))
    ),
    "already_member": Outcome(
        "observed", "成员视图证明当前已在群中；未另发申请。", frozenset((APPLY,))
    ),
    "already_contact": Outcome(
        "observed", "好友关系视图证明已经是好友，未发申请。", frozenset((ADD,))
    ),
    "group_pending": Outcome(
        "submitted", "准确群号的申请记录显示已提交、待审核；尚未证实入群。", frozenset((APPLY,))
    ),
    "contact_pending": Outcome(
        "submitted", "准确联系人的申请记录显示待审核；尚未成为好友。", frozenset((ADD,))
    ),
    "member_confirmed": Outcome(
        "succeeded", "已在该账号的成员视图核实目标群成员身份。", frozenset((APPLY,))
    ),
    "contact_confirmed": Outcome(
        "succeeded", "已在该账号好友关系页核实目标好友。", frozenset((ADD,))
    ),
    "application_approved": Outcome(
        "submitted", "目标申请记录显示获准；未另行证实成员身份。", frozenset((APPLY,))
    ),
    "application_rejected": Outcome("denied", "目标申请记录显示被拒绝。", frozenset((APPLY, ADD))),
    "application_expired": Outcome("failed", "目标申请记录显示已失效。", frozenset((APPLY, ADD))),
    "voice_ringing": Outcome(
        "submitted", "向准确联系人的语音呼叫正在响铃，未证实接通。", frozenset((VOICE,))
    ),
    "video_ringing": Outcome(
        "submitted", "向准确联系人的视频呼叫正在响铃，未证实接通。", frozenset((VIDEO,))
    ),
    "voice_connected": Outcome(
        "succeeded", "已回读准确联系人的语音通话接通状态。", frozenset((VOICE,))
    ),
    "video_connected": Outcome(
        "succeeded", "已回读准确联系人的视频通话接通状态。", frozenset((VIDEO,))
    ),
    "setting_observed": Outcome("observed", "已回读本账号的指定通知偏好。", frozenset((READ, SET))),
    "setting_changed": Outcome(
        "succeeded", "已回读本账号指定通知偏好与请求值一致。", frozenset((SET,))
    ),
    "needs_answer": Outcome(
        "waiting_human", "平台要求提供验证信息；未猜答案或提交。", frozenset((APPLY, ADD))
    ),
    "personal_check": Outcome(
        "waiting_human", "QQ 要求本人操作；已释放设备，不采集验证码或登录信息。", _ALL
    ),
    "scope_changed": Outcome("denied", "窗口、账号、目标或设备权限发生变化；未继续操作。", _ALL),
    "no_control": Outcome("unsupported", "此客户端没有可核验的操作入口。", _ALL),
    "no_match": Outcome(
        "observed",
        "客户端显示未找到该准确号码；没有提交。",
        frozenset((APPLY, ADD, CONTACT, GROUP, VOICE, VIDEO)),
    ),
    "unresolved": Outcome("unknown", "未取得明确回执，不能判定成功，不自动重试。", _ALL),
}
POST = frozenset(
    (
        "member_confirmed",
        "contact_confirmed",
        "setting_changed",
        "voice_ringing",
        "video_ringing",
        "voice_connected",
        "video_connected",
    )
)
NON_PROOFS = frozenset(("scope_changed", "personal_check", "no_control", "unresolved"))
POST = POST | {"miniapp_opened", "call_answered", "call_declined", "call_ended"}
POST_SAFE = POST | {
    "group_pending",
    "contact_pending",
    "application_rejected",
    "application_expired",
    "application_approved",
}


def result(op: str, status: str, evidence: str, summary: str, **data: object) -> dict:
    return {
        "operation_id": op,
        "status": status,
        "evidence_type": evidence,
        "safe_summary": summary,
        **({"data": data} if data else {}),
    }


def protected_question(value: str) -> bool:
    return bool(
        re.search(
            r"验证码|扫码|密码|密钥|身份证|银行卡|短信|登录|口令|https?://|file:|bearer |otp|password|captcha|sign.in|[\x00-\x1f]",
            value,
            re.I,
        )
    )


def decode(task: Assignment, proof: Proof, *, crossed: bool) -> dict:
    fail = result(task.operation_id, "unknown", "unresolved", OUTCOMES["unresolved"].summary)
    entry = OUTCOMES.get(proof.code)
    if (
        not entry
        or task.capability_id not in entry.actions
        or task.operation_id != proof.operation_id
        or task.ticket != proof.ticket
        or (
            task.capability_id == OPEN_MINIAPP
            and (task.mode != "execute" or task.args != {"miniapp_name": task.target})
        )
        or (proof.code in POST and not crossed)
        or (crossed and proof.code not in POST_SAFE)
    ):
        return fail
    if proof.code not in NON_PROOFS and (
        proof.receiver != task.receiver or proof.target != task.target
    ):
        return fail
    if proof.code == "live_call" and (
        not proof.record_ref
        or not proof.call_media
        or proof.call_state not in {"incoming", "connected"}
    ):
        return fail
    if (
        task.capability_id in CALL_WRITE
        and proof.code in POST
        and (
            not task.call_session
            or task.call_session != proof.record_ref
            or not task.call_media
            or task.call_media != proof.call_media
            or proof.call_state
            != {ANSWER: "connected", DECLINE: "declined", HANG: "ended"}[task.capability_id]
        )
    ):
        return fail
    if proof.code == "matching_names" and any(
        task.target.casefold() not in c.name.casefold()
        or not c.name.isprintable()
        or "://" in c.name
        for c in proof.candidates
    ):
        return fail
    data: dict[str, object] = {}
    if proof.code == "needs_answer" and proof.question:
        if protected_question(proof.question):
            return result(
                task.operation_id,
                "waiting_human",
                "personal_check",
                OUTCOMES["personal_check"].summary,
            )
        data.update(verification_question=proof.question, source="untrusted_qq_form_label")
    if proof.code.startswith("setting_"):
        if type(proof.value) is not bool or (
            task.capability_id == SET and task.args.get("enabled") is not proof.value
        ):
            return fail
        data["enabled"] = proof.value
    if not crossed and proof.code in {
        "group_pending",
        "contact_pending",
        "application_rejected",
        "application_expired",
        "application_approved",
    }:
        return result(
            task.operation_id,
            "observed",
            "prior_" + proof.code,
            "当前已存在对应申请记录；不是本次新提交。" + entry.summary,
        )
    return result(task.operation_id, entry.status, proof.code, entry.summary, **data)
