"""Offline catalogue contract: registered installation, safe products and wire are different facts."""

from types import SimpleNamespace as NS

import pytest
from jsonschema import Draft202012Validator

from ling.capabilities.qq_catalog import (
    ALIASES,
    capability_catalog,
    capability_specs,
    common_contract,
    field_types,
    lock,
    onebot_rows,
    row_for,
)
from ling.capabilities.qq_params import NON_BUSINESS, VERSIONS
from ling.contracts.v1 import CapabilityDescriptor

NAPCAT_REACTIONS = {"qq_set_msg_emoji_like", "qq_get_emoji_likes", "qq_fetch_emoji_like"}


def window(group=False):
    return NS(
        visibility="group_scope" if group else "subject_private",
        archived=False,
        contact_unavailable=False,
    )


@pytest.mark.parametrize(("version", "count"), zip(VERSIONS, (172, 178, 180, 206), strict=True))
def test_installation_vs_wire(version, count):
    actions = lock()["actions"]
    raw = [
        r for r in onebot_rows() if r["action"] in actions and not r["route"].endswith("_variant")
    ]
    assert len(raw) == len({r["action"] for r in raw}) == len(actions) == 206
    assert sum(version in r["versions"] for r in raw) == count
    specs = capability_specs(
        channel="onebot",
        grants=frozenset(r["grant_key"] for r in raw),
        window=window(),
        connector=NS(_qq_observed_version=version),
    )
    names = {s.tool_id for s in specs}
    assert len(names) == len(specs)
    for row in raw:
        action = row["action"]
        assert row["live_verified"] is False
        assert (row["tool_id"] in names) == (
            row["model_callable"]
            and version in row["versions"]
            and row["tool_id"] not in NAPCAT_REACTIONS
        )
        if row["category"] in NON_BUSINESS:
            assert not row["model_callable"] and row_for(row["tool_id"]) is None
        elif row["model_callable"]:
            assert row_for(row["tool_id"])["action"] == ALIASES.get(action, action)
    for s in specs:
        Draft202012Validator.check_schema(s.input_schema)
        assert not (
            set(s.input_schema["properties"])
            & {"action", "method", "headers", "url", "path", "flag", "params", "rawData"}
        )


@pytest.mark.parametrize("version", (*VERSIONS, "4.18.41-unattested", "snowluma-2.4.2", None))
def test_reaction_tools_require_a_supported_group_and_an_exact_grant(version):
    reactions = NAPCAT_REACTIONS | {"qq_get_msg_emoji_likes"}
    expected = reactions if version == "snowluma-2.4.2" else NAPCAT_REACTIONS if version else set()
    connector = NS(
        _qq_observed_version=version,
        capabilities=lambda: CapabilityDescriptor(
            capability_id="onebot", version="11", supports_group=True, supports_emoji_like=True
        ),
    )
    for group, grants in ((False, reactions), (True, reactions), (True, {"qq_get_emoji_likes"})):
        specs = capability_specs(
            channel="onebot",
            grants=frozenset(grants),
            window=window(group),
            connector=connector,
        )
        assert {s.tool_id for s in specs} == (expected & grants if group else set())
        for spec in specs:
            Draft202012Validator.check_schema(spec.input_schema)


def test_no_unbound_or_privileged_fallback():
    rs = onebot_rows()
    grants = frozenset(r["grant_key"] for r in rs)
    c = NS(_qq_observed_version=None)
    assert not capability_specs(channel="onebot", grants=grants, window=None, connector=c)
    assert not capability_specs(channel="onebot", grants=frozenset(), window=window(), connector=c)
    projected = capability_specs(channel="onebot", grants=grants, window=window(), connector=c)
    assert all(row_for(s.tool_id)["action"] is None for s in projected)
    c._qq_observed_version = "4.18.41-unattested"
    common = capability_specs(channel="onebot", grants=grants, window=window(), connector=c)
    assert any(row_for(s.tool_id)["action"] == "get_group_list" for s in common)
    assert all(not (a := row_for(s.tool_id)["action"]) or common_contract(a) for s in common)
    names = {
        s.tool_id
        for s in capability_specs(channel="onebot", grants=grants, window=window(True), connector=c)
    }
    assert not names & {
        "qq_membership_apply",
        "qq_get_friend_list",
        "qq_membership_review_applicant",
        "qq_get_friend_msg_history",
    }
    assert not names & {
        "qq_check_url_safely",
        "qq_set_doubt_friends_add_request",
    }  # native no-op/ignored parameter
    assert len({r["channel"] for r in capability_catalog()}) == 2


def test_napcat_space_access_is_private_and_writes_need_confirmation():
    rows = [
        row
        for row in onebot_rows()
        if "qzone" in (row["action"] or "") and "4.18.42" in row["versions"]
    ]
    assert len(rows) == 28
    for row in rows:
        read = row["action"].startswith("get_")
        assert row["audience"] == "account_private"
        assert (row["effect"] == "read_only") == read
        assert row["requires_confirmation"] != read
        assert (row["effect"] == "destructive") == row["action"].startswith("delete_")
    assert not capability_specs(
        channel="onebot",
        grants=frozenset(row["grant_key"] for row in rows),
        window=window(group=True),
        connector=NS(_qq_observed_version="4.18.42"),
        group_role="owner",
    )


@pytest.mark.parametrize("action", sorted(lock()["actions"]))
def test_each_declared_action_has_version_schema_and_its_own_audit_criterion(action):
    d = lock()["actions"][action]
    assert d["criterion"] and d["label"]
    for v, (_, ret) in d["versions"].items():
        assert field_types(action, v) is not None and ret in lock()["returns"]


def test_stream_hash_sequence_echo_and_truncation():
    import base64
    import hashlib
    import json

    from connectors.onebot.business import decode_download_stream

    from ling.ports.channel import ChannelError

    chunk = b"synthetic"
    frames = [
        {"type": "stream", "data_type": "file_info", "file_size": len(chunk)},
        {
            "type": "stream",
            "data_type": "file_chunk",
            "index": 0,
            "size": len(chunk),
            "data": base64.b64encode(chunk).decode(),
        },
        {
            "type": "response",
            "data_type": "file_complete",
            "total_chunks": 1,
            "total_bytes": len(chunk),
        },
    ]

    def encoded(xs, echo=False):
        return b"\r\n\r\n".join(
            json.dumps(
                {
                    "retcode": 0,
                    "status": "ok",
                    "stream": "stream-action",
                    "echo": "other" if echo and i == 1 else "ticket",
                    "data": f,
                }
            ).encode()
            for i, f in enumerate(xs)
        )

    assert decode_download_stream(encoded(frames)) == {
        "file_size": len(chunk),
        "content_sha256": hashlib.sha256(chunk).hexdigest(),
    }
    for raw in [
        encoded(frames[:-1]),
        encoded([frames[0], {**frames[1], "index": 1}, frames[-1]]),
        encoded(frames, True),
        encoded([frames[0], {**frames[1], "data": "?"}, frames[-1]]),
        encoded([{**frames[0], "file_size": len(chunk) + 1}, *frames[1:]]),
    ]:
        with pytest.raises(ChannelError):
            decode_download_stream(raw)


def test_native_published_folder_checks_tree_and_owner_scope(monkeypatch, tmp_path):
    import os

    from connectors.onebot.publish_qq_asset import PublicationError, publish, tree_hash

    from ling.capabilities.qq_resources import publication
    from ling.capabilities.qq_state import BoundScope, ScopeError

    root = tmp_path.resolve() / "share"
    obj = root / "objects" / "fixture"
    obj.mkdir(parents=True)
    f = obj / "sample.txt"
    f.write_text("synthetic")
    f.chmod(0o400)
    obj.chmod(0o500)
    k = tmp_path.resolve() / "dedicated-publisher-key"
    k.write_bytes(os.urandom(32))
    k.chmod(0o600)
    scope = BoundScope("actor", "desk", "11111", "w", "s", "22222")
    params = dict(
        root=root,
        key_file=k,
        object_id="fixture",
        actor="actor",
        instance="desk",
        receiver="11111",
        window="w",
        subject="s",
        destination="33333",
        label="样例目录",
    )
    try:
        publish(**params)
        monkeypatch.setenv("LING_QQ_PUBLISHED_ROOT", str(root))
        monkeypatch.setenv("LING_QQ_PUBLISHER_KEY_FILE", str(k))
        assert publication(scope, "fixture", "33333")["entries"] == 1
        for dest, name in [("33334", "fixture"), ("33333", "../fixture")]:
            with pytest.raises(ScopeError):
                publication(scope, name, dest)
        f.chmod(0o600)
        f.write_text("changed")
        f.chmod(0o400)
        with pytest.raises(ScopeError):
            publication(scope, "fixture", "33333")
        obj.chmod(0o700)
        f.unlink()
        f.symlink_to(k)
        obj.chmod(0o500)
        with pytest.raises(PublicationError):
            tree_hash(root, "fixture")
    finally:
        obj.chmod(0o700)


def test_catalogue_describes_window_and_version_restrictions_independently():
    from ling.capabilities.qq_catalog import version_allowed, window_scope_allowed

    rows = {r["tool_id"]: r for r in capability_catalog() if r["channel"] == "onebot"}
    for name in (
        "qq_get_profile_like",
        "qq_profile_like_people",
        "qq_client_open_miniapp",
        "qq_get_friend_msg_history",
        "qq_membership_apply",
        "qq_get_qzone_share_ark",
    ):
        assert rows[name]["audience"] == "account_private"
        assert window_scope_allowed(rows[name], window())
        assert not window_scope_allowed(rows[name], window(group=True))
    assert rows["qq_membership_dissolve"]["allowed_role"] == "owner"
    assert rows["qq_send_like"]["audience"] == "bound_window_and_object"
    for name in NAPCAT_REACTIONS | {"qq_get_msg_emoji_likes"}:
        assert rows[name]["group_only_versions"] == rows[name]["versions"]
    for row in rows.values():
        for version in row["versions"]:
            only_in_group = version in row.get("group_only_versions", ())
            assert version_allowed(row, version, window()) != only_in_group
            assert version_allowed(row, version, window(group=True))
        assert (row["audience"] == "account_private") != window_scope_allowed(
            row, window(group=True)
        )


@pytest.mark.parametrize("platform", ["napcat", "snowluma"])
def test_group_operations_distinguish_a_group_from_the_source_message(platform):
    from ling.capabilities import qq_snowluma

    version = qq_snowluma.VERSION if platform == "snowluma" else VERSIONS[-1]
    current = {
        "qq_set_group_name": {"group_name": "雨天读书会"},
        "qq_set_group_card": {"card": "纸鹤"},
        "qq_set_group_portrait": {"resource_ref": "msg_picture", "ordinal": 0},
        "qq_get_group_member_list": {},
    }
    specs = capability_specs(
        channel="onebot",
        grants=frozenset(current),
        window=window(True),
        connector=NS(_qq_observed_version=version),
        group_role="owner",
    )
    assert {s.tool_id for s in specs} == current.keys()
    for spec in specs:
        validator = Draft202012Validator(spec.input_schema)
        args = current[spec.tool_id]
        assert validator.is_valid(args)
        assert validator.is_valid({**args, "group_ref": "qr_" + "a" * 40})
        assert not validator.is_valid({**args, "group_ref": "msg_picture"})
