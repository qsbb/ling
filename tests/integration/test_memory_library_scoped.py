"""Live import permissions on the paged library route."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from ling.domains.memory import library
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    MemoryEpisode,
    MemoryImportForgetMarker,
    MemoryRow,
    Subject,
    User,
    utcnow,
)
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def test_library_uses_authenticated_account_pairs_for_count_and_page(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = logged_in.subject_id
    async with session_scope() as session:
        session.add_all([Subject(id="alias", merged_into=owner), Subject(id="other")])
        for key, subject, proof in (
            ("first", owner, "proven"), ("second", owner, "admin"),
            ("merged", "alias", "proven"), ("foreign", "other", "proven"),
            ("unverified", owner, "pending"),
        ):
            session.add(ActorAccount(
                id=key, connector_instance="fake", external_account_id=key,
                subject_id=subject, proof=proof,
            ))
        for key, account, source in (
            ("regular", "first", "first"), ("other_valid", "second", "second"),
            ("alias", "merged", "merged"), ("bad_pair", "first", "second"),
            ("bad_owner", "second", "first"), ("unverified", "unverified", "unverified"),
            ("wrong_binding", "foreign", "foreign"), ("other_subject", "first", "first"),
            ("forgotten", "first", "first"), ("local", None, None),
        ):
            session.add(MemoryRow(
                id=key, subject_id="other" if key == "other_subject" else owner,
                kind="assertion", text=f"orchard {key}", origin="user_statement",
                visibility="subject_private", import_key=key if account else None,
                import_source={"owner_qq": account} if account else None,
                source_account=f"fake:{source}" if source else None,
            ))
        session.add(MemoryImportForgetMarker(source_key="forgotten", subject_id=owner, forgotten_at=utcnow()))

    # A correlated per-row fallback gives the same JSON. Also verify which
    # branch is selected in the real list request, independently of wall time.
    original = library.active_source
    scopes = []

    def capture(model, **kwargs):
        if model is MemoryRow:
            scopes.append(kwargs.get("scoped_subject_id"))
        return original(model, **kwargs)

    monkeypatch.setattr(library, "active_source", capture)

    async def fetch(**kwargs):
        scopes.clear()
        response = await logged_in.client.get("/v1/memory", params={"view": "library", "limit": 50, **kwargs})
        assert response.status_code == 200, response.text
        assert scopes == [owner]
        return response.json()

    async def check(expected: set[str]) -> None:
        page = await fetch()
        assert {row["memory_id"] for row in page["memories"]} == expected
        assert page["total"] == len(expected) and not page["has_more"]

    await check({"regular", "other_valid", "alias", "local"})
    assert (await fetch(memory_id="regular"))["total"] == 1
    for denied in ("bad_pair", "bad_owner", "unverified", "wrong_binding", "other_subject", "forgotten"):
        assert (await fetch(memory_id=denied, include="all"))["memories"] == []
    first = await fetch(q="orchard", limit=2)
    last = await fetch(q="orchard", limit=2, offset=2)
    assert first["total"] == last["total"] == 4 and first["has_more"] and not last["has_more"]
    assert {m["memory_id"] for m in first["memories"] + last["memories"]} == {
        "regular", "other_valid", "alias", "local",
    }
    async with session_scope() as session:
        await session.execute(update(ActorAccount).where(ActorAccount.id == "first").values(revoked_at=utcnow()))
        session.add(User(id="alias-login", username="alias-login", password_hash="unused", subject_id="alias"))
    await check({"other_valid", "local"})
    assert (await fetch(memory_id="regular"))["total"] == 0
    assert (await fetch(memory_id="alias"))["total"] == 0
    async with session_scope() as session:
        await session.execute(update(ActorAccount).where(ActorAccount.id == "first").values(revoked_at=None))
    await check({"regular", "other_valid", "local"})
    assert (await fetch(memory_id="regular"))["total"] == 1


async def test_library_exact_id_cannot_fall_back_to_other_records(logged_in: TestEnv) -> None:
    from ling.domains.memory.purge import request_purge

    owner = logged_in.subject_id
    async with session_scope() as session:
        for key in ("first", "second", "expired", "archived", "withdrawn"):
            session.add(MemoryRow(
                id=key, subject_id=owner, kind="assertion", text=f"orchard {key}",
                origin="user_statement", visibility="subject_private",
                valid_until=utcnow() if key == "expired" else None,
                archived_at=utcnow() if key == "archived" else None,
                retracted=key == "withdrawn",
            ))
        # Identifiers are only unique inside a table.
        for key in ("first", "episode_only"):
            session.add(MemoryEpisode(
                id=key, subject_id=owner, window_id="window", summary=f"other {key}",
                origin="user_statement", visibility="subject_private",
            ))

    async def locate(key: str, **filters):
        response = await logged_in.client.get("/v1/memory", params={
            "view": "library", "memory_id": key, **filters,
        })
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total"] == len(page["memories"]) and not page["has_more"]
        return [(m["record_type"], m["memory_id"]) for m in page["memories"]]

    assert await locate("first") == [("memory", "first")]
    assert await locate("second", q="orchard") == [("memory", "second")]
    for key in ("missing", "episode_only", "expired", "archived", "withdrawn"):
        assert await locate(key) == []
    assert await locate("first", q="second") == []
    assert await locate("first", kind="episode") == []
    assert await locate("first", object_id="self") == []
    assert await locate("first", kind="knowledge") == []
    assert await locate("expired", include="all") == []
    assert await locate("archived", include="archived") == [("memory", "archived")]
    assert await locate("withdrawn", include="retracted") == [("memory", "withdrawn")]
    assert (await logged_in.client.get("/v1/memory?memory_id=first")).status_code == 422
    for invalid in ("", " ", "first/second", "a" * 65, "first\x00"):
        response = await logged_in.client.get("/v1/memory", params={"view": "library", "memory_id": invalid})
        assert response.status_code == 422
    duplicate = await logged_in.client.get("/v1/memory?view=library&memory_id=second&memory_id=first")
    assert duplicate.status_code == 422
    async with session_scope() as session:
        await request_purge(session, subject_id=owner)
    assert await locate("first") == []
