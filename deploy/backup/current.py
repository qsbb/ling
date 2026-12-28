"""Carry current revocations and external-effect evidence into an offline restore.

The original writers are stopped before collecting this material. Use COPY
over stdin and private staging files. Never pass user records as command args.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ling.backup_restore import BackupError

PSQL = ("psql", "-X", "-q", "-U", "ling", "-d", "ling", "-v", "ON_ERROR_STOP=1")
# A grant must still exist with the exact same scope, revision and audience.
# A replacement issued after the backup must not authorize an older task.
GRANTS = (
    "chat_disclosure_grants",
    "worldbook_chat_grants",
    "computer_grants",
    "device_call_grants",
    "media_asset_grants",
    "universal_rules",
)
EVIDENCE = ("operations", "delivery_receipts", "onebot_effect_attempts", "idempotency_keys")
LIVE = (
    "users",
    "auth_sessions",
    "actor_accounts",
    "consent_rules",
    "devices",
    "desktop_devices",
    "universal_endpoints",
    "external_plugins",
    "session_policies",
)
WORK = (
    "outbox_events",
    "commitments",
    "proactive_opportunities",
    "deferred_replies",
    "desktop_tasks",
)
TABLES = (*GRANTS, *EVIDENCE, *LIVE, *WORK)


def reconcile(stack: Any, container: str, directory: Path, docker: Callable[..., str]) -> None:
    """Apply an authoritative snapshot to the restored copy, never to the live database."""
    query = "SELECT tablename FROM pg_tables WHERE schemaname='public'"
    old = set(stack.run("exec", "-T", "db", *PSQL, "-Atc", query).splitlines())
    restored = set(docker("exec", container, *PSQL, "-Atc", query).splitlines())
    tables = [name for name in TABLES if name in restored and name in old]
    if not {"users", "operations", "delivery_receipts", "idempotency_keys", "outbox_events"} <= set(
        tables
    ):
        raise BackupError("无法核对现有授权及投递回执，保留原服务")
    if any(name in restored and name not in old for name in (*GRANTS, *LIVE, *WORK)):
        raise BackupError("原库缺少核对备份所需的授权或投递表")
    material = directory / "latest.csv"
    statements = directory / "reconcile.sql"

    # Copy only state for queued work. Keep the original payload and its audience.
    def export(table: str) -> str:
        if table == "operations":
            return "SELECT 'operations',row_to_json(r) FROM operations r WHERE kind='delivery'"
        if table in WORK:
            fields = {
                "outbox_events": "id,state,attempts",
                "commitments": "id,state,updated_at,delivery_operation_id,delivery_state",
                "proactive_opportunities": "id,state,delivery_operation_id,delivery_state,sent_at",
                "deferred_replies": "id,state,updated_at",
                "desktop_tasks": "id,actor_id,state",
            }[table]
            return f"SELECT '{table}', row_to_json(r) FROM (SELECT {fields} FROM {table}) r"
        return f"SELECT '{table}',row_to_json(r) FROM {table} r"

    copy = "COPY (" + " UNION ALL ".join(map(export, tables)) + ") TO STDOUT WITH (FORMAT csv)"
    stack.run("exec", "-T", "db", *PSQL, "-c", copy, output=material)
    with statements.open("wb") as out, material.open("rb") as source:
        out.write(
            b"CREATE TEMP TABLE live(kind text, v jsonb) ON COMMIT DROP;\n"
            b"COPY live FROM STDIN WITH (FORMAT csv);\n"
        )
        shutil.copyfileobj(source, out)
        out.write(b"\\.\nCREATE INDEX live_key ON live(kind,(v->>'id'));\n")

        def emit(sql: str) -> None:
            out.write((sql + ";\n").encode())

        for table in tables:
            rows = (
                f"SELECT (jsonb_populate_record(NULL::{table},v)).* FROM live WHERE kind='{table}'"
            )
            if table in GRANTS:
                # Preserve grant rows referenced by historical run/call records.
                change = {
                    "computer_grants": "UPDATE computer_grants a SET revoked_at=coalesce(revoked_at,now())",
                    "universal_rules": "UPDATE universal_rules a SET policy='off'",
                }.get(table, f"DELETE FROM {table} a")
                emit(f"""{change} WHERE NOT EXISTS (
                    SELECT FROM live WHERE kind='{table}' AND v=to_jsonb(a))""")
            elif table in EVIDENCE:
                # Receipt IDs and idempotency keys must survive even when
                # created after the selected backup. Use the current facts.
                key = "effect_key" if table == "onebot_effect_attempts" else "id"
                same = " OR (a.scope,a.key)=(b.scope,b.key)" if table == "idempotency_keys" else ""
                emit(f"DELETE FROM {table} a USING ({rows}) b WHERE a.{key}=b.{key}{same}")
                emit(f"INSERT INTO {table} {rows}")
                if table == "operations":
                    emit(
                        "UPDATE operations SET state='uncertain' WHERE state='running' AND kind='delivery'"
                    )
                elif table == "onebot_effect_attempts":
                    emit(
                        "UPDATE onebot_effect_attempts SET state='unknown' WHERE state='dispatching'"
                    )
            elif table == "users":
                emit(f"""UPDATE users a SET disabled=true WHERE NOT EXISTS
                    (SELECT FROM ({rows}) b WHERE a.id=b.id AND a.subject_id IS NOT DISTINCT FROM b.subject_id)""")
                emit(f"""UPDATE users a SET password_hash=b.password_hash,disabled=b.disabled,
                    role=b.role,must_change_password=b.must_change_password FROM ({rows}) b
                    WHERE a.id=b.id AND a.subject_id IS NOT DISTINCT FROM b.subject_id""")
            elif table == "auth_sessions":
                emit(f"""UPDATE auth_sessions a SET expires_at=least(a.expires_at,b.expires_at)
                    FROM ({rows}) b WHERE a.id=b.id""")
                emit(f"""DELETE FROM auth_sessions a WHERE NOT EXISTS (
                    SELECT FROM ({rows}) b WHERE a.id=b.id AND a.user_id=b.user_id
                    AND a.token_hash=b.token_hash AND b.revoked_at IS NULL AND b.expires_at>now())""")
            elif table in ("consent_rules", "session_policies"):
                emit(f"DELETE FROM {table}")
                emit(f"INSERT INTO {table} {rows}")
            elif table in ("devices", "actor_accounts"):
                emit(f"""UPDATE {table} a SET revoked_at=now() WHERE a.revoked_at IS NULL AND NOT EXISTS
                     (SELECT FROM ({rows}) b WHERE b.id=a.id AND b.revoked_at IS NULL
                     AND b.subject_id=a.subject_id AND b.updated_at=a.updated_at)""")
            elif table == "desktop_devices":
                emit(f"""UPDATE desktop_devices a SET paused=true, ready=false WHERE NOT EXISTS (
                     SELECT FROM ({rows}) b WHERE a.actor_id=b.actor_id AND a.pairing_rev=b.pairing_rev
                     AND a.token_hash=b.token_hash AND NOT b.paused AND a.computer_epoch=b.computer_epoch
                     AND a.activity_grant::jsonb IS NOT DISTINCT FROM b.activity_grant::jsonb
                     AND a.qq_grant::jsonb IS NOT DISTINCT FROM b.qq_grant::jsonb)""")
            elif table in ("universal_endpoints", "external_plugins"):
                emit(f"""UPDATE {table} a SET enabled=false WHERE NOT EXISTS (
                    SELECT FROM ({rows}) b WHERE b.id=a.id AND b.enabled AND
                    to_jsonb(a)-'last_checked_at'-'last_error'-'ready'=to_jsonb(b)-'last_checked_at'-'last_error'-'ready')""")
            elif table == "outbox_events":
                emit(f"""UPDATE outbox_events a SET state='cancelled',last_error='restore_review'
                    WHERE a.state IN ('pending','in_flight','running','processing') AND NOT EXISTS (
                    SELECT FROM live WHERE kind='{table}' AND v->>'id'=a.id AND v->>'state'='pending'
                    AND (v->>'attempts')::int=a.attempts)""")
            elif table == "commitments":
                emit(f"""UPDATE commitments a SET state='cancelled',cancel_reason='restore_review'
                    WHERE a.state='active' AND NOT EXISTS (SELECT FROM ({rows}) b WHERE b.id=a.id
                    AND b.state='active' AND b.updated_at=a.updated_at AND b.delivery_operation_id IS NULL AND a.delivery_operation_id IS NULL)""")
            elif table == "proactive_opportunities":
                emit(f"""UPDATE proactive_opportunities a SET state='uncertain'
                    WHERE a.state IN ('candidate','bound_candidate','drafting','dispatching')
                    AND NOT EXISTS (SELECT FROM ({rows}) b WHERE b.id=a.id AND b.state=a.state
                     AND b.delivery_operation_id IS NULL AND b.sent_at IS NULL AND b.delivery_state IS NULL)""")
            elif table in ("deferred_replies", "desktop_tasks"):
                same = (
                    "a.updated_at=b.updated_at"
                    if table == "deferred_replies"
                    else "a.actor_id=b.actor_id"
                )
                emit(f"""UPDATE {table} a SET state='cancelled' WHERE a.state IN ('pending','queued','running','claimed')
                    AND (a.state IN ('claimed','running') OR NOT EXISTS
                    (SELECT FROM ({rows}) b WHERE a.id=b.id AND {same} AND b.state=a.state))""")
    docker("exec", "-i", container, *PSQL, "--single-transaction", "-f", "-", source=statements)
