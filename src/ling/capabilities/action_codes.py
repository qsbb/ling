"""Disjoint recent short codes for behavior and language requests.

The two callers share only a collision filter. Each owns its targets and policies.
"""

import secrets
import threading
from collections import deque

_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_ISSUED: deque[str] = deque(maxlen=4096)
_LOCK = threading.Lock()


def issue_code(visible: str) -> str | None:
    with _LOCK:
        for _ in range(64):
            value = "".join(secrets.choice(_ALPHABET) for _ in range(4))
            if value not in _ISSUED and value not in visible:
                _ISSUED.append(value)
                return value
    return None
