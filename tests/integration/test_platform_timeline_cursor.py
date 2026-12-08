"""The open timeline reads forward without skipping bursts or replacing scrollback."""

from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from tests.integration.conftest import TestEnv, logged_in  # noqa: F401 - fixture


async def test_forward_cursor_and_history_are_window_local(logged_in: TestEnv) -> None:  # noqa: F811
    async with session_scope() as db:
        conversations = ConversationService(db)
        current = await conversations.create_window(
            subject_id=logged_in.subject_id, title="current", channel="onebot",
        )
        other = await conversations.create_window(
            subject_id=logged_in.subject_id, title="other", channel="onebot",
        )
        for n in range(1, 7):
            await conversations.add_message(current.id, role="user", text=f"message {n}")
        await conversations.add_message(other.id, role="user", text="not in this timeline")
        path = f"/v1/sessions/{current.id}/messages"

    async def read(**params: int) -> list[int]:
        result = await logged_in.client.get(path, params={"limit": 2, **params})
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["active_turn"] is None
        assert all(row["text"].startswith("message ") for row in body["messages"])
        return [row["sequence"] for row in body["messages"]]

    assert await read() == [5, 6]
    assert await read(before_sequence=5) == [3, 4]
    assert await read(after_sequence=0) == [1, 2]
    assert await read(after_sequence=2) == [3, 4]
    assert await read(after_sequence=4) == [5, 6]
    assert await read(after_sequence=6) == []
