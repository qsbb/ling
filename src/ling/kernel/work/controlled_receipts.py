"""Local settlement for a provider that can independently attest a specific write.

MCP itself has no such readback. Only a trusted adapter which verifies a committed,
uniquely keyed write against the provider's own ledger can supply this evidence.
Never construct it from model output, a tools/call response or an HTTP request.
"""

import json
from dataclasses import dataclass

from ling.config import Settings
from ling.domains.memory.service import remember_completed_activity
from ling.domains.work.observations import record_tool_result
from ling.domains.work.service import current, digest
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkRow, utcnow
from ling.kernel import mcp_execution
from ling.kernel.work import boundaries, calls, remote_tools
from ling.settings.service import published_dialogue_policy


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedMcpWrite:
    server_id: str
    endpoint: str
    tool: str
    operation_id: str
    arguments: dict
    receipt_id: str


async def settle_mcp_write(
    settings: Settings, *, work_id: str, attempt_id: str, receipt: VerifiedMcpWrite | None,
) -> bool:
    """Accept one matching receipt. Neither look up nor execute a remote tool here."""
    if not isinstance(receipt, VerifiedMcpWrite) or not all(
        isinstance(key, str) and key.strip() and len(key) <= 128
        for key in (receipt.operation_id, receipt.receipt_id)
    ):
        return False
    async with session_scope() as db:
        # Serialize with ordinary dispatch, withdrawal and the expiry sweep.
        work = await db.get(WorkRow, work_id, with_for_update=True)
        if not work or work.actor_id != settings.actor_id:
            return False
        call = await db.get(WorkAttempt, attempt_id)
        if not call or call.work_id != work.id or call.runner != "tool":
            return False
        pending = call.state == "active" and calls.attached(work, call)
        unknown = (
            call.state == "unknown" and work.state == "ready"
            and work.revision == call.revision and work.epoch == call.epoch
            and work.progress.get("observation") == {"tool_attempt": call.id}
            and call.receipt.get("outcome") == "unknown"
        )
        if not (pending or unknown):
            return False
        package = call.package
        if (
            package.get("sent") is not True or package.get("domain") or package.get("superseded")
            or not package.get("effect") or not package.get("permit")
            or boundaries.permit(settings, work) != package["permit"]
            or package.get("approved") != remote_tools.signature(call)
            or package["args"].get("operation_id") != receipt.operation_id
            or digest(package["args"]) != digest(receipt.arguments)
            or package["effect"] != digest(["mcp", package["tool"], package["args"]])
            or not (await published_dialogue_policy(db)).tools_enabled
            or not await current(db, work)
        ):
            return False

        # A lease authorizes dispatch. Its expiry does not undo a committed
        # external effect. Rebind the source, policy, principal and exact grant.
        offer = await remote_tools.binding(db, work, call, settings)
        if not offer or not offer.server:
            return False
        try:
            server, grant, _ = mcp_execution.current_grant(settings, offer.server)
        except (OSError, ValueError):
            return False
        if (
            server.id != receipt.server_id or server.endpoint != receipt.endpoint
            or grant.name != receipt.tool or not grant.requires_confirmation
        ):
            return False

        now = utcnow()
        result = {
            "data": json.dumps({"operation_id": receipt.operation_id, "receipt_id": receipt.receipt_id}),
            "untrusted": True, "truncated": False, "observed_at": now.isoformat(),
        }
        if pending:
            await calls.settle(db, work, call, now, "succeeded", result)
        else:
            # Preserve the unknown event and the worker's scheduling decision.
            # Its observation already points to this attempt.
            activity = await record_tool_result(db, work, call, now, "succeeded", result)
            if activity:
                await remember_completed_activity(db, actor_id=work.actor_id, activity_id=activity)
        return True
