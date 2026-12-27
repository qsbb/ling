"""Shared ORM imports are legitimate for reads. Mutations belong to the owner."""

import ast
import re
from pathlib import Path

import pytest

from ling.infra import models

LING = Path(__file__).resolve().parents[2] / "src" / "ling"
OWNERS = {
    "conversation": {"Message", "WindowContext", "PromptSnapshot", "HandoffCapsuleRow"},
    "relationship": {"RelationshipEvent", "RelationshipPreference"},
    "awareness": {"AwarenessItemRow"},
    "intent": {"IntentRow"},
    "proactive": {"ProactiveOpportunity"},
}


# Only an executed, literal single statement with a leading DML verb is
# classified. Do not treat a SQL example in a comment, log, or SELECT as DML.
_TABLE_MODELS = {m.local_table.name: m.class_.__name__ for m in models.Base.registry.mappers}
_IDENT = r'(?:"[^"]+"|[a-z_]\w*)'
# PostgreSQL comments separate tokens even without spaces. Finish each block
# at its own delimiter so a later comment in a SELECT cannot swallow the SELECT.
_GAP = r"(?:\s|--[^\n]*(?:\n|\Z)|(?>/\*.*?\*/))"
_LITERAL_WRITE = re.compile(
    rf"\A{_GAP}*(?:DELETE{_GAP}+FROM|INSERT{_GAP}+INTO|UPDATE|MERGE{_GAP}+INTO|"
    rf"TRUNCATE(?:{_GAP}+TABLE)?){_GAP}+(?:ONLY{_GAP}+)?"
    rf"(?:{_IDENT}{_GAP}*\.{_GAP}*)?(?P<table>{_IDENT})",
    re.IGNORECASE | re.DOTALL,
)


class _WriteScan(ast.NodeVisitor):
    """Resolve lexical names and simple ORM row provenance on the withdrawal paths.

    An arbitrary field name, dynamic SQL or a dynamic factory is not evidence of
    which model will be changed. This is a source check, not SQL auditing.
    """

    def __init__(self):
        self.bindings = {name: name for name in set.union(*OWNERS.values())}
        self.bindings.update({name: name for name in ("insert", "update", "delete", "select", "models", "aliased", "list", "sa", "text")})
        self.models = set.union(*OWNERS.values())
        self.writes = set()
        self.sql = {}

    def visit_Import(self, node):
        for alias in node.names:
            self.bindings[alias.asname or alias.name.split(".")[0]] = alias.name.split(".")[-1]

    def visit_ImportFrom(self, node):
        for alias in node.names:
            self.bindings[alias.asname or alias.name] = alias.name
            if node.module == "ling.infra.models":
                self.models.add(alias.name)

    def visit_FunctionDef(self, node):
        outer, sql = self.bindings, self.sql
        self.bindings, self.sql = outer.copy(), sql.copy()
        args = node.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
            if arg:
                self.bindings[arg.arg] = self._annotation(arg.annotation)
                self.sql.pop(arg.arg, None)
        for statement in node.body:
            self.visit(statement)
        self.bindings, self.sql = outer, sql

    visit_AsyncFunctionDef = visit_FunctionDef

    def _annotation(self, expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            expr = ast.parse(expr.value, mode="eval").body
        if isinstance(expr, ast.Subscript):
            return self._annotation(expr.slice)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
            return self._annotation(expr.left) or self._annotation(expr.right)
        return self._name(expr)

    def _name(self, expr):
        if isinstance(expr, ast.Name):
            return self.bindings.get(expr.id)
        if isinstance(expr, ast.Attribute):
            if expr.attr == "__table__":
                return self._name(expr.value)
            namespace = self._name(expr.value)
            if namespace == "models":
                self.models.add(expr.attr)
                return expr.attr
            if namespace in {"sa", "sqlalchemy"}:
                return expr.attr
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant):
            return self._name(expr.value)
        if isinstance(expr, ast.Await):
            return self._name(expr.value)
        if isinstance(expr, ast.IfExp):
            return self._name(expr.body) or self._name(expr.orelse)
        if isinstance(expr, ast.Call):
            name = self._name(expr.func)
            if name in self.models:
                return name
            if isinstance(expr.func, ast.Attribute):
                name = expr.func.attr
                if name in {"join", "where", "filter", "limit", "order_by", "with_for_update",
                            "all", "one_or_none", "first", "scalar_one", "scalar_one_or_none"}:
                    return self._name(expr.func.value)
                if name in {"scalar", "scalars"} and not expr.args:
                    return self._name(expr.func.value)
            if name in {"get", "get_one", "select", "scalar", "scalars", "execute", "aliased", "list"} and expr.args:
                return self._name(expr.args[0])
        return None

    def _literal_sql(self, expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name):
            return self.sql.get(expr.id)
        if isinstance(expr, ast.Call):
            if self._name(expr.func) == "text" and expr.args:
                return self._literal_sql(expr.args[0])
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "bindparams":
                return self._literal_sql(expr.func.value)
        return None

    def visit_Assign(self, node):
        self.generic_visit(node)
        value = self._name(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.bindings[target.id] = value
                self.sql[target.id] = self._literal_sql(node.value)

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            self.bindings[node.target.id] = self._name(node.value) or self._annotation(node.annotation)
            self.sql[node.target.id] = self._literal_sql(node.value)

    def visit_For(self, node):
        if isinstance(node.target, ast.Name):
            self.bindings[node.target.id] = self._name(node.iter)
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_Attribute(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            model = self._name(node.value)
            if model in self.models:
                self.writes.add(model)
            elif node.attr == "memory_hidden_at":
                self.writes.add("Message")
        self.generic_visit(node)

    def visit_Call(self, node):
        method = self._name(node.func)
        if isinstance(node.func, ast.Name) and node.func.id in {"setattr", "delattr"} and node.args:
            target = self._name(node.args[0])
            if target in self.models:
                self.writes.add(target)
        if method in {"insert", "update", "delete"} and node.args:
            self.writes.add(self._name(node.args[0]) or "<unknown target>")
        if isinstance(node.func, ast.Attribute):
            if node.func.attr in {"execute", "exec_driver_sql", "executemany", "scalar", "scalars"} and node.args:
                match = _LITERAL_WRITE.match(self._literal_sql(node.args[0]) or "")
                if match:
                    table = match["table"].strip('"').lower()
                    self.writes.add(_TABLE_MODELS.get(table, f"<table {table}>"))
            target = self._name(node.func.value)
            if target in self.models and node.func.attr in {"insert", "update", "delete"}:
                self.writes.add(target)
            if node.func.attr == "add_all" and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
                for item in node.args[0].elts:
                    if (model := self._name(item)) in self.models:
                        self.writes.add(model)
            if node.func.attr in {"add", "delete", "merge"} and node.args:
                model = self._name(node.args[0])
                if model in self.models:
                    self.writes.add(model)
        self.generic_visit(node)


def _writes(source):
    scan = _WriteScan()
    scan.visit(ast.parse(source))
    return scan.writes


def test_only_the_owner_issues_core_writes_for_each_withdrawal():
    _check_ownership(LING)


def _check_ownership(root):
    for owner, allowed in OWNERS.items():
        module = root / "domains" / owner / "source_forget.py"
        assert _writes(module.read_text(encoding="utf-8")) == allowed, owner
    memory = root / "domains/memory/forget_source.py"
    memory_writes = _writes(memory.read_text(encoding="utf-8"))
    assert memory_writes.isdisjoint(set.union(*OWNERS.values()))
    assert memory_writes == {
        "EntityRow", "MemoryEmbeddingRow", "MemoryEntityRow", "MemoryEpisode",
        "MemoryGistBatch", "MemoryImportAlias", "MemoryImportForgetMarker",
        "MemoryRetrievalLog", "MemoryRow", "MemorySourceForgetMarker", "OutboxEvent",
        "SharedArrangement",
    }
    coordinator = root / "kernel/forget_source.py"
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


@pytest.mark.parametrize(("statement", "model"), [
    ("table = Letter.__table__\ntable.update()", "Message"),
    ("item = await session.get(Event, ident)\nsetattr(item, 'note', None)", "RelationshipEvent"),
    ("entries = (await session.execute(select(Event))).scalars().all()\nentries[0].note = None", "RelationshipEvent"),
    ("alias = Letter\nchange(alias)", "Message"),
    ("mutate = sa.delete\nrow = models.IntentRow\nmutate(row)", "IntentRow"),
    ("row = await session.get(Event, ident)\ncopy = row\ncopy.note = None", "RelationshipEvent"),
    ("event: Event | None = lookup()\nif event:\n    event.note = None", "RelationshipEvent"),
    ("def redact(item: 'Event'):\n    item.note = None", "RelationshipEvent"),
    ("evt = Event()\nevt.note = None", "RelationshipEvent"),
    ("q = select(Event).join(Letter).where(Letter.id == mid)\n"
     "row = await session.scalar(q)\nrow.note = None", "RelationshipEvent"),
    ("for row in await session.scalars(select(Event)):\n    row.note = None", "RelationshipEvent"),
    ("row = await session.get(Letter, mid)\nawait session.delete(row)", "Message"),
    ("item = models.IntentRow()\nsession.add(item)", "IntentRow"),
])
def test_guard_tracks_local_targets_and_instance_writes(statement, model):
    assert _writes(_IMPORTS + statement) == {model}


_IMPORTS = (
    "import sqlalchemy as sa\n"
    "from sqlalchemy import update as change, select\n"
    "from ling.infra import models\n"
    "from ling.infra.models import Message as Letter, RelationshipEvent as Event\n"
)


def test_read_only_joins_unrelated_fields_and_shadowed_aliases_do_not_claim_a_write():
    assert not _writes(_IMPORTS + """
alias = Letter
def examine():
    row = session.scalar(select(Event).join(Letter))
    return row.note
def elsewhere(alias, row):
    alias.note = row.note = None
    cache.update(row)
    secret = session.scalar(select(Event.id))
    secret.note = None
entry = session.get(Event, ident)
entry = unrelated()
entry.note = None
text = "update(Letter)"
# change(Event)
""")


def test_guard_detects_both_owners_in_a_batch():
    assert _writes(_IMPORTS + "session.add_all([Letter(), Event()])") == {"Message", "RelationshipEvent"}


def test_sibling_bindings_are_local():
    assert _writes(_IMPORTS + """
def first():
    target = Event
    change(target)
def second():
    target = Letter
    change(target)
""") == {"Message", "RelationshipEvent"}


@pytest.mark.parametrize("statement", [
    '''await db.execute(text("DELETE FROM relationship_preferences WHERE id=:id"))''',
    '''await db.exec_driver_sql(' /* cleanup */ UPDATE "public"."relationship_preferences" SET value=NULL')''',
    '''from sqlalchemy import text as sql
query = 'insert INTO relationship_preferences (value) VALUES (:value)'
statement = sql(query)
await db.execute(statement)''',
])
def test_literal_sql_identifies_the_owner_of_the_executed_statement(statement):
    assert _writes(statement) == {"RelationshipPreference"}


def test_sql_examples_reads_and_unknown_targets_do_not_imply_a_known_model():
    assert not _writes("""
unused = text("DELETE FROM relationship_preferences")
await db.execute(text("SELECT 'UPDATE messages SET text=NULL'"))
await db.execute(text("-- DELETE FROM messages\\nSELECT id FROM relationship_preferences"))
await db.execute(text(f"DELETE FROM {table}"))
""")


@pytest.mark.parametrize("statement", [
    'row = await db.get_one(RelationshipPreference, key)\nrow.text = value',
    'row = await db.get_one(RelationshipPreference, key)\nawait db.delete(row)',
    'await db.execute(text("UPDATE /* owner */ relationship_preferences SET text=:v"))',
    'await db.execute(text("UPDATE relationship_preferences SET text=:v").bindparams(v="new"))',
    'statement = text(\'DELETE/**/FROM -- why\\n ONLY "public" /* table */ . relationship_preferences\')\n'
    'await db.execute(statement.bindparams())',
])
def test_relationship_writes_still_belong_only_to_the_owner(statement, tmp_path):
    assert _writes(statement) == {"RelationshipPreference"}
    owner = Path("domains/relationship/source_forget.py")
    memory = Path("domains/memory/forget_source.py")
    coordinator = Path("kernel/forget_source.py")
    for path in [*(Path("domains", name, "source_forget.py") for name in OWNERS), memory, coordinator]:
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_bytes((LING / path).read_bytes())

    for path in (owner, memory, coordinator):
        source = (LING / path).read_text(encoding="utf-8")
        (tmp_path / path).write_text(source + "\n" + statement, encoding="utf-8")
        if path == owner:
            _check_ownership(tmp_path)
        else:
            with pytest.raises(AssertionError):
                _check_ownership(tmp_path)
        (tmp_path / path).write_text(source, encoding="utf-8")


def test_get_one_reads_and_bound_selects_are_not_writes():
    assert not _writes("""
row = await db.get_one(RelationshipPreference, key)
value = row.text
query = text("/* note */ SELECT '/* sample */ UPDATE relationship_preferences' WHERE id=:key")
await db.execute(query.bindparams(key="DELETE FROM relationship_preferences"))
""")
