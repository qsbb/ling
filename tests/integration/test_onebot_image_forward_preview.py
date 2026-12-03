"""PostgreSQL-backed API dry run; network calls and platform sends are forbidden."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    ConnectorInstance,
    IdempotencyKey,
    MediaEvidenceRow,
    Message,
    Window,
)
from ling.infra.security import new_id
from tests.integration.conftest import WEB_ORIGIN, TestEnv

pytestmark = pytest.mark.w0_web
PATH = "/v1/media/onebot-image-forward/preview"
ORIGIN = {"origin": WEB_ORIGIN}
NAMESPACE = "onebot-preview-test"
OWNER_QQ = "20002"
SELF_QQ = "10001"
GROUP = "88888"
PRIVATE_URL = "https://gchat.qpic.cn/DO_NOT_RETURN"
MESSAGE = "never return the owner's private conversation"


async def prepare(env: TestEnv, invalid: str = "") -> dict[str, str]:
    async with session_scope() as session:
        subject = env.subject_id
        consent = await ConsentService(session).grant(subject_id=subject, scope="media.inbound")

        def window(scope: str, address: str, **kw: object) -> Window:
            values = {
                "id": new_id("win"),
                "channel": "onebot",
                "title": "重复群名",
                "actor_id": "actor_ling",
                "persona_id": "persona_ling",
                "subject_id": subject,
                "visibility": "group_scope" if scope == "group" else "subject_private",
                "origin_scope": "onebot",
                "origin_instance_id": "default",
                "origin_status": "known",
                "connector_window_ref": f"{NAMESPACE}:{scope}:{address}",
            }
            values.update(kw)
            return Window(**values)

        session.add_all(
            (
                ConnectorInstance(
                    scope="onebot",
                    instance_id="default",
                    display_name="Test",
                    enabled=invalid != "instance_disabled",
                ),
                ConnectorInstance(scope="onebot", instance_id="different", display_name="Other"),
            )
        )
        await session.flush()
        source = window("private", OWNER_QQ)
        target = window("group", GROUP, display_name_override="测试群")
        message = Message(
            id=new_id("msg"),
            role="user",
            sender_subject_id=subject,
            window_id=source.id,
            text=MESSAGE,
        )
        asset = MediaEvidenceRow(
            id=new_id("media"),
            actor_id="actor_ling",
            window_id=source.id,
            subject_id=subject,
            media_ref=PRIVATE_URL,
            consent_subject_id=subject,
            consent_revision=consent.revision,
            source_event_id=f"{SELF_QQ}:-777",
            dedupe_key="test-image",
        )
        bound = ActorAccount(
            id=new_id("acc"),
            connector_instance=NAMESPACE,
            external_account_id=OWNER_QQ,
            subject_id=subject,
            proof="proven",
        )
        now = datetime.now(UTC)
        if invalid == "duplicate":
            session.add(window("group", GROUP, archived=True))
        if invalid == "unavailable":
            target.contact_unavailable_reason = "bot_removed"
        if invalid == "switched_actor":
            target.actor_id = "different-actor"
        if invalid == "different_instance":
            target.origin_instance_id = "different"
        if invalid == "manual_binding":
            target.origin_manually_bound = True
        if invalid == "other_sender":
            message.sender_subject_id = "another-user"
        if invalid == "read_not_ownership":
            asset.subject_id = "another-user"  # owner grants read, but cannot forward
        if invalid == "revoked":
            await ConsentService(session).revoke(subject_id=subject, scope="media.inbound")
        if invalid == "expired":
            asset.expires_at = now - timedelta(seconds=1)
        if invalid == "recalled":
            message.retracted_at = now
        if invalid == "recall_event":
            session.add(
                IdempotencyKey(
                    id=new_id("idem"),
                    scope="connector:onebot:default:recall",
                    key=f"{NAMESPACE}:recall:-777",
                )
            )
        if invalid == "hidden":
            message.memory_hidden_at = now
        if invalid == "other_event":
            asset.source_event_id = f"{SELF_QQ}:-778"
        if invalid == "rotated_account":
            asset.source_event_id = "30003:-777"
        if invalid == "unverified_binding":
            bound.proof = "admin"
        session.add_all((source, target, bound))
        await session.flush()
        session.add_all(
            (
                message,
                asset,
                IdempotencyKey(
                    id=new_id("idem"),
                    scope=PLATFORM_MESSAGE_ID_SCOPE,
                    key=message.id,
                    result_ref="-777",
                ),
            )
        )
        await session.commit()
        return {
            "source_window_id": source.id,
            "source_message_id": message.id,
            "source_image_id": asset.id,
            "target_window_id": target.id,
        }


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "duplicate",
        "unavailable",
        "switched_actor",
        "different_instance",
        "manual_binding",
        "other_sender",
        "read_not_ownership",
        "revoked",
        "expired",
        "recalled",
        "recall_event",
        "hidden",
        "other_event",
        "rotated_account",
        "unverified_binding",
        "proactive_not_declared",
        "instance_disabled",
    ],
)
async def test_owner_must_select_exact_live_source_and_target(
    logged_in: TestEnv,
    invalid: str,
) -> None:
    env = logged_in
    body = await prepare(env, invalid)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: pytest.fail(str(req.url)))
    ) as client:
        env.app.state.onebot_connector = OneBotV11Connector(
            OneBotConfig(
                api_base="https://onebot.invalid",
                self_id=SELF_QQ,
                instance_id=NAMESPACE,
                supports_proactive=invalid != "proactive_not_declared",
            ),
            http=client,
        )
        env.app.state.settings = replace(env.settings, onebot_image_forward_preview=False)
        assert (await env.client.post(PATH, json=body, headers=ORIGIN)).status_code == 404
        env.app.state.settings = replace(env.settings, onebot_image_forward_preview=True)
        response = await env.client.post(PATH, json=body, headers=ORIGIN)
        assert response.status_code == (404 if invalid else 200), response.text
        assert PRIVATE_URL not in response.text and MESSAGE not in response.text
        if not invalid:
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {
                **body,
                "target_group": GROUP,
                "target_label": "测试群",
                "state": "preview_only",
                "can_send": False,
            }
            assert (
                await env.client.post(
                    PATH, json={**body, "remote_url": PRIVATE_URL}, headers=ORIGIN
                )
            ).status_code == 422
            assert (
                await env.client.post(
                    PATH, json={**body, "target_window_id": "测试群"}, headers=ORIGIN
                )
            ).status_code == 422
            assert (
                await env.client.post(
                    PATH, json={**body, "target_window_id": "win_" + "1" * 512}, headers=ORIGIN
                )
            ).status_code == 422
            assert (
                await env.client.post(PATH, json=body, headers={"origin": "https://other.invalid"})
            ).status_code == 403
            assert (
                await env.client.post(
                    PATH.removesuffix("/preview") + "/send", json=body, headers=ORIGIN
                )
            ).status_code == 404


async def test_same_subject_member_cannot_preview(logged_in: TestEnv) -> None:
    from ling.domains.identity.service import IdentityService

    env = logged_in
    body = await prepare(env)
    env.app.state.settings = replace(env.settings, onebot_image_forward_preview=True)
    async with session_scope() as session:
        await IdentityService(session).create_user(
            username="member",
            password="member-password",
            role="member",
            subject_id=env.subject_id,
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app),
        base_url=WEB_ORIGIN,
    ) as client:
        assert (await client.post(PATH, json=body, headers=ORIGIN)).status_code == 401
        login = await client.post(
            "/v1/auth/login",
            json={"username": "member", "password": "member-password"},
        )
        assert login.status_code == 200
        assert (await client.post(PATH, json=body, headers=ORIGIN)).status_code == 403
