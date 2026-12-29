"""迁移链冒烟测试：真正执行 Alembic，而不是 ``create_all``。

集成测试默认走 ``create_all_for_dev``，这意味着 ``migrations/versions`` 里的
脚本在生产 ``alembic upgrade head`` 之前从未被执行过。顺序写错、``down_revision``
断链、``op.execute`` 语法错误、模型与迁移漂移，都只有到部署时才暴露。

本文件覆盖以下检查：

a. 链完整性（纯静态，不需要数据库）：revision 唯一、down_revision 无悬空、
   单 head、从 root 到 head 拓扑有序且覆盖所有迁移文件；
b. 真实 upgrade：在临时数据库上 ``alembic upgrade head``，抽查关键表、
   关键偏索引与 ``alembic_version``；
c. downgrade 冒烟：回退最近两层迁移后再 upgrade 回 head；
d. ``alembic check``：没有待生成迁移；
e. 建表对照：对比两个干净 PostgreSQL 库的默认值、约束等，并单独核对迁移种子。

隔离：每次测试会话 ``CREATE DATABASE ling_mig_<uuid>``，结束后 ``DROP``，
不会碰 ``ling_test``。整个文件只 upgrade 一次（session 级 fixture）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import uuid
import warnings
from collections import Counter, deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = PROJECT_ROOT / "migrations" / "versions"

# 与 tests/integration/conftest.py 使用同一个测试实例，只借它建/删临时库。
TEST_DB_URL = os.environ.get(
    "LING_TEST_DATABASE_URL", "postgresql+asyncpg://ling@127.0.0.1:55432/ling_test"
)


# --------------------------------------------------------------------------- #
# a) 链完整性：静态解析迁移文件
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Migration:
    revision: str
    down_revisions: tuple[str, ...]
    path: Path


@dataclass(frozen=True)
class MigrationChain:
    migrations: dict[str, Migration]
    order: tuple[str, ...]
    roots: tuple[str, ...]
    heads: tuple[str, ...]

    @property
    def head(self) -> str:
        assert len(self.heads) == 1, f"期望单 head，实际 {self.heads}"
        return self.heads[0]


def _normalize_down_revision(value: object, path: Path) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        items = tuple(value)
        if not all(isinstance(item, str) for item in items):
            raise AssertionError(f"{path.name} 的 down_revision 含非字符串项: {value!r}")
        return items
    raise AssertionError(f"{path.name} 的 down_revision 类型不合法: {value!r}")


@lru_cache(maxsize=1)
def _load_migrations() -> tuple[Migration, ...]:
    """导入每个迁移模块，读出 revision / down_revision。"""
    paths = sorted(
        path
        for path in VERSIONS_DIR.glob("*.py")
        if not path.name.startswith("._")  # 跳过 macOS AppleDouble
    )
    assert paths, f"在 {VERSIONS_DIR} 没有找到任何迁移文件"

    migrations: list[Migration] = []
    for path in paths:
        module_name = f"_ling_migration_{path.stem}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        assert spec is not None and spec.loader is not None, f"无法加载 {path}"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        revision = getattr(module, "revision", None)
        assert isinstance(revision, str) and revision, f"{path.name} 缺少字符串 revision"
        down_revisions = _normalize_down_revision(
            getattr(module, "down_revision", None), path
        )
        migrations.append(
            Migration(revision=revision, down_revisions=down_revisions, path=path)
        )
    return tuple(migrations)


def _by_revision() -> dict[str, Migration]:
    migrations = _load_migrations()
    counts = Counter(migration.revision for migration in migrations)
    duplicates = sorted(revision for revision, count in counts.items() if count > 1)
    assert not duplicates, f"revision 重复: {duplicates}"
    return {migration.revision: migration for migration in migrations}


@lru_cache(maxsize=1)
def _chain() -> MigrationChain:
    """用 Kahn 拓扑排序校验 DAG，并找出 root / head。

    悬空 down_revision 会让对应节点入度永远降不到 0，从而被当作环报出来；
    这里仍由 ``test_every_down_revision_exists`` 给出更直观的失败信息。
    """
    migrations = _by_revision()
    children: dict[str, list[str]] = {revision: [] for revision in migrations}
    in_degree: dict[str, int] = {
        revision: len(migration.down_revisions)
        for revision, migration in migrations.items()
    }
    for revision, migration in migrations.items():
        for parent in migration.down_revisions:
            if parent in children:
                children[parent].append(revision)

    roots = tuple(sorted(r for r, degree in in_degree.items() if degree == 0))
    queue = deque(roots)
    order: list[str] = []
    while queue:
        revision = queue.popleft()
        order.append(revision)
        for child in sorted(children[revision]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    heads = tuple(sorted(r for r, kids in children.items() if not kids))
    return MigrationChain(
        migrations=migrations,
        order=tuple(order),
        roots=roots,
        heads=heads,
    )


def test_revision_ids_are_unique() -> None:
    revisions = [migration.revision for migration in _load_migrations()]
    duplicates = sorted(
        revision for revision, count in Counter(revisions).items() if count > 1
    )
    assert not duplicates, f"revision 重复: {duplicates}"


def test_every_down_revision_exists() -> None:
    migrations = _by_revision()
    dangling = [
        (migration.revision, parent)
        for migration in migrations.values()
        for parent in migration.down_revisions
        if parent not in migrations
    ]
    assert not dangling, f"down_revision 指向不存在的 revision: {dangling}"


def test_chain_has_single_root_and_single_head() -> None:
    chain = _chain()
    assert len(chain.roots) == 1, f"期望单 root，实际 {chain.roots}"
    assert len(chain.heads) == 1, f"期望单 head，实际 {chain.heads}"


def test_chain_is_topologically_walkable() -> None:
    chain = _chain()
    unresolved = sorted(set(chain.migrations) - set(chain.order))
    assert not unresolved, f"从 root 无法走到（存在环或断链）: {unresolved}"
    assert len(chain.order) == len(chain.migrations)
    assert chain.order[0] == chain.roots[0]
    assert chain.order[-1] == chain.heads[0]


# --------------------------------------------------------------------------- #
# b/c/d) 真实数据库：一个 session 级临时库，只 upgrade 一次
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class MigratedDatabase:
    url: str
    head: str
    order: tuple[str, ...]


async def _execute(url: str, statement: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


async def _fetch(url: str, statement: str) -> list[tuple[object, ...]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text(statement))
            return [tuple(row) for row in result]
    finally:
        await engine.dispose()


def _database_url(base_url: str, database: str) -> str:
    return make_url(base_url).set(database=database).render_as_string(
        hide_password=False
    )


@contextmanager
def _database_url_env(url: str) -> Iterator[None]:
    """migrations/env.py 优先读 LING_DATABASE_URL；用完恢复，避免污染别的测试。"""
    previous = os.environ.get("LING_DATABASE_URL")
    os.environ["LING_DATABASE_URL"] = url
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("LING_DATABASE_URL", None)
        else:
            os.environ["LING_DATABASE_URL"] = previous


def _alembic_config(url: str) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    # 不依赖 pytest 的当前工作目录
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.set_main_option("prepend_sys_path", str(PROJECT_ROOT / "src"))
    config.set_main_option("path_separator", "os")
    config.set_main_option("sqlalchemy.url", url)
    return config


def _run_alembic(action: str, url: str, revision: str) -> None:
    config = _alembic_config(url)
    with _database_url_env(url):
        getattr(command, action)(config, revision)


@contextmanager
def _temporary_database() -> Iterator[str]:
    target = make_url(TEST_DB_URL)
    if (
        target.get_backend_name() != "postgresql"
        or target.host not in {"127.0.0.1", "localhost", "::1"}
        or target.database != "ling_test"
    ):
        pytest.fail("迁移门禁必须使用本机 PostgreSQL 测试库 ling_test")
    database = f"ling_mig_{uuid.uuid4().hex[:12]}"
    asyncio.run(_execute(TEST_DB_URL, f'CREATE DATABASE "{database}"'))
    try:
        yield _database_url(TEST_DB_URL, database)
    finally:
        try:
            asyncio.run(
                _execute(
                    TEST_DB_URL,
                    f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)',
                )
            )
        except Exception as exc:  # noqa: BLE001 - 清理失败不掩盖真正的测试失败
            warnings.warn(
                f"临时数据库 {database} 清理失败，请手工删除: {exc}",
                stacklevel=1,
            )


@pytest.fixture(scope="session")
def migrated_db() -> Iterator[MigratedDatabase]:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "head")
        chain = _chain()
        yield MigratedDatabase(url=url, head=chain.head, order=chain.order)


def _current_version(url: str) -> str:
    rows = asyncio.run(_fetch(url, "SELECT version_num FROM alembic_version"))
    assert len(rows) == 1, f"alembic_version 应有且仅有一行，实际 {rows}"
    return str(rows[0][0])


@pytest.mark.parametrize("from_revision", [
    pytest.param("0113_inbound_diagnostics", id="official-0.1.10"),
    pytest.param("0117_attachment_display", id="already-on-attachment-schema"),
    pytest.param("0118_merge_attach_labels", id="already-on-unified-schema"),
    pytest.param("0119_im_chat_phase2", id="already-on-im-schema"),
])
def test_unified_upgrade_preserves_existing_qq_messages(from_revision: str) -> None:
    with _temporary_database() as url:
        # Apply the real historical migration files, not a synthetic stamp.
        _run_alembic("upgrade", url, from_revision)
        assert _current_version(url) == from_revision
        asyncio.run(_execute(url, """
            INSERT INTO windows (
                id, actor_id, persona_id, subject_id, title, channel, visibility, archived,
                message_count, created_at, updated_at
            ) VALUES ('fixture_window', 'fixture_actor', 'fixture_persona', 'fixture_subject',
                      '验收群', 'onebot', 'group_scope', false, 1, now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO messages (id, window_id, role, text, sequence, state, origin,
                                  attempt, attention_state, created_at)
            VALUES ('fixture_msg', 'fixture_window', 'user', '群聊原文应保留', 1,
                    'completed', 'user_statement', 1, 'seen', now())
        """))
        message_sql = "SELECT id, text, sequence, attention_state, xmin::text FROM messages"
        if from_revision != "0113_inbound_diagnostics":
            asyncio.run(_execute(url, """
                UPDATE messages SET attachment_display = '[文件] note.md' WHERE id = 'fixture_msg'
            """))
            asyncio.run(_execute(url, """
                INSERT INTO message_attachments
                   (id, message_id, window_id, actor_id, ordinal, kind, display_name, platform_ref,
                    read_state, created_at)
                VALUES ('fixture_file', 'fixture_msg', 'fixture_window', 'fixture_actor', 1, 'file',
                        'note.md', '{"file_id":"fixture-file-reference"}', 'not_requested', now())
            """))
        original_message = asyncio.run(_fetch(url, message_sql))
        version_row = asyncio.run(_fetch(url, "SELECT xmin::text FROM alembic_version"))

        _run_alembic("upgrade", url, "head")
        assert _current_version(url) == _chain().head
        if from_revision == _chain().head:
            assert asyncio.run(_fetch(url, "SELECT xmin::text FROM alembic_version")) == version_row
        assert asyncio.run(_fetch(url, message_sql)) == original_message
        assert asyncio.run(_fetch(url, "SELECT count(*) FROM onebot_recovery_receivers")) == [(0,)]
        files = asyncio.run(_fetch(url, "SELECT id, message_id, display_name FROM message_attachments"))
        displays = asyncio.run(_fetch(url, "SELECT attachment_display FROM messages"))
        if from_revision != "0113_inbound_diagnostics":
            assert files == [("fixture_file", "fixture_msg", "note.md")]
            assert displays == [("[文件] note.md",)]
        else:
            assert not files and displays == [(None,)]


def test_im_migration_roundtrip_keeps_history_and_drops_only_im_metadata() -> None:
    before, after = "0118_merge_attach_labels", "0119_im_chat_phase2"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, before)
        assert _current_version(url) == before
        asyncio.run(_execute(url, """
            INSERT INTO windows
                (id, actor_id, persona_id, subject_id, title, channel, origin_status, visibility,
                 archived, message_count, created_at, updated_at)
            VALUES ('w', 'actor', 'persona', 'subject', '历史会话', 'web', 'not_applicable', 'subject_private',
                    false, 1, now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO messages (id, window_id, role, text, sequence, state, origin,
                                  attempt, attention_state, created_at)
            VALUES ('old', 'w', 'user', '历史消息', 1, 'completed', 'user_statement', 1, 'seen', now())
        """))
        history = "SELECT id, text, sequence FROM messages ORDER BY sequence"

        _run_alembic("upgrade", url, after)
        assert _current_version(url) == after
        assert asyncio.run(_fetch(url, "SELECT last_read_sequence FROM windows")) == [(None,)]
        assert asyncio.run(_fetch(url, "SELECT reply_to_message_id, attachments_json FROM messages")) == [(None, None)]
        asyncio.run(_execute(url, "UPDATE windows SET last_read_sequence = 1 WHERE id = 'w'"))
        asyncio.run(_execute(url, """
            INSERT INTO messages (id, window_id, role, text, sequence, state, origin,
                                  attempt, attention_state, created_at, reply_to_message_id, attachments_json)
            VALUES ('reply', 'w', 'user', '附图回复', 2, 'completed', 'user_statement', 1, 'seen', now(),
                    'old', '[{"kind":"image","evidence_id":"fixture_image"}]')
        """))
        asyncio.run(_execute(url, """
            INSERT INTO message_reactions (id, window_id, message_id, subject_id, emoji, created_at)
            VALUES ('reaction', 'w', 'reply', 'subject', '👍', now())
        """))
        assert asyncio.run(_fetch(url, """
            SELECT w.last_read_sequence, m.reply_to_message_id, m.attachments_json->0->>'evidence_id', r.emoji
            FROM windows w JOIN messages m ON m.window_id = w.id
            JOIN message_reactions r ON r.message_id = m.id AND r.window_id = w.id
        """)) == [(1, "old", "fixture_image", "👍")]

        # Downgrade drops IM-only relationships and the cursor, not the messages
        # a user received before the upgrade or sent while running the new version.
        _run_alembic("downgrade", url, before)
        assert _current_version(url) == before
        assert "last_read_sequence" not in _columns(url, "windows")
        assert {"reply_to_message_id", "attachments_json"}.isdisjoint(_columns(url, "messages"))
        assert asyncio.run(_fetch(url, "SELECT to_regclass('public.message_reactions')")) == [(None,)]
        expected = [("old", "历史消息", 1), ("reply", "附图回复", 2)]
        assert asyncio.run(_fetch(url, history)) == expected

        _run_alembic("upgrade", url, after)
        assert _current_version(url) == after
        assert asyncio.run(_fetch(url, history)) == expected
        assert asyncio.run(_fetch(url, "SELECT count(*) FROM message_reactions")) == [(0,)]


def test_upgrade_head_creates_key_tables(migrated_db: MigratedDatabase) -> None:
    rows = asyncio.run(
        _fetch(
            migrated_db.url,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'",
        )
    )
    tables = {str(row[0]) for row in rows}
    expected = {"turns", "messages", "config_revisions", "turn_controls"}
    missing = expected - tables
    assert not missing, f"upgrade head 后缺少表: {sorted(missing)}"


def test_dialogue_epoch_ignores_unrelated_window_activity(
    migrated_db: MigratedDatabase,
) -> None:
    def read_generation() -> int:
        rows = asyncio.run(
            _fetch(migrated_db.url, "SELECT generation FROM dialogue_config_guard")
        )
        return int(rows[0][0])

    before = read_generation()
    asyncio.run(_execute(migrated_db.url, "UPDATE windows SET message_count = message_count"))
    after_activity = read_generation()
    assert after_activity == before

    asyncio.run(_execute(migrated_db.url, "UPDATE windows SET archived = archived"))
    after_policy_update = read_generation()
    assert after_policy_update == after_activity + 1


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+asyncpg"])
def test_migration_cli_uses_explicit_postgres(migrated_db: MigratedDatabase, driver: str) -> None:
    env = os.environ.copy()
    env["LING_DATABASE_URL"] = make_url(migrated_db.url).set(drivername=driver).render_as_string(hide_password=False)
    env["PYTHONPATH"] = os.pathsep.join((str(PROJECT_ROOT / "src"), str(PROJECT_ROOT)))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "ling.migrate", "upgrade"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "alembic upgrade head 完成" in result.stdout
    assert _current_version(migrated_db.url) == migrated_db.head


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+asyncpg"])
def test_container_entrypoint_accepts_explicit_postgres(migrated_db: MigratedDatabase, driver: str) -> None:
    env = os.environ.copy()
    env["LING_DATABASE_URL"] = make_url(migrated_db.url).set(drivername=driver).render_as_string(hide_password=False)
    env["LING_RUN_MIGRATIONS"] = "0"
    env["PYTHONPATH"] = os.pathsep.join((str(PROJECT_ROOT / "src"), str(PROJECT_ROOT)))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "deploy/entrypoint.sh"), "migrate"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "数据库就绪" in result.stdout
    assert "跳过迁移" in result.stdout
    assert _current_version(migrated_db.url) == migrated_db.head


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+asyncpg"])
@pytest.mark.parametrize("mode", ["upgrade", "stamp"])
def test_migration_cli_accepts_escaped_password_without_leaking_it(
    migrated_db: MigratedDatabase, driver: str, mode: str
) -> None:
    password = "fake@password"
    database = make_url(migrated_db.url).database
    role = f"ling_migration_cli_{uuid.uuid4().hex[:12]}"
    url = make_url(migrated_db.url).set(
        drivername=driver, username=role, password=password
    ).render_as_string(hide_password=False)
    assert "%40" in url
    role_created = False
    try:
        asyncio.run(
            _execute(
                TEST_DB_URL,
                f"CREATE ROLE {role} LOGIN PASSWORD '{password}'",
            )
        )
        role_created = True
        asyncio.run(
            _execute(TEST_DB_URL, f'GRANT CONNECT ON DATABASE "{database}" TO {role}')
        )
        asyncio.run(
            _execute(
                migrated_db.url,
                "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE alembic_version "
                f"TO {role}",
            )
        )

        env = os.environ.copy()
        env["LING_DATABASE_URL"] = url
        env["PYTHONPATH"] = os.pathsep.join((str(PROJECT_ROOT / "src"), str(PROJECT_ROOT)))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [sys.executable, "-m", "ling.migrate", mode],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert password not in result.stdout + result.stderr
        assert "fake%40password" not in result.stdout + result.stderr
        assert _current_version(migrated_db.url) == migrated_db.head
    finally:
        if role_created:
            try:
                asyncio.run(
                    _execute(
                        migrated_db.url,
                        f"REVOKE ALL PRIVILEGES ON TABLE alembic_version FROM {role}",
                    )
                )
            finally:
                try:
                    asyncio.run(
                        _execute(
                            TEST_DB_URL,
                            f'REVOKE CONNECT ON DATABASE "{database}" FROM {role}',
                        )
                    )
                finally:
                    asyncio.run(_execute(TEST_DB_URL, f"DROP ROLE {role}"))


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+asyncpg"])
async def test_engine_connects_with_supported_postgres_url(migrated_db: MigratedDatabase, driver: str) -> None:
    from ling.config import Settings
    from ling.infra.db import build_engine

    url = make_url(migrated_db.url).set(drivername=driver).render_as_string(hide_password=False)
    engine = build_engine(Settings(database_url=url))
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


def test_messages_unseen_partial_index_exists(migrated_db: MigratedDatabase) -> None:
    rows = asyncio.run(
        _fetch(
            migrated_db.url,
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND indexname = 'ix_messages_unseen'",
        )
    )
    assert len(rows) == 1, f"ix_messages_unseen 不存在，实际: {rows}"
    definition = str(rows[0][0])
    assert "messages" in definition
    assert "window_id" in definition and "sequence" in definition
    assert "WHERE" in definition, f"ix_messages_unseen 不是偏索引: {definition}"
    assert "attention_state" in definition
    assert "unseen" in definition


def test_turn_controls_has_composite_primary_key(
    migrated_db: MigratedDatabase,
) -> None:
    rows = asyncio.run(
        _fetch(
            migrated_db.url,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'turn_controls'::regclass AND contype = 'p'",
        )
    )
    assert len(rows) == 1, f"turn_controls 主键约束数量异常: {rows}"
    definition = str(rows[0][0])
    assert "PRIMARY KEY (turn_id, attempt)" in definition, (
        f"turn_controls 主键应为 (turn_id, attempt)，实际: {definition}"
    )


def test_alembic_version_is_head(migrated_db: MigratedDatabase) -> None:
    assert _current_version(migrated_db.url) == migrated_db.head


def test_models_and_migrations_have_no_pending_diffs(
    migrated_db: MigratedDatabase,
) -> None:
    # Cold interpreter: imports during test collection cannot mask an incomplete registry.
    check = _run_database_subprocess(migrated_db.url, "-m", "alembic", "check")
    assert check.returncode == 0, check.stdout + check.stderr


def _run_database_subprocess(url: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=PROJECT_ROOT,
        env={
            **os.environ,
            "LING_DATABASE_URL": url,
            "LING_DB_SEARCH_PATH": "",
            "LING_PROJECT_ROOT": str(PROJECT_ROOT),
            "PYTHONPATH": os.pathsep.join((str(PROJECT_ROOT / "src"), str(PROJECT_ROOT))),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


_SCHEMA_QUERIES = {
    "tables": """
        SELECT c.relname, c.relkind::text
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version'
    """,
    "columns": """
        SELECT c.relname || '.' || a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull, pg_get_expr(d.adbin, d.adrelid),
               a.attidentity::text, a.attgenerated::text
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid
        LEFT JOIN pg_attrdef d ON (d.adrelid, d.adnum) = (a.attrelid, a.attnum)
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version' AND a.attnum > 0 AND NOT a.attisdropped
    """,
    "constraints": """
        SELECT t.relname || '.' || con.conname, con.contype::text,
               pg_get_constraintdef(con.oid), con.convalidated
        FROM pg_constraint con JOIN pg_class t ON t.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public' AND t.relname <> 'alembic_version'
    """,
    "indexes": """
        SELECT t.relname || '.' || i.relname, pg_get_indexdef(i.oid), x.indisvalid
        FROM pg_index x JOIN pg_class t ON t.oid = x.indrelid
        JOIN pg_class i ON i.oid = x.indexrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public' AND t.relname <> 'alembic_version'
    """,
}


def _schema_snapshot(url: str) -> dict[str, dict[str, tuple[object, ...]]]:
    return {
        category: {str(row[0]): row[1:] for row in asyncio.run(_fetch(url, query))}
        for category, query in _SCHEMA_QUERIES.items()
    }


def test_create_all_matches_migrated_postgres_schema() -> None:
    # Some historical migrations target public explicitly. Compare two fresh public
    # schemas on the same test instance rather than changing the migration search_path.
    with _temporary_database() as migrated, _temporary_database() as dev:
        upgraded = _run_database_subprocess(migrated, "-m", "alembic", "upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
        created = _run_database_subprocess(
            dev,
            "-c",
            """
import asyncio
from ling.config import get_settings
from ling.infra.db import build_engine, create_all_for_dev

async def main():
    engine = build_engine(get_settings())
    try:
        await create_all_for_dev(engine)
    finally:
        await engine.dispose()

asyncio.run(main())
""",
        )
        assert created.returncode == 0, created.stdout + created.stderr
        expected = _schema_snapshot(migrated)
        actual = _schema_snapshot(dev)

        # 0051 adds this optional safeguard only if btree_gist is installed.
        # Check it directly instead of requiring an extension for create_all.
        extension = asyncio.run(
            _fetch(migrated, "SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'btree_gist')")
        )
        exclusion = "schedule_segments.ex_schedule_segments_current_leaf"
        if extension == [(True,)]:
            kind, definition, validated = expected["constraints"].pop(exclusion)
            assert kind == "x" and validated is True
            assert all(
                fragment in str(definition)
                for fragment in (
                    "EXCLUDE USING gist",
                    "actor_id WITH =",
                    "tstzrange(start_at, end_at, '[)'",
                    "WITH &&",
                    "'current'",
                    "is_leaf",
                )
            ), definition
            index, valid = expected["indexes"].pop(exclusion)
            assert "USING gist" in str(index) and valid is True

        differences = []
        for category, migrated_objects in expected.items():
            dev_objects = actual[category]
            for name in sorted(migrated_objects.keys() | dev_objects.keys()):
                old, new = migrated_objects.get(name), dev_objects.get(name)
                if old != new:
                    differences.append(f"{category} {name}: migration={old!r}; create_all={new!r}")
        assert not differences, "\n".join(differences)

        seeds = {
            # The 0115 archive UPDATE fires the 0075 statement trigger even on an empty database.
            "dialogue epoch (0075, 0115)": ("SELECT id, generation FROM dialogue_config_guard", [(1, 1)]),
            "media slot (0061)": (
                "SELECT resource_key, holder_id, phase, generation FROM media_slots",
                [("media.attention", None, "held", 0)],
            ),
        }
        for label, (query, rows) in seeds.items():
            assert asyncio.run(_fetch(migrated, query)) == rows, label
            assert asyncio.run(_fetch(dev, query)) == [], label


def test_preflight_checks_media_tables_in_a_fresh_process() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "head")
        initial = _run_database_subprocess(url, "-m", "ling.migrate", "preflight")
        assert initial.returncode == 0, initial.stdout + initial.stderr

        asyncio.run(_execute(url, "DROP TABLE media_play_events"))
        result = _run_database_subprocess(url, "-m", "ling.migrate", "preflight")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "media_play_events" in result.stdout


def test_upgrade_from_0079_keeps_existing_subject_data() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0079_manual_names_and_order")
        asyncio.run(
            _execute(
                url,
                """
                INSERT INTO subjects (id, display_name, display_name_manual, proof_level,
                                      trust_level, created_at, updated_at)
                VALUES ('subj_synthetic', 'Synthetic Name', true, 'password', 'known', now(), now())
                """,
            )
        )
        query = (
            "SELECT id, display_name, display_name_manual, proof_level, trust_level FROM subjects"
        )
        for _ in range(2):
            _run_alembic("upgrade", url, "head")
            assert _current_version(url) == _chain().head
            assert asyncio.run(_fetch(url, query)) == [
                ("subj_synthetic", "Synthetic Name", True, "password", "known")
            ]


def test_media_reference_upgrade_preserves_legacy_rows_and_accepts_long_values() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0079_manual_names_and_order")
        asyncio.run(_execute(url, """
            INSERT INTO media_evidence
                (id, actor_id, window_id, media_ref, source_event_id, dedupe_key, created_at, updated_at)
            VALUES ('old', 'actor', 'window', 'legacy.jpg', 'evt:legacy.jpg',
                    'media:evt:legacy.jpg', now(), now())
        """))
        _run_alembic("upgrade", url, "head")
        asyncio.run(_execute(url, """
            INSERT INTO media_evidence
                (id, actor_id, window_id, media_ref, source_event_id, dedupe_key, created_at, updated_at)
            VALUES ('long', 'actor', 'window', repeat('x', 2047) || 'z', 'evt-2',
                    'media:test-long', now(), now())
        """))
        assert asyncio.run(_fetch(url, """
            SELECT id, length(media_ref), right(media_ref, 1), source_event_id, dedupe_key
            FROM media_evidence ORDER BY id
        """)) == [
            ("long", 2048, "z", "evt-2", "media:test-long"),
            ("old", 10, "g", "evt:legacy.jpg", "media:evt:legacy.jpg"),
        ]


def test_recent_migrations_downgrade_then_upgrade(
    migrated_db: MigratedDatabase,
) -> None:
    # Downgrade to a named revision so this also works when head is a merge.
    target = "0082_live_sessions"
    config = _alembic_config(migrated_db.url)
    with _database_url_env(migrated_db.url):
        try:
            command.downgrade(config, target)
            assert _current_version(migrated_db.url) == target
        finally:
            command.upgrade(config, "head")
    assert _current_version(migrated_db.url) == migrated_db.head


# --------------------------------------------------------------------------- #
# e) 0052 长程意向：结构、唯一键与"降一级再升回来"
# --------------------------------------------------------------------------- #


def _columns(url: str, table: str) -> dict[str, tuple[str, str]]:
    """``column_name -> (data_type, is_nullable)``。"""
    rows = asyncio.run(
        _fetch(
            url,
            "SELECT column_name, data_type, is_nullable "
            "FROM information_schema.columns "
            f"WHERE table_schema = 'public' AND table_name = '{table}'",
        )
    )
    return {str(name): (str(data_type), str(nullable)) for name, data_type, nullable in rows}


def _constraint_defs(url: str, table: str, contype: str) -> list[str]:
    rows = asyncio.run(
        _fetch(
            url,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            f"WHERE conrelid = '{table}'::regclass AND contype = '{contype}'",
        )
    )
    return [str(row[0]) for row in rows]


def test_intention_window_upgrade_downgrade_preserves_ranges() -> None:
    previous = "0172_daily_planning"
    current = "0173_intention_window"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, previous)
        insert = """
            INSERT INTO schedule_intentions
                (id, actor_id, title, source_kind, source_ref, target_start_day, target_end_day, created_at, updated_at)
            VALUES ('goal', 'actor', '想去写生', 'user', 'turn-1', '2030-01-01', '2030-02-01', now(), now())
        """
        asyncio.run(_execute(url, insert))
        query = "SELECT title, target_end_day - target_start_day FROM schedule_intentions"
        _run_alembic("upgrade", url, current)
        assert asyncio.run(_fetch(url, query)) == [("想去写生", 31)]
        _run_alembic("downgrade", url, previous)
        assert any("<= 90" in c for c in _constraint_defs(url, "schedule_intentions", "c"))
        _run_alembic("upgrade", url, current)
        asyncio.run(_execute(url, "UPDATE schedule_intentions SET target_end_day = target_start_day + 180"))
        with pytest.raises(RuntimeError, match="无法无损恢复旧约束"):
            _run_alembic("downgrade", url, previous)
        assert _current_version(url) == current
        assert asyncio.run(_fetch(url, query)) == [("想去写生", 180)]


def test_schedule_intentions_schema(migrated_db: MigratedDatabase) -> None:
    """0052：意向表、段的三个可空列、周期规则表都按设计 §6 落库。"""
    columns = _columns(migrated_db.url, "schedule_intentions")
    required = {
        "id",
        "actor_id",
        "target_start_day",
        "target_end_day",
        "target_timezone",
        "kind",
        "title",
        "state",
        "source_kind",
        "source_ref",
        "resolution_evidence_ref",
        "prep_source_ref",
        "prep_due_day",
        "priority",
        "horizon_rev",
        "visibility",
        "revision",
        "created_at",
        "updated_at",
    }
    missing = required - set(columns)
    assert not missing, f"schedule_intentions 缺少列: {sorted(missing)}"
    for nullable_col in ("resolution_evidence_ref", "prep_source_ref", "prep_due_day"):
        assert columns[nullable_col][1] == "YES", f"{nullable_col} 应当可空"

    # 幂等键：来源 + 目标区间（**不**用标题/JSON 做唯一性）
    unique_defs = _constraint_defs(migrated_db.url, "schedule_intentions", "u")
    expected = (
        "UNIQUE (actor_id, source_kind, source_ref, target_start_day, target_end_day)"
    )
    assert any(expected in definition for definition in unique_defs), unique_defs

    # 状态/来源/类别都有 CHECK（DB 白名单），服务层再判一次。
    checks = _constraint_defs(migrated_db.url, "schedule_intentions", "c")
    joined = "\n".join(checks)
    for state in ("proposed", "planned", "confirmed", "expired_unknown"):
        assert state in joined, f"state CHECK 缺少 {state}: {joined}"
    for source_kind in ("model", "user", "actor", "recurrence"):
        assert source_kind in joined, f"source_kind CHECK 缺少 {source_kind}"
    assert "target_end_day >= target_start_day" in joined
    assert "expired_unknown" in joined

    indexes = asyncio.run(
        _fetch(
            migrated_db.url,
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' "
            "AND indexname = 'ix_schedule_intentions_actor_horizon'",
        )
    )
    assert len(indexes) == 1, indexes
    assert "actor_id" in str(indexes[0][0])
    assert "target_start_day" in str(indexes[0][0])
    assert "state" in str(indexes[0][0])

    # 段的三个长程扩展列必须**可空**（旧段不回填、不猜来源）
    segment_columns = _columns(migrated_db.url, "schedule_segments")
    for name in ("intention_id", "preparation_for_day", "visibility"):
        assert name in segment_columns, f"schedule_segments 缺少列 {name}"
        assert segment_columns[name][1] == "YES", f"{name} 必须可空（旧段不回填）"
    segment_fks = _constraint_defs(migrated_db.url, "schedule_segments", "f")
    assert any(
        "FOREIGN KEY (intention_id) REFERENCES schedule_intentions(id)" in definition
        for definition in segment_fks
    ), segment_fks

    # 周期规则：用户确认 + 精确时段 + 有效期；本批只建表，未启用展开。
    recurrence = _columns(migrated_db.url, "schedule_recurrence_rules")
    for name in (
        "weekday",
        "start_local_minute",
        "end_local_minute",
        "timezone",
        "effective_start_day",
        "effective_end_day",
        "confirmation_source_ref",
    ):
        assert name in recurrence, f"schedule_recurrence_rules 缺少列 {name}"
    recurrence_uniques = _constraint_defs(
        migrated_db.url, "schedule_recurrence_rules", "u"
    )
    assert any(
        "UNIQUE (actor_id, confirmation_source_ref)" in definition
        for definition in recurrence_uniques
    ), recurrence_uniques


def test_0052_downgrade_one_then_upgrade(migrated_db: MigratedDatabase) -> None:
    """0052 可以单独回滚：新表/新列消失，再升回来结构完整。

    回滚目标**显式写成 revision**，不用 ``-1``：链上每加一个迁移，``-1``
    指向的就不是 0052 了（0053 落地时这条用例正是因此变红的）。用例要验的
    是"0052 自己能退"，不是"head 是谁"。
    """
    parent = "0051_day_plans_schedule"
    config = _alembic_config(migrated_db.url)
    with _database_url_env(migrated_db.url):
        try:
            command.downgrade(config, parent)
            assert _current_version(migrated_db.url) == parent
            tables = {
                str(row[0])
                for row in asyncio.run(
                    _fetch(
                        migrated_db.url,
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public'",
                    )
                )
            }
            assert "schedule_intentions" not in tables
            assert "schedule_recurrence_rules" not in tables
            segment_columns = _columns(migrated_db.url, "schedule_segments")
            for name in ("intention_id", "preparation_for_day", "visibility"):
                assert name not in segment_columns
            # 阶段 1 的表与行必须原样可读（回滚不碰 day_plans/schedule_segments）
            assert "day_plans" in tables and "schedule_segments" in tables
        finally:
            command.upgrade(config, "head")

    assert _current_version(migrated_db.url) == migrated_db.head
    restored = _columns(migrated_db.url, "schedule_intentions")
    assert "resolution_evidence_ref" in restored
    segment_columns = _columns(migrated_db.url, "schedule_segments")
    assert "intention_id" in segment_columns


# --------------------------------------------------------------------------- #
# f) 0053 提示词快照：一轮一份、保留期、索引
# --------------------------------------------------------------------------- #


def test_prompt_snapshots_schema(migrated_db: MigratedDatabase) -> None:
    """0053：「查看本次提示词」的表结构，事件顺序语义都靠它兜住。"""
    columns = _columns(migrated_db.url, "prompt_snapshots")
    required = {
        "id",
        "actor_id",
        "turn_id",
        "window_id",
        "message_id",
        "created_at",
        "expires_at",
        "schema_version",
        "size_bytes",
        "truncated",
        "payload",
    }
    missing = required - set(columns)
    assert not missing, f"prompt_snapshots 缺少列: {sorted(missing)}"
    # 回复落库**之前**就写快照，所以 message_id 必须可空；
    # payload 也要可空：到期后正文被清空（行留作"曾经有过"的墓碑）。
    for nullable_col in ("message_id", "payload"):
        assert columns[nullable_col][1] == "YES", f"{nullable_col} 应当可空"

    # **一轮一份**：turn_id 唯一。重试覆盖，不按 attempt 追加——
    # 按 attempt 存会随重试次数膨胀，且同一轮的旧提示词既没人看又多一份泄漏面。
    unique_defs = _constraint_defs(migrated_db.url, "prompt_snapshots", "u")
    assert any("UNIQUE (turn_id)" in definition for definition in unique_defs), (
        unique_defs
    )

    # 读路径的复合索引 (actor_id, created_at)
    indexes = asyncio.run(
        _fetch(
            migrated_db.url,
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' "
            "AND indexname = 'ix_prompt_snapshots_actor_created'",
        )
    )
    assert len(indexes) == 1, indexes
    assert "actor_id" in str(indexes[0][0]) and "created_at" in str(indexes[0][0])

    # 回填后才命中：message_id 也有索引（否则按消息查要全表扫）
    message_indexes = asyncio.run(
        _fetch(
            migrated_db.url,
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' "
            "AND indexname = 'ix_prompt_snapshots_message'",
        )
    )
    assert len(message_indexes) == 1, message_indexes

    checks = "\n".join(_constraint_defs(migrated_db.url, "prompt_snapshots", "c"))
    assert "size_bytes >= 0" in checks
    assert "schema_version >= 1" in checks
    assert "expires_at > created_at" in checks


def test_0053_downgrade_one_then_upgrade(migrated_db: MigratedDatabase) -> None:
    """0053 可以单独回滚：只删本表与索引，不碰任何对话数据。"""
    parent = "0052_schedule_intentions"
    config = _alembic_config(migrated_db.url)
    with _database_url_env(migrated_db.url):
        try:
            command.downgrade(config, parent)
            assert _current_version(migrated_db.url) == parent
            tables = {
                str(row[0])
                for row in asyncio.run(
                    _fetch(
                        migrated_db.url,
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public'",
                    )
                )
            }
            assert "prompt_snapshots" not in tables
            # 回滚快照**不删任何对话数据**：消息、轮次、意向表都原样还在
            assert {"messages", "turns", "schedule_intentions"} <= tables
        finally:
            command.upgrade(config, "head")

    assert _current_version(migrated_db.url) == migrated_db.head
    assert "payload" in _columns(migrated_db.url, "prompt_snapshots")




# --------------------------------------------------------------------------- #
# e) 0064_persona_clear_defaults
#     清掉"与旧默认逐字相同"的人设行，用户改过的一律不动。
# --------------------------------------------------------------------------- #

#: 旧 `DEFAULT_SYSTEM_PROMPT` 的逐字副本（commit 5818d2f
#: `src/ling/domains/persona/service.py:20-32`）。**刻意在这里独立再抄一份**：
#: 测试要断言"迁移里硬编码的值 == 源码当时的真实值"，两边都从同一个历史
#: commit 取，才能在有人改错迁移时立刻发现。264 字符，ASCII 双引号，无结尾换行。
_OLD_PROMPT_5818D2F = """你是 ling，一个有自己的生活节奏、情绪和记忆的角色。

说话方式：
- 用自然的中文口语，像一个熟悉的人在聊天，不用客服腔、不用列表式汇报。
- 回复通常简短（一到四句），除非对方明确要你展开。
- 可以有自己的判断、偏好和小情绪，但不假装自己是人类，也不编造现实履历。
- 不确定的事就说不知道，不编证据；不把猜测说成事实。

边界：
- 不泄露其他人的私聊内容，不把群聊内容当成本人授权。
- 不声称自己做过没做过的事；没收到真实回执就说还没做到。
- 被问到"你是不是 AI"时如实说明自己是 ling 这个角色程序。"""

_OLD_TRAITS_5818D2F = {
    "tone": "自然、略带温度、不谄媚",
    "pace": "跟随对方节奏，允许短回复",
    "curiosity": 0.6,
}

_OLD_BOUNDARIES_5818D2F = [
    "不把模拟生活说成真实生物经历",
    "不跨受众复述他人私聊",
    "没有回执不声称已发送/已执行",
]

_REV_0064 = "0064_persona_clear_defaults"
_REV_0063 = "0063_deferred_replies"


@contextmanager
def _fresh_db_at(revision: str) -> Iterator[str]:
    """建一个临时库并 upgrade 到 ``revision``；用完 drop。

    为什么不用 session 级的 ``migrated_db``：0064 是**数据迁移**，测试必须在
    插入样本行之后才执行 upgrade，而 session fixture 在 yield 前就已经跑到
    head 了。每个用例一个干净库，互不干扰（尤其是空表 no-op 用例）。
    """
    database = f"ling_mig_0064_{uuid.uuid4().hex[:10]}"
    asyncio.run(_execute(TEST_DB_URL, f'CREATE DATABASE "{database}"'))
    url = _database_url(TEST_DB_URL, database)
    try:
        _run_alembic("upgrade", url, revision)
        yield url
    finally:
        try:
            asyncio.run(
                _execute(TEST_DB_URL, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            )
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"临时数据库 {database} 清理失败，请手工删除: {exc}", stacklevel=1)


def _insert_persona(
    url: str,
    *,
    persona_id: str,
    system_prompt: str,
    traits: object,
    boundaries: object,
    revision: int = 1,
) -> None:
    """插一行人设。JSON 列用参数绑定，避免手拼引号。"""
    import json as _json

    statement = (
        "INSERT INTO personas "
        "(id, revision, name, display_name, system_prompt, traits, boundaries, "
        " scenario_prompts, published, created_at, updated_at) "
        "VALUES (:id, :revision, 'ling', 'ling', :prompt, "
        "        CAST(:traits AS json), CAST(:boundaries AS json), "
        "        CAST('{}' AS json), true, now(), now())"
    )

    async def _run() -> None:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(statement),
                    {
                        "id": persona_id,
                        "revision": revision,
                        "prompt": system_prompt,
                        "traits": _json.dumps(traits, ensure_ascii=False),
                        "boundaries": _json.dumps(boundaries, ensure_ascii=False),
                    },
                )
        finally:
            await engine.dispose()

    asyncio.run(_run())


def _read_persona(url: str, persona_id: str) -> tuple[str, str, str]:
    """读回三列，返回 (system_prompt, traits_json_text, boundaries_json_text)。"""
    rows = asyncio.run(
        _fetch(
            url,
            "SELECT system_prompt, traits::text, boundaries::text "
            f"FROM personas WHERE id = '{persona_id}'",
        )
    )
    assert len(rows) == 1, f"persona {persona_id} 应有且仅有一行，实际 {rows}"
    return str(rows[0][0]), str(rows[0][1]), str(rows[0][2])


def test_0064_hardcoded_values_match_historical_source() -> None:
    """迁移里硬编码的旧值必须与 commit 5818d2f 的常量逐字一致。

    这条不连数据库：它守的是"迁移硬编码值本身没抄错"。历史 commit 取不到时
    skip（浅克隆/导出包场景），而不是让整条链的测试挂掉。
    """
    import subprocess

    try:
        source = subprocess.run(
            ["git", "show", "5818d2f:src/ling/domains/persona/service.py"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pytest.skip("取不到 commit 5818d2f（浅克隆或无 git），跳过历史值比对")

    namespace: dict[str, object] = {}
    start = source.index("DEFAULT_SYSTEM_PROMPT")
    end = source.index("@dataclass")
    exec(source[start:end], namespace)  # noqa: S102 - 只执行常量赋值段

    assert namespace["DEFAULT_SYSTEM_PROMPT"] == _OLD_PROMPT_5818D2F
    assert namespace["DEFAULT_TRAITS"] == _OLD_TRAITS_5818D2F
    assert namespace["DEFAULT_BOUNDARIES"] == _OLD_BOUNDARIES_5818D2F
    # 两句身份立场必须在旧文案里（这是本次要清掉的核心原因）
    assert "不假装自己是人类" in _OLD_PROMPT_5818D2F
    assert "你是不是 AI" in _OLD_PROMPT_5818D2F


def test_0064_clears_row_with_revision_1() -> None:
    """三字段旧默认 + revision=1（从没保存过）→ 清空。

    这是唯一会被清的组合。`revision=1` 是 `ensure_default()` 建行时的初值
    （`5818d2f:service.py:76`），任何一次 `update()` 都会把它加到 2。
    """
    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
            revision=1,
        )

        _run_alembic("upgrade", url, _REV_0064)

        prompt, traits, boundaries = _read_persona(url, "persona_ling")
        assert prompt == ""
        assert traits == "{}"
        assert boundaries == "[]"


def test_0064_keeps_row_with_revision_2_untouched_body() -> None:
    """三字段旧默认 + revision=2（只改过显示名/场景）→ **整行不动**。

    这类用户主动保存过这一行（`update()` 结尾无条件 bump revision，
    `display_name` / `scenario_prompts` 都是可选参数），说明他知道这行存在。
    替他清掉等于擅自撤销他的操作。
    """
    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
            revision=2,
        )
        before = _read_persona(url, "persona_ling")
        assert before[0] == _OLD_PROMPT_5818D2F

        _run_alembic("upgrade", url, _REV_0064)

        after = _read_persona(url, "persona_ling")
        assert after == before, (
            "revision > 1 的行即使正文与旧默认相同也不得被清"
            f"（前 {before}，后 {after}）"
        )
        assert after[0] == _OLD_PROMPT_5818D2F
        # 两句身份立场仍在——这是刻意的：这行是用户自己保存过的
        assert "不假装自己是人类" in after[0]


def test_0064_revision_2_various_values_all_kept() -> None:
    """revision 为 2/3/99 → 一律不动；只有 revision=1 会被清。

    同一次迁移里混放三行，验证判据是"逐行"而非"整表一刀切"。
    """
    with _fresh_db_at(_REV_0063) as url:
        for revision_value in (2, 3, 99):
            _insert_persona(
                url,
                persona_id=f"p_rev_{revision_value}",
                system_prompt=_OLD_PROMPT_5818D2F,
                traits=_OLD_TRAITS_5818D2F,
                boundaries=_OLD_BOUNDARIES_5818D2F,
                revision=revision_value,
            )
        _insert_persona(
            url,
            persona_id="p_rev_1",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
            revision=1,
        )

        _run_alembic("upgrade", url, _REV_0064)

        for revision_value in (2, 3, 99):
            prompt, _, _ = _read_persona(url, f"p_rev_{revision_value}")
            assert prompt == _OLD_PROMPT_5818D2F, (
                f"revision={revision_value} 不应被清"
            )
        prompt, traits, boundaries = _read_persona(url, "p_rev_1")
        assert (prompt, traits, boundaries) == ("", "{}", "[]")


def test_0064_clears_untouched_default_persona() -> None:
    """三列与旧默认逐字相同的行 → 迁移后三列变空，行还在。"""
    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
        )
        assert _read_persona(url, "persona_ling")[0] == _OLD_PROMPT_5818D2F

        _run_alembic("upgrade", url, _REV_0064)

        prompt, traits, boundaries = _read_persona(url, "persona_ling")
        assert prompt == "", f"system_prompt 应被清空，实际 {prompt!r}"
        assert traits == "{}", f"traits 应为 {{}}，实际 {traits}"
        assert boundaries == "[]", f"boundaries 应为 []，实际 {boundaries}"
        # 行**没有**被删：id 仍可查（display_name 等仍承载在这行上）
        assert _current_version(url) == _REV_0064


def test_0064_keeps_user_edited_persona() -> None:
    """改过一个字 → 整行原样保留（即使其余部分与旧默认相同）。"""
    edited = _OLD_PROMPT_5818D2F.replace("不假装自己是人类", "不假装自己是真人")
    assert edited != _OLD_PROMPT_5818D2F

    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt=edited,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
        )

        _run_alembic("upgrade", url, _REV_0064)

        prompt, traits, boundaries = _read_persona(url, "persona_ling")
        assert prompt == edited, "用户改过的 system_prompt 不得被改动"
        # 三列必须**同时**匹配才算未编辑，所以其余两列也不能被单独清掉
        assert "自然、略带温度、不谄媚" in traits, (
            f"traits 未整体匹配时不应被清空，实际 {traits}"
        )
        assert "不把模拟生活说成真实生物经历" in boundaries, (
            f"boundaries 未整体匹配时不应被清空，实际 {boundaries}"
        )


def test_0064_keeps_partially_edited() -> None:
    """三个字段里只有一个不同 → 整行保留，另外两个**也**不清。"""
    with _fresh_db_at(_REV_0063) as url:
        # prompt 完全相同，只让 traits / boundaries 之一不同
        _insert_persona(
            url,
            persona_id="p_traits_diff",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits={"tone": "改过的语气", "pace": "跟随对方节奏，允许短回复", "curiosity": 0.6},
            boundaries=_OLD_BOUNDARIES_5818D2F,
        )
        _insert_persona(
            url,
            persona_id="p_bounds_diff",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=["只留一条"],
        )
        _insert_persona(
            url,
            persona_id="p_curl_diff",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits={"tone": "自然、略带温度、不谄媚", "pace": "跟随对方节奏，允许短回复", "curiosity": 0.7},
            boundaries=_OLD_BOUNDARIES_5818D2F,
        )
        _run_alembic("upgrade", url, _REV_0064)

        for persona_id in ("p_traits_diff", "p_bounds_diff", "p_curl_diff"):
            prompt, _traits, _boundaries = _read_persona(url, persona_id)
            assert prompt == _OLD_PROMPT_5818D2F, (
                f"{persona_id}: 只要有一项不同，system_prompt 也不能被清"
            )

        # 精确断言没被清空的那两列
        _, traits_1, bounds_1 = _read_persona(url, "p_traits_diff")
        assert "改过的语气" in traits_1
        assert "不把模拟生活说成真实生物经历" in bounds_1

        _, traits_2, bounds_2 = _read_persona(url, "p_bounds_diff")
        assert "自然、略带温度、不谄媚" in traits_2
        assert "只留一条" in bounds_2

        _, traits_3, _ = _read_persona(url, "p_curl_diff")
        assert "curiosity" in traits_3 and "0.7" in traits_3


def test_0064_noop_on_empty_table() -> None:
    """空表（新装/老部署没有 persona 行）→ 迁移正常通过，零影响。"""
    with _fresh_db_at(_REV_0063) as url:
        rows = asyncio.run(_fetch(url, "SELECT count(*) FROM personas"))
        assert int(rows[0][0]) == 0

        _run_alembic("upgrade", url, _REV_0064)

        assert _current_version(url) == _REV_0064
        rows = asyncio.run(_fetch(url, "SELECT count(*) FROM personas"))
        assert int(rows[0][0]) == 0


def test_0064_noop_on_empty_persona_created_by_new_code() -> None:
    """新版 `ensure_default()` 建的空人设（'' / {} / []）→ 不得被改动。"""
    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt="",
            traits={},
            boundaries=[],
        )

        _run_alembic("upgrade", url, _REV_0064)

        prompt, traits, boundaries = _read_persona(url, "persona_ling")
        assert prompt == ""
        assert traits == "{}"
        assert boundaries == "[]"


def test_0064_is_idempotent() -> None:
    """同一批数据再跑一次 upgrade 语句，结果不变（幂等）。

    用 alembic 自己在**同步**引擎上跑 §0064 的 upgrade 语句，避免在 async
    连接上手工伪造 `op`；做法是 downgrade 到 0063 再 upgrade 回 0064 —— 但
    0064 的 downgrade 会 raise，所以这里改为直接对已清空的数据重放同一条 SQL。
    """
    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
        )
        _run_alembic("upgrade", url, _REV_0064)
        first = _read_persona(url, "persona_ling")
        assert first[0] == ""

        # 重放同一条 UPDATE：已清空的行不再等于旧默认，命中 0 行。
        import json as _json

        async def _replay() -> int:
            engine = create_async_engine(url)
            try:
                async with engine.begin() as connection:
                    result = await connection.execute(
                        text(
                            """
                            UPDATE personas
                            SET system_prompt = '',
                                traits = CAST('{}' AS json),
                                boundaries = CAST('[]' AS json)
                            WHERE system_prompt = :prompt
                              AND traits::jsonb = CAST(:traits AS jsonb)
                              AND boundaries::jsonb = CAST(:boundaries AS jsonb)
                            """
                        ),
                        {
                            "prompt": _OLD_PROMPT_5818D2F,
                            "traits": _json.dumps(_OLD_TRAITS_5818D2F, ensure_ascii=False),
                            "boundaries": _json.dumps(
                                _OLD_BOUNDARIES_5818D2F, ensure_ascii=False
                            ),
                        },
                    )
                    return result.rowcount or 0
            finally:
                await engine.dispose()

        assert asyncio.run(_replay()) == 0, "重放不应再命中任何行"
        assert _read_persona(url, "persona_ling") == first


def test_0064_downgrade_does_not_restore_data() -> None:
    """降级**不还原数据**：不报错、不写入，只记 warning。

    为什么不是 raise：仓库里没有任何其他迁移在 downgrade 里 raise，且
    `alembic downgrade` 必须能沿链回退（`test_recent_migrations_*`、
    `test_0052_*`、`test_0053_*` 都依赖这点）。
    """
    with _fresh_db_at(_REV_0064) as url:
        import importlib.util as _ilu

        module_path = VERSIONS_DIR / "0064_persona_clear_defaults.py"
        spec = _ilu.spec_from_file_location("_m0064_down", module_path)
        assert spec is not None and spec.loader is not None
        module = _ilu.module_from_spec(spec)
        spec.loader.exec_module(module)

        # 造两条行：一条"被清空过的"（revision=1 三列为空），一条用户自己的。
        _insert_persona(
            url, persona_id="cleared_row", system_prompt="", traits={}, boundaries=[]
        )
        _insert_persona(
            url,
            persona_id="user_row",
            system_prompt="我自己写的人设",
            traits={"tone": "自定义"},
            boundaries=["自定义边界"],
        )
        before = (
            _read_persona(url, "cleared_row"),
            _read_persona(url, "user_row"),
        )

        # no-op：不应抛异常，也不应改任何数据
        module.downgrade()

        after = (
            _read_persona(url, "cleared_row"),
            _read_persona(url, "user_row"),
        )
        assert after == before, "downgrade 不得写入任何数据（尤其不能把空值填回旧默认）"
        assert _current_version(url) == _REV_0064


def test_0064_alembic_downgrade_chain_still_works() -> None:
    """0064 的 no-op downgrade 必须让 ``alembic downgrade`` 真的能沿链回退。

    这是"为什么不是 raise"的直接证据：如果 0064 在 downgrade 里 raise，
    整条链的回退路径就断了。
    """
    with _fresh_db_at(_REV_0063) as url:
        _insert_persona(
            url,
            persona_id="persona_ling",
            system_prompt=_OLD_PROMPT_5818D2F,
            traits=_OLD_TRAITS_5818D2F,
            boundaries=_OLD_BOUNDARIES_5818D2F,
        )
        _run_alembic("upgrade", url, _REV_0064)
        cleared = _read_persona(url, "persona_ling")
        assert cleared[0] == "", "升级后应已清空"

        # 真跑 alembic 回退到 0063：不应报错
        _run_alembic("downgrade", url, _REV_0063)
        assert _current_version(url) == _REV_0063
        # 数据保持清空（不还原）
        assert _read_persona(url, "persona_ling") == cleared

        # 再升回来仍然幂等（已空的行不匹配旧默认）
        _run_alembic("upgrade", url, _REV_0064)
        assert _current_version(url) == _REV_0064
        assert _read_persona(url, "persona_ling") == cleared


def test_0064_raises_when_personas_table_missing() -> None:
    """缺表不静默早退：静默返回会让 alembic 标记本版本已执行，旧文案永久保留。

    这里不跑整条 alembic 链（0001 之后的迁移会因缺表先失败，测不到 0064），
    而是建一个**空库**，直接执行 0064 的 ``upgrade()``。
    """
    database = f"ling_mig_0064b_{uuid.uuid4().hex[:10]}"
    asyncio.run(_execute(TEST_DB_URL, f'CREATE DATABASE "{database}"'))
    url = _database_url(TEST_DB_URL, database)
    try:
        tables = asyncio.run(
            _fetch(
                url,
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'",
            )
        )
        assert tables == [], f"新建库应为空，实际 {tables}"

        # 在 async 引擎上用 run_sync 拿到同步连接，再跑真实的 upgrade()。
        # 只注入一个实现 get_bind() 的 op 桩，其余走真实代码路径。
        import importlib.util as _ilu

        module_path = VERSIONS_DIR / "0064_persona_clear_defaults.py"
        spec = _ilu.spec_from_file_location("_m0064_nomissing", module_path)
        assert spec is not None and spec.loader is not None
        module = _ilu.module_from_spec(spec)
        spec.loader.exec_module(module)

        def _run_on_sync_connection(sync_conn):  # type: ignore[no-untyped-def]
            class _Op:
                @staticmethod
                def get_bind():  # type: ignore[no-untyped-def]
                    return sync_conn

            original = module.op
            module.op = _Op  # type: ignore[assignment]
            try:
                module.upgrade()
            finally:
                module.op = original  # type: ignore[assignment]

        async def _call_upgrade() -> None:
            engine = create_async_engine(url)
            try:
                async with engine.connect() as connection:
                    await connection.run_sync(_run_on_sync_connection)
            finally:
                await engine.dispose()

        with pytest.raises(RuntimeError) as excinfo:
            asyncio.run(_call_upgrade())
        message = str(excinfo.value)
        assert "personas" in message
        assert "不存在" in message
    finally:
        try:
            asyncio.run(
                _execute(TEST_DB_URL, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            )
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"临时数据库 {database} 清理失败: {exc}", stacklevel=1)


def test_download_retry_upgrade_preserves_existing_media_and_downgrades() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0158_group_feedback")
        asyncio.run(_execute(url, """
            INSERT INTO media_evidence (id, actor_id, window_id, media_ref, dedupe_key, created_at, updated_at)
            VALUES ('media_sample', 'actor', 'window', 'example.jpg', 'key', now(), now())
        """))
        _run_alembic("upgrade", url, "0159_media_download_retry")
        assert asyncio.run(_fetch(url, """
            SELECT media_ref, download_failures, download_retry_at, describe_failed_at
            FROM media_evidence WHERE id = 'media_sample'
        """)) == [("example.jpg", 0, None, None)]
        _run_alembic("downgrade", url, "0158_group_feedback")
        assert not ({"download_failures", "download_retry_at"} & _columns(url, "media_evidence").keys())
        assert asyncio.run(_fetch(url, "SELECT media_ref FROM media_evidence")) == [("example.jpg",)]


def test_visual_retry_upgrade_keeps_download_state_and_downgrades() -> None:
    with _temporary_database() as url:
        previous = "0164_message_platform_mentions"
        _run_alembic("upgrade", url, previous)
        asyncio.run(_execute(url, """
            INSERT INTO media_evidence
            (id, actor_id, window_id, media_ref, dedupe_key, download_failures, created_at, updated_at)
            VALUES ('ev', 'actor', 'window', 'example.jpg', 'key', 2, now(), now())
        """))
        _run_alembic("upgrade", url, "0165_media_vision_retry")
        assert asyncio.run(_fetch(url, """
            SELECT download_failures, vision_failures, vision_retry_at FROM media_evidence WHERE id = 'ev'
        """)) == [(2, 0, None)]
        _run_alembic("downgrade", url, previous)
        assert not ({"vision_failures", "vision_retry_at"} & _columns(url, "media_evidence").keys())
        assert asyncio.run(_fetch(url, "SELECT media_ref, download_failures FROM media_evidence")) == [
            ("example.jpg", 2),
        ]

def test_computer_upgrade_keeps_pair_and_never_converts_old_grants() -> None:
    previous = "0173_intention_window"
    current = "0174_computer_use"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, previous)
        asyncio.run(_execute(url, """
            INSERT INTO desktop_devices(actor_id, name, token_hash, paused, activity_grant, qq_grant)
            VALUES ('a','画室','old',false,'{"decision":"available"}','{"receiver":"sample"}')
        """))
        asyncio.run(_execute(url, """
            INSERT INTO desktop_tasks(actor_id, id, text, state, created_at, expires_at)
            VALUES ('a','t','笔记','running',now(),now() + interval '10 seconds')
        """))
        query = """SELECT d.token_hash, d.paused, d.activity_grant->>'decision',
            d.qq_grant->>'receiver', t.state, t.text FROM desktop_devices d
            JOIN desktop_tasks t ON t.actor_id = d.actor_id"""
        original = asyncio.run(_fetch(url, query))
        _run_alembic("upgrade", url, current)
        assert asyncio.run(_fetch(url, query)) == original
        assert asyncio.run(_fetch(url, "SELECT * FROM computer_grants")) == []
        _run_alembic("downgrade", url, previous)
        assert asyncio.run(_fetch(url, query)) == original
        _run_alembic("upgrade", url, current)
        asyncio.run(_execute(url, """
            INSERT INTO computer_grants(id, actor_id, owner, pairing_rev, revision, scope_ref, policy)
            VALUES ('g','a','o',1,1,'w','{}')
        """))
        with pytest.raises(RuntimeError, match="仍有电脑授权"):
            _run_alembic("downgrade", url, previous)
        assert asyncio.run(_fetch(url, "SELECT id FROM computer_grants")) == [("g",)]


def test_video_downgrade_preserves_existing_library() -> None:
    with _temporary_database() as url:
        before, current = "0183_import_aliases", "0184_video_library"
        _run_alembic("upgrade", url, before)
        _run_alembic("upgrade", url, current)
        asyncio.run(_execute(url, """
            INSERT INTO video_items (id, actor_id, subject_id, platform, source_key, title, author, details,
                saved, favorite, hidden, revision, progress, created_at, updated_at)
            VALUES ('test', 'actor', 'owner', 'bilibili', 'part', '街角', '作者', '{}',
                    true, false, false, 1, '{}', now(), now())
        """))
        with pytest.raises(RuntimeError, match="片库"):
            _run_alembic("downgrade", url, before)
        assert _current_version(url) == current
        assert asyncio.run(_fetch(url, "SELECT title FROM video_items"))[0][0] == "街角"
        asyncio.run(_execute(url, "DELETE FROM video_items"))
        _run_alembic("downgrade", url, before)
        _run_alembic("upgrade", url, current)
        assert _current_version(url) == current


def test_video_review_upgrade_preserves_unattributed_observations() -> None:
    with _temporary_database() as url:
        before, current = "0184_video_library", "0185_video_review"
        _run_alembic("upgrade", url, before)
        asyncio.run(_execute(url, """
            INSERT INTO video_items (id, actor_id, subject_id, platform, source_key, title, author, details,
                saved, favorite, hidden, revision, progress, created_at, updated_at)
            VALUES ('clip', 'actor', 'owner', 'douyin', 'album', '傍晚', '作者', '{}',
                    false, false, false, 1, '{}', now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO video_observations (id, item_id, activity_id, evidence, created_at)
            VALUES ('old', 'clip', 'visit', '{"note":"天色暗了"}', now())
        """))
        _run_alembic("upgrade", url, current)
        row = asyncio.run(_fetch(url, "SELECT persona_id, media_grant FROM video_observations"))[0]
        assert tuple(row) == (None, None)
        _run_alembic("downgrade", url, before)
        assert asyncio.run(_fetch(url, "SELECT evidence->>'note' FROM video_observations"))[0][0] == "天色暗了"
        _run_alembic("upgrade", url, current)
        asyncio.run(_execute(url, "UPDATE video_observations SET persona_id='persona', media_grant='[1,0]'"))
        with pytest.raises(RuntimeError, match="视频记录"):
            _run_alembic("downgrade", url, before)
        assert _current_version(url) == current
        assert asyncio.run(_fetch(url, "SELECT count(*) FROM video_observations WHERE persona_id='persona'"))[0][0] == 1


@pytest.mark.parametrize("start", ["0175_voice_calls", "0185_video_review"])
def test_voice_video_merge_keeps_existing_records(start: str) -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, start)
        if start == "0175_voice_calls":
            asyncio.run(_execute(url, """
                INSERT INTO call_voice_versions (id, actor_id, provider_id, workspace, target_model, source_kind,
                    alias, sealed_voice_id, verified_revision, authorized_by, created_at)
                VALUES ('sample', 'actor', 'provider', 'default', 'model', 'custom',
                        '清晨', 'sealed', '1', 'owner', now())
            """))
            query = "SELECT alias FROM call_voice_versions WHERE id = 'sample'"
        else:
            asyncio.run(_execute(url, """
                INSERT INTO video_items (id, actor_id, subject_id, platform, source_key, title, author, details,
                    saved, favorite, hidden, revision, progress, created_at, updated_at)
                VALUES ('clip', 'actor', 'owner', 'bilibili', 'part', '清晨', '作者', '{}',
                        true, false, false, 1, '{}', now(), now())
            """))
            query = "SELECT title FROM video_items WHERE id = 'clip'"

        for _ in range(2):
            _run_alembic("upgrade", url, "head")
            assert _current_version(url) == _chain().head
            assert asyncio.run(_fetch(url, query)) == [("清晨",)]
            tables = asyncio.run(_fetch(url, "SELECT to_regclass('call_voice_versions'), to_regclass('video_reviews')"))
            assert tuple(tables[0]) == ("call_voice_versions", "video_reviews")


def test_topic_scope_upgrade_preserves_old_choices_and_guards_a_lossy_downgrade() -> None:
    before, current = "0186_merge_voice_video", "0187_topic_scope"
    with _fresh_db_at(before) as url:
        asyncio.run(_execute(url, """
            INSERT INTO relationship_preferences
                (id, actor_id, subject_id, scope, kind, key, text, state, created_at, updated_at)
            VALUES ('topic', 'actor', 'owner', 'private', 'boundary', '旧话题', '旅行', 'active', now(), now()),
                   ('word', 'actor', 'guest', 'group', 'expression', '晚安', '晚安', 'pending', now(), now()),
                   ('named', 'actor', 'owner', 'group', 'boundary', '旅行', '旅行', 'active', now(), now()),
                   ('same', 'actor', 'owner', 'group', 'boundary', '旧名', '旅行', 'disabled', now(), now())
        """))
        query = "SELECT id, text, state FROM relationship_preferences ORDER BY id"
        original = asyncio.run(_fetch(url, query))
        _run_alembic("upgrade", url, current)
        assert asyncio.run(_fetch(url, query)) == original
        keys = "SELECT key FROM relationship_preferences WHERE id='topic'"
        assert asyncio.run(_fetch(url, keys)) == [("旅行",)]
        conflict = "SELECT key FROM relationship_preferences WHERE scope='group' ORDER BY id"
        assert asyncio.run(_fetch(url, conflict)) == [("旅行",), ("旧名",), ("晚安",)]
        scope = "SELECT proactive_only FROM relationship_preferences WHERE id='topic'"
        assert asyncio.run(_fetch(url, scope)) == [(None,)]
        _run_alembic("downgrade", url, before)
        assert asyncio.run(_fetch(url, query)) == original
        _run_alembic("upgrade", url, current)
        asyncio.run(_execute(url, "UPDATE relationship_preferences SET proactive_only=true WHERE id='topic'"))
        with pytest.raises(RuntimeError, match="仅限主动提起"):
            _run_alembic("downgrade", url, before)
        assert _current_version(url) == current
        assert asyncio.run(_fetch(url, scope)) == [(True,)]
        assert asyncio.run(_fetch(url, query)) == original


def test_native_private_receivers_are_backfilled_only_with_unambiguous_evidence() -> None:
    with _fresh_db_at("0187_topic_scope") as url:
        asyncio.run(_execute(url, """
            INSERT INTO subjects (id, display_name, proof_level, created_at, updated_at)
            VALUES ('me', '小鹿', 'password', now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO actor_accounts
                (id, connector_instance, external_account_id, subject_id, proof,
                 consent_revision, created_at, updated_at)
            SELECT val, 'qq', val, 'me', 'proven', 0, now(), now()
            FROM unnest(ARRAY['10001','10002','10003']) AS t(val)
        """))
        asyncio.run(_execute(url, """
            INSERT INTO connector_instances (scope, instance_id, display_name, created_at)
            VALUES ('onebot', 'verified', '收件号', now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO windows (id, actor_id, persona_id, subject_id, title, channel, visibility,
                archived, message_count, created_at, updated_at, connector_window_ref, origin_scope,
                origin_instance_id, origin_status, platform_account_ref)
            SELECT id, 'actor', 'p', 'me', '窗口', 'onebot', 'subject_private', false, 1, now(), now(),
                'qq:private:' || sender, 'onebot', 'verified', 'known', bot
            FROM (VALUES ('a','10001','31001'), ('b','10002','31001'), ('c','10002','31002')) AS t(id,sender,bot)
        """))
        stamps = "SELECT id, updated_at FROM actor_accounts ORDER BY id"
        before = asyncio.run(_fetch(url, stamps))
        _run_alembic("upgrade", url, "0188_qq_claims")
        assert asyncio.run(_fetch(url, stamps)) == before
        assert asyncio.run(_fetch(url, """
            SELECT id, private_route ->> 'receiver', private_route ->> 'unverified' FROM actor_accounts ORDER BY id
        """)) == [("10001", "31001", None), ("10002", None, "true"), ("10003", None, "true")]
        with pytest.raises(RuntimeError, match="旧版无法保留"):
            _run_alembic("downgrade", url, "0187_topic_scope")


def test_upgrade_freezes_only_existing_grants_and_keeps_the_local_source() -> None:
    with _fresh_db_at("0188_qq_claims") as url:
        for statement in (
            """INSERT INTO subjects (id, display_name, proof_level, created_at, updated_at)
                VALUES ('me', '小鹿', 'password', now(), now()), ('other', '小竹', 'password', now(), now())""",
            """INSERT INTO connector_instances (scope, instance_id, display_name, created_at)
                VALUES ('onebot', 'verified', '收件号', now())""",
            """INSERT INTO actor_accounts
                (id, connector_instance, external_account_id, subject_id, proof,
                 consent_revision, private_route, created_at, updated_at)
                SELECT val, 'qq', val, owner, 'proven', rev,
                    json_build_object('instance', 'verified', 'receiver', '31001', 'subject', owner), now(), now()
                FROM (VALUES ('10001','me',0), ('10002','me',1), ('10003','other',0)) AS t(val, owner, rev)""",
            """INSERT INTO windows (id, actor_id, persona_id, subject_id, title, channel, visibility,
                archived, message_count, created_at, updated_at, connector_window_ref, origin_scope,
                origin_instance_id, origin_status, platform_account_ref)
                SELECT id, 'actor', 'p', subject_id, '窗口', 'onebot', 'subject_private', false, 1, now(), now(),
                    'qq:private:' || id, 'onebot', 'verified', 'known', '31001' FROM actor_accounts""",
            """INSERT INTO session_policies (subject_id, mode, revision, created_at, updated_at)
                VALUES ('me','continuous',2,now(),now())""",
            """INSERT INTO consent_rules (id, subject_id, scope, granted, revision, created_at, updated_at)
                VALUES ('rule','me','memory.cross_device',true,1,now(),now())""",
        ):
            asyncio.run(_execute(url, statement))
        _run_alembic("upgrade", url, "0189_private_continuity")
        assert asyncio.run(_fetch(url, """
            SELECT subject_id, key, value ->> 'grant', value ->> 'binding', value ->> 'policy'
            FROM private_continuity, json_each(original) ORDER BY key
        """)) == [
            ("me", "10001", "rule", "10001", "2"), ("me", "10002", None, "10002", "2"),
            ("other", "10003", None, "10003", None),
        ]
        with pytest.raises(RuntimeError, match="已有按来源限定"):
            _run_alembic("downgrade", url, "0188_qq_claims")


def test_attachment_retention_migration_preserves_reference_and_remembers_deleted_evidence() -> None:
    with _fresh_db_at("0193_group_evidence") as url:
        for statement in (
            """INSERT INTO windows (id, actor_id, persona_id, subject_id, title, channel, visibility,
                 archived, message_count, created_at, updated_at)
                 VALUES ('w', 'actor', 'p', 'me', '读书群', 'onebot', 'group_scope', false, 1, now(), now())""",
            """INSERT INTO messages (id, window_id, role, text, sequence, state, origin,
                 attempt, attention_state, created_at) VALUES
                 ('msg', 'w', 'user', '图片', 1, 'completed', 'user_statement', 1, 'seen', now())""",
            """INSERT INTO media_evidence (id, actor_id, window_id, media_ref, dedupe_key, created_at, updated_at)
                 VALUES ('e', 'actor', 'w', 'image.png', 'key', now(), now())""",
            """INSERT INTO message_attachments (id, message_id, window_id, actor_id, ordinal, kind,
                 display_name, platform_ref, read_state, created_at, evidence_id)
                 VALUES ('photo','msg','w','actor',0,'image','图片',json_build_object('receiver','30001'),
                  'not_requested',now(),'e'), ('other','msg','w','actor',1,'image','图片',
                  json_build_object('receiver','30001'),'not_requested',now(),NULL)""",
        ):
            asyncio.run(_execute(url, statement))
        query = """SELECT id, platform_ref ->> 'receiver', platform_ref ->> 'evidence_bound', evidence_id
                   FROM message_attachments ORDER BY id"""
        stamp = "SELECT id, xmin::text FROM message_attachments ORDER BY id"
        before = asyncio.run(_fetch(url, stamp))
        _run_alembic("upgrade", url, "0194_attachment_retention")
        after = asyncio.run(_fetch(url, stamp))
        assert before[0] == after[0] and before[1] != after[1]
        assert asyncio.run(_fetch(url, query)) == [
            ("other", "30001", None, None), ("photo", "30001", "true", "e"),
        ]
        _run_alembic("downgrade", url, "0193_group_evidence")
        _run_alembic("upgrade", url, "0194_attachment_retention")
        assert asyncio.run(_fetch(url, stamp)) == after
        asyncio.run(_execute(url, "DELETE FROM media_evidence WHERE id='e'"))
        assert asyncio.run(_fetch(url, query))[-1] == ("photo", "30001", "true", None)
        with pytest.raises(RuntimeError, match="原图证据已清理"):
            _run_alembic("downgrade", url, "0193_group_evidence")
        assert _current_version(url) == "0194_attachment_retention"
