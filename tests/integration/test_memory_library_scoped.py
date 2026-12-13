"""Live import permissions on the paged library route."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from ling.domains.memory import library
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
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
    async with session_scope() as session:
        await session.execute(update(ActorAccount).where(ActorAccount.id == "first").values(revoked_at=None))
    await check({"regular", "other_valid", "local"})
