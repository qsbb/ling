"""Exercised OneBot HTTP entry and bound SQL state; never uses a real account, process or socket."""

import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.capabilities import qq_events, qq_execution
from ling.capabilities.qq_catalog import execute_capability
from ling.config import Settings
from ling.infra.security import SecretBox


@pytest.fixture
def setup(postgres_session_factory, monkeypatch, tmp_path):
    @asynccontextmanager
    async def transaction():
        async with postgres_session_factory() as db, db.begin():
            yield db

    monkeypatch.setattr(qq_execution, "session_scope", transaction)
    monkeypatch.setattr(qq_events, "session_scope", transaction)
    config = Settings(root_key="qq-contract-synthetic-key", data_dir=tmp_path)
    w = NS(
        channel="onebot",
        visibility="subject_private",
        subject_id="s1",
        id="w1",
        actor_id="actor",
        origin_status="known",
        origin_scope="onebot",
        origin_instance_id="default",
        platform_account_ref="11111",
        connector_window_ref="onebot-test:private:22222",
        archived=False,
        contact_unavailable=False,
    )
    app = NS(state=NS(settings=NS(actor_id="actor")))
    calls = []
    responses = {
        "get_login_info": {"user_id": "11111"},
        "get_version_info": {
            "app_name": "NapCat.Onebot",
            "protocol_version": "v11",
            "app_version": "4.18.28",
        },
    }

    def receive(req):
        action = req.url.path[1:]
        payload = json.loads(req.content)
        calls.append((action, payload))
        v = responses[action]
        if isinstance(v, Exception):
            raise v
        if callable(v):
            v = v(payload)
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": v})

    c = OneBotV11Connector(
        OneBotConfig(
            self_id="11111", instance_id="onebot-test", api_base="https://synthetic.invalid"
        ),
        http=httpx.AsyncClient(transport=httpx.MockTransport(receive)),
    )
    from ling.kernel import qq_native_witness

    qq_native_witness.install(c)
    monkeypatch.setattr(qq_native_witness, "session_scope", transaction)
    c._qq_ref_box = SecretBox(config)

    async def run(name, args, op="op_test"):
        return await execute_capability(
            connector=c,
            window=w,
            receiver="11111",
            capability=name,
            args=args,
            operation_id=op,
            subject_id="s1",
        )

    return run, c, calls, responses, w, app, transaction


@pytest.mark.asyncio
async def test_granted_directory_to_bound_destination_no_raw_identity(setup):
    run, c, calls, res, w, app, transaction = setup
    res["get_group_list"] = [
        {"group_id": "33333", "group_name": "同名群", "cookie": "must-not-leak"},
        {"group_id": "44444", "group_name": "同名群", "url": "https://localhost/private"},
    ]
    r = await run("qq_get_group_list", {})
    assert r["status"] == "observed" and "must-not-leak" not in str(r) and "localhost" not in str(r)
    target = r["data"][1]["group_id_ref"]
    res["send_msg"] = {"message_id": "7997"}
    r = await run("qq_send_msg", {"text": "fixture", "destination_ref": target})
    assert calls[-1] == ("get_login_info", {})
    assert r["status"] == "succeeded" and calls[-2] == (
        "send_msg",
        {"group_id": "44444", "message": [{"type": "text", "data": {"text": "fixture"}}]},
    )
    assert (await run("qq_send_msg", {"text": "fixture", "group_id": "44444"}))[
        "status"
    ] == "denied"
    w.id = "wrong"
    assert (await run("qq_send_msg", {"text": "fixture", "destination_ref": target}))[
        "status"
    ] == "denied"
    assert sum(a == "send_msg" for a, _ in calls) == 1


@pytest.mark.asyncio
async def test_request_ingress_real_flag_and_subtype_before_approval(setup):
    run, c, calls, res, w, app, transaction = setup
    event = {
        "post_type": "request",
        "request_type": "group",
        "sub_type": "invite",
        "self_id": 11111,
        "user_id": 22222,
        "group_id": 33333,
        "flag": "secret-synthetic-event",
        "time": int(time.time()),
    }

    async def ingest(verified):
        return await qq_events.observe_event(
            app=app,
            connector=c,
            payload=event,
            instance=("onebot", "default"),
            transport_verified=verified,
        )

    assert not (await ingest(False))["accepted"]
    assert (await ingest(True))["accepted"]
    res["get_group_system_msg"] = {"join_requests": [], "invited_requests": []}
    output = await run("qq_membership_list_requests", {"count": 10})
    assert event["flag"] not in str(output)
    handle = output["data"]["authenticated_requests"][0]["request_ref"]
    assert (await run("qq_membership_review_applicant", {"request_ref": handle, "approve": True}))[
        "status"
    ] == "denied"
    res["set_group_add_request"] = None
    assert (await run("qq_membership_respond_invite", {"request_ref": handle, "approve": True}))[
        "status"
    ] == "submitted"
    assert (
        await run(
            "qq_membership_respond_invite", {"request_ref": handle, "approve": True}, "op_again"
        )
    )["status"] == "denied"
    assert [p for a, p in calls if a == "set_group_add_request"] == [
        {"flag": event["flag"], "approve": True}
    ]


@pytest.mark.asyncio
async def test_verified_role_and_independent_readback(setup):
    run, c, calls, res, w, _, _ = setup
    w.visibility = "group_scope"
    w.connector_window_ref = "onebot-test:group:33333"
    res["get_group_member_info"] = {"group_id": "33333", "user_id": "11111", "role": "member"}
    assert (await run("qq_set_group_name", {"group_name": "new"}))["status"] == "denied"
    assert all(a != "set_group_name" for a, _ in calls)
    res["get_group_member_info"]["role"] = "admin"
    res["set_group_name"] = None
    res["get_group_info"] = {"group_id": "33333", "group_name": "new"}
    assert (await run("qq_set_group_name", {"group_name": "new"}))["status"] == "succeeded"
    res["get_group_info"] = {"group_id": "different", "group_name": "new"}
    assert (await run("qq_set_group_name", {"group_name": "new"}))["status"] == "submitted"


@pytest.mark.asyncio
async def test_apply_never_falls_back_to_approval_and_already_member_is_not_new_success(
    setup, monkeypatch
):
    from connectors.desktop import qq_actions

    run, c, calls, res, w, _, _ = setup
    records = []

    async def ui(**kwargs):
        records.append(kwargs["group_number"])
        return {"status": "waiting_human", "evidence_type": "no_paired_device"}

    monkeypatch.setattr(qq_actions, "apply_to_group", ui)
    res["get_group_list"] = [{"group_id": "54321"}]
    assert (await run("qq_membership_apply", {"group_number": "54321"}))["status"] == "observed"
    assert (await run("qq_membership_apply", {"group_number": "55555"}))[
        "status"
    ] == "waiting_human"
    assert records == ["55555"] and all(a != "set_group_add_request" for a, _ in calls)
    # Wrong receiver on same configured instance: no new action.
    res["get_login_info"]["user_id"] = "66666"
    assert (await run("qq_membership_apply", {"group_number": "55555"}))["status"] == "denied"
    assert records == ["55555"]


@pytest.mark.asyncio
async def test_no_receipt_not_success_or_retried(setup):
    run, c, calls, res, w, _, _ = setup
    for v in [None, {}, httpx.ReadTimeout("mock failed"), {"message_id": False}]:
        res["send_msg"] = v
        assert (await run("qq_send_msg", {"text": "fixture"}))["status"] == "unknown"
    assert sum(a == "send_msg" for a, _ in calls) == 4


@pytest.mark.asyncio
async def test_live_group_role_gates_actual_projection(setup):
    from ling.capabilities.qq_catalog import (
        capability_specs,
        current_role_for_projection,
        observe_version,
    )

    _, c, calls, res, w, _, _ = setup
    await observe_version(c, stable_instance=w.origin_instance_id)
    w.visibility = "group_scope"
    w.connector_window_ref = "onebot-test:group:33333"
    grants = frozenset(["qq_set_group_admin", "qq_set_group_name", "qq_get_group_info"])
    for role, n in [("member", 1), ("admin", 2), ("owner", 3)]:
        res["get_group_member_info"] = {"group_id": "33333", "user_id": "11111", "role": role}
        actual = await current_role_for_projection(c, w, grants)
        specs = capability_specs(
            grants=grants, window=w, channel="onebot", connector=c, group_role=actual
        )
        assert actual == role and len(specs) == n


@pytest.mark.asyncio
async def test_native_stream_staging_requires_final_content_sha256(setup, monkeypatch):
    import hashlib

    from ling.capabilities.qq_resources import stage_resource
    from ling.capabilities.qq_state import BoundScope, ScopeError, keybox, remember

    _, c, calls, res, w, _, tx = setup
    sc = BoundScope(w.actor_id, c.instance_id, w.platform_account_ref, w.id, w.subject_id, "22222")
    content = b"synthetic resource"

    async def fetch(_url):
        return content, "application/octet-stream"

    monkeypatch.setattr(c, "fetch_media", fetch)
    async with tx() as db:
        ref = await remember(
            db, sc, keybox(c), kind="resource", value="https://gchat.qpic.cn/synthetic"
        )
        for sha, good in [("f" * 64, False), (hashlib.sha256(content).hexdigest(), True)]:

            def respond(p, sha=sha):
                tag = p["stream_id"]
                if "chunk_data" in p:
                    return {"status": "chunk_received", "stream_id": tag}
                return {
                    "status": "file_complete",
                    "stream_id": tag,
                    "sha256": sha,
                    "file_path": "/native/temp/ling_" + tag + ".bin",
                }

            res["upload_file_stream"] = respond
            if good:
                assert (await stage_resource(db, c, sc, ref))["sha256"] == sha
            else:
                with pytest.raises(ScopeError):
                    await stage_resource(db, c, sc, ref)


@pytest.mark.asyncio
async def test_admin_source_and_choice_cannot_cross_stable_instance(setup):
    from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

    _, c, _, _, _, _, tx = setup
    async with tx() as db:
        s = BoundScope("a", "same-runtime", "11111", "", "", "", False, "stable-A")
        ref = await remember(db, s, keybox(c), kind="req_invite", value={"flag": "original"})
        other = BoundScope("a", "same-runtime", "11111", "", "", "", False, "stable-B")
        with pytest.raises(ScopeError):
            await get_ref(db, other, keybox(c), ref, {"req_invite"}, account_request=True)
        assert (await get_ref(db, s, keybox(c), ref, {"req_invite"}, account_request=True))[0][
            "flag"
        ] == "original"


def native_schema(node):
    if isinstance(node, list):
        return {"type": "array", "items": native_schema(node[0])}
    if isinstance(node, dict):
        if "one" in node:
            return {"anyOf": [native_schema(x) for x in node["one"]]}
        if "enum" in node:
            return {"enum": node["enum"]}
        f = node["fields"]
        return {
            "type": "object",
            "properties": {k.rstrip("?"): native_schema(v) for k, v in f.items()},
            "required": [k for k in f if not k.endswith("?")],
        }
    if node.startswith("="):
        return {"const": json.loads(node[1:])}
    if node in {"number", "boolean", "integer", "string", "null"}:
        return {"type": node}
    return {}


@pytest.mark.asyncio
async def test_all_noncompound_canonical_routes_emit_typed_native_payload(
    setup, monkeypatch, tmp_path
):
    """Protocol reachability is NOT proof of the effect. Source-producing/compound cases have separate tests."""
    from jsonschema import Draft202012Validator

    from ling.capabilities.qq_catalog import ALIASES, field_types, lock, onebot_rows
    from ling.capabilities.qq_params import field_plan, plan_schema
    from ling.capabilities.qq_state import BoundScope, keybox, remember

    run, c, calls, res, w, _, tx = setup

    async def fetch_image(_url):
        return b"\x89PNG\r\n\x1a\nsynthetic", "image/png"

    monkeypatch.setattr(c, "fetch_media", fetch_image)
    exceptions = {
        "set_doubt_friends_add_request",
        "delete_msg",
        "set_group_add_request",
        "set_friend_add_request",
        "send_group_forward_msg",
        "send_private_forward_msg",
        "send_forward_msg",
        "forward_group_single_msg",
        "forward_friend_single_msg",
        "create_flash_task",
        "upload_file_stream",
        "send_online_file",
        "send_online_folder",
        "add_custom_face",
        "get_mini_app_ark",
        "click_inline_keyboard_button",
        "set_custom_face_desc",
        "delete_custom_face",
        "download_file_stream",
        "download_file_record_stream",
        "download_file_image_stream",
    }
    problems = []
    called = set()
    private = BoundScope(
        w.actor_id,
        c.instance_id,
        w.platform_account_ref,
        w.id,
        w.subject_id,
        "22222",
        False,
        w.origin_instance_id,
    )
    group = BoundScope(
        w.actor_id,
        c.instance_id,
        w.platform_account_ref,
        w.id,
        w.subject_id,
        "33333",
        True,
        w.origin_instance_id,
    )
    native_values = {
        "fileset": "fixture-set",
        "group": "33333",
        "person": "22222",
        "resource": "https://gchat.qpic.cn/synthetic",
        "url": "https://gchat.qpic.cn/synthetic",
        "message": "1234",
        "sequence": "102",
        "collection_object": "synthetic collectible",
        "emoji": "16",
        "emoji_type": "0",
        "file": "opaque_file_uuid",
        "face": "native-face",
        "folder": "folder-native",
        "forward": "native-forward",
        "online_msg": "1234567",
    }
    by_scope = {}
    async with tx() as db:
        for sc in [private, group]:
            by_scope[sc] = {
                kind: await remember(db, sc, keybox(c), kind=kind, value=v, target=sc.target)
                for kind, v in native_values.items()
            }
    import os

    from connectors.onebot.verify_qq_contracts import attest

    path = tmp_path.resolve() / "attestation"
    path.mkdir()
    key = tmp_path.resolve() / "publisher-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    # Synthetic operator signature exercises the version gate only. The extractor is tested
    # separately against each installation's actual bytes; no platform write is used.
    attest(
        {"missing": [], "added": [], "mismatched": [], "bundle_sha_matches": True},
        "4.18.41-local",
        path,
        key,
        stable_instance=w.origin_instance_id,
        runtime_instance=c.instance_id,
        receiver=c.configured_account_id,
        endpoint=c._config.api_base,
    )
    monkeypatch.setenv("LING_QQ_PUBLISHED_ROOT", str(path))
    monkeypatch.setenv("LING_QQ_PUBLISHER_KEY_FILE", str(key))
    for version in ["4.18.9", "4.18.28", "4.18.41-local"]:
        res["get_version_info"]["app_version"] = version.removesuffix("-local")
        for row in onebot_rows():
            a = row["action"]
            name = row["tool_id"]
            if (
                not a
                or a in exceptions | set(ALIASES)
                or not row["model_callable"]
                or version not in row["versions"]
                or row["route"] != "napcat"
            ):
                continue
            types = field_types(a, version)
            fields = types.get("fields", {})
            props = plan_schema(a, types, name)
            sc = (
                group
                if version in row.get("group_only_versions", ())
                or (("group_id" in fields or a == "group_poke") and not a.startswith("get_friend"))
                else private
            )
            w.visibility = "group_scope" if sc.group else "subject_private"
            w.connector_window_ref = (
                f"{c.instance_id}:{'group' if sc.group else 'private'}:{sc.target}"
            )
            plan = field_plan(a, types)
            args = {}
            extra = {
                "get_file": {"file_ref"},
                "get_image": {"file_ref"},
                "get_record": {"file_ref"},
                "get_forward_msg": {"forward_ref"},
                "delete_essence_msg": {"message_ref"},
                "get_group_files_by_folder": {"folder_ref"},
                "delete_group_folder": {"folder_ref"},
                "create_group_file_folder": {"folder_name"},
                "complete_group_todo": {"message_ref"},
                "set_group_todo": {"message_ref"},
                "cancel_group_todo": {"message_ref"},
                "download_file": {"link_ref"},
                "set_group_member_permissions": {"allow_member_create_group"},
                "set_group_admin": {"enable"},
                "set_group_card": {"card"},
                "set_group_leave": {"group_ref"},
            }
            for field in (
                set(props.get("required", []))
                | extra.get(a, set())
                | (
                    {"person_ref"}
                    if sc.group and "user_id" in fields and "person_ref" in plan
                    else set()
                )
            ):
                schema = props["properties"][field]
                kind = (
                    plan[field][1]
                    if field in plan
                    else ("forward" if field == "forward_ref" else "")
                )
                if kind:
                    refs = by_scope[sc]
                    if kind not in refs:
                        async with tx() as db:
                            refs[kind] = await remember(
                                db, sc, keybox(c), kind=kind, value="12345", target=sc.target
                            )
                    val = refs[kind]
                    args[field] = [val] if schema.get("type") == "array" else val
                elif schema.get("enum"):
                    args[field] = schema["enum"][0]
                elif schema.get("type") == "integer":
                    args[field] = schema.get("minimum", 1)
                elif schema.get("type") == "boolean":
                    args[field] = True
                elif schema.get("type") == "array":
                    args[field] = ["test"]
                else:
                    args[field] = "fixture"
            res["get_group_member_info"] = {
                "group_id": sc.target,
                "user_id": c.configured_account_id,
                "role": "owner",
            }
            res["get_group_info"] = {"group_id": sc.target, "group_name": "fixture"}
            res["get_essence_msg_list"] = []
            res["_get_group_notice"] = []
            res["get_group_member_list"] = [
                {"group_id": sc.target, "user_id": sc.receiver, "role": "owner"}
            ]
            res["get_friend_list"] = []
            res["get_group_list"] = []
            shape = lock()["returns"][lock()["actions"][a]["versions"][version][1]][0]
            example = {
                "object": {"ok": True},
                "array": [],
                "string": "platform",
                "null": None,
                "unspecified": {"ok": True},
            }.get(shape, {"ok": True})
            if a == "send_msg" or a == "send_group_ai_record":
                example = {"message_id": "54321"}
            if a != "get_group_member_info":
                res[a] = example
            if a in {"get_ai_record", "send_group_ai_record"}:
                res["get_ai_characters"] = [
                    {
                        "type": "日常",
                        "characters": [{"character_id": "synthetic", "character_name": "明亮"}],
                    }
                ]
                voices = await run("qq_get_ai_characters", {})
                args = {"voice_ref": voices["data"]["voices"][0]["voice_ref"], "text": "示例"}
            if a == "get_flash_file_url":
                res["get_flash_file_list"] = {
                    "result": 0,
                    "fileLists": [
                        {
                            "isEnd": True,
                            "fileList": [
                                {
                                    "fileSetId": native_values["fileset"],
                                    "name": "fixture.png",
                                    "fileSize": "10",
                                    "srvFileId": "example-file",
                                }
                            ],
                        }
                    ],
                }
                listing = await run(
                    "qq_get_flash_file_list", {"fileset_ref": by_scope[sc]["fileset"]}
                )
                args = {"file_ref": listing["data"]["files"][0]["file_ref"]}
            before = len(calls)
            r = await run(name, args)
            candidates = [p for method, p in calls[before:] if method == a]
            if not candidates:
                problems.append([version, a, r["evidence_type"], sorted(args)])
                continue
            payload = candidates[0]
            errors = list(Draft202012Validator(native_schema(types)).iter_errors(payload))
            unknown = set(payload) - {k.rstrip("?") for k in fields}
            if errors or unknown:
                problems.append(
                    [
                        version,
                        a,
                        [(list(e.path), str(e.validator)) for e in errors],
                        sorted(unknown),
                    ]
                )
            called.add((version, a))
    assert not problems, json.dumps(problems)
    assert {
        v: sum(pair[0] == v for pair in called) for v in ("4.18.9", "4.18.28", "4.18.41-local")
    } == {
        "4.18.9": 116,
        "4.18.28": 122,
        "4.18.41-local": 124,
    }


@pytest.mark.asyncio
async def test_real_window_source_to_target_and_withdrawal(setup, monkeypatch):
    from datetime import UTC, datetime

    from ling.infra.models import IdempotencyKey, Message, MessageAttachment, Window
    from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE

    run, c, calls, res, w, _, tx = setup
    async with tx() as db:
        from ling.infra.models import ConnectorInstance

        db.add(
            ConnectorInstance(scope="onebot", instance_id=w.origin_instance_id, display_name="test")
        )
        await db.flush()
        db.add(
            Window(
                id=w.id,
                actor_id=w.actor_id,
                persona_id="p",
                subject_id=w.subject_id,
                title="synthetic",
                channel=w.channel,
                visibility=w.visibility,
                origin_scope="onebot",
                origin_status="known",
                origin_instance_id="default",
                connector_window_ref=w.connector_window_ref,
                platform_account_ref=w.platform_account_ref,
            )
        )
        await db.flush()
        db.add(
            Message(
                id="msg_synthetic",
                window_id=w.id,
                role="user",
                sender_subject_id=w.subject_id,
                text="synthetic",
                state="completed",
                sequence=1,
            )
        )
        await db.flush()
        db.add_all(
            [
                IdempotencyKey(
                    id="proof-map",
                    key="msg_synthetic",
                    scope=PLATFORM_MESSAGE_ID_SCOPE,
                    result_ref="6789",
                ),
                IdempotencyKey(
                    id="proof-view",
                    key="msg_synthetic",
                    scope=ONEBOT_VIEW_SOURCE_SCOPE,
                    result_ref="11111:6789::22222",
                ),
                MessageAttachment(
                    id="att_s",
                    message_id="msg_synthetic",
                    actor_id=w.actor_id,
                    window_id=w.id,
                    ordinal=0,
                    kind="image",
                    platform_ref={
                        "instance": c.instance_id,
                        "receiver": "11111",
                        "url": "https://gchat.qpic.cn/synthetic",
                    },
                ),
            ]
        )
    res["get_group_list"] = [{"group_id": "33333", "group_name": "同名群"}]
    dest = (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]
    res["forward_group_single_msg"] = None
    assert (
        await run(
            "qq_forward_group_single_msg",
            {"source_message_ref": "msg_synthetic", "destination_ref": dest},
        )
    )["status"] == "unknown"
    assert ("forward_group_single_msg", {"message_id": "6789", "group_id": "33333"}) in calls
    assert (
        await run(
            "qq_forward_friend_single_msg",
            {"source_message_ref": "msg_synthetic", "destination_ref": dest},
        )
    )["status"] == "denied"
    res["forward_friend_single_msg"] = None
    res["get_friend_list"] = [{"user_id": "22222", "nickname": "same name"}]
    person = (await run("qq_get_friend_list", {}))["data"][0]["user_id_ref"]
    assert (
        await run(
            "qq_forward_friend_single_msg",
            {"source_message_ref": "msg_synthetic", "destination_ref": person},
        )
    )["status"] == "unknown"
    assert ("forward_friend_single_msg", {"message_id": "6789", "user_id": "22222"}) in calls
    res["send_forward_msg"] = {"message_id": "776", "forward_id": "forward-verified"}
    res["get_forward_msg"] = {"messages": [{"message_id": "6789"}]}
    assert (
        await run(
            "qq_send_forward_msg",
            {"source_message_refs": ["msg_synthetic"], "destination_ref": dest},
        )
    )["status"] == "succeeded"
    assert (
        "send_forward_msg",
        {
            "group_id": "33333",
            "message": [{"type": "node", "data": {"id": "6789", "nickname": "", "content": []}}],
        },
    ) in calls
    res["send_msg"] = {"message_id": "27548"}

    async def fetch(_):
        return b"fixture bytes", "image/png"

    monkeypatch.setattr(c, "fetch_media", fetch)
    r = await run(
        "qq_messages_send_attachment",
        {"modality": "image", "resource_ref": "msg_synthetic", "destination_ref": dest},
    )
    assert (
        r["status"] == "succeeded"
        and calls[-1] == ("get_login_info", {})
        and calls[-2][0] == "send_msg"
        and calls[-2][1]["message"][0]["type"] == "image"
        and "https://" not in str(calls[-2][1])
    )
    assert (
        await run(
            "qq_messages_send_attachment", {"modality": "audio", "resource_ref": "msg_synthetic"}
        )
    )["status"] == "denied"
    assert (
        await run("qq_messages_reply", {"source_message_ref": "msg_synthetic", "text": "reply"})
    )["status"] == "succeeded"
    async with tx() as db:
        m = await db.get(Message, "msg_synthetic")
        m.retracted_at = datetime.now(UTC)
    before = sum(a == "forward_group_single_msg" for a, _ in calls)
    assert (
        await run(
            "qq_forward_group_single_msg",
            {"source_message_ref": "msg_synthetic", "destination_ref": dest},
        )
    )["status"] == "denied"
    assert sum(a == "forward_group_single_msg" for a, _ in calls) == before


@pytest.mark.asyncio
async def test_compound_asset_actions_dont_accept_paths_or_unguarded_callbacks(
    setup, monkeypatch, tmp_path
):
    import base64
    import hashlib
    import os

    from connectors.onebot.publish_qq_asset import publish

    from ling.capabilities.qq_state import BoundScope, keybox, remember

    run, c, calls, res, w, _, tx = setup
    s = BoundScope(
        w.actor_id,
        c.instance_id,
        w.platform_account_ref,
        w.id,
        w.subject_id,
        "22222",
        False,
        w.origin_instance_id,
    )
    async with tx() as db:
        media = await remember(
            db, s, keybox(c), kind="resource", value="https://gchat.qpic.cn/synthetic"
        )
        face = await remember(
            db,
            s,
            keybox(c),
            kind="face_metadata",
            value={"res_id": "face1", "md5": "f" * 32, "emoji_id": "2"},
        )
        card = await remember(
            db,
            s,
            keybox(c),
            kind="miniapp",
            value={
                "type": "bili",
                "title": "fixture",
                "desc": "",
                "jumpUrl": "https://www.bilibili.com/video/fixture",
                "picUrl": "",
            },
        )
        other = await remember(db, s, keybox(c), kind="person", value="33333")

    async def fetch(_):
        return b"fixture-content", "image/png"

    monkeypatch.setattr(c, "fetch_media", fetch)
    chunks = {}

    def upload(p):
        k = p["stream_id"]
        if p.get("chunk_data"):
            chunks[k] = hashlib.sha256(base64.b64decode(p["chunk_data"])).hexdigest()
            return {"stream_id": k, "status": "chunk_received"}
        return {
            "stream_id": k,
            "status": "file_complete",
            "sha256": chunks[k],
            "file_path": "/native/temp/ling_" + k + ".bin",
        }

    res["upload_file_stream"] = upload
    res["create_flash_task"] = {"task_id": "t1"}
    res["send_online_file"] = None
    res["add_custom_face"] = None
    res["set_custom_face_desc"] = {"result": 0}
    res["fetch_custom_face_detail"] = [
        {"emoId": 2, "resId": "face1", "md5": "f" * 32, "desc": "fixture"}
    ]
    res["delete_custom_face"] = None
    res["get_mini_app_ark"] = {"data": {"app": "com.tencent.miniapp_01", "desc": "fixture"}}
    for a, args in [
        ("create_flash_task", {"resource_refs": [media]}),
        ("send_online_file", {"resource_ref": media}),
        ("add_custom_face", {"resource_ref": media}),
        ("set_custom_face_desc", {"face_ref": face, "desc": "fixture"}),
        ("delete_custom_face", {"face_ref": face}),
        ("get_mini_app_ark", {"card_ref": card}),
    ]:
        r = await run("qq_" + a, args)
        assert r["status"] in {"observed", "submitted", "succeeded"}, (a, r)
        assert not any("/native/temp" in str(value) for value in r.values())
        assert any(method == a for method, _ in calls)
    assert (await run("qq_upload_file_stream", {"resource_ref": media}))[
        "evidence_type"
    ] == "content_hash_readback"
    assert (await run("qq_send_online_folder", {"folder_ref": "/native/secret"}))[
        "status"
    ] == "denied"
    root = tmp_path.resolve() / "native"
    obj = root / "objects" / "synthetic"
    obj.mkdir(parents=True)
    asset = obj / "sample"
    asset.write_text("fixture")
    asset.chmod(0o400)
    obj.chmod(0o500)
    key = tmp_path.resolve() / "publisher"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    try:
        publish(
            root=root,
            key_file=key,
            object_id="synthetic",
            stable_instance=w.origin_instance_id,
            instance=c.instance_id,
            receiver=s.receiver,
            actor=s.actor,
            subject=s.subject,
            window=w.id,
            destination=s.target,
            label="共享文件夹",
        )
        monkeypatch.setenv("LING_QQ_PUBLISHED_ROOT", str(root))
        monkeypatch.setenv("LING_QQ_PUBLISHER_KEY_FILE", str(key))
        items = await run("qq_resources_list_published", {})
        assert (
            items["status"] == "observed"
            and len(items["data"]) == 1
            and str(root) not in str(items)
        )
        handle = items["data"][0]["folder_ref"]
        assert (await run("qq_send_online_folder", {"folder_ref": handle, "person_ref": other}))[
            "status"
        ] == "denied"
        res["send_online_folder"] = None
        assert (await run("qq_send_online_folder", {"folder_ref": handle}))["status"] == "submitted"
        assert calls[-1] == ("send_online_folder", {"user_id": s.target, "folder_path": str(obj)})
    finally:
        obj.chmod(0o700)


@pytest.mark.asyncio
async def test_actual_stream_connector_http_responses_all_three_routes(setup):
    import base64
    import hashlib

    from ling.capabilities.qq_state import BoundScope, keybox, remember

    run, c, _, _, w, _, tx = setup
    scope = BoundScope(
        w.actor_id,
        c.instance_id,
        w.platform_account_ref,
        w.id,
        w.subject_id,
        "22222",
        False,
        w.origin_instance_id,
    )
    async with tx() as db:
        ref = await remember(db, scope, keybox(c), kind="file", value="platform-file-id")
    file = b"synthetic"
    seen = []

    def handle(req):
        a = req.url.path[1:]
        p = json.loads(req.content)
        seen.append((a, p))
        if a in {"get_login_info", "get_version_info"}:
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "retcode": 0,
                    "data": {"user_id": "11111"}
                    if a == "get_login_info"
                    else {
                        "app_name": "NapCat.Onebot",
                        "app_version": "4.18.28",
                        "protocol_version": "v11",
                    },
                },
            )
        frames = [
            {
                "type": "stream",
                "data_type": "file_info",
                "file_name": "fixture.bin",
                "file_size": len(file),
            },
            {
                "type": "stream",
                "data_type": "file_chunk",
                "index": 0,
                "size": len(file),
                "data": base64.b64encode(file).decode(),
            },
            {
                "type": "response",
                "data_type": "file_complete",
                "total_bytes": len(file),
                "total_chunks": 1,
            },
        ]
        return httpx.Response(
            200,
            content=b"\r\n\r\n".join(
                json.dumps(
                    {
                        "retcode": 0,
                        "status": "ok",
                        "echo": "synthetic",
                        "stream": "stream-action",
                        "data": x,
                    }
                ).encode()
                for x in frames
            ),
        )

    c._http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    for a in ["download_file_stream", "download_file_record_stream", "download_file_image_stream"]:
        r = await run("qq_" + a, {"file_ref": ref})
        assert (
            r["status"] == "observed"
            and r["data"]["content_sha256"] == hashlib.sha256(file).hexdigest()
        )
        assert (a, {"file_id": "platform-file-id"}) in seen
    await c._http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("original_state", ["submitted", "unknown", "dispatching"])
async def test_membership_notice_observes_membership_without_attributing_prior_request(
    setup, original_state
):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from ling.infra.models import ConnectorInstance, DeliveryReceiptRow, Operation, Window
    from ling.kernel.channel_actions import KIND, binding, digest

    _, c, calls, res, w, app, tx = setup
    async with tx() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="default", display_name="test"))
        await db.flush()
        win = Window(
            id=w.id,
            actor_id=w.actor_id,
            persona_id="p",
            subject_id=w.subject_id,
            title="synthetic",
            channel=w.channel,
            visibility=w.visibility,
            origin_status="known",
            origin_scope="onebot",
            origin_instance_id="default",
            platform_account_ref=w.platform_account_ref,
            connector_window_ref=w.connector_window_ref,
        )
        db.add(win)
        await db.flush()
        db.add(
            Operation(
                id="op-membership",
                kind=KIND,
                actor_id=w.actor_id,
                subject_id=w.subject_id,
                state=original_state,
                created_at=datetime.now(UTC) - timedelta(seconds=5),
                payload={
                    "tool": "qq_membership_apply",
                    "target": w.id,
                    "source": w.id,
                    "origin": "turn:synthetic",
                    "binding": binding(win),
                    "apply_key": digest(["onebot", "11111", "33333"]),
                },
            )
        )
    ev = {
        "post_type": "notice",
        "notice_type": "group_increase",
        "user_id": "11111",
        "self_id": "11111",
        "group_id": "33333",
        "time": int(time.time()),
    }

    async def notice(e, verified):
        return await qq_events.observe_event(
            app=app,
            connector=c,
            payload=e,
            instance=("onebot", "default"),
            transport_verified=verified,
        )

    async def state():
        async with tx() as db:
            return (await db.get(Operation, "op-membership")).state

    res["get_group_list"] = []
    await notice(ev, False)
    await notice({**ev, "user_id": "22222"}, True)
    await notice(ev, True)
    assert await state() == original_state
    res["get_group_list"] = [{"group_id": "33333"}]
    await notice(ev, True)
    await notice(ev, True)
    assert await state() == original_state
    async with tx() as db:
        assert (
            len(
                (
                    await db.scalars(
                        select(DeliveryReceiptRow).where(
                            DeliveryReceiptRow.operation_id == "op-membership"
                        )
                    )
                ).all()
            )
            == 1
        )
    async with tx() as db:
        rec = await db.scalar(
            select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == "op-membership")
        )
        assert (
            rec.state == "observed" and rec.action_evidence["application_result"] == "uncorrelated"
        )
    assert all(method not in {"set_group_add_request", "send_msg"} for method, _ in calls)


@pytest.mark.asyncio
async def test_search_candidate_remains_read_only_even_after_platform_info(setup):
    from ling.capabilities.qq_state import keybox, remember

    run, c, calls, res, w, _, tx = setup
    sc = qq_execution.scope_for(c, w, w.platform_account_ref, w.subject_id)
    async with tx() as db:
        tentative = await remember(db, sc, keybox(c), kind="found_group", value="33333")
    res["get_group_info"] = {"group_id": "33333", "group_name": "同名不代表同群"}
    r = await run("qq_get_group_info", {"group_ref": tentative})
    assert r["status"] == "observed" and r["data"]["group_id"] == "33333"
    for candidate in [tentative, r["data"]["group_id_ref"]]:
        assert (await run("qq_send_msg", {"text": "fixture", "destination_ref": candidate}))[
            "status"
        ] == "denied"
    assert all(a != "send_msg" for a, _ in calls)


@pytest.mark.asyncio
async def test_verified_keyboard_and_real_request_reviews_are_separate(setup):
    from ling.infra.models import ConnectorInstance, IdempotencyKey, Message, Window
    from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE

    run, c, calls, res, w, app, tx = setup
    w.visibility = "group_scope"
    w.connector_window_ref = "onebot-test:group:33333"
    async with tx() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="default", display_name="test"))
        await db.flush()
        win = Window(
            id=w.id,
            actor_id=w.actor_id,
            persona_id="p",
            subject_id=w.subject_id,
            title="synthetic",
            channel=w.channel,
            visibility=w.visibility,
            origin_status="known",
            origin_scope="onebot",
            origin_instance_id="default",
            platform_account_ref=w.platform_account_ref,
            connector_window_ref=w.connector_window_ref,
        )
        db.add(win)
        await db.flush()
        db.add(
            Message(
                id="msg_keyboard",
                window_id=w.id,
                role="user",
                sender_subject_id="s1",
                text="synthetic action",
                state="completed",
                sequence=1,
            )
        )
        await db.flush()
        db.add_all(
            [
                IdempotencyKey(
                    id="kp", key="msg_keyboard", scope=PLATFORM_MESSAGE_ID_SCOPE, result_ref="34567"
                ),
                IdempotencyKey(
                    id="kq",
                    key="msg_keyboard",
                    scope=ONEBOT_VIEW_SOURCE_SCOPE,
                    result_ref="11111:34567::22222",
                ),
            ]
        )
    keyboard = {
        "type": "keyboard",
        "data": {
            "content": {
                "app_id": "8888",
                "rows": [
                    {
                        "buttons": [
                            {
                                "id": "b1",
                                "render_data": {"label": "查看"},
                                "action": {
                                    "type": 1,
                                    "data": "callback-private",
                                    "permission": {"type": 2},
                                },
                            }
                        ]
                    }
                ],
            }
        },
    }
    payload = {
        "group_id": 33333,
        "message_id": 34567,
        "message_seq": "76543",
        "message": [{**keyboard, "type": "json"}],
    }
    res["get_msg"] = payload
    res["click_inline_keyboard_button"] = {"result": 0}
    args = {"message_ref": "msg_keyboard"}
    r = await run("qq_get_msg", args)
    assert "buttons" not in r["data"]  # lookalike JSON is not native authority
    payload["message"] = [keyboard]
    r = await run("qq_get_msg", args)
    ref = r["data"]["buttons"][0]["button_ref"]
    assert "callback-private" not in str(r)
    assert (await run("qq_click_inline_keyboard_button", {"button_ref": ref}))[
        "status"
    ] == "submitted"
    assert calls[-1][1] == {
        "group_id": "33333",
        "bot_appid": "8888",
        "msg_seq": "76543",
        "button_id": "b1",
        "callback_data": "callback-private",
    }
    w.visibility = "subject_private"
    w.connector_window_ref = "onebot-test:private:22222"
    base = {
        "post_type": "request",
        "self_id": "11111",
        "user_id": "22222",
        "time": int(time.time()),
    }
    for e in [
        {**base, "request_type": "friend", "flag": "original-friend"},
        {
            **base,
            "request_type": "group",
            "sub_type": "add",
            "group_id": "33333",
            "flag": "original-applicant",
        },
    ]:
        assert (
            await qq_events.observe_event(
                app=app,
                connector=c,
                payload=e,
                instance=("onebot", "default"),
                transport_verified=True,
            )
        )["accepted"]
    res["get_group_system_msg"] = {"join_requests": [], "invited_requests": []}
    req = (await run("qq_membership_list_requests", {"count": 10}))["data"][
        "authenticated_requests"
    ]
    by = {r["request_type"]: r["request_ref"] for r in req}
    res["set_group_add_request"] = None
    res["set_friend_add_request"] = None
    res["get_group_member_info"] = {"group_id": "33333", "user_id": "11111", "role": "member"}
    assert (
        await run("qq_membership_review_applicant", {"request_ref": by["add"], "approve": False})
    )["status"] == "denied"
    res["get_group_member_info"]["role"] = "admin"
    assert (
        await run("qq_membership_review_applicant", {"request_ref": by["add"], "approve": False})
    )["status"] == "submitted"
    assert (
        await run("qq_contacts_respond_request", {"request_ref": by["friend"], "approve": True})
    )["status"] == "submitted"


@pytest.mark.asyncio
async def test_actual_app_box_required_for_review_and_single_use_claim(setup, tmp_path):
    from ling.capabilities.qq_state import (
        ScopeError,
        describe_review_refs,
        get_ref,
        keybox,
        remember,
    )
    from ling.kernel.qq_native_witness import READER, install

    _, c, _, _, w, _, transaction = setup
    scope = qq_execution.scope_for(c, w, w.platform_account_ref, w.subject_id)
    configured = keybox(c)
    alien = SecretBox(Settings(root_key="another-app-domain", data_dir=tmp_path))
    async with transaction() as db:
        ref = await remember(db, scope, configured, kind="found_group", value="33333")
    args = {"group_ref": ref}
    async with transaction() as db:
        labels = await describe_review_refs(db, w, w.subject_id, args, read_port=READER, box=alien)
        assert "不可核准" in labels["group_ref:" + ref]
        with pytest.raises(ScopeError, match="unreadable_bound_source"):
            await get_ref(db, scope, alien, ref, {"found_group"}, claim="wrong")
        install(c, box=configured)
        labels = await describe_review_refs(
            db, w, w.subject_id, args, read_port=READER, box=keybox(c)
        )
        assert labels["group_ref:" + ref] == "群号 33333"
        v, _ = await get_ref(db, scope, keybox(c), ref, {"found_group"}, claim="right")
        assert v == "33333"


@pytest.mark.asyncio
async def test_detect_rotation_after_business_read_and_native_object_mismatch(setup):
    run, _, _, res, _, _, _ = setup

    def rotates(_):
        res["get_login_info"] = {"user_id": "98765"}
        return [{"group_id": "99999", "group_name": "should-not-leak"}]

    res["get_group_list"] = rotates
    rotated = await run("qq_get_group_list", {})
    assert rotated["status"] == "denied" and "should-not-leak" not in str(rotated)
    res["get_login_info"] = {"user_id": "11111"}
    res["get_group_list"] = [{"group_id": "33333", "group_name": "ok"}]
    ref = (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]
    res["get_group_info"] = {"group_id": "44444", "group_name": "unrelated-object"}
    wrong = await run("qq_get_group_info", {"group_ref": ref})
    assert wrong["status"] == "unknown" and "unrelated-object" not in str(wrong)


@pytest.mark.asyncio
async def test_apply_never_uses_membership_from_rotated_account(setup):
    run, _, calls, res, _, _, _ = setup

    def observed(_):
        res["get_login_info"] = {"user_id": "77777"}
        return [{"group_id": "33333"}]

    res["get_group_list"] = observed
    out = await run("qq_membership_apply", {"group_number": "33333"})
    assert out["status"] == "denied" and out["evidence_type"] == "membership_account_rotated"
    assert all(a.startswith("get_") for a, _ in calls)


@pytest.mark.asyncio
async def test_schema_rollback_preserves_bound_sources_and_allows_empty_roundtrip(setup):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import delete, inspect

    from ling.capabilities.qq_state import QQBoundReference, keybox, remember

    _, c, _, _, w, _, tx = setup
    scope = qq_execution.scope_for(c, w, w.platform_account_ref, w.subject_id)
    migration = importlib.import_module("migrations.versions.0127_qq_bound_references")

    def migrate(connection, operation):
        with Operations.context(MigrationContext.configure(connection)):
            operation()
        return inspect(connection).has_table("qq_bound_references")

    async with tx() as db:
        ref = await remember(db, scope, keybox(c), kind="group", value="33333")
    async with tx() as db:
        with pytest.raises(RuntimeError, match="保留当前数据库结构"):
            await (await db.connection()).run_sync(migrate, migration.downgrade)
        assert await db.get(QQBoundReference, ref) is not None
        # The only row here is synthetic, in a disposable per-test schema.
        await db.execute(delete(QQBoundReference).where(QQBoundReference.id == ref))
        connection = await db.connection()
        assert not await connection.run_sync(migrate, migration.downgrade)
        assert await connection.run_sync(migrate, migration.upgrade)


@pytest.mark.asyncio
async def test_unrecognized_installation_and_unattested_fork_wire_match_dispatch(setup):
    from ling.capabilities.qq_catalog import capability_specs, observe_version

    run, c, calls, res, w, _, _ = setup
    res["get_group_list"] = []
    for version, should_reach in [("unknown-build", False), ("4.18.41", True)]:
        res["get_version_info"]["app_version"] = version
        await observe_version(c, refresh=True, stable_instance=w.origin_instance_id)
        specs = capability_specs(
            channel="onebot", window=w, grants=frozenset({"qq_get_group_list"}), connector=c
        )
        assert bool(specs) is should_reach
        before = len(calls)
        r = await run("qq_get_group_list", {})
        assert r["status"] == ("observed" if should_reach else "unsupported")
        assert any(a == "get_group_list" for a, _ in calls[before:]) is should_reach


async def test_napcat_profile_likes_and_group_card_check_actual_objects(setup):
    run, _, calls, res, window, *_ = setup
    res["get_version_info"]["app_version"] = "4.18.42"
    res["send_like"] = None
    res["get_profile_like"] = {
        "uid": "ignore_this",
        "favoriteInfo": {"total_count": 16, "today_count": 3},
        "voteInfo": {"new_count": 2, "userInfos": [{"uid": "ignore_this"}]},
    }
    assert (await run("qq_send_like", {}))["status"] == "submitted"
    assert calls[-1] == ("send_like", {"user_id": "22222", "times": 1})
    info = await run("qq_get_profile_like", {})
    assert ("get_profile_like", {"start": 0, "count": 10}) in calls
    assert info["data"]["voteInfo"] == {"new_count": 2}
    assert info["data"]["favoriteInfo"]["today_count"] == 3 and "ignore_this" not in str(info)
    res["get_online_clients"] = []
    assert (await run("qq_get_online_clients", {}))["status"] == "unknown"
    res["set_qq_profile"] = {"result": 0}
    res["get_stranger_info"] = {"user_id": 11111, "nickname": "小夏", "long_nick": "下雨了"}
    changes = {"nickname": "小夏", "personal_note": "晴天"}
    assert (await run("qq_set_qq_profile", changes))["status"] == "submitted"
    res["get_stranger_info"]["long_nick"] = "晴天"
    assert (await run("qq_set_qq_profile", changes))["status"] == "succeeded"
    assert ("get_stranger_info", {"user_id": "11111", "no_cache": True}) in calls
    res["set_self_longnick"] = {"result": 0}
    res["get_stranger_info"]["long_nick"] = ""
    assert (await run("qq_set_self_longnick", {"longNick": ""}))["status"] == "succeeded"

    window.visibility = "group_scope"
    window.connector_window_ref = "onebot-test:group:33333"
    assert (await run("qq_get_profile_like", {}))["status"] == "denied"
    assert (await run("qq_send_like", {}))["status"] == "denied"
    assert (await run("qq_set_group_card", {}))["status"] == "denied"
    res["set_group_card"] = None
    res["get_group_member_info"] = {"group_id": 33333, "user_id": 11111, "card": "小夏"}
    assert (await run("qq_set_group_card", {"card": "小夏"}))["status"] == "succeeded"
    assert ("set_group_card", {"group_id": "33333", "user_id": "11111", "card": "小夏"}) in calls
    assert sum(a == "send_like" for a, _ in calls) == 1


@pytest.mark.parametrize("backend", ["napcat", "snowluma"])
async def test_rotation_during_send_never_mints_a_recall_handle(setup, backend):
    from tests.integration.test_qq_qzone import NC, SL

    run, _, calls, res, *_ = setup
    res["get_version_info"] = NC if backend == "napcat" else SL

    def rotates(_):
        res["get_login_info"] = {"user_id": "98765"}
        return {"message_id": 4567}

    res["send_msg"] = rotates
    sent = await run("qq_send_msg", {"text": "模拟账号切换"})
    assert sent["status"] == "unknown" and "own_message_ref" not in str(sent)
    assert sum(a == "send_msg" for a, _ in calls) == 1


async def test_matching_group_name_after_sender_rotation_is_not_confirmation(setup):
    run, _, calls, res, w, _, _ = setup
    w.visibility = "group_scope"
    w.connector_window_ref = "onebot-test:group:33333"
    res["set_group_name"] = None
    res["get_group_member_info"] = {"group_id": 33333, "user_id": 11111, "role": "owner"}

    def readback(_):
        res["get_login_info"] = {"user_id": "98765"}
        return {"group_id": 33333, "group_name": "测试群"}

    res["get_group_info"] = readback
    r = await run("qq_set_group_name", {"group_name": "测试群"})
    assert r["status"] == "unknown" and r["evidence_type"] == "write_account_rotated"
    assert sum(a == "set_group_name" for a, _ in calls) == 1


async def test_connection_stops_while_checking_sent_message(setup):
    run, connector, calls, res, *_ = setup

    def disconnect(_):
        connector._ling_runtime_active = False
        return {"user_id": "11111"}

    def sent(_):
        res["get_login_info"] = disconnect
        return {"message_id": 4567}

    res["send_msg"] = sent
    receipt = await run("qq_send_msg", {"text": "测试连接替换"})
    assert receipt["status"] == "unknown" and "own_message_ref" not in str(receipt)
    assert sum(a == "send_msg" for a, _ in calls) == 1


@pytest.mark.parametrize("rotate", [True, False])
async def test_recall_receipt_checked_on_sender_account(setup, rotate):
    run, _, calls, res, *_ = setup
    res["send_msg"] = {"message_id": 7654}
    sent = await run("qq_send_msg", {"text": "测试撤回"}, "op_artificial_send")

    def recall(_):
        if rotate:
            res["get_login_info"] = {"user_id": "98765"}
        return None

    res["delete_msg"] = recall
    args = {"message_ref": sent["data"]["own_message_ref"]}
    receipt = await run("qq_delete_msg", args, "op_artificial_recall")
    assert receipt["status"] == ("unknown" if rotate else "succeeded")
    res["get_login_info"] = {"user_id": "11111"}
    assert (await run("qq_delete_msg", args, "op_repeat_recall"))["status"] == "denied"
    assert sum(a == "delete_msg" for a, _ in calls) == 1


@pytest.mark.parametrize("rotate", [True, False])
async def test_history_recall_does_not_mark_other_accounts_receipt(setup, rotate):
    from datetime import UTC, datetime

    from ling.infra.models import DeliveryReceiptRow, Message, Operation
    from tests.integration.test_qq_snowluma_execution import witnessed

    run, _, calls, res, w, _, tx = setup
    await witnessed(setup)
    async with tx() as db:
        db.add(
            Message(
                id="msg_actor",
                window_id=w.id,
                turn_id="turn_actor",
                role="actor",
                text="模拟回复",
                origin="model_inference",
                sequence=2,
                state="completed",
            )
        )
        db.add(
            Operation(
                id="op_delivery",
                kind="delivery",
                actor_id=w.actor_id,
                state="succeeded",
                payload={"reply_plan": "plan_turn_actor", "part_ordinal": 1, "parts_total": 1},
            )
        )
        await db.flush()
        db.add(
            DeliveryReceiptRow(
                id="rcpt_actor",
                operation_id="op_delivery",
                channel="onebot",
                state="delivered",
                platform_message_id="7654",
                observed_at=datetime.now(UTC),
            )
        )

    def recall(_):
        if rotate:
            res["get_login_info"] = {"user_id": "98765"}
        return None

    res["delete_msg"] = recall
    receipt = await run("qq_delete_msg", {"message_ref": "msg_actor"})
    assert receipt["status"] == ("unknown" if rotate else "succeeded"), receipt
    assert [p for a, p in calls if a == "delete_msg"] == [{"message_id": "7654"}]
    async with tx() as db:
        msg = await db.get(Message, "msg_actor")
        assert (msg.recalled_at is None) is rotate
        assert (msg.recall_receipt_id is None) is rotate
