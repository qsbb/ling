"""Plan a strictly forward Alembic chain without importing the candidate on the host."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .git_schema import AFTER, ID, valid_head
from .git_source import GitSource, Refused

# Installed with the independently verified tool. A candidate cannot supply
# its own authorization to import Python modules in the migration process.
PROFILE = Path(__file__).with_name("upgrade-0199.json")
ENERGY_PROFILE = Path(__file__).with_name("upgrade-0198.json")
# Retain independently checked targets, including installations before the topic migration.
MOTIVE_PROFILE = Path(__file__).with_name("upgrade-0197.json")
GROUP_PROFILE = Path(__file__).with_name("upgrade-0196.json")
PREVIOUS_PROFILE = Path(__file__).with_name("upgrade-0187.json")
MERGE_PROFILE = Path(__file__).with_name("upgrade-0186.json")


def reviewed_profiles() -> list[dict[str, Any]]:
    profiles = PROFILE, ENERGY_PROFILE, MOTIVE_PROFILE, GROUP_PROFILE, PREVIOUS_PROFILE, MERGE_PROFILE
    return [json.loads(path.read_bytes()) for path in profiles]


def reviewed_graph(
    source: GitSource, target: str, start: str
) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    entry = source.git("ls-tree", target, "--", "migrations/versions")
    for profile in reviewed_profiles():
        if entry == f"040000 tree {profile['versions']}\tmigrations/versions":
            break
    else:
        return None
    paths = profile.pop("paths")
    if start not in paths:
        return None
    ordered = [{"revision": rev} for rev in paths[start]]
    if not ordered or ordered[-1]["revision"] != profile["head"]:
        raise Refused("schema")
    ordered[0]["previous"] = start
    return ordered, profile


SQL_TYPES = {
    "Text": "text",
    "String": "varchar",
    "Integer": "integer",
    "BigInteger": "bigint",
    "Boolean": "boolean",
    "Float": "double precision",
    "JSON": "json",
    "Date": "date",
    "DateTime": "timestamp",
    "LargeBinary": "bytea",
}


def literal(node: ast.expr) -> str:
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        raise Refused("schema")
    return node.value


def identifier(node: ast.expr) -> str:
    value = literal(node)
    if re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value) is None:
        raise Refused("schema")
    return '"' + value + '"'


def call(node: ast.expr, namespace: str) -> str:
    if (
        not isinstance(node, ast.Call)
        or not isinstance(node.func, ast.Attribute)
        or not isinstance(node.func.value, ast.Name)
        or node.func.value.id != namespace
    ):
        raise Refused("schema")
    return node.func.attr


def _flags(expr: ast.Call, **required: bool) -> None:
    if len(expr.keywords) != len(required) or any(
        k.arg not in required
        or not isinstance(k.value, ast.Constant)
        or k.value.value is not required[k.arg]
        for k in expr.keywords
    ):
        raise Refused("schema")


def _ddl(step: ast.stmt) -> str:
    # Generate only these additive operations. Never evaluate Python from a repository.
    if not isinstance(step, ast.Expr) or not isinstance(step.value, ast.Call):
        raise Refused("schema")
    expr = step.value
    name = call(expr, "op")
    if name == "create_index" and len(expr.args) == 3:
        if expr.keywords:
            _flags(expr, unique=False)
        idx, table, fields = expr.args
        if not isinstance(fields, ast.List) or not fields.elts:
            raise Refused("schema")
        cols = ", ".join(map(identifier, fields.elts))
        return f"CREATE INDEX {identifier(idx)} ON public.{identifier(table)} ({cols})"
    if name != "add_column" or expr.keywords or len(expr.args) != 2:
        raise Refused("schema")
    table, col = expr.args
    if not isinstance(col, ast.Call) or call(col, "sa") != "Column" or len(col.args) != 2:
        raise Refused("schema")
    _flags(col, nullable=True)
    key, kind = col.args
    if not isinstance(kind, ast.Call):
        raise Refused("schema")
    typ = SQL_TYPES.get(call(kind, "sa"))
    if not typ or kind.keywords:
        raise Refused("schema")
    if kind.args:
        size = kind.args[0]
        if (
            typ != "varchar"
            or len(kind.args) != 1
            or not isinstance(size, ast.Constant)
            or type(size.value) is not int
            or not 1 <= size.value <= 10485760
        ):
            raise Refused("schema")
        typ += f"({size.value})"
    return f"ALTER TABLE public.{identifier(table)} ADD COLUMN {identifier(key)} {typ}"


def parse(data: bytes, filename: str, trusted: dict[str, str]) -> dict[str, Any]:
    try:
        module = ast.parse(data)
    except (ValueError, SyntaxError) as exc:
        raise Refused("schema") from exc
    meta = {}
    functions = {}
    imports: set[str] = set()
    digest = hashlib.sha256(data).hexdigest()
    approved = trusted.get(filename) == digest
    for node in module.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            field = node.targets[0].id
            if field in meta:
                raise Refused("schema")
            if field in ("revision", "down_revision"):
                meta[field] = literal(node.value)
                continue
            if (
                field in ("depends_on", "branch_labels")
                and isinstance(node.value, ast.Constant)
                and node.value.value is None
            ):
                meta[field] = None
                continue
        if isinstance(node, ast.FunctionDef) and node.name in ("upgrade", "downgrade"):
            if (
                node.name in functions
                or node.decorator_list
                or node.args.args
                or node.args.posonlyargs
                or node.args.kwonlyargs
                or node.args.vararg
                or node.args.kwarg
                or getattr(node, "type_params", ())
            ):
                raise Refused("schema")
            if node.returns and not (
                isinstance(node.returns, ast.Constant) and node.returns.value is None
            ):
                raise Refused("schema")
            functions[node.name] = node
            continue
        if isinstance(node, (ast.ImportFrom, ast.Import)) and ast.unparse(node) in (
            "import sqlalchemy as sa",
            "from alembic import op",
            "from __future__ import annotations",
        ):
            imports.add(ast.unparse(node))
            continue
        if not approved or not isinstance(node, (ast.ImportFrom, ast.Import, ast.FunctionDef)):
            raise Refused("schema")
    rev = meta.get("revision")
    if (
        not valid_head(rev)
        or rev == AFTER
        or not ID.fullmatch(meta.get("down_revision", ""))
        or int(rev[:4]) <= int(meta["down_revision"][:4])
        or filename != rev + ".py"
        or "upgrade" not in functions
    ):
        raise Refused("schema")
    if not approved:
        needed = {n.id for n in ast.walk(functions["upgrade"]) if isinstance(n, ast.Name)}
        if ("op" in needed and "from alembic import op" not in imports) or (
            "sa" in needed and "import sqlalchemy as sa" not in imports
        ):
            raise Refused("schema")
    return {
        "revision": rev,
        "previous": meta["down_revision"],
        "digest": digest,
        "sql": None if approved else [_ddl(stmt) for stmt in functions["upgrade"].body],
    }


def plan(
    source: GitSource, old: str, target: str, start: str, trusted: dict[str, str]
) -> list[dict[str, Any]]:
    if not valid_head(start):
        raise Refused("schema")
    diff = source.git(
        "diff", "--name-status", "--no-renames", old, target, "--", "migrations", "alembic.ini"
    )
    successors = {}
    seen = {start}
    for row in diff.splitlines():
        if row.partition("\t")[2] == "migrations/README.md":
            continue
        match = re.fullmatch(r"A\tmigrations/versions/([0-9]{4}_[a-z0-9_]+\.py)", row)
        if not match:
            raise Refused("schema")
        name = match[1]
        path = "migrations/versions/" + name
        if not source.git("ls-tree", target, "--", path).startswith("100644 blob "):
            raise Refused("schema")
        entry = parse(source.blob(target, path), name, trusted)
        if entry["revision"] in seen or entry["previous"] in successors:
            raise Refused("schema")
        seen.add(entry["revision"])
        successors[entry["previous"]] = entry
    ordered = []
    while start in successors:
        step = successors.pop(start)
        ordered.append(step)
        start = step["revision"]
    if successors or not ordered:
        raise Refused("schema")
    return ordered
