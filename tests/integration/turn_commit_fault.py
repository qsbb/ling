"""Faults scoped to the first transaction writing a completed turn."""

from contextlib import contextmanager

from sqlalchemy import event

from ling.infra import db


@contextmanager
def interrupt_completion(env, monkeypatch, mode):
    engine = db.init_engine(env.settings).sync_engine
    dialect = engine.dialect
    commit = dialect.do_commit
    driver = None
    hits = []

    def inserting(conn, cursor, statement, parameters, context, many):
        nonlocal driver
        if driver is not None or not context.isinsert or "actor_events" not in statement:
            return
        if any(p.get("type") == "turn.completed" for p in context.compiled_parameters):
            driver = conn.connection.driver_connection
            if mode == "event":
                hits.append("event")
                raise RuntimeError("reject completion event")

    def finish(connection):
        if driver is None or connection.driver_connection is not driver or hits:
            return commit(connection)
        if mode == "rollback":
            dialect.do_rollback(connection)
        else:
            assert mode == "ack"
            commit(connection)
        hits.append(mode)
        raise ConnectionError("commit interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(dialect, "do_commit", finish)
        event.listen(engine, "before_cursor_execute", inserting)
        try:
            yield hits
        finally:
            event.remove(engine, "before_cursor_execute", inserting)
