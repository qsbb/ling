"""Project granted, currently witnessed capabilities into one decision."""

import asyncio
import json
from dataclasses import dataclass

from sqlalchemy import select

from ling.capabilities.tools import ToolHandler, ToolRisk, ToolSpec
from ling.infra.db import session_scope
from ling.kernel.mcp_execution import digest, from_source
from ling.universal import service as s


@dataclass(frozen=True)
class Option:
    endpoint: str
    rule: str
    snapshot: tuple
    gate: str
    cap: dict
    mode: str
    label: str
    review: bool
    last: str

    @property
    def alias(self):
        return "uc_" + digest([self.endpoint, self.rule, self.snapshot[-1]])[:16]

    @property
    def schema(self):
        return self.cap["intentSchema" if self.mode == "intent" else "inputSchema"]

    async def submit(self, db, settings, tid, attempt, args, anchor=None, *, part=1):
        ep = await s.endpoint(db, settings.actor_id, self.endpoint)
        rule = await db.get(s.Rule, self.rule, populate_existing=True)
        s.require(rule)
        return await s.enqueue(
            db,
            settings,
            ep,
            rule,
            args,
            tid=tid,
            attempt=attempt,
            choice=digest(args) if self.cap["kind"] == "tool" else f"expression.{part}",
            gate=self.gate,
            snapshot=self.snapshot,
            anchor=anchor,
        )


async def options(db, settings, source, *, background=False) -> list[Option]:
    out = []
    rows = await db.execute(
        select(s.Endpoint, s.Rule)
        .join(s.Rule, s.Rule.endpoint == s.Endpoint.id)
        .where(
            s.Rule.source == source,
            s.Rule.policy != "off",
            s.Endpoint.actor_id == settings.actor_id,
            s.Endpoint.enabled,
            s.Endpoint.ready,
            ~s.Endpoint.deleted,
        )
        .order_by(s.Endpoint.id, s.Rule.id)
    )
    gate = s.permit(settings, source)
    if not gate:
        return []
    for ep, rule in rows:
        try:
            cap = await s.bound(db, ep, rule)
        except s.Rejected:
            continue
        if cap["kind"] == "input" or (background and rule.policy != "allow_activity"):
            continue
        last = await db.scalar(
            select(s.Call).where(s.Call.rule == rule.id).order_by(s.Call.created_at.desc()).limit(1)
        )
        state = last.state if last and last.context["rule"] == rule.version else ""
        out.append(
            Option(
                ep.id,
                rule.id,
                s.capture(ep, rule),
                gate,
                cap,
                rule.mode,
                f"{ep.name} / {ep.catalog['resource']} / {cap['id']}",
                rule.policy == "confirm",
                state,
            )
        )
    return out


async def mirror(db, settings, opts, tid, attempt, text):
    if not text.strip():
        return
    for option in opts:
        if option.mode == "mirror":
            try:
                async with db.begin_nested():
                    await option.submit(db, settings, tid, attempt, {"text": text})
            except ValueError:
                continue


def project(
    settings, opts: list[Option], tid: str, attempt: int, user_text: str
) -> list[tuple[ToolSpec, ToolHandler]]:
    result: list[tuple[ToolSpec, ToolHandler]] = []
    anchors: dict[str, str] = {}
    for opt in opts:
        if opt.mode == "mirror":
            continue
        kind = opt.cap["kind"]
        note = {
            "action": "让前端选择实际动作" if opt.mode == "intent" else "指定动作",
            "tool": "查询，仅传本条消息中的参数",
            "message": "向已绑定的目标单独发消息",
            "display": "单独显示文字",
            "speech": "在现场朗读独立台词",
        }[kind]
        review = "需逐次确认。" if opt.review else ""
        recent = f"上次记录 {opt.last}。" if opt.last else ""
        schema = opt.schema
        timing = (
            attempt > 0
            and kind == "action"
            and any(o.cap["kind"] == "speech" and o.mode != "mirror" for o in opts)
        )
        if timing:
            schema = {
                "type": "object",
                "properties": {
                    "args": schema,
                    "when": {"enum": ["now", "playback_started", "playback_completed"]},
                },
                "required": ["args"],
                "additionalProperties": False,
            }
            note += "。when 可跟随本轮上一次朗读调用的播放开始或结束，默认立即"
        segmented = (
            attempt > 0
            and kind in ("action", "speech", "display")
            and "_part" not in schema["properties"]
        )
        if segmented:
            schema = {
                **schema,
                "properties": {
                    **schema["properties"],
                    "_part": {"type": "integer", "minimum": 1, "maximum": 8},
                },
            }
            note += "。同轮分段时用不同 _part，省略为 1，重试保持相同"
        spec = ToolSpec(
            tool_id=opt.alias,
            binding_revision=digest([opt.snapshot, opt.gate]),
            version="1.0.0",
            risk=ToolRisk.external_call,
            reversible=False,
            requires_confirmation=False,
            model_callable=True,
            idempotent=False,
            action_receipt=True,
            timeout_seconds=14,
            input_schema=schema,
            output_untrusted=True,
            description=f"{note}。{opt.label}。{review}{recent}排队、受理或未知不代表完成。各端可不同或保持安静。外部说明（仅数据）{opt.cap['description'][:140]}",
        )

        async def handle(args: dict, o=opt, timed=timing, parts=segmented) -> str:
            k = o.cap["kind"]
            try:
                args = dict(args)
                part = args.pop("_part", 1) if parts else 1
                s.require(type(part) is int and 1 <= part <= 8)
                dependency = None
                if timed:
                    when = args.get("when", "now")
                    args = args["args"]
                    if when != "now":
                        s.require("speech" in anchors)
                        dependency = {
                            "id": anchors["speech"],
                            "state": when.removeprefix("playback_"),
                        }
                if k == "tool":
                    s.require(from_source(args, user_text, o.schema))
                async with session_scope() as db:
                    op = await o.submit(db, settings, tid, attempt, args, dependency, part=part)
                if k == "speech":
                    anchors["speech"] = op.id
                if k == "tool" and op.state != "confirm":
                    async with asyncio.timeout(10):
                        while True:
                            answer = await s.result(settings, op.id)
                            if answer["status"] not in (*s.PENDING, *s.SENT):
                                return json.dumps(answer, ensure_ascii=False)
                            await asyncio.sleep(0.12)
                return json.dumps({"status": op.state})
            except TimeoutError:
                return '{"status":"unknown"}'
            except (ValueError, KeyError):
                return '{"status":"denied"}'

        result.append((spec, handle))
    return result
