"""Versioned QQ operation catalogue. Transport names are never arguments.

The raw installation lock is exhaustive, not an assertion of runtime success.
Model projection is driven by exact grants, audience, bound instance and surface.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any

from ling.capabilities import qq_contacts, qq_expressions, qq_qzone, qq_snowluma
from ling.capabilities.qq_params import (
    ALIASES,
    GLOBAL,
    GROUP_ADMIN,
    NON_BUSINESS,
    OWNER,
    REQUESTS,
    VERSIONS,
    plan_schema,
    wire,
)
from ling.capabilities.tools import ToolRisk, ToolSpec

_GROUP_REACTIONS = {"set_msg_emoji_like", "get_emoji_likes", *qq_expressions.REACTIONS}


@lru_cache(maxsize=1)
def lock() -> dict[str, Any]:
    return json.loads(
        files("ling.capabilities").joinpath("qq_napcat_contracts.json").read_text(encoding="utf8")
    )


def field_types(action: str, version: str | None = None) -> dict[str, Any]:
    if version == qq_snowluma.VERSION:
        return qq_snowluma.field_types(action)
    info = lock()["actions"][action]
    version = version or next(v for v in reversed(VERSIONS) if v in info["versions"])
    return lock()["schemas"][info["versions"][version][0]]


def semantic_id(name: str) -> str:
    if name.startswith(("qq_membership_", "qq_contacts_")):
        return name.replace("_", ".", 2)
    return name.replace("_", ".", 1)


async def observe_version(
    connector: Any, *, refresh: bool = False, stable_instance: str | None = None
) -> str | None:
    """Observe only the configured endpoint. Never infer a vendor fork from a version prefix."""
    from time import monotonic

    from connectors.onebot.business import invoke

    from ling.ports.channel import ChannelError

    if (
        not refresh
        and getattr(connector, "_qq_version_stable", None) == stable_instance
        and getattr(connector, "_qq_version_until", 0) > monotonic()
    ):
        return getattr(connector, "_qq_observed_version", None)
    try:
        data = await invoke(connector, "get_version_info", {})
    except ChannelError:
        data = None
    v = qq_snowluma.recognize(data)
    if (
        v is None
        and isinstance(data, dict)
        and data.get("app_name") == "NapCat.Onebot"
        and data.get("protocol_version") == "v11"
    ):
        ver = str(data.get("app_version", "")).removeprefix("v")
        if ver in {"4.18.41", "4.18.41-local"}:
            # The local manifest has this native app_version; the runtime string cannot
            # establish that its two fork-only methods exist. Use only common contracts.
            from connectors.onebot.verify_qq_contracts import verified_installation

            v = (
                "4.18.41-local"
                if verified_installation(connector, stable_instance, "4.18.41-local")
                else "4.18.41-unattested"
            )
        elif ver in VERSIONS:
            v = ver
    connector._qq_version_stable = stable_instance
    connector._qq_observed_version = v
    connector._qq_version_until = monotonic() + 30
    return v


def common_contract(action: str) -> bool:
    versions = lock()["actions"].get(action, {}).get("versions", {})
    return set(versions) == set(VERSIONS) and len({tuple(x) for x in versions.values()}) == 1


def group_only(action: str | None, version: str | None) -> bool:
    # The presence of a message API does not establish private reaction support.
    return action in _GROUP_REACTIONS or (
        version == qq_snowluma.VERSION and action in qq_snowluma.GROUP_ONLY
    )


def reaction_write_enabled(connector: Any, window: Any) -> bool:
    describe = getattr(connector, "capabilities", None)
    return callable(describe) and describe().supports_emoji_like_in(
        is_group=window.visibility == "group_scope"
    )


def version_allowed(row: dict[str, Any], version: str | None, window: Any) -> bool:
    action = row["action"]
    if group_only(action, version) and window.visibility != "group_scope":
        return False
    return version in row["versions"] or (
        version == "4.18.41-unattested" and common_contract(action)
    )


def onebot_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    exclusive = {
        action: {"kind": kind, "label": label, "criterion": evidence, "versions": {}}
        for action, (kind, label, evidence) in qq_snowluma.EXCLUSIVE.items()
    }
    for action, data in (lock()["actions"] | exclusive).items():
        kind = data["kind"]
        exposed = kind not in NON_BUSINESS and not data.get("upstream_stub")
        name = (
            wire(action)
            if kind not in NON_BUSINESS
            else "qq_service_" + action.lstrip("._").lower()
        )
        if action in {"set_doubt_friends_add_request", "check_url_safely", "_get_model_show"}:
            exposed = False  # native decision is ignored, or the read returns a constant
        row = dict(
            channel="onebot",
            capability_id=semantic_id(name),
            tool_id=name,
            grant_key=name,
            action=action,
            label=data["label"],
            category=kind,
            versions=list(data["versions"]),
            evidence=data["criterion"],
            model_callable=exposed,
            requires_confirmation=kind in "DPBA"
            or action
            in {
                "_mark_all_as_read",
                "set_group_card",
                "send_qzone_msg",
                "upload_file_stream",
                "receive_online_file",
                "download_fileset",
                "download_file",
            },
            effect=(
                "read_only"
                if kind in "RF"
                else "destructive"
                if kind in "DB"
                else "external_write"
                if kind in "PAW"
                else "service_only"
            ),
            route=(
                "upstream_empty_handler"
                if data.get("upstream_stub")
                else "service_only"
                if kind in NON_BUSINESS
                else "upstream_ignores_decision"
                if action == "set_doubt_friends_add_request"
                else "upstream_constant_result"
                if action in {"check_url_safely", "_get_model_show"}
                else "snowluma"
                if action in exclusive
                else "napcat"
            ),
            upstream_static=True,
            live_verified=False,
        )
        if action in {"upload_file_stream", "download_fileset", "download_file"}:
            row["effect"] = "stages_resource"
        row.update(
            contract_version="qq-native/1",
            input_signatures={v: sig[0] for v, sig in data["versions"].items()},
            output_signatures={v: sig[1] for v, sig in data["versions"].items()},
            allowed_role="owner"
            if action in OWNER
            else "administrator_or_owner"
            if action in GROUP_ADMIN
            else "account_member",
            retry="fresh_read_only"
            if row["effect"] == "read_only"
            else "never_repeat_without_evidence",
            test_id="onebot:" + action,
        )
        if action == "set_doubt_friends_add_request":
            # NapCat ignores approve=false. Only the reviewed SL variant can
            # consume an SL-specific, one-use request from its own inbox.
            sl_id = qq_contacts.REVIEW_DOUBT
            signatures = {qq_snowluma.VERSION: "snowluma-2.4.2:" + action}
            rows.append(
                {
                    **row,
                    "versions": [qq_snowluma.VERSION],
                    "model_callable": True,
                    "route": "snowluma_variant",
                    "grant_key": sl_id,
                    "tool_id": sl_id,
                    "capability_id": semantic_id(sl_id),
                    "input_signatures": signatures,
                    "output_signatures": signatures,
                    "evidence": "仅处理原平台仍在等待的同一申请",
                }
            )
        elif action in qq_snowluma.ACTIONS:
            row["versions"].append(qq_snowluma.VERSION)
            row["input_signatures"][qq_snowluma.VERSION] = "snowluma-2.4.2:" + action
            row["output_signatures"][qq_snowluma.VERSION] = "snowluma-2.4.2:" + action
        rows.append(row)
    by_action = {r["action"]: r for r in rows}
    # An invitation and a membership review require separate roles and event types.
    for name, label, action in [
        (qq_contacts.LIKERS, "互动.查看给本账号点资料赞的人，可单独授权回赞", "get_profile_like"),
        ("qq_membership_review_applicant", "群请求.审核入群申请", "set_group_add_request"),
        (
            "qq_messages_send_attachment",
            "发送指定类型的原件/QQ 表情/可分享名片到授权会话",
            "send_msg",
        ),
        ("qq_messages_reply", "向当前会话引用原消息回复；禁止换目标", "send_msg"),
        ("qq_membership_dissolve", "群管理.解散群", "set_group_leave"),
    ]:
        entry = by_action[action]
        if name == "qq_membership_dissolve":
            # SL only implements leave. Its handler does not accept is_dismiss.
            entry = {
                **entry,
                "versions": [v for v in entry["versions"] if v != qq_snowluma.VERSION],
                **{
                    key: {v: sig for v, sig in entry[key].items() if v != qq_snowluma.VERSION}
                    for key in ("input_signatures", "output_signatures")
                },
            }
        rows.append(
            {
                **entry,
                "label": label,
                "grant_key": name,
                "tool_id": name,
                "capability_id": semantic_id(name),
                "route": "napcat_variant",
            }
        )
    rows.append(
        dict(
            channel="onebot",
            capability_id="qq.membership.apply",
            tool_id="qq_membership_apply",
            grant_key="qq_membership_apply",
            action=None,
            label="群请求.按群号主动申请",
            category="P",
            versions=[],
            evidence="已提交待审核与已经入群分别核证",
            model_callable=True,
            requires_confirmation=True,
            effect="external_write",
            route="client_or_handoff",
            upstream_static=False,
            live_verified=False,
        )
    )
    rows.append(
        dict(
            channel="onebot",
            capability_id="qq.messages.current_objects",
            tool_id="qq_messages_current_objects",
            grant_key="qq_messages_current_objects",
            action=None,
            label="在当前会话查看有原生凭据的消息/可撤回项及附件句柄",
            category="R",
            versions=[],
            evidence="原收发映射与当前受众",
            model_callable=True,
            requires_confirmation=False,
            effect="read_only",
            route="current_objects",
            upstream_static=False,
            live_verified=False,
        )
    )
    rows.append(
        dict(
            channel="onebot",
            capability_id="qq.resources.list_published",
            tool_id="qq_resources_list_published",
            grant_key="qq_resources_list_published",
            action=None,
            label="查看属主明确发布给本账号/会话/目标的只读共享文件夹",
            category="R",
            versions=[],
            evidence="原生宿主签发与文件树哈希",
            model_callable=True,
            requires_confirmation=False,
            effect="read_only",
            route="native_publisher",
            upstream_static=False,
            live_verified=False,
        )
    )
    from connectors.sdk import qq_contract
    from connectors.sdk.qq_contract import READ_ACTIONS

    for cid, (label, schema) in getattr(
        qq_contract, "ALL_CLIENT_ACTIONS", qq_contract.CLIENT_ACTIONS
    ).items():
        name = cid.replace(".", "_")
        read = cid in READ_ACTIONS
        rows.append(
            dict(
                channel="onebot",
                capability_id=cid,
                tool_id=name,
                grant_key=name,
                action=None,
                label=label,
                category="R" if read else "P",
                versions=[],
                evidence="已授权客户端原生状态",
                model_callable=True,
                requires_confirmation=not read,
                effect="read_only" if read else "external_write",
                route="client",
                upstream_static=False,
                live_verified=False,
                input_schema=schema,
            )
        )
    for row in rows:
        row["audience"] = "account_private" if _private_only(row) else "bound_window_and_object"
        if restricted := [v for v in row["versions"] if group_only(row["action"], v)]:
            row["group_only_versions"] = restricted
        if row["tool_id"] == "qq_membership_dissolve":
            row["allowed_role"] = "owner"
    return rows


def capability_catalog() -> list[dict[str, Any]]:
    from ling.capabilities import qq_official

    return [*onebot_rows(), *qq_official.catalog()]


def row_for(capability: str) -> dict[str, Any] | None:
    # Keep audit aliases as separate rows, dispatch via the canonical action only.
    return next(
        (
            row
            for row in onebot_rows()
            if row["tool_id"] == capability
            and row["action"] not in ALIASES
            and row["model_callable"]
        ),
        None,
    )


def _private_only(row: dict[str, Any]) -> bool:
    from connectors.sdk.qq_contract import PRIVATE_CLIENT

    return (
        row.get("capability_id") in PRIVATE_CLIENT
        or row["action"] in GLOBAL
        or row["action"] in qq_qzone.ACTIONS
        or row["tool_id"] in {*REQUESTS, "qq_membership_apply", "qq_resources_list_published"}
        or row["action"]
        in {
            "forward_friend_single_msg",
            "forward_group_single_msg",
            "send_online_file",
            "send_online_folder",
            "get_friend_msg_history",
            "get_private_file_url",
            "upload_private_file",
            "mark_private_msg_as_read",
            "friend_poke",
        }
    )


def window_scope_allowed(row: dict[str, Any], window: Any) -> bool:
    if window is None:
        return False
    if getattr(window, "archived", True) or getattr(window, "contact_unavailable", False):
        return False
    vis = getattr(window, "visibility", "")
    return vis == "subject_private" or (vis == "group_scope" and not _private_only(row))


def capability_specs(
    *,
    channel: str,
    grants: frozenset[str],
    window: Any = None,
    connector: Any = None,
    client_grants: frozenset[str] = frozenset(),
    group_role: str | None = None,
) -> tuple[ToolSpec, ...]:
    if channel == "qqbot":
        from ling.capabilities import qq_official

        return tuple(
            qq_official.specs(channel=channel, grants=grants, window=window, connector=connector)
        )
    if channel != "onebot" or not grants or connector is None or window is None:
        return ()
    selected = {}
    for row in onebot_rows():
        name, action = row["tool_id"], row["action"]
        if (
            name not in grants
            or action in ALIASES
            or not row["model_callable"]
            or not window_scope_allowed(row, window)
        ):
            continue
        if window.visibility == "group_scope":
            from ling.capabilities.qq_params import GROUP_ADMIN, OWNER

            if action in GROUP_ADMIN and group_role not in {"owner", "admin"}:
                continue
            if (action in OWNER or name == "qq_membership_dissolve") and group_role != "owner":
                continue
        actual_version = getattr(connector, "_qq_observed_version", None)
        if row["route"] == "client" and row["capability_id"] not in client_grants:
            continue
        if action and not version_allowed(row, actual_version, window):
            continue
        if action == "set_msg_emoji_like" and not reaction_write_enabled(connector, window):
            continue
        data = (
            field_types(action, actual_version if actual_version in row["versions"] else None)
            if action
            else {}
        )
        schema = row.get("input_schema") or plan_schema(action or "", data, name)
        risk = (
            ToolRisk.irreversible
            if row["effect"] == "destructive"
            else ToolRisk.external_publish
            if row["requires_confirmation"]
            else ToolRisk.read_only
            if row["effect"] == "read_only"
            else ToolRisk.reversible
        )
        selected[name] = ToolSpec(
            name,
            "1",
            row["label"]
            + "。"
            + row["evidence"]
            + "。引用须来自当前已授权视野。"
            + (
                "此操作会把原消息所在整个会话标为已读。"
                if actual_version == qq_snowluma.VERSION
                and action
                in {"mark_msg_as_read", "mark_group_msg_as_read", "mark_private_msg_as_read"}
                else ""
            ),
            risk,
            row["requires_confirmation"],
            risk not in {ToolRisk.irreversible, ToolRisk.external_publish},
            model_callable=True,
            idempotent=row["effect"] == "read_only",
            input_schema=schema,
            model_result_chars=3500,
        )
    return tuple(selected[k] for k in sorted(selected))


async def execute_capability(
    *,
    connector: Any,
    window: Any,
    receiver: str,
    capability: str,
    args: dict[str, Any],
    operation_id: str,
    subject_id: str,
) -> dict[str, Any]:
    if getattr(window, "channel", "") == "qqbot":
        from ling.capabilities import qq_official

        return await qq_official.execute(
            connector=connector,
            window=window,
            receiver=receiver,
            capability=capability,
            args=args,
            operation_id=operation_id,
            subject_id=subject_id,
        )
    from ling.capabilities.qq_execution import execute_onebot

    return await execute_onebot(
        connector=connector,
        window=window,
        receiver=receiver,
        capability=capability,
        args=args,
        operation_id=operation_id,
        subject_id=subject_id,
    )


async def current_role_for_projection(
    connector: Any, window: Any, grants: frozenset[str]
) -> str | None:
    """Only perform a non-mutating role check if this group has granted a role-sensitive tool."""
    from connectors.onebot.business import invoke

    from ling.capabilities.qq_objects import NUM
    from ling.capabilities.qq_params import GROUP_ADMIN, OWNER
    from ling.infra.platform_window import split_window_ref
    from ling.ports.channel import ChannelError

    if window.visibility != "group_scope" or not grants & (
        {wire(a) for a in GROUP_ADMIN | OWNER} | {"qq_membership_dissolve"}
    ):
        return None
    parts = split_window_ref(window.connector_window_ref or "")
    if not parts or parts[:2] != (connector.instance_id, "group") or not NUM.fullmatch(parts[2]):
        return None
    try:
        receiver = await connector.verified_recovery_receiver()
        if not receiver or receiver != window.platform_account_ref:
            return None
        m = await invoke(
            connector,
            "get_group_member_info",
            {"group_id": parts[2], "user_id": receiver, "no_cache": True},
        )
        return (
            m["role"]
            if isinstance(m, dict)
            and str(m.get("group_id")) == parts[2]
            and str(m.get("user_id")) == receiver
            and m.get("role") in {"owner", "admin", "member"}
            else None
        )
    except ChannelError:
        return None
