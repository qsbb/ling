"""The paired host owns transport leases. Operation decisions belong to settlement."""

import ast
from pathlib import Path


def _ledger_access(source):
    tree = ast.parse(source)
    ledger = {
        "Operation",
        "DeliveryReceiptRow",
        "IdempotencyKey",
        "OutboxEvent",
        "enqueue_activity_receipt",
    }
    return {
        node.name if isinstance(node, ast.alias) else node.attr
        for node in ast.walk(tree)
        if isinstance(node, (ast.alias, ast.Attribute))
        and (node.name if isinstance(node, ast.alias) else node.attr) in ledger
    }


def test_bridge_does_not_own_action_state_receipts_deduplication_or_notifications():
    path = Path(__file__).resolve().parents[2] / "connectors/desktop/qq_bridge.py"
    assert _ledger_access(path.read_text(encoding="utf-8")) == set()


def test_guard_detects_reintroduced_writes_including_local_imports():
    assert _ledger_access('"""Operation"""\n# models.DeliveryReceiptRow') == set()
    assert _ledger_access(
        "async def report(db):\n"
        "    from ling.infra.models import DeliveryReceiptRow as Receipt, IdempotencyKey\n"
        "    db.add(Receipt())\n"
        "    await actions.enqueue_activity_receipt(db, models.Operation())\n"
    ) == {"Operation", "DeliveryReceiptRow", "IdempotencyKey", "enqueue_activity_receipt"}
