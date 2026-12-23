"""Run directly beside universal.py or via python -m connectors.sdk.universal_demo."""

import argparse
import asyncio
import contextlib
import json
import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from .universal import Client
else:
    from universal import Client


def schema(key, *choices):
    field = {"enum": list(choices)} if choices else {"type": "string"}
    return {
        "type": "object",
        "properties": {key: field},
        "required": [key],
        "additionalProperties": False,
    }


FACE = dict(
    id="face",
    kind="action",
    description="本地形象。可指定动作，或根据心情编排。",
    modes=["exact", "intent"],
    inputSchema=schema("motion", "点头", "微笑"),
    intentSchema=schema("mood", "赞同", "开心"),
    supports=["status", "cancel"],
)


class DemoClient(Client):
    drop_once = False

    async def respond(self, frame, emit=None):
        first = frame.get("operation_id") not in self.records
        reply = await super().respond(frame, emit)
        if (
            first
            and self.drop_once
            and frame["type"] == "invoke"
            and reply
            and reply["state"] == "completed"
        ):
            self.drop_once = False
            print("已模拟丢失完成回执。保留日志并重启演示端以测试原操作查询。", flush=True)
            return None
        return reply


def make(args):
    client = DemoClient(
        args.device, args.resource or args.device, os.getenv("LING_DEVICE_TOKEN", ""), args.journal
    )

    client.drop_once = args.drop_first

    async def perform(frame, progress):
        name = frame["capability"]
        params = frame["args"]
        print("本地模拟", frame["operation_id"], name, params, flush=True)
        if name == "places":
            return {"address": "西门" if params["place"] == "公园" else "未收录"}
        if name == "face":
            motion = (
                params["motion"]
                if frame["mode"] == "exact"
                else {"赞同": "点头", "开心": "微笑"}[params["mood"]]
            )
            print("实际表演", motion, flush=True)
            return {"actual": motion, "simulated": True}
        if name == "voice":
            await progress(position_ms=0, simulated=True)
            await asyncio.sleep(args.delay)
            print("模拟播放结束", flush=True)
            return {"played_ms": round(1000 * args.delay), "simulated": True}
        return {"local_only": True}

    if args.role in ("all", "scene"):
        client.register(dict(id="mic", kind="input"))
        for name, kind in [("voice", "speech"), ("screen", "display")]:
            client.register(dict(id=name, kind=kind, supports=["status", "cancel"]), perform)
    if args.role in ("all", "face"):
        client.register(FACE, perform)
    if args.role in ("all", "directory"):
        client.register(
            dict(
                id="places",
                kind="tool",
                description="本地公园地址查询",
                inputSchema=schema("place"),
                outputSchema=schema("address"),
                supports=["status"],
            ),
            perform,
        )
    if args.role in ("all", "phone"):
        client.register(
            dict(id="sms", kind="message", description="仅写入本机模拟收件箱", supports=["status"]),
            perform,
        )
    return client, perform


async def interactive(client, perform):
    while True:
        raw = await asyncio.to_thread(sys.stdin.readline)
        if not raw:
            return
        line = raw.strip()
        if line == "/add":
            client.register(FACE, perform)
        elif line == "/remove":
            if "face" in client.handlers:
                client.remove("face")
        elif line == "/records":
            print(json.dumps(client.records, ensure_ascii=False), flush=True)
        elif line and client.ready.is_set() and "mic" in client.handlers:
            await client.event("mic", None if line == "/stop" else line)
        else:
            print("等待输入设备就绪", flush=True)


async def listen(peer):
    while True:
        print("Ling", await peer.inbox.get(), flush=True)


async def main(args):
    peer, perform = make(args)
    if args.mode == "http":
        import uvicorn

        await uvicorn.Server(
            uvicorn.Config(
                peer.http, host="127.0.0.1", port=args.port, interface="asgi3", lifespan="off"
            )
        ).serve()
        return
    tasks = [asyncio.create_task(interactive(peer, perform)), asyncio.create_task(listen(peer))]
    try:
        if args.mode == "forward_ws":
            async with await peer.serve_ws("127.0.0.1", args.port) as server:
                await server.serve_forever()
        else:
            while True:
                try:
                    if args.mode == "poll":
                        await peer.poll(args.url)
                    else:
                        await peer.reverse(args.url)
                except Exception as exc:
                    print("连接已断开，稍后重新发现", type(exc).__name__, flush=True)
                await asyncio.sleep(2)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ling 本地模拟设备")
    parser.add_argument("mode", choices=["reverse_ws", "forward_ws", "http", "poll"])
    parser.add_argument("--device", default="demo")
    parser.add_argument("--resource")
    parser.add_argument("--url")
    parser.add_argument(
        "--role", choices=["all", "scene", "phone", "directory", "face"], default="all"
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--delay", type=float, default=2)
    parser.add_argument(
        "--drop-first", action="store_true", help="模拟一次完成回执丢失（WebSocket 和领取端）"
    )
    parser.add_argument("--journal", help="本地回执文件，每台模拟设备单独使用")
    opts = parser.parse_args()
    if opts.drop_first and (not opts.journal or opts.mode == "http"):
        parser.error("模拟丢回执需要 --journal，使用 WebSocket 或 HTTP 领取")
    if opts.mode in ("poll", "reverse_ws") and not opts.url:
        parser.error("请提供 --url，复制面板上的设备连接地址")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(opts))
