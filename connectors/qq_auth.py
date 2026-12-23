"""The official QQ adapters use the same token exchange and failure semantics."""

import httpx

from ling.ops.diagnostics import reason_text
from ling.ports.channel import ChannelError, ChannelErrorKind


def _failure(
    reason: str,
    kind: ChannelErrorKind = ChannelErrorKind.rejected,
    *,
    retriable: bool = False,
) -> ChannelError:
    return ChannelError(kind, reason_text(reason), reason=reason, retriable=retriable)


async def request_token(
    client: httpx.AsyncClient, url: str, app_id: str, secret: str,
) -> tuple[str, int]:
    """No message is submitted here. A transport failure can be retried safely."""
    if not app_id or not secret:
        raise ChannelError(
            ChannelErrorKind.unauthorized, "缺少 QQ app_id 或 client_secret", reason="secret_missing",
        )
    try:
        response = await client.post(url, json={"appId": app_id, "clientSecret": secret})
    except (httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
        raise _failure("qq_auth_endpoint") from exc
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise _failure("qq_auth_timeout", ChannelErrorKind.unreachable, retriable=True) from exc
    except httpx.HTTPError as exc:
        raise _failure("qq_auth_network", ChannelErrorKind.unreachable, retriable=True) from exc
    status = response.status_code
    if status != 200:
        reason = f"qq_auth_http_{status}" if 100 <= status < 600 else "qq_auth_refused"
        if status in (401, 403):
            raise _failure(reason, ChannelErrorKind.unauthorized)
        if status == 429:
            raise _failure(reason, ChannelErrorKind.rate_limited, retriable=True)
        if status == 408 or status >= 500:
            raise _failure(reason, ChannelErrorKind.unreachable, retriable=True)
        raise _failure(reason)
    try:
        data = response.json()
    except (ValueError, RecursionError) as exc:
        raise _failure("qq_auth_invalid_json") from exc
    if not isinstance(data, dict):
        raise _failure("qq_auth_invalid_object")
    if any(data.get(key) not in (None, 0, "0") for key in ("err_code", "code")):
        raise _failure("qq_auth_refused")
    token = data.get("access_token")
    if not isinstance(token, str) or not token.isascii() or not token.isprintable() or " " in token or not token:
        raise _failure("qq_auth_invalid_token")
    # Both integer and decimal string lifetimes occur in valid QQ replies.
    ttl = data.get("expires_in", 7200)
    if isinstance(ttl, str) and ttl.isascii() and ttl.isdecimal() and len(ttl) <= 10:
        ttl = int(ttl)
    if type(ttl) is not int or not 0 < ttl <= 2**32 - 1:
        raise _failure("qq_auth_invalid_expiry")
    return token, ttl
