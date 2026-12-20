"""Peer-side collection ledger, separate from Ling's work database."""

import json
from dataclasses import dataclass

from ling.kernel.work import calls
from ling.kernel.work.controlled_receipts import VerifiedMcpWrite
from tests.integration.book_catalogue import HOST, LOOKUP, chat_menu, chat_query
from tests.integration.test_tool_activity import _window
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_work import Model, advance, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_tools import invoke

SAVE = "save_book"
ACCOUNT = "reader-seven"
LIST = "spring-shelf"
OPERATION = "order-507"


@dataclass
class Order:
    work: str
    call: str
    tool: str
    book: dict
    args: dict


class Shelf:
    def __init__(self, peer):
        self.ledger = {}
        self.server_id = None
        self.peer = peer
        self.peer.tools[SAVE] = {
            "type": "object",
            "properties": {
                "account": {"type": "string", "const": ACCOUNT},
                "list_id": {"type": "string", "const": LIST},
                "book_id": {"type": "string", "minLength": 1},
                "operation_id": {"type": "string", "minLength": 1},
            },
            "required": ["account", "list_id", "book_id", "operation_id"],
            "additionalProperties": False,
        }
        self.lookup = peer.call
        peer.call = self.call

    def call(self, host, name, args):
        if name == LOOKUP:
            return self.lookup(host, name, args)
        assert name == SAVE
        key = args["operation_id"]
        assert key not in self.ledger
        receipt = {"operation_id": key, "receipt_id": f"accepted-{len(self.ledger) + 1}"}
        self.ledger[key] = {
            "server_id": self.server_id, "endpoint": f"https://{host}/mcp",
            "tool": name, "arguments": dict(args), **receipt,
        }
        return receipt

    def verified_write(self, operation_id):
        """The peer can read its own ledger even after the host has lost its session."""
        record = self.ledger.get(operation_id)
        return VerifiedMcpWrite(**record) if record else None

    @property
    def writes(self):
        return [call for call in self.peer.calls if call[1] != LOOKUP]


async def request_save(env, endpoint, shelf, *, omit=None):
    await _bind_model(env, enabled=True)
    await configure(env, background_tools=["mcp"])
    record = await shelf.peer.register(env, extra=[{
        "name": SAVE, "enabled": True, "description": "收藏到指定书单", "requires_confirmation": True,
    }])
    shelf.server_id = record["id"]
    window = await _window(env)
    lookup = next(t for t in await chat_menu(env, endpoint) if "title" in t["parameters"]["properties"])
    reply = await chat_query(env, endpoint, window, lookup["name"], "湖边的风筝")
    assert reply["outcome"] == "succeeded"
    book = json.loads(reply["data"])
    args = {"account": ACCOUNT, "list_id": LIST, "book_id": book["book_id"], "operation_id": OPERATION}
    # The owner explicitly supplies these fields again. A chat receipt isn't work material.
    material = json.dumps(args, ensure_ascii=False)
    work = await post(env, dict(objective="请将指定书加入我的书单", material=material, window_id=window))
    view = await decide(env, "write", text="待授权")
    item, = [t for t in view["可用工具"] if t.get("kind") == "mcp" and "list_id" in t["schema"]["properties"]]
    assert item["approval"] is True
    if omit:
        del args[omit]
    assert await advance(env.settings, Model(invoke(item["id"], **args)))
    attempts = [a for a in (await get(env, work["id"]))["attempts"] if a["runner"] == "tool"]
    assert not await calls.dispatch(env.settings)
    assert not shelf.writes and not shelf.ledger
    if omit:
        assert not attempts
        return None
    call, = attempts
    assert call["state"] == "approval"
    proposal = call["tool_proposal"]
    assert proposal["args"] == args and proposal["destination"] == f"https://{HOST}"
    return Order(work["id"], call["id"], item["id"], book, args)
