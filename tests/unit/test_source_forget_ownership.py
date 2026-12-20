"""Shared ORM imports are legitimate for reads. Mutations belong to the owner."""

import ast
from pathlib import Path

import pytest

LING = Path(__file__).resolve().parents[2] / "src" / "ling"
OWNERS = {
    "conversation": {"Message", "WindowContext", "PromptSnapshot", "HandoffCapsuleRow"},
    "relationship": {"RelationshipEvent", "RelationshipPreference"},
    "awareness": {"AwarenessItemRow"},
    "intent": {"IntentRow"},
    "proactive": {"ProactiveOpportunity"},
}


def _writes(source):
    """Identify direct SQLAlchemy Core writes, including named imports with aliases."""
    tree = ast.parse(source)
    aliases = {
        item.asname: item.name
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        for item in node.names if item.asname
    }

    def name(expr):
        if isinstance(expr, ast.Attribute):
            return expr.attr
        if isinstance(expr, ast.Name):
            return aliases.get(expr.id, expr.id)
        return None

    writes = {
        name(call.args[0])
        for call in ast.walk(tree) if isinstance(call, ast.Call) and call.args
        and name(call.func) in {"insert", "update", "delete"}
    }

    if any(
        isinstance(node, ast.Attribute) and node.attr == "memory_hidden_at" and isinstance(node.ctx, ast.Store)
        for node in ast.walk(tree)
    ):
        writes.add("Message")
    return writes


def test_only_the_owner_issues_core_writes_for_each_withdrawal():
    for owner, allowed in OWNERS.items():
        module = LING / "domains" / owner / "source_forget.py"
        assert _writes(module.read_text(encoding="utf-8")) == allowed, owner
    memory = LING / "domains/memory/forget_source.py"
    assert _writes(memory.read_text(encoding="utf-8")).isdisjoint(set.union(*OWNERS.values()))
    coordinator = LING / "kernel/forget_source.py"
    assert not _writes(coordinator.read_text(encoding="utf-8"))


@pytest.mark.parametrize("statement", [
    "delete(RelationshipPreference)",
    "from ling.infra.models import RelationshipPreference as Row\nupdate(Row)",
    "from sqlalchemy import insert as add\nadd(models.RelationshipPreference)",
])
def test_guard_distinguishes_owner_writes_from_joins_and_comments(statement):
    read = "select(RelationshipPreference.id)  # update(Message)\n"
    assert not _writes(read)
    assert _writes(read + statement) == {"RelationshipPreference"}
    assert _writes("command.memory_hidden_at = now") == {"Message"}
