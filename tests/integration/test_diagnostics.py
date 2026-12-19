"""Exercise the public console, not just its formatting helpers."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import ConsoleEvent
from ling.kernel import inbound_intake
from ling.ops import diagnostics as diag
from ling.ops.event_archive import ArchiveHandler, _trim, archive_events
from ling.ports.model import ModelErrorKind
from tests.integration.conftest import TestEnv
from tests.integration.test_logs_api import _login_as_member
from tests.integration.test_reply_failure_diagnosis import (
    _bind,
    _event_body,
    _FailingGenerationRouter,
    _FakeOneBot,
    _install,
    _post,
)
from tests.unit.test_onebot_ws_session import EVENT, _reverse

URL = "/v1/logs/diagnostics"


async def _page(env: TestEnv, **params):
    response = await env.client.get(URL, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def test_real_groups_and_legacy_log_obey_roles(logged_in: TestEnv, caplog):
    env = logged_in
    now = datetime.now(UTC) - timedelta(minutes=1)
    model = "diagnostic-model"
    with caplog.at_level(logging.INFO), diag.scope(fresh=True, model_id=model) as cause:
        async with archive_events("worker"):
            for status in (500, 500, 429):
                diag.record(
                    "model",
                    "request",
                    "failed",
                    stage="http",
                    code="http_error",
                    http_status=status,
                    request_id=diag.new_ref(),
                    output_chars=0,
                    headers={"authorization": "private_key"},
                    body="private_body",
                )
            with diag.scope(owner_only=True, task="personal.job"):
                diag.record(
                    "model", "request", "failed", stage="http", code="http_error", http_status=500
                )
                diag.record("task", "outbox", "failed", code="retry_exhausted")
            diag.record("model", "candidate", "recovered", fallback=True)
    filters = dict(service="worker", model_id=model, since=now.isoformat())
    groups = await _page(env, view="incidents", **filters)
    assert sorted(g["occurrences"] for g in groups["items"]) == [1, 1, 1, 2], groups
    group = next(g for g in groups["items"] if g["occurrences"] == 2)
    assert group["affected"] == 1 and group["http_status"] == 500
    assert "429" not in group["message"] and "上游" in group["advice"]
    first = await _page(env, group=group["group"], limit=1, http_status=500)
    second = await _page(env, group=group["group"], limit=1, before=first["before"])
    assert (
        second["before"] is None
        and first["items"][0]["request_id"] != second["items"][0]["request_id"]
    )
    assert len((await _page(env, view="calls", **filters))["items"]) == 5
    assert len((await _page(env, view="tasks", **filters))["items"]) == 1
    assert not (await _page(env, q="%", **filters))["items"]
    assert (await _page(env, q="正文 0 字", **filters))["items"]
    assert not (await _page(env, until=now.isoformat(), model_id=model))["items"]
    assert (
        await env.client.get(URL, params={"until": now.isoformat(), **filters})
    ).status_code == 422
    export = await env.client.get(URL + "/export", params=filters)
    assert export.status_code == 200
    assert not any(
        value in export.text
        for value in (
            cause["operation_id"],
            model,
            "private_body",
            "private_key",
            "personal.job",
            "owner_only",
        )
    )
    assert len({r["operation_id"] for r in export.json()["items"]}) == 1
    async with session_scope() as session:
        await IdentityService(session).create_user(
            username="admin_ops", password="ops-password", role="admin"
        )
    await env.client.post(
        "/v1/auth/login", json={"username": "admin_ops", "password": "ops-password"}
    )
    safe = await _page(env, view="incidents", **filters)
    assert sorted(g["occurrences"] for g in safe["items"]) == [1, 2]
    assert not (await _page(env, task="personal.job"))["items"]
    live = await env.client.get("/v1/logs/events", params={"trace_id": cause["trace_id"]})
    assert "personal.job" not in live.text and model in live.text
    assert (await env.client.get(URL + "/export")).status_code == 403
    await _login_as_member(env)
    assert (await env.client.get(URL)).status_code == 403
    assert (await env.client.get(URL + "/export")).status_code == 403


async def test_slow_trim_cannot_undo_archive_or_trigger_cleanup_every_second(logged_in, monkeypatch, caplog):
    from sqlalchemy import text

    from ling.ops import event_archive

    handler = ArchiveHandler("worker")
    calls = []

    async def slow_trim(session):
        calls.append(True)
        await session.execute(text("SELECT pg_sleep(3.25)"))

    def add_event():
        event = logging.LogRecord("ling.worker", logging.INFO, "", 1, "sample", (), None)
        event.event_name = "delivery_reconciled"
        handler.emit(event)

    async def events():
        async with session_scope() as session:
            return list(await session.scalars(
                select(ConsoleEvent.payload["event_name"].as_string())
                .where(ConsoleEvent.payload["process"].as_string() == "worker")
                .order_by(ConsoleEvent.cursor)
            ))

    monkeypatch.setattr(event_archive, "_trim", slow_trim)
    add_event()
    await handler.flush_batch()
    assert handler.lost == 0
    assert await events() == ["delivery_reconciled"]
    assert calls == [True] and "归档清理" in caplog.text
    add_event()
    await handler.flush_batch()
    assert calls == [True]
    assert await events() == ["delivery_reconciled"] * 2

    # Cleanup can run normally at its next deadline. A real write loss must still be visible.
    monkeypatch.setattr(event_archive, "_trim", _trim)
    handler._clean_after = 0
    handler.lost = 1
    add_event()
    await handler.flush_batch()
    assert (await events())[-2:] == ["archive_gap", "delivery_reconciled"]


async def test_archive_gap_survives_filters_and_retention(logged_in: TestEnv):
    handler = ArchiveHandler("worker")
    handler.lost = 2
    await handler.flush_batch()
    assert (await _page(logged_in, model_id="missing"))["gap"]
    now = datetime.now(UTC)
    async with session_scope() as session:
        for op, group, age in [(None, None, 8), ("o", None, 15), ("o", "g", 15), ("o", "g", 31)]:
            session.add(
                ConsoleEvent(
                    diag_time=now - timedelta(days=age),
                    diag_operation=op,
                    diag_group=group,
                    payload={"test_marker": "retention"},
                    levelno=40,
                )
            )
        await session.flush()
        await _trim(session)
        rows = (
            await session.scalars(
                select(ConsoleEvent).where(
                    ConsoleEvent.payload["test_marker"].as_string() == "retention"
                )
            )
        ).all()
        assert [row.diag_group for row in rows] == ["g"]


async def test_separate_inbound_traces_one_real_reverse_socket(monkeypatch):
    seen = []
    done = asyncio.Event()

    async def process(*_, **kwargs):
        seen.append(diag.current())
        if len(seen) == 1:
            raise ValueError("first failed")
        done.set()
        return {"accepted": True}

    monkeypatch.setattr(inbound_intake, "process_inbound_payload", process)
    with diag.scope(fresh=True, turn_id="turn_" + "a" * 24) as parent:
        async with _reverse() as (_, server, peer, _):
            for kind in ("private", "group"):
                await peer.send(json.dumps({**EVENT, "message_type": kind}))
            await asyncio.wait_for(done.wait(), 3)
            assert server.received == 2 and diag.current() == parent
    assert len({c["trace_id"] for c in [parent, *seen]}) == 3
    assert len({c["operation_id"] for c in seen}) == 2
    assert seen[0]["connection_id"] == seen[1]["connection_id"]
    assert not any("turn_id" in c for c in seen)


async def test_failure_before_send_is_not_a_failed_send(logged_in: TestEnv, caplog):
    env = logged_in
    fake = _FakeOneBot()
    _install(env, fake)
    await _bind(env)
    inner = env.app.state.router
    stub = _FailingGenerationRouter(
        inner, kind=ModelErrorKind.error, message="private_failure", retriable=False
    )
    env.app.state.router = stub
    try:
        with caplog.at_level(logging.INFO):
            async with archive_events("api"):
                await _post(env, _event_body())
    finally:
        env.app.state.router = inner
    assert stub.generation_calls == 1 and not fake.sent
    failed = (await _page(env, action="inbound", outcome="failed"))["items"]
    assert (
        failed and failed[0]["entry_id"].startswith("in_") and "未进入发送" in failed[0]["message"]
    )
    op = (await _page(env, operation_id=failed[0]["operation_id"]))["items"]
    assert any(row["outcome"] == "started" for row in op)
    assert not any(row["action"] == "delivery" for row in op)
    assert "private_failure" not in str(op)


async def test_observe_only_and_waiting_are_distinct_on_both_pages(logged_in, caplog):
    from tests.integration import test_session_display_fields as group

    group._install(logged_in, group.FakeOneBot())
    await group._bind(logged_in)
    group._allow_owner_in_group(logged_in)
    with caplog.at_level(logging.INFO):
        async with archive_events("api"):
            for index, sender in enumerate((888888888, int(group.QQ_USER))):
                # 两位成员说同一句会触发群聊复读判定，干扰观察与等待的对照。
                text = ("随便说说", "换个话题")[index]
                body = group._event_body(
                    message_type="group",
                    sub_type="normal",
                    group_id=700000001,
                    message_id=1771 + index,
                    user_id=sender,
                    message=text,
                    raw_message=text,
                )
                response = await group._post(logged_in, body)
                assert response.json()["decision"] == "deferred_attention"
    page = await _page(logged_in, action="inbound")
    seen = {r["code"]: r for r in page["items"]}
    skipped = seen["group_observe_only"]
    assert skipped["outcome"] == "skipped" and "仅允许观察" in skipped["message"]
    assert seen["group_attention_wait"]["outcome"] == "waiting"
    live = await logged_in.client.get("/v1/logs/events", params={"trace_id": skipped["trace_id"]})
    assert "仅允许观察" in live.text and "待查看" not in live.text


async def test_bad_receipt_is_bound_to_the_waiting_caller(caplog):
    from ling.ports.channel import ChannelError
    from tests.unit.test_onebot_ws_session import _receive

    async with _reverse() as (_, server, peer, _):

        async def reply():
            req = await _receive(peer)
            await peer.send(
                json.dumps(
                    {
                        "echo": req["echo"],
                        "stream": "unexpected",
                        "retcode": 0,
                        "status": "ok",
                        "data": {"user_id": "100200300"},
                    }
                )
            )

        task = asyncio.create_task(reply())
        with diag.scope(fresh=True) as caller, caplog.at_level(logging.INFO):
            try:
                await server.transport.call("get_login_info", {}, timeout=2)
            except ChannelError:
                pass
            else:
                raise AssertionError("invalid receipt was accepted")
        await task
    errors = [
        r.diagnostic
        for r in caplog.records
        if getattr(r, "diagnostic", {}).get("code") == "invalid_receipt"
    ]
    assert len(errors) == 1 and errors[0]["operation_id"] == caller["operation_id"]
    assert errors[0]["stage"] == "login" and errors[0]["outcome"] == "failed"


def test_recovery_survives_quiet_stdout_and_legacy_buffer_cannot_bypass_owner(caplog):
    from ling.logging_setup import LogRingBuffer, RingBufferHandler

    sink = ArchiveHandler("worker")
    buffer = LogRingBuffer(10)
    legacy = RingBufferHandler(buffer)
    root = logging.getLogger()
    root.addHandler(sink)
    root.addHandler(legacy)
    try:
        with caplog.at_level(logging.WARNING):
            for hidden in (True, False):
                with diag.scope(fresh=True, owner_only=hidden):
                    logging.getLogger("ling.models.router").warning(
                        "private_marker" if hidden else "public_marker"
                    )
                    for outcome in ("started", "failed", "retrying", "recovered"):
                        diag.record("task", "outbox", outcome)
        events = [r["payload"] for r in sink.queue if r["payload"].get("action") == "outbox"]
        assert [r["outcome"] for r in events] == ["started", "failed", "retrying", "recovered"] * 2
        assert [r["owner_only"] for r in events] == [True] * 4 + [False] * 4
        assert "public_marker" in repr(buffer.snapshot()) and "private_marker" not in repr(
            buffer.snapshot()
        )
    finally:
        root.removeHandler(sink)
        root.removeHandler(legacy)


async def test_late_flush_does_not_reorder_history_or_merge_http_routes(logged_in):
    sink = ArchiveHandler("api")
    marker = diag.new_ref()
    for offset, method in ((0, "POST"), (-5, "GET"), (-10, "POST")):
        sink.handle(
            logging.makeLogRecord(
                dict(
                    name="ling.api.access",
                    levelno=30,
                    levelname="WARNING",
                    trace_id=marker,
                    created=datetime.now(UTC).timestamp() + offset,
                    msg="private body",
                    event_name="http_request_completed",
                    attributes={
                        "http.request.method": method,
                        "http.route": "/v1/sessions",
                        "http.response.status_code": 500,
                    },
                )
            )
        )
    await sink.flush_batch()
    grouped = await _page(logged_in, view="incidents", trace_id=marker)
    first = await _page(logged_in, trace_id=marker, limit=1)
    second = await _page(logged_in, trace_id=marker, limit=2, before=first["before"])
    rows = first["items"] + second["items"]
    assert [r["timestamp"] for r in rows] == sorted([r["timestamp"] for r in rows], reverse=True)
    assert [r["occurrences"] for r in grouped["items"]] == [2, 1]
    assert grouped["items"][0]["cursor"] == rows[0]["cursor"]
    assert "private body" not in str(rows)


async def test_media_history_is_scoped_to_one_item_and_export_realiases_it(logged_in, caplog):
    # logged_in already archives root events. A second handler would record every download twice.
    handler, = (h for h in logging.getLogger().handlers if isinstance(h, ArchiveHandler))
    assert handler.process == "api"
    media = diag.digest_ref("window-a/item")
    other = diag.digest_ref("window-b/item")
    with caplog.at_level(logging.INFO):
        for item, outcome in ((media, "failed"), (other, "failed"), (media, "succeeded")):
            with diag.scope(fresh=True, owner_only=True, media_id=item, run_id=diag.new_ref()):
                diag.record(
                    "media", "download", outcome, code="download_error" if outcome == "failed" else "",
                    next_retry_at="2026-12-18T12:00:00+00:00" if outcome == "failed" else None,
                    retryable=True if outcome == "failed" else None,
                )
    await handler.flush_batch()
    page = await _page(logged_in, media_id=media)
    assert [row["outcome"] for row in page["items"]] == ["succeeded", "failed"]
    assert {row["media_id"] for row in page["items"]} == {media}
    assert {row["process"] for row in page["items"]} == {"api"}
    group, = (await _page(logged_in, view="incidents", media_id=media))["items"]
    assert group["download_recovered_at"] == page["items"][0]["timestamp"]
    unrelated, = (await _page(logged_in, view="incidents", media_id=other))["items"]
    assert "download_recovered_at" not in unrelated
    assert page["items"][1]["next_retry_at"] == unrelated["next_retry_at"]
    assert "next_retry_at" not in group and "retryable" not in group
    summary = await logged_in.client.get(URL + "/export", params={"view": "incidents", "media_id": media})
    assert summary.status_code == 200 and media not in summary.text
    exported, = summary.json()["items"]
    assert exported["download_recovered_at"] == group["download_recovered_at"]
    assert "next_retry_at" not in exported and "retryable" not in exported
    with caplog.at_level(logging.INFO), diag.scope(fresh=True, owner_only=True, media_id=media):
        diag.record("media", "download", "failed", code="download_timeout")
    await handler.flush_batch()
    assert all("download_recovered_at" not in r for r in (
        await _page(logged_in, view="incidents", media_id=media)
    )["items"])
    export = await logged_in.client.get(URL + "/export", params={"media_id": media})
    assert export.status_code == 200 and media not in export.text and other not in export.text
    assert [row["outcome"] for row in export.json()["items"]] == ["failed", "succeeded", "failed"]
    assert len({row["media_id"] for row in export.json()["items"]}) == 1
    async with session_scope() as session:
        await IdentityService(session).create_user(username="media_ops", password="ops-password", role="admin")
    await logged_in.client.post("/v1/auth/login", json={"username": "media_ops", "password": "ops-password"})
    assert not (await _page(logged_in, media_id=media))["items"]
