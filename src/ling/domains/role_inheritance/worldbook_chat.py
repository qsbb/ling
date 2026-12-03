"""Share a specific approved worldbook summary with one owner Web window."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.role_inheritance.extraction import eligible_text
from ling.infra.models import (
    ConversationAttemptSnapshot,
    DialogueConfigGuard,
    Persona,
    Subject,
    User,
    Window,
    WindowDialogueOverride,
)
from ling.infra.worldbook_scope import WorldbookChatGrant as Grant
from ling.models.router import ModelRouter
from ling.ports.audience import FreezeAudience
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelError

LIMIT = 48
MAX_PER_TURN = 3
PROFILE = "dialogue.fast"


@dataclass(frozen=True)
class Scope:
    actor: str
    owner_user: str
    subject: str
    window: str
    persona: str
    persona_revision: int
    window_revision: int
    policy_revision: int
    generation: int
    readable: bool


@dataclass(frozen=True)
class Pin:
    model_ref: str
    provider: str
    model: str
    destination: str


@dataclass(frozen=True)
class Item:
    batch_id: str
    claim_id: str
    source_revision: int
    worldline: str
    text: str
    keys: tuple[str, ...]
    awareness: str


@dataclass(frozen=True)
class AuthorizedItem:
    item: Item
    grant_revision: int


class WorldbookUnavailable(ValueError):
    pass


def model_pin(router: ModelRouter, config: EffectiveConfig) -> Pin:
    if config.dialogue.tools_enabled or config.dialogue.voice.kind is not None:
        raise WorldbookUnavailable("text_only")
    try:
        target, _ = router.resolve(config, PROFILE)
        provider = config.providers[target.provider_id]
        host = urlsplit(provider.base_url or "").hostname or provider.kind
    except (ModelError, ValueError, KeyError) as exc:
        raise WorldbookUnavailable("model_unavailable") from exc
    model_ref = hashlib.sha256(json.dumps([
        "ordinary-worldbook", config.revision, provider.provider_id, provider.kind,
        provider.base_url, target.model_id,
    ], ensure_ascii=False).encode()).hexdigest()
    return Pin(model_ref, provider.provider_id, target.model_id, host)


async def scope_for(
    session: AsyncSession, *, freeze_audience: FreezeAudience,
    window_id: str, subject_id: str, actor_id: str, persona_id: str,
    persona_revision: int | None, window_revision: int, owner_user: str | None = None,
) -> Scope:
    if not persona_id or persona_revision is None:
        raise WorldbookUnavailable("scope_unavailable")
    stmt = select(Subject.forget_generation, User.id, Persona.revision, Window.visibility,
                  WindowDialogueOverride.revision).select_from(Window).join(
        Subject, Subject.id == Window.subject_id,
    ).join(User, User.subject_id == Subject.id).join(
        Persona, Persona.id == persona_id,
    ).outerjoin(WindowDialogueOverride, WindowDialogueOverride.window_id == Window.id).where(
        Window.id == window_id, Window.subject_id == subject_id, Window.actor_id == actor_id,
        Window.channel == "web", Window.visibility.in_(("subject_private", "window_private")),
        Window.archived.is_(False), Subject.merged_into.is_(None), User.role == "owner",
        User.disabled.is_(False), User.must_change_password.is_(False),
    )
    if owner_user is not None:
        stmt = stmt.where(User.id == owner_user)
    rows = (await session.execute(stmt.limit(2))).all()
    if len(rows) != 1:
        raise WorldbookUnavailable("scope_unavailable")
    generation, user_id, actual_persona_revision, visibility, override_revision = rows[0]
    if actual_persona_revision != persona_revision or (override_revision or 0) != window_revision:
        raise WorldbookUnavailable("scope_changed")
    audience = await freeze_audience(
        session, subject_id=subject_id, window_id=window_id, window_visibility=visibility,
    )
    return Scope(actor_id, user_id, subject_id, window_id, persona_id, persona_revision,
                 window_revision, audience.revision, generation, audience.allows_long_term_memory())


# Stay inside the approved projection. PostgreSQL selects the summary fields,
# not the stored draft, snippets/quotes, whole raw source, or other literary lanes.
_CANDIDATES = """
SELECT r.id AS batch_id, r.revision AS source_revision, coalesce(r.draft->>'worldline', r.id) AS worldline,
       c->>'id' AS claim_id, c->>'text' AS text, c->'keys' AS keys, c->>'awareness' AS awareness
FROM role_inheritance_batches r
CROSS JOIN LATERAL json_array_elements(CASE WHEN json_typeof(r.draft->'claims') = 'array'
                     THEN r.draft->'claims' ELSE '[]'::json END) AS c
WHERE r.actor_id = :actor AND r.owner_subject_id = :subject AND r.owner_user_id = :owner_user
  AND r.persona_id = :persona AND r.forget_generation = :generation AND r.state = 'committed'
  AND r.source_kind = 'mixed' AND c->>'kind' = 'worldbook' AND c->>'accepted' = 'true'
  AND c->>'strength' = 'explicit' AND c->>'awareness' IN ('witnessed', 'told')
  AND EXISTS (
    SELECT 1 FROM json_array_elements(CASE WHEN json_typeof(r.draft->'people') = 'array'
                           THEN r.draft->'people' ELSE '[]'::json END) p
    WHERE p->>'role' = 'focus'
      AND (c->'known_by')::jsonb ? (p->>'id')
  )
  AND (
    SELECT count(*) FROM json_array_elements(CASE WHEN json_typeof(r.draft->'people') = 'array'
                                    THEN r.draft->'people' ELSE '[]'::json END) p
    WHERE p->>'role' = 'focus'
  ) = 1
"""


async def candidates(session: AsyncSession, scope: Scope) -> list[Item]:
    if not scope.readable:
        return []
    result = await session.execute(text(_CANDIDATES + " ORDER BY r.id, c->>'id' LIMIT :limit"), {
        "actor": scope.actor, "subject": scope.subject, "owner_user": scope.owner_user,
        "persona": scope.persona, "generation": scope.generation, "limit": LIMIT,
    })
    return [
        Item(row.batch_id, row.claim_id, row.source_revision, row.worldline,
             row.text, tuple(row.keys), row.awareness)
        for row in result if (isinstance(row.text, str) and eligible_text(row.text)
                              and isinstance(row.keys, list) and 1 <= len(row.keys) <= 6
                              and all(isinstance(k, str) and k.strip() and eligible_text(k) for k in row.keys))
    ]


def valid(grant: Grant, scope: Scope, item: Item, pin: Pin) -> bool:
    return bool(
        grant.enabled and grant.expires_at > datetime.now(UTC)
        and grant.window_id == scope.window and grant.actor_id == scope.actor
        and grant.owner_user_id == scope.owner_user and grant.subject_id == scope.subject
        and grant.persona_id == scope.persona and grant.persona_revision == scope.persona_revision
        and grant.window_revision == scope.window_revision and grant.policy_revision == scope.policy_revision
        and grant.forget_generation == scope.generation and grant.worldline == item.worldline
        and grant.source_revision == item.source_revision and grant.model_ref == pin.model_ref
    )


async def recent_grants(session: AsyncSession, window_id: str) -> list[Grant]:
    return list(await session.scalars(select(Grant).where(Grant.window_id == window_id)
        .order_by(Grant.expires_at.desc(), Grant.batch_id, Grant.claim_id).limit(LIMIT * 2)))


def validate_expiry(expires: datetime) -> None:
    now = datetime.now(UTC)
    if expires.tzinfo is None or not now < expires <= now + timedelta(hours=24):
        raise WorldbookUnavailable("invalid_expiry")


async def for_turn(
    session: AsyncSession, *, freeze_audience: FreezeAudience, turn_id: str, attempt: int, window_id: str, subject_id: str,
    actor_id: str, persona_id: str | None, config: EffectiveConfig, profile: str,
    router: ModelRouter, message: str,
) -> tuple[AuthorizedItem, ...]:
    if profile != PROFILE or not message.strip() or not persona_id:
        return ()
    # No grant means no inspection of any book. Most turns only incur this
    # indexed lookup, and non-Web/group turns don't call this function at all.
    grants = [g for g in await recent_grants(session, window_id) if g.enabled and g.expires_at > datetime.now(UTC)]
    if not grants:
        return ()
    attempt_row = await session.get(ConversationAttemptSnapshot, (turn_id, attempt))
    if attempt_row is None or attempt_row.persona_id != persona_id or attempt_row.global_revision != config.revision:
        return ()
    epoch = await session.scalar(select(DialogueConfigGuard.generation))
    if (epoch or 0) != attempt_row.impact_epoch:
        return ()
    try:
        pin = model_pin(router, config)
        scope = await scope_for(
            session, freeze_audience=freeze_audience, window_id=window_id, subject_id=subject_id,
            actor_id=actor_id, persona_id=persona_id,
            persona_revision=attempt_row.persona_revision, window_revision=attempt_row.session_revision,
        )
    except WorldbookUnavailable:
        return ()
    approved = {(g.batch_id, g.claim_id): g for g in grants}
    rendered = []
    for item in await candidates(session, scope):
        grant = approved.get((item.batch_id, item.claim_id))
        if grant and valid(grant, scope, item, pin) and any(key.casefold() in message.casefold() for key in item.keys):
            rendered.append(AuthorizedItem(item, grant.revision))
    # Multiple canonical batches for one persona are an ambiguity, not permission to merge worlds.
    if len({(v.item.batch_id, v.item.worldline) for v in rendered}) > 1:
        return ()
    return tuple(rendered[:MAX_PER_TURN])
