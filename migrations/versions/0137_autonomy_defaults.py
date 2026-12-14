"""Inherit only defaults materialized by a proven, unrelated system write."""

import json
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0137_autonomy_defaults"
down_revision = "0136_model_calls"
branch_labels = None
depends_on = None

KEYS = ("tools_enabled", "browser_search_enabled", "bilibili_search_enabled",
        "group_reply_delivery_enabled", "proactive_delivery_enabled")


def inherited(rows):
    """An arbitrary PUT can supply both a note and a full snapshot.

    Only the persona operation can change persona_id between published revisions.
    Credentials rotations copy the preceding payload verbatim. A generic draft
    can set False explicitly, even when the stored value was already False.
    """
    eligible = set()
    seen = set()
    previous = {}
    last = None
    for row in rows:
        data = row.payload
        if not isinstance(data, dict) or not isinstance(data.get("dialogue", {}), dict):
            return set()
        if last and (row.published_at <= last or row.created_at < last):
            return set()  # rollback or draft based on a different publication
        dialogue = data.get("dialogue", {})
        persona = data.get("persona_id")
        rotated = (data == previous and row.created_by is None
                   and (row.note or "").startswith(("密钥变更：", "密钥删除：")))
        switched = (
            persona and previous.get("persona_id") and persona != previous["persona_id"]
            and row.note == f"切换人格 → {persona}"
            and {"voice", "group_turn_budget", "quiet_start_minute", "quiet_end_minute"} <= dialogue.keys()
        )
        if switched:
            eligible.update(key for key in KEYS if key not in seen and dialogue.get(key) is False)
        elif not rotated:
            eligible.clear()
        eligible = {key for key in eligible if dialogue.get(key) is False}
        seen.update(dialogue)
        previous, last = data, row.published_at
    return eligible


def upgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE config_revisions IN SHARE ROW EXCLUSIVE MODE"))
    rows = db.execute(sa.text("""
        SELECT revision, state, payload, created_at, published_at, created_by, note
        FROM config_revisions WHERE published_at IS NOT NULL ORDER BY revision
    """)).all()
    if (not rows or rows[-1].state != "published" or rows[0].revision != 1
            or any(r.state != "superseded" for r in rows[:-1])
            or len({r.revision for r in rows}) != len(rows)
            or any("_autonomy_upgrade" in (r.payload or {}) for r in rows if isinstance(r.payload, dict))):
        return
    keys = sorted(inherited(rows))
    if not keys:
        return
    old = rows[-1]
    payload = dict(old.payload)
    payload["dialogue"] = {**payload["dialogue"], **dict.fromkeys(keys, True)}
    payload["_autonomy_upgrade"] = {"from": old.revision, "inherited": keys}
    db.execute(sa.text("UPDATE config_revisions SET state='superseded' WHERE state='published'"))
    db.execute(sa.text("""
        INSERT INTO config_revisions(id, revision, state, payload, validation_errors, created_at, published_at, note)
        SELECT :id, max(revision) + 1, 'published', CAST(:data AS json), '[]', now(), now(), :note
        FROM config_revisions
    """), dict(id="cfg_" + uuid4().hex, data=json.dumps(payload), note="继承原先由切换人格自动补齐的默认设置"))
    db.execute(sa.text("UPDATE dialogue_config_guard SET generation=generation+1 WHERE id=1"))


def downgrade() -> None:
    # Never silently undo later operator edits. The operator can re-publish
    # the preserved previous revision before returning to an older release.
    if op.get_bind().scalar(sa.text("""
        SELECT 1 FROM config_revisions WHERE state='published'
        AND payload->'_autonomy_upgrade' IS NOT NULL LIMIT 1
    """)):
        raise RuntimeError("请先回滚到升级前的配置修订，或明确发布当前设置后再降级。")
