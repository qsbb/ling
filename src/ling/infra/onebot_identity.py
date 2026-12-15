"""Stable digest of the configured OneBot receiving account."""

import hashlib


def account_digest(value: str) -> str:
    return hashlib.sha256(("onebot-receiver:" + value).encode()).hexdigest()
