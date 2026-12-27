"""Read-only, window-scoped name lookup and independently granted live-call actions."""

from __future__ import annotations

import asyncio
import re

import httpx

from connectors.sdk.qq_contract import (
    ANSWER,
    ARGUMENTS,
    CALL_INSPECT,
    CALL_WORK,
    DECLINE,
    HANG,
    OPEN_MINIAPP,
    SEARCH,
    Candidate,
    Proof,
)
from connectors.sdk.qq_host import Frame


def profile_schema(model, locator):
    """Export action names and a minimal, intentionally fictional entry for this device."""
    schema = model.model_json_schema()
    fields = schema["properties"]
    for name in ("availability", "screens"):
        fields[name]["propertyNames"] = {"enum": sorted(ARGUMENTS)}
    fields["availability"].update(
        description="各动作可用时的前台标记。示例中的控件名为虚构值，请按实际 QQ 版本替换。",
        examples=[{OPEN_MINIAPP: locator("example_miniapps", "marker")}],
    )
    fields["screens"].update(
        description="按动作列出可核实的页面。小程序示例从唯一入口打开，入口和结果页都要能读出应用全名。示例控件名须替换。",
        examples=[
            {
                OPEN_MINIAPP: [
                    {
                        "page": "ready",
                        "marker": locator("example_entry", "marker"),
                        "target": locator("example_entry_name", "text"),
                        "controls": {"commit": locator("example_open", "button")},
                    },
                    {
                        "page": "evidence",
                        "marker": locator("example_opened", "marker"),
                        "target": locator("example_opened_name", "text"),
                        "code": "miniapp_opened",
                    },
                ]
            }
        ],
    )
    return schema


def extension_frame(task, s, page, frame, *, text, locate, many):
    """Don't read a candidate until the exact rendered query scope matches."""
    from dataclasses import replace

    if task.capability_id in CALL_WORK and s.page == "call_record":
        return replace(frame, call_state=s.call_state, call_media=s.call_media)
    if task.capability_id not in SEARCH or s.page != "results" or frame.target != task.target:
        return frame
    rows, more = many(page, s.candidate_row)
    if not rows and not (s.empty and locate(page, s.empty)):
        return Frame("unavailable")
    # A generic empty list may still be loading. Unproven end-of-list stays partial.
    partial = more or not (s.end and locate(page, s.end))
    found = []
    seen = set()
    for row in rows:
        label = text(s.candidate_name, row)
        if (
            not isinstance(label, str)
            or len(label) > 64
            or task.target.casefold() not in label.casefold()
            or not label.isprintable()
            or "://" in label
        ):
            partial = True
            continue
        number = text(s.candidate_number, row)
        if not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]{3,14}", number):
            partial = True
            continue
        if number in seen:
            continue
        seen.add(number)
        if len(found) >= 6:
            partial = True
            break
        found.append((label, number))
    return replace(frame, candidates=tuple(found), truncated=partial)


def eligible_call_page(action, state):
    return state in (
        {"incoming", "connected"}
        if action == CALL_INSPECT
        else {"connected"}
        if action == HANG
        else {"incoming"}
    )


async def drive(task, surface, permit):
    crossed = False

    def proof(code, frame=None):
        return Proof(
            operation_id=task.operation_id,
            ticket=task.ticket,
            code=code,
            receiver=frame.account if frame else None,
            target=frame.target if frame else None,
            record_ref=frame.record_ref if frame else None,
            call_state=frame.call_state if frame else None,
            call_media=frame.call_media if frame else None,
            truncated=frame.truncated if frame else False,
            candidates=[Candidate(name=n, number=v) for n, v in frame.candidates]
            if frame and code == "matching_names"
            else [],
        )

    def stop(code):
        return proof("unresolved" if crossed else code)

    seen = set()
    try:
        for _ in range(12):
            f = surface.observe(task)
            if f.page == "human":
                return stop("personal_check")
            if f.page == "unavailable":
                return stop("no_control")
            if f.account != task.receiver:
                return stop("scope_changed")
            if task.capability_id in SEARCH:
                if f.page == "results":
                    return (
                        proof("matching_names", f)
                        if f.target == task.target
                        else stop("scope_changed")
                    )
                if f.page == "query_ready" and f.target != task.target:
                    return stop("scope_changed")
                command = {
                    "home": "open_lookup",
                    "search": "enter_target",
                    "query_ready": "search_exact",
                }.get(f.page)
                if not command or f.page in seen:
                    return stop("no_control")
                seen.add(f.page)
                if not await permit(False) or not surface.operate(task, f, command):
                    return stop("scope_changed")
                await asyncio.sleep(0.1)
                continue
            if f.page != "call_record":
                return stop("no_control")
            if f.target != task.target:
                return stop("scope_changed")
            if not f.record_ref or not f.call_state or not f.call_media:
                return stop("no_control")
            if task.capability_id == CALL_INSPECT:
                return (
                    proof("live_call", f)
                    if eligible_call_page(CALL_INSPECT, f.call_state)
                    else stop("no_control")
                )
            if (
                not task.call_session
                or task.call_session != f.record_ref
                or task.call_media != f.call_media
            ):
                return stop("scope_changed")
            wanted, code = {
                ANSWER: ("connected", "call_answered"),
                DECLINE: ("declined", "call_declined"),
                HANG: ("ended", "call_ended"),
            }[task.capability_id]
            if crossed:
                if f.call_state == wanted:
                    return proof(code, f)
                if not eligible_call_page(task.capability_id, f.call_state):
                    return stop("unresolved")
                await asyncio.sleep(0.1)
                continue
            if not eligible_call_page(task.capability_id, f.call_state):
                return stop("scope_changed")
            if not await permit(True):
                return stop("scope_changed")
            crossed = True
            if not surface.operate(task, f, "commit"):
                return stop("unresolved")
            await asyncio.sleep(0.1)
    except (ValueError, KeyError, OSError, TimeoutError, httpx.HTTPError):
        return stop("no_control")
    return stop("no_control")


def validate_extension(action, screens):
    """Reject profiles that could give a read-only search an outward button or share call controls."""
    if action == OPEN_MINIAPP:
        # The only outward control lives on a uniquely identified native entry.
        # A search result click or an embedded webview can never be a receipt.
        allowed = {
            "home": {"open_lookup"},
            "search": {"enter_target"},
            "query_ready": {"search_exact"},
            "ready": {"commit"},
            "evidence": set(),
        }
        if not {"ready", "evidence"} <= {s.page for s in screens}:
            raise ValueError("打开小程序必须分别核实入口和打开后的页面")
        for s in screens:
            if (
                s.page not in allowed
                or set(s.controls) != allowed[s.page]
                or s.answer_needed
                or (s.page in {"ready", "evidence", "query_ready"} and not s.target)
                or (s.page == "evidence" and s.code != "miniapp_opened")
                or (s.page == "ready" and s.target == s.controls["commit"])
                or any(t is not s and t.marker == s.marker for t in screens)
            ):
                raise ValueError("小程序仅支持精确查找、确认打开和独立回读")
    elif action in SEARCH:
        allowed = {
            "home": {"open_lookup"},
            "search": {"enter_target"},
            "query_ready": {"search_exact"},
            "results": set(),
        }
        if not any(s.page == "results" for s in screens):
            raise ValueError("名称搜索必须有独立结果页")
        for s in screens:
            if s.page == "query_ready" and not s.target:
                raise ValueError("检索前必须独立回读当前查询词")
            if s.page not in allowed or not set(s.controls) <= allowed[s.page]:
                raise ValueError("名称搜索只可查找，不能选择候选或提交")
    elif action in CALL_WORK:
        accepted = {ANSWER: "connected", DECLINE: "declined", HANG: "ended"}.get(action)
        if not any(eligible_call_page(action, s.call_state) for s in screens) or (
            accepted and not any(s.call_state == accepted for s in screens)
        ):
            raise ValueError("缺少当前会话或操作后的可区分状态")
        for s in screens:
            if s.page != "call_record" or (
                s.controls
                and (
                    action == CALL_INSPECT
                    or not eligible_call_page(action, s.call_state)
                    or set(s.controls) != {"commit"}
                )
            ):
                raise ValueError("通话只允许在适当状态执行本动作")
    elif any(s.page in {"results", "call_record"} for s in screens):
        raise ValueError("专用屏幕不能为其他动作提供证据")
