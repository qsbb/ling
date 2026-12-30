"""登录应统一处理失败、在工作线程校验口令，并按应用实例限速。"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from unittest.mock import Mock, call

import pytest
from httpx import Response
from sqlalchemy import select

from ling.domains.identity import service
from ling.domains.identity.service import LoginRateLimiter
from ling.infra.db import session_scope
from ling.infra.models import User
from ling.infra.security import DUMMY_PASSWORD_HASH
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def _login(env: TestEnv, username: str, password: str) -> Response:
    return await env.client.post(
        "/v1/auth/login", json={"username": username, "password": password}
    )


def _failure(response: Response) -> dict[str, object]:
    assert response.status_code == 401, response.text
    error = dict(response.json()["error"])
    error.pop("trace_id", None)
    return error


async def test_failed_logins_do_the_same_password_work(web_env: TestEnv, monkeypatch):
    """每种失败都完成一次相同成本的真实校验。请求总耗时还包含建连和调度。"""
    verify = Mock(wraps=service.verify_password)
    derive = Mock(wraps=hashlib.scrypt)
    monkeypatch.setattr(service, "verify_password", verify)
    monkeypatch.setattr(hashlib, "scrypt", derive)

    wrong = _failure(await _login(web_env, "tester", "wrong-password"))
    missing = _failure(await _login(web_env, "no-such-user", "wrong-password"))
    async with session_scope() as session:
        user = (await session.scalars(select(User).where(User.username == "tester"))).one()
        stored = user.password_hash
        user.disabled = True

    disabled = _failure(await _login(web_env, "tester", "tester-password"))
    assert wrong == missing == disabled
    assert stored != DUMMY_PASSWORD_HASH
    assert verify.call_args_list == [
        call("wrong-password", stored),
        call("wrong-password", DUMMY_PASSWORD_HASH),
        call("tester-password", DUMMY_PASSWORD_HASH),
    ]
    costs = [tuple(c.kwargs[k] for k in ("n", "r", "p", "dklen")) for c in derive.call_args_list]
    assert len(costs) == 3 and len(set(costs)) == 1


async def test_repeated_failures_are_rate_limited(web_env: TestEnv, monkeypatch):
    limiter = web_env.app.state.login_limiter  # type: ignore[attr-defined]
    verify = Mock(wraps=service.verify_password)
    monkeypatch.setattr(service, "verify_password", verify)
    threshold = LoginRateLimiter.FAILURE_THRESHOLD
    failures = [
        _failure(await _login(web_env, "tester", "wrong-password")) for _ in range(threshold)
    ]
    keys = LoginRateLimiter.keys_for("tester", "127.0.0.1")
    assert limiter.retry_after(keys) > 0
    assert LoginRateLimiter().retry_after(keys) == 0

    # 限速时，正确口令也不能登录，错误体不暴露锁定状态，且不再做昂贵校验。
    for password in ("wrong-password", "tester-password"):
        assert _failure(await _login(web_env, "tester", password)) == failures[-1]
    assert verify.call_count == threshold


async def test_success_clears_failure_counter(web_env: TestEnv):
    limiter = web_env.app.state.login_limiter  # type: ignore[attr-defined]
    keys = LoginRateLimiter.keys_for("tester", "127.0.0.1")
    for _ in range(2):
        for _ in range(LoginRateLimiter.FAILURE_THRESHOLD - 1):
            _failure(await _login(web_env, "tester", "wrong-password"))
        assert limiter.retry_after(keys) == 0
        assert (await _login(web_env, "tester", "tester-password")).status_code == 200
        assert limiter.retry_after(keys) == 0


async def test_scrypt_runs_off_the_event_loop(web_env: TestEnv, monkeypatch):
    """校验期间事件循环必须能处理回调。若主线程同步等待校验线程，回调就无法放行。"""
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    released = threading.Event()

    def verify(password: str, stored: str) -> bool:
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(released.set)
        assert released.wait(timeout=10), "口令校验期间事件循环没有执行回调"
        return True

    monkeypatch.setattr(service, "verify_password", verify)
    assert (await _login(web_env, "tester", "tester-password")).status_code == 200
    assert released.is_set()


async def test_concurrent_logins_do_not_serialize(web_env: TestEnv, monkeypatch):
    """五个并发登录都能进入密码校验，任何一个都不必先等另一个校验完成。"""
    count = 5
    concurrent_checks = threading.Barrier(count, timeout=10)

    def verify(password: str, stored: str) -> bool:
        try:
            concurrent_checks.wait()
        except threading.BrokenBarrierError as error:
            raise AssertionError("并发登录未能同时进入密码校验") from error
        return False

    monkeypatch.setattr(service, "verify_password", verify)
    results = await asyncio.gather(
        *[_login(web_env, "tester", "wrong-password") for _ in range(count)]
    )
    assert all(r.status_code == 401 for r in results)
