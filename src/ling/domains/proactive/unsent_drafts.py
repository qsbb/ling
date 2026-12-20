"""未发出草稿的私聊一次性提示。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ling.infra.json_store import as_utc, atomic_write_json, lock_json

UNSENT_DRAFTS_FILENAME = "unsent_drafts.json"


@dataclass(frozen=True)
class DraftSelection:
    """In-process reference to the exact draft and its rendered contribution."""

    draft_id: str
    subject_id: str
    created_at: datetime
    prompt: str = field(repr=False)


@dataclass
class UnsentDraft:
    draft_id: str
    subject_id: str
    text: str
    reason_unsent: str
    created_at: datetime
    expires_at: datetime
    # Only a confirmed reply containing the original text establishes a mention.
    mentioned: bool = False
    selected_for_prompt: bool = False
    prompt_turn_id: str | None = None
    prompt_attempt: int | None = None

    def selection(self) -> DraftSelection:
        text = " ".join(self.text.split())[:180]
        return DraftSelection(
            self.draft_id, self.subject_id, self.created_at,
            f"曾想发给对方的一句关心（仅作背景）：{text}",
        )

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
        drafts = {}
        for subject_id, item in payload["drafts"].items():
            if item["subject_id"] != subject_id:
                continue
            # v1 set mentioned while compiling, even if the contribution was later cut.
            if "selected_for_prompt" not in item:
                item["selected_for_prompt"] = item.pop("mentioned", False)
            drafts[subject_id] = UnsentDraft(**item)
        return drafts

    def _save(self, drafts: dict[str, UnsentDraft]) -> None:
        items = {}
        for subject_id, draft in drafts.items():
            items[subject_id] = {
                **asdict(draft),
                "created_at": draft.created_at.isoformat(),
                "expires_at": draft.expires_at.isoformat(),
            }
        atomic_write_json(self.path, {"version": 2, "drafts": items})

    def add_draft(self, draft: UnsentDraft, *, now: datetime | None = None) -> None:
        current = as_utc(now or datetime.now(UTC))
        if draft.selected_for_prompt or draft.mentioned or not draft.is_current(current) or not draft.text.strip():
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
        return [draft] if draft and draft.is_current(current) and (include_mentioned or not draft.selected_for_prompt) else []

    def candidate(
        self, *, subject_id: str, is_group: bool, purge_open: bool, now: datetime | None = None,
    ) -> DraftSelection | None:
        if purge_open or is_group:
            return None
        rows = self.list_drafts(subject_id=subject_id, now=now)
        return rows[0].selection() if rows else None

    def consume(
        self, *, subject_id: str, now: datetime | None = None, expected: DraftSelection | None = None,
    ) -> UnsentDraft | None:
        """Compatibility path for a one-off prompt selection without reply evidence."""
        return self._record(subject_id=subject_id, expected=expected, now=now)

    def record_outcome(
        self, *, subject_id: str, draft: DraftSelection, turn_id: str, attempt: int,
        reply_text: str, now: datetime | None = None,
    ) -> UnsentDraft | None:
        """Use only the committed Web reply or the confirmed part of a platform reply."""
        if not turn_id or attempt < 1:
            return None
        return self._record(
            subject_id=subject_id, expected=draft, now=now, turn_id=turn_id,
            attempt=attempt, reply_text=reply_text,
        )

    def _record(
        self, *, subject_id: str, expected: DraftSelection | None, now: datetime | None,
        turn_id: str | None = None, attempt: int | None = None, reply_text: str = "",
    ) -> UnsentDraft | None:
        if not self.path.exists():
            return None
        with lock_json(self.path):
            drafts = self._load()
            draft = drafts.get(subject_id)
            current = as_utc(now or datetime.now(UTC))
            if draft is None or not draft.is_current(current):
                return None
            if expected is not None and expected != draft.selection():
                return None
            if draft.selected_for_prompt and (
                not turn_id or draft.prompt_turn_id != turn_id or draft.prompt_attempt != attempt
            ):
                return None
            # A later receipt may extend the confirmed text of the same attempt.
            # Do not infer a paraphrase or mark an unconfirmed suffix as expressed.
            quoted = bool(draft.text.strip()) and draft.text in reply_text
            recorded = replace(
                draft, selected_for_prompt=True, prompt_turn_id=turn_id, prompt_attempt=attempt,
                mentioned=draft.mentioned or quoted,
            )
            if recorded != draft:
                drafts[subject_id] = recorded
                self._save(drafts)
            return recorded


def consume_unsent_draft(
    store: UnsentDraftStore, *, subject_id: str, is_group: bool,
    now: datetime | None = None, purge_open: bool = False,
) -> UnsentDraft | None:
    if purge_open or is_group:
        return None
    return store.consume(subject_id=subject_id, now=now)
