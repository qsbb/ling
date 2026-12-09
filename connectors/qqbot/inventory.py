"""Locked primary-document inventory; comparison operates on supplied public sitemap XML.

Generated autogen contracts and legacy guild documentation are distinct denominators.
A route mapped here is never a licence, a live verification, or a grant to a role.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from xml.etree import ElementTree

BASE = "https://bot.q.qq.com/wiki/develop/api-v2/"
SOURCE = "https://bot.q.qq.com/wiki/sitemap.xml"
VERSION = "official-v2.2026-12-09"


def urls(xml: bytes) -> set[str]:
    return {
        url[len(BASE) :]
        for n in ElementTree.fromstring(xml).findall(".//{*}loc")
        if (url := n.text or "").startswith(BASE)
        and url[len(BASE) :].startswith(("autogen/api/", "autogen/event/", "server-inter/channel/"))
    }


@lru_cache(maxsize=1)
def snapshot() -> dict[str, str]:
    return json.loads(files(__package__).joinpath("contract_lock.json").read_text(encoding="utf8"))[
        "contracts"
    ]


def compare(xml: bytes) -> dict[str, list[str]]:
    old = set(snapshot())
    new = urls(xml)
    return {"added": sorted(new - old), "removed": sorted(old - new)}


def rows() -> list[dict]:
    import hashlib

    result = []
    for path, route in snapshot().items():
        # Audit row only. The separately grantable typed actions reference the same
        # source; a raw HTTP endpoint or arbitrary event reader is never a tool.
        prefix = (
            "event"
            if path.startswith("autogen/event/")
            else "api"
            if path.startswith("autogen/api/")
            else "guild_doc"
        )
        key = "qqbot_contract_" + hashlib.sha256(path.encode()).hexdigest()[:16]
        result.append(
            dict(
                channel="qqbot",
                capability_id=key.replace("_", ".", 1),
                tool_id=key,
                grant_key=key,
                action=path,
                label=f"{prefix} · {path.rsplit('/', 1)[-1] or '目录'}",
                category="S",
                versions=[VERSION],
                evidence="官方文档目录锁；不表示账号有权、已对外执行或实机验证",
                model_callable=False,
                requires_confirmation=False,
                effect="service_only",
                route=route,
                source=BASE + path,
                upstream_static=True,
                live_verified=False,
            )
        )
    return result
