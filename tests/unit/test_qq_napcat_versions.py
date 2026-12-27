"""Offline version recognition and compatibility tests for the NapCat catalogue."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from connectors.onebot import business, verify_qq_contracts

from ling.capabilities.qq_catalog import common_contract, field_types, lock, observe_version
from ling.capabilities.qq_params import native_schema, valid


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("4.18.9", "4.18.9"),
        ("4.18.28", "4.18.28"),
        ("v4.18.42", "4.18.42"),
        ("4.18.42-local", None),
        ("4.18.43", None),
        ("4.18.41", "4.18.41-unattested"),
        ("4.18.41-local", "4.18.41-unattested"),
    ],
)
async def test_only_recognized_native_versions_are_projected(monkeypatch, reported, expected):
    endpoint = SimpleNamespace()
    info = {"app_name": "NapCat.Onebot", "app_version": reported, "protocol_version": "v11"}

    async def invoke(connector, action, params):
        assert connector is endpoint and action == "get_version_info" and params == {}
        return info

    monkeypatch.setattr(business, "invoke", invoke)
    monkeypatch.setattr(verify_qq_contracts, "verified_installation", lambda *_: False)
    assert await observe_version(endpoint, stable_instance="desk") == expected
    info.update(app_name="other", app_version="4.18.42")
    assert await observe_version(endpoint, stable_instance="changed") is None
    info.update(app_name="NapCat.Onebot", protocol_version="v12")
    assert await observe_version(endpoint, refresh=True, stable_instance="desk") is None


async def test_version_refresh_switches_contracts_without_mixing_vendors(monkeypatch):
    from ling.capabilities import qq_snowluma

    endpoint = SimpleNamespace()
    info = {"app_name": "NapCat.Onebot", "app_version": "4.18.42", "protocol_version": "v11"}

    async def invoke(connector, action, params):
        return info

    monkeypatch.setattr(business, "invoke", invoke)
    assert await observe_version(endpoint) == "4.18.42"
    info.update(app_name="SnowLuma", app_version="2.4.2-node")
    version = await observe_version(endpoint, refresh=True)
    assert version == qq_snowluma.VERSION
    assert field_types("delete_qzone_msg", version)["fields"]["tid"] == "string"
    info.update(app_version="4.18.42")
    assert await observe_version(endpoint, refresh=True) is None


def test_qzone_contracts_are_version_specific():
    db = lock()
    assert field_types("delete_qzone_msg", "4.18.28")["fields"]["tid"] == "string"
    assert field_types("delete_qzone_msg", "4.18.42")["fields"]["tid"] == {
        "one": ["string", "integer"]
    }
    send = db["actions"]["send_qzone_msg"]["versions"]
    assert db["returns"][send["4.18.41-local"][1]] == ["object", ["tid"]]
    assert db["returns"][send["4.18.42"][1]] == ["object", ["tid", "time"]]
    assert set(field_types("set_qzone_profile", "4.18.42")["fields"]) == {"name?", "description?"}
    assert field_types("get_qzone_public_comments", "4.18.42")["fields"]["feed"] == "map"

    # A later version must not withdraw or expand the shared contract for an
    # unattested 4.18.41 installation.
    legacy = {"4.18.9", "4.18.28", "4.18.41-local"}
    for action, entry in db["actions"].items():
        versions = entry["versions"]
        shared = legacy <= versions.keys() and len({tuple(versions[v]) for v in legacy}) == 1
        assert common_contract(action) == shared, action
    assert not common_contract("unrecognized_backend_action")


def test_qzone_native_objects_keep_upstream_fields_but_require_their_identity():
    schema = native_schema(field_types("get_qzone_comment_replies", "4.18.42"))
    feed = {"union_id": {"ugc_id": "post", "extra": 1}}
    comment = {"id": "comment", "extra": {"value": 2}}
    assert valid(schema, {"feed_ref": feed, "comment": comment})
    assert not valid(schema, {"feed_ref": feed, "comment": {"extra": 2}})
    assert not valid(schema, {"feed_ref": {}, "comment": comment})
    assert not valid(schema, {"feed_ref": feed, "comment": comment, "extra": 3})
    public = native_schema(field_types("get_qzone_public_feed_detail", "4.18.42"))
    assert valid(public, {"feed": feed})
    assert not valid(public, {"feed": "string"})


@pytest.mark.skipif(
    not shutil.which("node")
    or not (
        os.environ.get("LING_TYPESCRIPT_MODULE")
        or (
            Path(__file__).resolve().parents[2] / "clients/web-console/node_modules/typescript"
        ).exists()
    ),
    reason="The offline installation verifier needs Node.js and TypeScript",
)
@pytest.mark.parametrize("variable", ["n", "r"])
def test_offline_reader_handles_both_registry_forms_without_running_bundle(tmp_path, variable):
    bundle = tmp_path / "fixture.mjs"
    bundle.write_text(
        """
        throw Error("the bundle must never execute");
        const text = (label) => T.Union([T.String(), T.Boolean()], {description: label});
        const item = T.Object({note: T.Optional(text("description"))});
        class Example {
          actionName = "example";
          payloadSchema = T.Object({...item.properties, feed: T.Object({}, {additionalProperties: T.Unknown()})});
          returnSchema = T.Composite([item, T.Object({id: T.String()})]);
          _handle() { return 1; }
        }
        function register(t) { auto.push(t); }
        function list(t, e) {
          return [
            new Example(t, e)
          ];
        }
        function registry(t, e) {
          const VAR = list(t, e), map = new Map();
          VAR.forEach((entry) => {
            map.set(`${entry.actionName}_rate_limited`, entry);
          }), auto.forEach(() => {});
        }
        """.replace("VAR", variable),
        encoding="utf8",
    )
    rows = json.loads(
        subprocess.check_output(
            [
                "node",
                str(Path(verify_qq_contracts.__file__).with_name("extract_napcat_contracts.cjs")),
                str(bundle),
            ],
            timeout=30,
        )
    )
    assert set(rows) == {"example"}
    assert verify_qq_contracts.compact(rows["example"]["payloadSchema"]) == {
        "fields": {"note?": {"one": ["string", "boolean"]}, "feed": "map"}
    }
    assert set(rows["example"]["returnSchema"]["properties"]) == {"note", "id"}
