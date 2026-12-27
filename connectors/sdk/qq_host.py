"""Run a bounded client action against one verified foreground surface.

A host may register its native accessibility implementation here. The server grants
one final-effect permit; navigation, clicks and generic success text are not receipts.
The same driver interface works for a mobile companion backed by its own native UI.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import Protocol

import httpx

from connectors.sdk.desktop_input import HEADERS, input_slot
from connectors.sdk.qq_contract import (
    ADD,
    APPLY,
    ARGUMENTS,
    CALL_WORK,
    CONTACT,
    GROUP,
    NON_PROOFS,
    OPEN_MINIAPP,
    OUTCOMES,
    POST,
    READ,
    SEARCH,
    SET,
    VIDEO,
    VOICE,
    Assignment,
    CallMedia,
    CallState,
    Heartbeat,
    Proof,
    protected_question,
    target_of,
)

# Local monotonic upper bound on issuing new input; never extend it after a slow poll.
input_deadline: ContextVar[float] = ContextVar("qq_input_deadline", default=0.0)


@dataclass(frozen=True)
class Frame:
    page: str
    account: str | None = None
    target: str | None = None
    code: str | None = None
    value: bool | None = None
    answer_needed: bool = False
    record_ref: str | None = None
    question: str | None = None
    candidates: tuple[tuple[str, str], ...] = ()
    truncated: bool = False
    call_state: CallState | None = None
    call_media: CallMedia | None = None


class Surface(Protocol):
    def capabilities(self) -> Heartbeat: ...
    def observe(self, task: Assignment) -> Frame: ...
    def operate(self, task: Assignment, frame: Frame, command: str) -> bool:
        """Freshly revalidate the same foreground account/target/frame; never global input."""
        ...


# Navigation only. Per-version profiles may map an item ONLY if it has no outward effect.
_GRAPH = {
    "home": "open_lookup",
    "search": "enter_target",
    "query_ready": "search_exact",
    "result": "open_exact",
    "profile": "open_form",
    "settings_home": "open_preference",
}
_LOOKUP = {APPLY, ADD, CONTACT, GROUP, VIDEO, VOICE}
_REQUIRED_TARGET = {"result", "profile", "form", "ready", "evidence"}


async def perform(
    task: Assignment, surface: Surface, permit: Callable[[bool], Awaitable[bool]]
) -> Proof:
    crossed = False

    def receipt(code: str, frame: Frame | None = None) -> Proof:
        return Proof(
            operation_id=task.operation_id,
            ticket=task.ticket,
            code=code,
            receiver=frame.account if frame else None,
            target=frame.target if frame else None,
            value=frame.value if frame else None,
            record_ref=frame.record_ref if frame else None,
            question=frame.question if frame and code == "needs_answer" else None,
        )

    def stop(code: str) -> Proof:
        return receipt("unresolved" if crossed else code)

    try:
        # Revalidate wire input even when used outside the built-in HTTP transport.
        model = ARGUMENTS[task.capability_id][1].model_validate(task.args)
        arguments = model.model_dump(exclude_none=True)
        if target_of(arguments) != task.target:
            return stop("scope_changed")
        if task.mode == "observe_only":
            # Reconciliation intentionally doesn't even navigate: only a matching,
            # operator-visible native receipt/member record can contribute evidence.
            frame = surface.observe(task)
            if frame.page == "human":
                return stop("personal_check")
            if frame.account != task.receiver or frame.target != task.target:
                return stop("scope_changed")
            if frame.page != "evidence" or frame.code not in {
                "group_pending",
                "already_member",
                "member_confirmed",
                "application_rejected",
                "application_expired",
                "application_approved",
            }:
                return stop("no_control")
            return receipt(frame.code, frame)
        if task.capability_id in CALL_WORK | SEARCH:
            from connectors.sdk.qq_extended import drive

            return await drive(task, surface, permit)
        seen = set()
        for _ in range(12):
            frame = surface.observe(task)
            if frame.page == "human":
                return stop("personal_check")
            if frame.page == "unavailable":
                return stop("no_control")
            if frame.account != task.receiver:
                return stop("scope_changed")
            if task.capability_id == OPEN_MINIAPP:
                if frame.page not in {"home", "search", "query_ready", "ready", "evidence"}:
                    return stop("no_control")
                if frame.page == "query_ready" and frame.target != task.target:
                    return stop("scope_changed")
            if frame.page in _REQUIRED_TARGET and frame.target != task.target:
                return stop("scope_changed")
            if frame.question and protected_question(frame.question):
                return stop("personal_check")
            if frame.page == "evidence":
                code = frame.code or ""
                if (
                    code not in OUTCOMES
                    or code in NON_PROOFS
                    or task.capability_id not in OUTCOMES[code].actions
                ):
                    return stop("no_control")
                if (
                    code == "setting_observed"
                    and task.capability_id == SET
                    and frame.value is not arguments["enabled"]
                ):
                    return stop("no_control")  # a read-only page has no edit route
                if task.capability_id == OPEN_MINIAPP:
                    if code != "miniapp_opened":
                        return stop("no_control")
                    if not crossed:
                        return receipt("miniapp_visible", frame)
                if code in POST and not crossed:
                    return stop("no_control")
                return receipt(code, frame)
            if (
                crossed
                and task.capability_id == SET
                and frame.page == "ready"
                and frame.value is arguments["enabled"]
            ):
                return receipt("setting_changed", frame)
            if crossed:  # the page may still be repainting after one commit
                await asyncio.sleep(0.12)
                continue
            if frame in seen:
                return stop("no_control")
            seen.add(frame)
            action = task.capability_id
            if frame.page == "ready":
                if action == GROUP:
                    return receipt("group_found", frame)
                if action == CONTACT:
                    return receipt("contact_found", frame)
                if action in {READ, SET}:
                    if type(frame.value) is not bool:
                        return stop("no_control")
                    if action == READ or frame.value == arguments["enabled"]:
                        return receipt("setting_observed", frame)
                if frame.answer_needed:
                    return receipt(
                        "needs_answer", frame
                    )  # expected answer not accepted on screen yet
                if not await permit(True):
                    return stop("scope_changed")
                # From now on interruption / changed foreground / write timeout is unknown.
                crossed = True
                if not surface.operate(task, frame, "commit"):
                    return stop("unresolved")
                await asyncio.sleep(0.1)
                continue
            command: str | None
            if frame.page == "form":
                if action not in {ADD, APPLY} or not frame.answer_needed:
                    return stop("no_control")
                if not arguments.get("verification_answer"):
                    return receipt("needs_answer", frame)
                command = "enter_answer"
            else:
                command = _GRAPH.get(frame.page)
                if action in {READ, SET}:
                    if frame.page == "home":
                        command = "open_settings"
                    elif frame.page != "settings_home":
                        return stop("no_control")
                if frame.page == "profile" and action not in {ADD, APPLY}:
                    return stop("no_control")
                if frame.page == "settings_home" and action in _LOOKUP:
                    return stop("no_control")
                if not command:
                    return stop("no_control")
            if not await permit(False) or not surface.operate(task, frame, command):
                return stop("scope_changed")
            await asyncio.sleep(0.1)
    except (OSError, RuntimeError, ValueError, KeyError, httpx.HTTPError, TimeoutError):
        return stop("unresolved" if crossed else "no_control")
    return stop("no_control")


class QQCompanion:
    def __init__(self, client: httpx.AsyncClient, surface: Surface):
        self.client, self.surface = client, surface

    async def _post(self, endpoint: str, body: dict) -> dict:
        r = await self.client.post(
            "/v1/desktop/qq/companion/" + endpoint, json=body, timeout=3, headers=HEADERS
        )
        r.raise_for_status()
        return r.json()

    async def tick(self) -> bool:
        heartbeat = self.surface.capabilities()
        sent = monotonic()
        data = await self._post("poll", heartbeat.model_dump())
        if not data.get("task"):
            return False
        task = Assignment.model_validate(data["task"])
        ticket = {"operation_id": task.operation_id, "ticket": task.ticket}
        valid = data.get("valid_seconds")
        if not isinstance(valid, (int, float)) or isinstance(valid, bool) or not 0 < valid <= 60:
            return False
        deadline = sent + min(15.0, valid) - 0.10

        async def permit(cross: bool) -> bool:
            if monotonic() >= deadline:
                return False
            reply = await self._post("cross" if cross else "check", ticket)
            return monotonic() < deadline and reply.get("permitted") is True

        token = input_deadline.set(deadline)
        try:
            with input_slot() as acquired:
                if not acquired:
                    return False
                proof = await perform(task, self.surface, permit)
        finally:
            input_deadline.reset(token)
        return (await self._post("report", proof.model_dump())).get("accepted") is True
