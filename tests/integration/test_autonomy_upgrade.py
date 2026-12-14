"""Exercise the actual migration against a published PostgreSQL history."""
from datetime import timedelta
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import ConfigRevision, utcnow
from ling.ports.config import DialoguePolicy
from ling.settings.service import _dialogue_to_dict
from tests.integration.test_tool_activity import BASE

upgrade = import_module("migrations.versions.0137_autonomy_defaults")
KEYS = ("tools_enabled", "browser_search_enabled", "bilibili_search_enabled",
        "group_reply_delivery_enabled", "proactive_delivery_enabled")


async def apply(db, action="upgrade"):
    def run(conn):
        with Operations.context(MigrationContext.configure(conn)):
            getattr(upgrade, action)()
    await (await db.connection()).run_sync(run)


@pytest.mark.parametrize("kind", ["switch", "manual", "uncertain", "credential", "explicit", "rollback", "same"])
async def test_inherits_only_proven_passive_defaults(logged_in, kind):
    template = _dialogue_to_dict(DialoguePolicy())
    template.update(dict.fromkeys(KEYS, False))
    template.update(quiet_start_minute=1300, proactive_daily_limit=0)
    moment = utcnow() - timedelta(days=1)
    previous = {key: value for key, value in template.items() if key not in KEYS}
    if kind == "explicit":
        previous.update(group_reply_delivery_enabled=True, proactive_delivery_enabled=False)
    persona = "p1" if kind == "same" else "p2"
    data = {"test_mode": True, "persona_id": persona, "dialogue": template}
    history = [
        ({"persona_id": "p1", "dialogue": previous}, None),
        (data, None if kind == "manual" else f"切换人格 → {persona}"),
    ]
    if kind in {"credential", "uncertain"}:
        history.append((data, "密钥变更：local" if kind == "credential" else None))
    async with session_scope() as db:
        for index, (payload, note) in enumerate(history, 1):
            stamp = moment + timedelta(minutes=index)
            active = (index == 1 if kind == "rollback" else index == len(history))
            db.add(ConfigRevision(
                id=f"cfg_{index}", revision=index, payload=payload, note=note,
                created_at=stamp, published_at=stamp + timedelta(seconds=1),
                created_by=None if kind == "credential" and index == 3 else "test",
                state="published" if active else "superseded",
            ))
        await db.flush()
        await apply(db)
        await apply(db)
        rows = (await db.scalars(select(ConfigRevision).order_by(ConfigRevision.revision)
                                 .execution_options(populate_existing=True))).all()
        changed = kind in {"switch", "credential", "explicit"}
        assert [r.payload for r in rows[:len(history)]] == [p for p, _ in history]
        assert len(rows) == len(history) + int(changed)
        selected, = [row for row in rows if row.state == "published"]
        if changed:
            assert selected.revision == len(history) + 1
            with pytest.raises(RuntimeError, match="回滚"):
                await apply(db, "downgrade")
        else:
            await apply(db, "downgrade")
    dialogue = (await logged_in.client.get("/v1/settings/config")).json()["dialogue"]
    enabled = {k for k in KEYS if dialogue[k]}
    assert enabled == (set(KEYS[:3]) if kind == "explicit" else
                       set(KEYS) if changed or kind == "rollback" else set())
    assert dialogue["quiet_start_minute"] == 1300 and dialogue["proactive_daily_limit"] == 0
    if changed:
        rolled = await logged_in.client.post("/v1/settings/rollback", json={"to_revision": len(history)})
        assert rolled.is_success, rolled.text
        assert set((await logged_in.client.get(BASE)).json()["legacy"]) == set(KEYS)
        async with session_scope() as db:
            await apply(db, "downgrade")
            await apply(db)
        assert set((await logged_in.client.get(BASE)).json()["legacy"]) == set(KEYS)


async def test_restore_only_selected_global_delivery_limit(logged_in):
    client = logged_in.client
    draft = await client.put("/v1/settings/draft", json={"dialogue": dict.fromkeys(KEYS, False)})
    assert (await client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})).is_success
    for key in KEYS[3:]:
        before = (await client.get(BASE)).json()
        body = {"key": key, "revision": before["revision"]}
        assert (await client.post(BASE + "/restore", json=body)).is_success
        assert (await client.post(BASE + "/restore", json=body)).status_code == 409
        assert set((await client.get(BASE)).json()["legacy"]) == set(before["legacy"]) - {key}
