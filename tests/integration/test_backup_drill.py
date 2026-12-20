"""Exercise the two shell scripts on real, disposable PostgreSQL databases."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tarfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ling.capabilities.delivery import DeliveryOutcome, DeliveryService
from ling.config import Settings
from ling.contracts.v1 import DeliveryState, OperationState, Visibility
from ling.domains.activity.service import ActivityService
from ling.domains.conversation.service import ConversationService
from ling.domains.media.assets import AssetNotFound, GeneratedMediaService
from ling.domains.media.exports import ExportDenied
from ling.domains.memory.restore_privacy import ForgetState, ForgottenSource
from ling.domains.memory.service import MemoryService
from ling.infra.models import (
    MediaEvidenceRow,
    MemoryRow,
    MemorySourceForgetMarker,
    Operation,
    OutboxEvent,
    ProviderCredential,
    Subject,
)
from ling.infra.security import SecretBox
from ling.kernel.forget_source import forget_source
from ling.kernel.restore_privacy import replay_forgetting
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage
from tests.integration.test_delivery import FakeConnector
from tests.integration.test_migrations import _database_url, _execute, _fetch, _run_alembic

SCRIPTS = Path(__file__).resolve().parents[2] / "deploy" / "backup"
OWNER = "drill-reader"
MEDIA = b"uploaded fixture"
AUDIO = b"generated fixture"


@contextmanager
def _database() -> Iterator[str]:
    """Never reuse or reset a named database, even if a random name collides."""
    base = os.environ["LING_TEST_DATABASE_URL"]
    target = make_url(base)
    if (
        target.drivername != "postgresql+asyncpg"
        or target.username != "ling"
        or target.host != "127.0.0.1"
        or target.port != 55432
        or target.database != "ling_test"
        or target.query
    ):
        pytest.fail("恢复测试只允许通过本机隔离测试库 ling_test 建库")
    name = f"ling_{uuid.uuid4().hex}_drill"
    query = f"SELECT oid FROM pg_database WHERE datname = '{name}'"
    if asyncio.run(_fetch(base, query)):
        pytest.fail("随机演练库已存在")
    asyncio.run(_execute(base, f'CREATE DATABASE "{name}" TEMPLATE template0'))
    created = asyncio.run(_fetch(base, query))
    print(f"created {name} {created}")
    try:
        yield _database_url(base, name)
    finally:
        if not created or asyncio.run(_fetch(base, query)) != created:
            pytest.fail("演练库标识已变动，停止清理")
        asyncio.run(_execute(base, f'DROP DATABASE "{name}" WITH (FORCE)'))
        assert not asyncio.run(_fetch(base, query))
        print(f"removed {name}")


def _run(root: Path, url: str, *args: str | Path) -> subprocess.CompletedProcess[str]:
    # Explicit environment: no inherited Compose, libpq or application settings.
    env = {
        "HOME": str(root),
        "TMPDIR": str(root),
        "PATH": os.environ["PATH"],
        "LING_DATABASE_URL": url,
        "LING_DATA_DIR": str(root / "data"),
        "LING_BACKUP_VIA_COMPOSE": "0",
        "PGCLIENTENCODING": "UTF8",
    }
    result = subprocess.run(
        ["bash", SCRIPTS / args[0], *args[1:]],
        env=env,
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=120,
    )
    print(result.stdout)
    return result


def _backup(root: Path, url: str, name: str) -> Path:
    out = root / name
    run = _run(root, url, "backup.sh", out)
    assert run.returncode == 0, run.stdout
    (dump,) = out.glob("ling-*.dump")
    return dump


def _restore(dump: Path, url: str) -> subprocess.CompletedProcess[str]:
    return _run(dump.parent.parent, url, "restore_drill.sh", "--into-empty-db", dump, url)


def _legacy_history(url: str) -> None:
    _run_alembic("upgrade", url, "0166_console_retention")
    for statement in (
        "INSERT INTO actor_states (actor_id, persona_id, revision) VALUES ('actor_ling','reader',2)",
        """INSERT INTO actor_events (
            id, actor_id, persona_id, type, origin, visibility, occurred_at, observed_at, revision, payload
        ) SELECT id, 'actor_ling', 'reader', 'persona.updated', 'user_statement',
                 'subject_private', now(), now(), 2, json_build_object('source',id)
          FROM (VALUES ('event_b'),('event_a')) AS legacy(id)""",
        "CREATE TABLE drill_links (event_id varchar(64) REFERENCES actor_events(id))",
        "INSERT INTO drill_links SELECT id FROM actor_events",
    ):
        asyncio.run(_execute(url, statement))
    _run_alembic("upgrade", url, "head")


def _timeline(url: str) -> None:
    events = """
        SELECT id, original_revision, revision, payload->>'source'
        FROM actor_events JOIN drill_links ON event_id=id ORDER BY id
    """
    actor = """
        SELECT persona_id, revision, original_revision FROM actor_states WHERE actor_id='actor_ling'
    """
    assert asyncio.run(_fetch(url, events)) == [("event_a", 2, 2, "event_a"), ("event_b", 2, 3, "event_b")]
    assert asyncio.run(_fetch(url, actor)) == [("reader", 3, 2)]


async def _part(session: AsyncSession, connector: FakeConnector) -> DeliveryOutcome:
    return await DeliveryService(session).deliver(
        connector=connector,
        actor_id="actor_ling",
        subject_id=OWNER,
        plan_id="reading",
        part_ordinal=1,
        message=OutboundMessage(
            operation_id="draft", window_ref="reader", text="我看到第二章了", is_group=False
        ),
    )


async def _seed(url: str, data: Path) -> tuple[str, str, str]:
    engine = create_async_engine(url)
    try:
        (data / "media").mkdir(parents=True)
        original = data / "media" / "upload.bin"
        original.write_bytes(MEDIA)
        box = SecretBox(Settings(data_dir=data, database_url=url, root_key=""))
        async with async_sessionmaker(engine).begin() as session:
            session.add(Subject(id=OWNER))
            session.add(
                ProviderCredential(id="key", provider_id="local", ciphertext=box.encrypt("fixture"))
            )
            conversation = ConversationService(session, persona_id="reader")
            window = (await conversation.create_window(subject_id=OWNER)).id
            for name, sentence in (
                ("before", "原来的书店地址"),
                ("after", "新的书店地址"),
                ("keep", "我喜欢书店的陶器"),
            ):
                message = await conversation.add_message(
                    window,
                    role="user",
                    text=sentence,
                    turn_id=name,
                    sender_subject_id=OWNER,
                )
                session.add(
                    MemoryRow(
                        id=name,
                        subject_id=OWNER,
                        kind="assertion",
                        text=sentence,
                        turn_id=name,
                        origin="user_statement",
                        visibility="subject_private",
                        source_message_id=message.message_id,
                        source_event_ids=[f"message:{message.message_id}"],
                        source_window_id=window,
                    )
                )
            session.add(
                OutboxEvent(
                    id="extract",
                    subject_id=OWNER,
                    topic="memory.extract",
                    payload={"turn_id": "after"},
                )
            )
            session.add(
                MemoryRow(
                    id="withdrawn",
                    subject_id=OWNER,
                    kind="assertion",
                    text="别再提书店电话",
                    origin="user_statement",
                    visibility="subject_private",
                )
            )
            await session.flush()
            assert await forget_source(session, subject_id=OWNER, memory_id="before")
            assert await MemoryService(session).retract("withdrawn", reason="withdrawal")
            activities = ActivityService(session)
            reading = await activities.propose(kind="reading")
            await activities.transition(reading.activity_id, "running", checkpoint={"page": 42})
            session.add(
                MediaEvidenceRow(
                    id="original",
                    actor_id="actor_ling",
                    window_id=window,
                    subject_id=OWNER,
                    media_ref=f"file:{original}",
                    dedupe_key="upload",
                )
            )
            service = GeneratedMediaService(session, data_dir=data, root_key=b"x" * 32)
            # The original digest has expired, but a different window still has a grant.
            first = await service.save_bytes(
                AUDIO, actor_id="actor_ling", window_id="old", retention_seconds=-1
            )
            asset = await service.save_bytes(
                AUDIO, actor_id="actor_ling", window_id=window, retention_days=0
            )
            assert first.digest == asset.digest and first.asset_id != asset.asset_id
            with pytest.raises(AssetNotFound):
                await service.view(first.digest)
            # A fully expired recording can already have been removed by cleanup.
            expired = await service.save_bytes(
                b"expired", actor_id="actor_ling", window_id="old", retention_seconds=-1
            )
            (data / expired.relative_path).unlink()
            platform = FakeConnector(
                raise_error=ChannelError(ChannelErrorKind.uncertain, "timeout")
            )
            sent = await _part(session, platform)
            assert sent.state == OperationState.uncertain and not sent.skipped
            assert [m.operation_id for m in platform.sent] == [sent.operation_id]
            return window, asset.asset_id, sent.operation_id
    finally:
        await engine.dispose()


async def _forget_after_backup(url: str) -> ForgetState:
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine).begin() as session:
            assert await forget_source(session, subject_id=OWNER, memory_id="after")
            rows = await session.scalars(select(MemorySourceForgetMarker))
            state = ForgetState(
                sources=[ForgottenSource.model_validate(r, from_attributes=True) for r in rows]
            )
            assert {m.turn_id for m in state.sources} == {"before", "after"}
            return ForgetState.model_validate_json(state.model_dump_json())
    finally:
        await engine.dispose()


async def _check_application(
    url: str,
    data: Path,
    state: ForgetState,
    window: str,
    asset: str,
    operation: str,
) -> None:
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            # The dump has the original withdrawal, but predates the second one.
            assert set(await session.scalars(select(MemorySourceForgetMarker.turn_id))) == {
                "before"
            }
            assert await session.get(MemoryRow, "after")
            withdrawn = await session.get(MemoryRow, "withdrawn")
            assert withdrawn is not None and withdrawn.retracted
            op = await session.get(Operation, operation)
            assert op is not None and op.state == "uncertain"
        for _ in range(2):
            async with sessions.begin() as session:
                await replay_forgetting(session, state)
        async with sessions.begin() as session:
            assert set(await session.scalars(select(MemorySourceForgetMarker.turn_id))) == {
                "before",
                "after",
            }
            messages = await ConversationService(session).messages_for_prompt(window)
            assert [m.text for m in messages] == ["我喜欢书店的陶器"]
            assert set(await session.scalars(select(MemoryRow.id))) == {"keep", "withdrawn"}
            pending = await session.get(OutboxEvent, "extract")
            assert pending is not None and pending.state == "cancelled"
            recalled = await MemoryService(session).recall(
                subject_id=OWNER,
                query="书店",
                visibility_allow={Visibility.subject_private},
                record_log=False,
            )
            assert [hit.memory_id for hit in recalled.hits] == ["keep"]
            (reading,) = await ActivityService(session).scheduled()
            assert (reading.kind, reading.checkpoint, reading.state) == (
                "reading",
                {"page": 42},
                "running",
            )
            box = SecretBox(Settings(data_dir=data, database_url=url, root_key=""))
            credential = await session.get(ProviderCredential, "key")
            assert credential is not None
            assert (
                credential.provider_id == "local"
                and box.decrypt(credential.ciphertext) == "fixture"
            )
            service = GeneratedMediaService(session, data_dir=data, root_key=b"x" * 32)
            restored_asset = await service.view(asset)
            with pytest.raises(AssetNotFound):
                await service.view(restored_asset.digest)
            assert (
                await service.read_for_window(
                    asset,
                    requester_actor="actor_ling",
                    requester_window=window,
                )
                == AUDIO
            )
            with pytest.raises(ExportDenied):
                await service.read_for_window(
                    asset, requester_actor="actor_ling", requester_window="unrelated"
                )

        for receipt, expected in (
            (DeliveryState.uncertain, OperationState.uncertain),
            (DeliveryState.delivered, OperationState.succeeded),
        ):
            connector = FakeConnector(receipt_state=receipt)
            async with sessions.begin() as session:
                result = await DeliveryService(session).reconcile(connector, operation)
                assert connector.queried == [operation] and result.state == expected
            async with sessions.begin() as session:
                replay = await _part(session, connector)
                assert not connector.sent and replay.skipped
                assert replay.operation_id == operation and replay.state == expected
                assert replay.delivered == (receipt == DeliveryState.delivered)
    finally:
        await engine.dispose()


async def _backup_with_temporary_table(root: Path, url: str) -> Path:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("CREATE TEMP TABLE draft_only AS SELECT 1 AS draft"))
            await connection.commit()
            assert await connection.scalar(text("SELECT draft FROM draft_only")) == 1
            return _backup(root, url, "snapshot")
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    for tool in ("psql", "pg_dump", "pg_restore"):
        if shutil.which(tool) is None:
            pytest.skip(f"恢复演练需要 {tool}")
    for key in list(os.environ):
        if key.startswith(("PG", "LING_EMBEDDING_", "LING_RERANK_")):
            monkeypatch.delenv(key)


def test_drill_restores_a_live_timeline_without_repeating_a_delivery(tmp_path: Path) -> None:
    """Reconcile a real restored operation before retrying the exact same reply."""
    with _database() as source:
        _legacy_history(source)
        _timeline(source)
        data = tmp_path / "data"
        facts = asyncio.run(_seed(source, data))
        dump = asyncio.run(_backup_with_temporary_table(tmp_path, source))
        (tomb,) = dump.parent.glob("tombstones-*.txt")
        assert tomb.read_text().startswith("withdrawn|")
        state = asyncio.run(_forget_after_backup(source))
        # Take the originals offline. References must be served from the archive.
        data.rename(tmp_path / "source-offline")
        data.mkdir()
        (archive,) = dump.parent.glob("media-*.tar")
        shutil.copyfile(dump.parent / "keys" / "root.key", data / "root.key")
        with tarfile.open(archive) as media:
            media.extractall(data, filter="data")
        assert (data / "media" / "upload.bin").read_bytes() == MEDIA
        with _database() as restored:
            run = _restore(dump, restored)
            assert run.returncode == 0, run.stdout
            assert "备份记录 1 条，恢复后 1 条" in run.stdout
            assert "生成媒体 1 条" in run.stdout
            _timeline(restored)
            assert asyncio.run(
                _fetch(restored, "SELECT count(*) FROM pg_class WHERE relname='draft_only'")
            ) == [(0,)]
            asyncio.run(_check_application(restored, data, state, *facts))
            occupied = _restore(dump, restored)
            assert occupied.returncode != 0 and "空库" in occupied.stdout
            _run_alembic("downgrade", restored, "0166_console_retention")
            old_events = "SELECT id, revision FROM actor_events JOIN drill_links ON event_id=id ORDER BY id"
            old_state = "SELECT revision FROM actor_states WHERE actor_id='actor_ling'"
            assert asyncio.run(_fetch(restored, old_events)) == [("event_a", 2), ("event_b", 2)]
            assert asyncio.run(_fetch(restored, old_state)) == [(2,)]
            _run_alembic("upgrade", restored, "head")
            _timeline(restored)

        # Both incomplete archives are genuine exports with their own matching hashes.
        for directory in ("media", "generated_media"):
            (data / directory).rename(tmp_path / directory)
            incomplete = _backup(tmp_path, source, "missing-" + directory)
            with _database() as restored:
                failed = _restore(incomplete, restored)
                assert failed.returncode != 0 and f"缺失：{directory}/" in failed.stdout, failed.stdout
            (tmp_path / directory).rename(data / directory)


def test_drill_detects_incomplete_snapshots_with_valid_hashes(tmp_path: Path) -> None:
    with _database() as source:
        _run_alembic("upgrade", source, "head")
        data = tmp_path / "data"
        data.mkdir()
        SecretBox(Settings(data_dir=data, database_url=source, root_key=""))
        dump = _backup(tmp_path, source, "no-tombs")
        assert next(dump.parent.glob("tombstones-*.txt")).read_bytes() == b""
        with _database() as restored:
            run = _restore(dump, restored)
            assert run.returncode == 0 and "备份记录 0 条，恢复后 0 条" in run.stdout
        for table in ("media_evidence", "idempotency_keys"):
            asyncio.run(_execute(source, f"ALTER TABLE {table} RENAME TO omitted"))
            dump = _backup(tmp_path, source, table)
            with _database() as restored:
                run = _restore(dump, restored)
                assert run.returncode != 0 and table in run.stdout, run.stdout
            asyncio.run(_execute(source, f"ALTER TABLE omitted RENAME TO {table}"))
