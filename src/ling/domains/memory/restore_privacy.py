"""Validate restored memory identities and reconcile subject-wide purge generations."""

from __future__ import annotations

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_decisions import Decision
from ling.domains.memory.purge import purge_subject, request_purge
from ling.infra.models import MemorySourceForgetMarker, Message, Subject, Window


class ForgottenSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(min_length=1, max_length=64)
    subject_id: str = Field(min_length=1, max_length=64)
    window_id: str = Field(min_length=1, max_length=64)
    turn_id: str = Field(min_length=1, max_length=64)
    forgotten_at: AwareDatetime


class ForgottenImport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    subject_id: str = Field(min_length=1, max_length=64)
    forgotten_at: AwareDatetime


class GroupCutoff(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(gt=0)
    before: AwareDatetime
    sections: dict[str, str]


class RestoredGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: str
    namespace: str
    external_id: str
    paused: bool
    primary: str | None
    held: set[str]
    forgotten: dict[str, GroupCutoff]
    request: str | None
    included: set[str]


class Directions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    directions: dict[str, str | None]


class RouteRestrictions(BaseModel):
    """The intersection of two versions, never a source of new grants."""

    model_config = ConfigDict(extra="forbid")
    accounts: dict[str, tuple[str, AwareDatetime]]
    revoked: set[str]
    claims: set[str]
    grants: dict[str, tuple[str, int, AwareDatetime | None]]
    modes: dict[str, tuple[str, int]]
    edges: dict[str, Directions]
    reviews: set[str]
    groups: dict[str, RestoredGroup]
    withdrawals: dict[str, tuple[str, AwareDatetime | None, AwareDatetime | None]]
    withdrawn_events: list[tuple[str, str]]


class ForgetState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routes: RouteRestrictions | None = None
    sources: list[ForgottenSource] = Field(default_factory=list)
    imports: list[ForgottenImport] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    generations: dict[str, int] = Field(default_factory=dict)


async def restore_generations(session: AsyncSession, state: ForgetState) -> None:
    for subject_id, generation in state.generations.items():
        stored = await session.scalar(select(Subject.forget_generation).where(Subject.id == subject_id))
        if stored is None or stored >= generation:
            continue
        request = await request_purge(session, subject_id=subject_id)
        await purge_subject(session, tombstone_id=request.tombstone_id)
        await session.execute(update(Subject).where(Subject.id == subject_id).values(
            forget_generation=generation,
        ))


async def needs_withdrawal(session: AsyncSession, marker: ForgottenSource) -> bool:
    saved = await session.get(MemorySourceForgetMarker, marker.message_id)
    source = await session.get(Message, marker.message_id)
    if source is not None:
        window = await session.get(Window, source.window_id)
        private = (
            window is not None and window.subject_id == marker.subject_id
            and window.visibility in {"subject_private", "window_private"}
        )
        owner = (
            source.role == "user" and source.sender_subject_id == marker.subject_id
        ) or (private and source.role in {"user", "actor"} and source.sender_subject_id is None)
        if not owner or source.window_id != marker.window_id or (source.turn_id or source.id) != marker.turn_id:
            raise ValueError("restored_memory_source_identity_mismatch")
    return saved is None or (source is not None and source.memory_hidden_at is None)


if __name__ == "__main__":
    # An outdated restore script must not report success without applying the markers.
    raise SystemExit("遗忘恢复入口已更新，请使用配套的恢复程序")
