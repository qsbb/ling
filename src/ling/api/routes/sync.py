"""Hub <-> Edge 节点同步接口。

提供两条由所有者鉴权保护的端点：

1. ``GET /v1/sync/snapshot``（OwnerAuth）：返回当前激活人格摘要、``actor_public``
   可见性的活跃自述条目（绝不泄露 ``subject_private``）、记忆删除墓碑计数与列表、
   服务端时间与同步游标。
2. ``POST /v1/sync/turns``（OwnerWrite）：接收边缘设备上报的对话轮次，校验非空
   ``device_id`` 与 ``client_turn_id``，按 ``(device_id, client_turn_id)`` 幂等去重。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.api.deps import DbSession, PersonaDep, SettingsDep
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonStore
from ling.infra.json_store import atomic_write_json, lock_json
from ling.infra.models import MemoryPurgeTombstone

router = APIRouter(tags=["sync"])

EDGE_SYNC_TURNS_FILENAME = "edge_sync_turns.json"
EDGE_SYNC_TURNS_SCHEMA_VERSION = 1
_SNAPSHOT_SELF_CANON_LIMIT = 200
_SNAPSHOT_TOMBSTONE_LIMIT = 200
_MAX_TURNS_PER_BATCH = 500


class PersonaSummaryOut(BaseModel):
    exists: bool
    persona_id: str
    revision: int
    name: str
    display_name: str
    system_prompt: str
    traits: dict[str, Any] = Field(default_factory=dict)
    boundaries: list[str] = Field(default_factory=list)


class SelfCanonPublicOut(BaseModel):
    entry_id: str
    actor_id: str
    category: str
    statement: str
    source: str
    visibility: str
    created_at: str
    expires_at: str | None = None


class DeletionTombstoneOut(BaseModel):
    tombstone_id: str
    subject_id: str
    generation: int
    state: str
    requested_at: str
    completed_at: str | None = None


class SyncSnapshotOut(BaseModel):
    node_role: str
    actor_id: str
    persona: PersonaSummaryOut
    self_canon: list[SelfCanonPublicOut]
    tombstones_count: int
    tombstones: list[DeletionTombstoneOut]
    server_time: str
    cursor: str


class SyncTurnIn(BaseModel):
    client_turn_id: str
    session_id: str = ""
    user_text: str = ""
    actor_text: str = ""
    created_at: str | None = None

    @field_validator("client_turn_id")
    @classmethod
    def _validate_client_turn_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("client_turn_id must not be empty")
        if len(cleaned) > 128:
            raise ValueError("client_turn_id exceeds maximum length of 128")
        return cleaned


class SyncTurnsRequest(BaseModel):
    device_id: str
    turns: list[SyncTurnIn] = Field(default_factory=list, max_length=_MAX_TURNS_PER_BATCH)

    @field_validator("device_id")
    @classmethod
    def _validate_device_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("device_id must not be empty")
        if len(cleaned) > 128:
            raise ValueError("device_id exceeds maximum length of 128")
        return cleaned


class SyncTurnsResponse(BaseModel):
    accepted: int
    duplicate: int
    total_received: int


class SyncTurnStore:
    """边缘设备上报轮次的本地原子 JSON 去重存储。"""

    def __init__(self, path: Path) -> None:
        raw = Path(path)
        self.path = raw / EDGE_SYNC_TURNS_FILENAME if raw.is_dir() else raw

    def _read_turns_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, Mapping):
            return []
        items = raw.get("turns")
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, Mapping)]

    def _write_turns_unlocked(self, turns: Sequence[Mapping[str, Any]]) -> None:
        payload = {
            "schema_version": EDGE_SYNC_TURNS_SCHEMA_VERSION,
            "turns": list(turns),
        }
        atomic_write_json(self.path, payload)

    def ingest_turns(
        self,
        device_id: str,
        turns: Sequence[SyncTurnIn],
        *,
        now: datetime | None = None,
    ) -> SyncTurnsResponse:
        """按 ``(device_id, client_turn_id)`` 幂等写入并返回去重统计。"""
        received_at = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        accepted = 0
        duplicate = 0
        with lock_json(self.path):
            existing = self._read_turns_unlocked()
            seen: set[tuple[str, str]] = {
                (str(item.get("device_id", "")), str(item.get("client_turn_id", "")))
                for item in existing
            }
            for item in turns:
                key = (device_id, item.client_turn_id)
                if key in seen:
                    duplicate += 1
                    continue
                seen.add(key)
                existing.append(
                    {
                        "device_id": device_id,
                        "client_turn_id": item.client_turn_id,
                        "session_id": item.session_id,
                        "user_text": item.user_text,
                        "actor_text": item.actor_text,
                        "created_at": item.created_at,
                        "received_at": received_at,
                    }
                )
                accepted += 1
            if accepted > 0:
                self._write_turns_unlocked(existing)
        return SyncTurnsResponse(
            accepted=accepted,
            duplicate=duplicate,
            total_received=len(turns),
        )


async def _fetch_tombstones(
    session: AsyncSession, *, limit: int = _SNAPSHOT_TOMBSTONE_LIMIT
) -> tuple[int, list[DeletionTombstoneOut]]:
    total = int(
        (await session.execute(select(func.count()).select_from(MemoryPurgeTombstone))).scalar_one()
    )
    rows = list(
        (
            await session.execute(
                select(MemoryPurgeTombstone)
                .order_by(MemoryPurgeTombstone.requested_at.desc())
                .limit(limit)
            )
        ).scalars()
    )
    items = [
        DeletionTombstoneOut(
            tombstone_id=row.id,
            subject_id=row.subject_id,
            generation=row.generation,
            state=row.state,
            requested_at=row.requested_at.isoformat(),
            completed_at=row.completed_at.isoformat() if row.completed_at is not None else None,
        )
        for row in rows
    ]
    return total, items


def _build_cursor(
    *,
    persona: PersonaSummaryOut,
    self_canon: Sequence[SelfCanonPublicOut],
    tombstones_count: int,
    tombstones: Sequence[DeletionTombstoneOut],
) -> str:
    payload = {
        "persona_id": persona.persona_id,
        "persona_revision": persona.revision,
        "persona_exists": persona.exists,
        "self_canon_ids": [entry.entry_id for entry in self_canon],
        "tombstones_count": tombstones_count,
        "latest_tombstone_id": tombstones[0].tombstone_id if tombstones else None,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"v1:{digest[:24]}"


@router.get("/sync/snapshot", response_model=SyncSnapshotOut)
async def get_sync_snapshot(
    auth: OwnerAuth,
    persona: PersonaDep,
    session: DbSession,
    settings: SettingsDep,
    response: Response,
) -> SyncSnapshotOut:
    """拉取同步快照：激活人格摘要、公开自述台账、删除墓碑与游标。"""
    del auth
    response.headers["Cache-Control"] = "no-store"

    view = await persona.get_or_none()
    if view is None:
        persona_summary = PersonaSummaryOut(
            exists=False,
            persona_id=settings.persona_id,
            revision=0,
            name="",
            display_name="",
            system_prompt="",
            traits={},
            boundaries=[],
        )
    else:
        persona_summary = PersonaSummaryOut(
            exists=True,
            persona_id=view.persona_id,
            revision=view.revision,
            name=view.name,
            display_name=view.display_name,
            system_prompt=view.system_prompt,
            traits=dict(view.traits or {}),
            boundaries=list(view.boundaries or []),
        )

    store = SelfCanonStore(settings.data_dir / SELF_CANON_FILENAME)
    # is_group=True 强制只返回 visibility == "actor_public" 的活跃条目，不泄露私聊条目。
    public_entries = store.list_active(
        settings.actor_id,
        is_group=True,
        limit=_SNAPSHOT_SELF_CANON_LIMIT,
    )
    self_canon_out = [
        SelfCanonPublicOut(
            entry_id=entry.entry_id,
            actor_id=entry.actor_id,
            category=entry.category,
            statement=entry.statement,
            source=entry.source,
            visibility=entry.visibility,
            created_at=entry.created_at.isoformat(),
            expires_at=entry.expires_at.isoformat() if entry.expires_at is not None else None,
        )
        for entry in public_entries
    ]

    tombstones_count, tombstones = await _fetch_tombstones(session)
    server_time = datetime.now(UTC).isoformat()
    cursor = _build_cursor(
        persona=persona_summary,
        self_canon=self_canon_out,
        tombstones_count=tombstones_count,
        tombstones=tombstones,
    )

    return SyncSnapshotOut(
        node_role=settings.node_role,
        actor_id=settings.actor_id,
        persona=persona_summary,
        self_canon=self_canon_out,
        tombstones_count=tombstones_count,
        tombstones=tombstones,
        server_time=server_time,
        cursor=cursor,
    )


@router.post("/sync/turns", response_model=SyncTurnsResponse)
async def post_sync_turns(
    body: SyncTurnsRequest,
    auth: OwnerWrite,
    settings: SettingsDep,
    response: Response,
) -> SyncTurnsResponse:
    """幂等接收边缘设备同步上报的对话轮次。"""
    del auth
    response.headers["Cache-Control"] = "no-store"
    store = SyncTurnStore(settings.data_dir / EDGE_SYNC_TURNS_FILENAME)
    return store.ingest_turns(body.device_id, body.turns)
