"""未发出草稿的私聊一次性提示。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ling.infra.json_store import as_utc, atomic_write_json, lock_json

UNSENT_DRAFTS_FILENAME = "unsent_drafts.json"


@dataclass
class UnsentDraft:
    draft_id: str
    subject_id: str
    text: str
    reason_unsent: str
    created_at: datetime
    expires_at: datetime
    mentioned: bool = False

    def __post_init__(self) -> None:
        self.created_at = as_utc(self.created_at)
        self.expires_at = as_utc(self.expires_at)

    def is_current(self, now: datetime) -> bool:
        return self.created_at <= now < min(self.expires_at, self.created_at + timedelta(days=1))


class UnsentDraftStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, UnsentDraft]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return {
            subject_id: UnsentDraft(**item) for subject_id, item in payload["drafts"].items()
            if item["subject_id"] == subject_id
        }

    def _save(self, drafts: dict[str, UnsentDraft]) -> None:
        items = {}
        for subject_id, draft in drafts.items():
            items[subject_id] = {
                **asdict(draft),
                "created_at": draft.created_at.isoformat(),
                "expires_at": draft.expires_at.isoformat(),
            }
        atomic_write_json(self.path, {"version": 1, "drafts": items})

    def add_draft(self, draft: UnsentDraft, *, now: datetime | None = None) -> None:
        current = as_utc(now or datetime.now(UTC))
        if draft.mentioned or not draft.is_current(current) or not draft.text.strip():
            return
        with lock_json(self.path):
            drafts = {key: item for key, item in self._load().items() if item.is_current(current)}
            previous = drafts.get(draft.subject_id)
            if previous and (
                previous.draft_id == draft.draft_id
                or (previous.created_at, previous.draft_id) >= (draft.created_at, draft.draft_id)
            ):
                return
            drafts[draft.subject_id] = draft
            self._save(drafts)

    def list_drafts(
        self, *, subject_id: str, now: datetime | None = None, include_mentioned: bool = False,
    ) -> list[UnsentDraft]:
        if not self.path.exists():
            return []
        with lock_json(self.path):
            draft = self._load().get(subject_id)
        current = as_utc(now or datetime.now(UTC))
        return [draft] if draft and draft.is_current(current) and (include_mentioned or not draft.mentioned) else []

    def consume(
        self, *, subject_id: str, now: datetime | None = None,
    ) -> UnsentDraft | None:
        if not self.path.exists():
            return None
        with lock_json(self.path):
            drafts = self._load()
            draft = drafts.get(subject_id)
            current = as_utc(now or datetime.now(UTC))
            if draft is None or draft.mentioned or not draft.is_current(current):
                return None
            drafts[subject_id] = replace(draft, mentioned=True)
            self._save(drafts)
            return drafts[subject_id]


def consume_unsent_draft(
    store: UnsentDraftStore, *, subject_id: str, is_group: bool,
    now: datetime | None = None, purge_open: bool = False,
) -> UnsentDraft | None:
    if purge_open or is_group:
        return None
    return store.consume(subject_id=subject_id, now=now)
