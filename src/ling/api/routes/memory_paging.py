"""Opaque, scope-bound positions for the owner's two views of the same experiences."""

from __future__ import annotations

import base64
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Request

from ling.api.deps import CurrentAuth, DbSession
from ling.api.errors import LingError
from ling.contracts.v1 import ErrorCode
from ling.domains.memory import gist_library as library
from ling.infra.security import load_signing_root_key
from ling.ports.config import MemoryPolicy


@dataclass(frozen=True)
class Position:
    cipher: Fernet = field(repr=False)
    through: library.ListingCutoff
    after: tuple[datetime, str] | None = None

    def _bound(self) -> str:
        pending = ",".join(str(tx) for tx in self.through.pending)
        return f"{self.through.at.isoformat()}|{pending}"

    def cursor(self, at: datetime, item_id: str) -> str:
        # The library's stable sort key includes a private, precise timestamp.
        return self.cipher.encrypt(f"{self._bound()}|{at.isoformat()}|{item_id}".encode()).decode()

    def snapshot(self) -> str:
        # The map supports jumping directly to page numbers and loads themes separately.
        return self.cipher.encrypt(self._bound().encode()).decode()


def expired() -> LingError:
    return LingError(ErrorCode.invalid_request, "翻页位置已失效，请从头浏览", status_code=422)


async def position(
    request: Request, db: DbSession, auth: CurrentAuth, policy: MemoryPolicy, *,
    view: Literal["graph", "library"], token: str | None, start: datetime | None,
    end: datetime | None, zone: str, query: str = "",
) -> Position:
    subject = auth.user.subject_id
    scope = await library.paging_scope(db, subject)
    filters = json.dumps([
        view, auth.user.id, subject, scope, policy.gist_mode, policy.max_retention_days, zone, query, start, end,
    ], default=str).encode()
    root = load_signing_root_key(request.app.state.settings)
    key = hmac.digest(root, b"ling:gists:page:v4:" + filters, "sha256")
    cipher = Fernet(base64.urlsafe_b64encode(key))
    if token is None:
        return Position(cipher, await library.listing_cutoff(db))
    try:
        raw = token.encode("ascii")
        if base64.urlsafe_b64encode(base64.urlsafe_b64decode(raw)) != raw:
            raise ValueError
        value = cipher.decrypt(raw).decode()
        first, pending, *rest = value.split("|", 2)
        cutoff = library.ListingCutoff(
            datetime.fromisoformat(first), tuple(int(tx) for tx in pending.split(",") if tx),
        )
        if view == "graph":
            return Position(cipher, cutoff)
        stamp, item_id = rest[0].split("|", 1)
        return Position(cipher, cutoff, (datetime.fromisoformat(stamp), item_id))
    except (ValueError, InvalidToken):
        raise expired() from None
