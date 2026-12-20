"""A frozen snapshot and a later grant check must not borrow each other's authority."""

from sqlalchemy import select

from ling.contracts.v1 import Visibility
from ling.domains.audience import AudienceSnapshot, visibility_set
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow
from tests.integration.conftest import TestEnv


async def test_cross_device_grant_only_extends_the_authorized_private_snapshot(logged_in: TestEnv):
    owner = logged_in.subject_id
    async with session_scope() as session:
        for scope in ("public", "actor_private", "subject_private", "admin_only"):
            session.add(MemoryRow(
                id=scope, kind="assertion", text=scope, subject_id=owner, visibility=scope,
                origin="user_statement", source_visibility="public",
            ))
        await ConsentService(session).grant(subject_id=owner, scope="memory.cross_device")

    async def snapshot(window: str) -> AudienceSnapshot:
        async with session_scope() as session:
            return await AudienceSnapshot.freeze(
                session, subject_id=owner, window_id=window, window_visibility=window,
            )

    private = await snapshot("subject_private")
    group = await snapshot("group_scope")
    async with session_scope() as session:
        await ConsentService(session).revoke(subject_id=owner, scope="memory.cross_device")
    after = await snapshot("subject_private")

    assert private.cross_device_granted and group.cross_device_granted and not after.cross_device_granted
    assert visibility_set(private) - visibility_set(after) == {Visibility.actor_private}
    async with session_scope() as session:
        for audience, expected in (
            (private, {"public", "subject_private", "actor_private"}),
            (group, {"public"}),
            (after, {"public", "subject_private"}),
        ):
            selected = await session.scalars(select(MemoryRow.id).where(
                MemoryRow.subject_id == owner, audience.memory_row_predicate(),
            ))
            assert set(selected) == expected
            rows = await session.scalars(select(MemoryRow).where(MemoryRow.subject_id == owner))
            assert {r.id for r in rows if audience.memory_row_visible(r)} == expected
