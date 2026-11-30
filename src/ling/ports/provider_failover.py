"""Classify failures for calls that may incur charges."""

def is_billing_safe_failover(
    *,
    status_code: int | None,
    is_connect_error: bool = False,
    is_timeout: bool = False,
    post_charge: bool = False,
) -> bool:
    if post_charge or is_timeout:
        return False
    if status_code is not None and (status_code == 400 or 200 <= status_code < 300):
        return False
    return is_connect_error or status_code in {401, 403, 429}
