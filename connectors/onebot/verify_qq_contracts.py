"""Offline installation check. Read an operator-supplied bundle as *text*, never import or run it.

Usage: python -m connectors.onebot.verify_qq_contracts 4.18.28 /copy/of/napcat.mjs
Requires Node and the existing frontend dev dependency TypeScript. Never connects to QQ.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from ling.capabilities.qq_catalog import lock


def compact(schema: dict | None) -> Any:
    if not schema:
        return "*"
    if "const" in schema:
        return "=" + json.dumps(schema["const"], ensure_ascii=False)
    if "enum" in schema:
        return {"enum": schema["enum"]}
    if "anyOf" in schema:
        return {"one": [compact(i) for i in schema["anyOf"]]}
    if schema.get("type") == "object":
        if "properties" not in schema:
            return "map"
        return {
            **({"open": True} if schema.get("additionalProperties") == {} else {}),
            "fields": {
                k
                + ("" if k in schema.get("required", []) and "default" not in v else "?"): compact(
                    v
                )
                for k, v in schema["properties"].items()
            },
        }
    if schema.get("type") == "array":
        return [compact(schema.get("items"))]
    return schema.get("type", "*")


def check(version: str, path: Path) -> dict:
    db = lock()
    rows = json.loads(
        subprocess.run(
            ["node", str(Path(__file__).with_name("extract_napcat_contracts.cjs")), str(path)],
            check=True,
            timeout=60,
            capture_output=True,
        ).stdout
    )
    expected = {a for a, v in db["actions"].items() if version in v["versions"]}
    mismatches = []
    for a in sorted(set(rows) & expected):
        native = rows[a]
        if native.get("payloadSchema_unresolved") or native.get("returnSchema_unresolved"):
            mismatches.append(a)
            continue
        s = compact(native.get("payloadSchema", {"type": "object", "properties": {}}))
        ret = native.get("returnSchema", {})
        desc = [
            ret.get("type") or ("variant" if "anyOf" in ret else "unspecified"),
            sorted(ret.get("properties", {})),
        ]
        seen = db["actions"][a]
        sig, back = seen["versions"][version]
        if (
            db["schemas"][sig] != s
            or db["returns"][back] != desc
            or bool(native.get("stub")) != (version in seen.get("upstream_stub", ()))
        ):
            mismatches.append(a)
    return {
        "registered": len(rows),
        "missing": sorted(expected - set(rows)),
        "added": sorted(set(rows) - expected),
        "mismatched": mismatches,
        "bundle_sha_matches": hashlib.sha256(path.read_bytes()).hexdigest() == db["lock"][version],
    }


def attest(
    result: dict,
    version: str,
    root: Path,
    key_file: Path,
    *,
    stable_instance: str,
    runtime_instance: str,
    receiver: str,
    endpoint: str,
) -> None:
    import os
    import tempfile
    import time

    from connectors.onebot.publish_qq_asset import key_bytes, mac, path_ok

    if (
        any(result[k] for k in ("missing", "added", "mismatched"))
        or not result["bundle_sha_matches"]
    ):
        raise ValueError("installation_does_not_match")
    d = root / "installations"
    path_ok(d)
    d.mkdir(mode=0o700, exist_ok=True)
    ident = hashlib.sha256(
        json.dumps(
            [stable_instance, runtime_instance, receiver, endpoint.rstrip("/")],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    b = dict(
        version=version,
        sha=lock()["lock"][version],
        binding=ident,
        until=int(time.time()) + 86400,
        purpose="installation",
    )
    with tempfile.NamedTemporaryFile("w", dir=d, delete=False) as f:
        json.dump({"body": b, "hmac": mac(b, key_bytes(key_file))}, f)
    os.replace(f.name, d / (ident + ".json"))


def verified_installation(c: Any, stable: str | None, version: str) -> bool:
    import hmac
    import os
    import time

    from connectors.onebot.publish_qq_asset import key_bytes, mac, path_ok

    if (
        not stable
        or getattr(c._config, "transport", "legacy") in ("forward_ws", "reverse_ws")
        or not os.environ.get("LING_QQ_PUBLISHED_ROOT")
        or not os.environ.get("LING_QQ_PUBLISHER_KEY_FILE")
    ):
        return False
    try:
        binding = hashlib.sha256(
            json.dumps(
                [stable, c.instance_id, c.configured_account_id, c._config.api_base.rstrip("/")],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        p = Path(os.environ["LING_QQ_PUBLISHED_ROOT"]) / "installations" / (binding + ".json")
        path_ok(p)
        if not p.is_file() or p.stat().st_size > 4096:
            return False
        raw = json.loads(p.read_bytes())
        b = raw["body"]
        return (
            b["purpose"] == "installation"
            and b["binding"] == binding
            and b["version"] == version
            and b["sha"] == lock()["lock"][version]
            and time.time() < b["until"] <= time.time() + 86401
            and hmac.compare_digest(
                raw["hmac"], mac(b, key_bytes(Path(os.environ["LING_QQ_PUBLISHER_KEY_FILE"])))
            )
        )
    except (OSError, AttributeError, ValueError, KeyError, TypeError):
        return False


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("version", choices=lock()["lock"])
    cli.add_argument("bundle", type=Path)
    for field in [
        "attest-root",
        "key-file",
        "stable-instance",
        "runtime-instance",
        "receiver",
        "endpoint",
    ]:
        cli.add_argument("--" + field)
    args = cli.parse_args()
    result = check(args.version, args.bundle)
    print(json.dumps(result, ensure_ascii=False))
    if args.attest_root:
        if not all(
            [
                args.key_file,
                args.stable_instance,
                args.runtime_instance,
                args.receiver,
                args.endpoint,
            ]
        ):
            cli.error(
                "installation attestation requires the owner key, both instance IDs, receiver and configured endpoint"
            )
        attest(
            result,
            args.version,
            Path(args.attest_root),
            Path(args.key_file),
            stable_instance=args.stable_instance,
            runtime_instance=args.runtime_instance,
            receiver=args.receiver,
            endpoint=args.endpoint,
        )
    raise SystemExit(
        1
        if any(result[k] for k in ("missing", "added", "mismatched"))
        or not result["bundle_sha_matches"]
        else 0
    )
