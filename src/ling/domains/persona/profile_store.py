"""Editing and publishing role profiles while keeping source material private."""

from __future__ import annotations

import builtins
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.persona.profile import PersonaProfile, ProfileEntry
from ling.domains.persona.service import PersonaService, PersonaView, current_profile_sources
from ling.infra.models import PersonaProfileDraft, PersonaProfileVersion, Subject, utcnow
from ling.settings.window_policy import lock_dialogue_config


class ProfileError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProfileAuthor:
    actor_id: str
    user_id: str
    subject_id: str


class ProfileStore:
    def __init__(self, session: AsyncSession, author: ProfileAuthor) -> None:
        self.session = session
        self.author = author

    async def _generation(self) -> int:
        generation = await self.session.scalar(
            select(Subject.forget_generation).where(Subject.id == self.author.subject_id),
        )
        if generation is None:
            raise ProfileError("profile_not_found")
        return generation

    def _drafts(self):
        return select(PersonaProfileDraft).where(
            PersonaProfileDraft.actor_id == self.author.actor_id,
            PersonaProfileDraft.author_user_id == self.author.user_id,
            PersonaProfileDraft.author_subject_id == self.author.subject_id,
            PersonaProfileDraft.withdrawn_at.is_(None),
        )

    async def list(self) -> list[PersonaProfileDraft]:
        return list(await self.session.scalars(
            self._drafts()
            .where(
                PersonaProfileDraft.published_revision.is_(None),
                PersonaProfileDraft.forget_generation == await self._generation(),
            )
            .order_by(PersonaProfileDraft.updated_at.desc())
            .limit(50),
        ))

    async def get(self, draft_id: str, *, lock: bool = False) -> PersonaProfileDraft:
        query = self._drafts().where(
            PersonaProfileDraft.id == draft_id,
            PersonaProfileDraft.forget_generation == await self._generation(),
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        row = await self.session.scalar(query)
        if row is None:
            raise ProfileError("profile_not_found")
        return row

    async def create(self, *, draft_id: str, persona_id: str | None, display_name: str) -> PersonaProfileDraft:
        base = await PersonaService(self.session).get(persona_id) if persona_id else None
        row = PersonaProfileDraft(
            id=draft_id,
            actor_id=self.author.actor_id,
            author_user_id=self.author.user_id,
            author_subject_id=self.author.subject_id,
            forget_generation=await self._generation(),
            persona_id=persona_id,
            base_revision=base.revision if base else None,
            revision=1,
            display_name=base.display_name if base else display_name.strip(),
            profile=(base.profile if base and base.profile else PersonaProfile()).model_dump(mode="json"),
            import_state={},
        )
        self.session.add(row)
        await self.session.flush()
        return row

    @staticmethod
    def require_editable(row: PersonaProfileDraft, expected_revision: int) -> None:
        if row.revision != expected_revision or row.published_revision is not None:
            raise ProfileError("profile_draft_changed")

    @staticmethod
    def save(
        row: PersonaProfileDraft, *, expected_revision: int, profile: PersonaProfile, display_name: str,
    ) -> None:
        ProfileStore.require_editable(row, expected_revision)
        stored = {entry.id: entry for entry in PersonaProfile.model_validate(row.profile).entries}
        entries = []
        for entry in profile.entries:
            prior = stored.get(entry.id)
            if prior is None:
                candidate = row.import_state.get("candidates", {}).get(entry.id)
                if candidate:
                    prior = ProfileEntry.model_validate(candidate["entry"])
            source = prior.source_id if prior else None
            private = prior.source_private if prior else False
            entries.append(entry.model_copy(update={
                "source_id": source, "source_private": private,
                "audience": "owner" if private else entry.audience,
            }))
        row.profile = profile.model_copy(update={"entries": tuple(entries)}).model_dump(mode="json")
        row.display_name = display_name.strip()
        row.revision += 1
        row.updated_at = utcnow()

    async def active_draft_profile(self, row: PersonaProfileDraft) -> PersonaProfile:
        profile = PersonaProfile.model_validate(row.profile)
        previous_sources: set[str] = set()
        if row.persona_id:
            current = await current_profile_sources(self.session, profile, persona_id=row.persona_id)
            previous_sources = {entry.id for entry in current.entries}
        return profile.model_copy(update={
            "entries": tuple(
                entry for entry in profile.entries
                if not entry.source_id or entry.source_id == row.id or entry.id in previous_sources
            ),
        })

    async def _remember(self, view: PersonaView) -> None:
        if await self.session.get(PersonaProfileVersion, (view.persona_id, view.revision)) is None:
            self.session.add(PersonaProfileVersion(
                persona_id=view.persona_id,
                revision=view.revision,
                display_name=view.display_name,
                profile=view.profile.model_dump(mode="json") if view.profile is not None else None,
            ))

    async def publish(self, draft_id: str, expected_revision: int) -> tuple[str, int]:
        await lock_dialogue_config(self.session)
        row = await self.get(draft_id, lock=True)
        if row.revision == expected_revision and row.published_revision is not None and row.persona_id:
            return row.persona_id, row.published_revision
        self.require_editable(row, expected_revision)
        if not row.display_name.strip():
            raise ProfileError("profile_name_required")
        profile = await self.active_draft_profile(row)
        service = PersonaService(self.session)
        if row.persona_id:
            base = await service.get(row.persona_id)
            if base.revision != row.base_revision:
                raise ProfileError("profile_base_changed")
            await self._remember(base)
            view = await service.update(
                persona_id=base.persona_id, expected_revision=base.revision,
                display_name=row.display_name, profile=profile,
            )
        else:
            view = await service.create(display_name=row.display_name, profile=profile)
        row.persona_id = view.persona_id
        row.published_revision = view.revision
        await self._remember(view)
        await self.session.flush()
        return view.persona_id, view.revision

    async def versions(self, persona_id: str) -> builtins.list[PersonaProfileVersion]:
        await PersonaService(self.session).get(persona_id)
        return list(await self.session.scalars(
            select(PersonaProfileVersion)
            .where(PersonaProfileVersion.persona_id == persona_id)
            .order_by(PersonaProfileVersion.revision.desc())
            .limit(50),
        ))

    async def source_drafts(self, persona_id: str, revisions: builtins.list[int]) -> dict[int, str]:
        rows = await self.session.scalars(self._drafts().where(
            PersonaProfileDraft.persona_id == persona_id,
            PersonaProfileDraft.published_revision.in_(revisions),
            PersonaProfileDraft.forget_generation == await self._generation(),
        ))
        return {
            row.published_revision: row.id for row in rows
            if row.published_revision is not None and row.import_state
        }

    async def restore(self, persona_id: str, *, revision: int, expected_revision: int) -> PersonaView:
        await lock_dialogue_config(self.session)
        version = await self.session.get(PersonaProfileVersion, (persona_id, revision))
        if version is None:
            raise ProfileError("profile_not_found")
        service = PersonaService(self.session)
        current = await service.get(persona_id)
        if current.revision != expected_revision:
            raise ProfileError("profile_base_changed")
        await self._remember(current)
        profile = await current_profile_sources(
            self.session, PersonaProfile.model_validate(version.profile or {}), persona_id=persona_id,
        )
        updated = await service.update(
            persona_id=persona_id, expected_revision=current.revision,
            display_name=version.display_name, profile=profile,
        )
        await self._remember(updated)
        return updated

    async def withdraw(self, draft_id: str) -> None:
        await lock_dialogue_config(self.session)
        row = await self.get(draft_id, lock=True)
        row.withdrawn_at = utcnow()
        await self.session.flush()
        if row.persona_id and row.published_revision is not None and row.import_state:
            service = PersonaService(self.session)
            view = await service.get(row.persona_id)
            await service.update(persona_id=row.persona_id, profile=view.profile)
