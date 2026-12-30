"""每日 token 额度按实例所在时区记账，全局和单家限额同时生效。

## 为什么按 token 而不是按钱

按钱需要一张单价表：每家供应商、每个模型、每次调价都要维护。而 token 数是
供应商**回执里就有**的数字——记它不需要价目表，也不会因为对方调价而失真。
代价是"额度"和"花了多少钱"不再一一对应，但对"今天别把它用爆"这个目的，
token 是更直接、更不容易算错的那个量。

## 为什么额度挂在供应商，不挂在职责

额度是"这家一天能用多少"。同一家下面的五个职责共用一份额度，才符合
"我买的是这家的 200k tokens/天"这件事。按职责分别限额会造出
"看图片还有额度、日常对话已经用完"这种没人能解释的状态。

## 超限之后

这一家在这一天里被当作**不可用**：有备用供应商就转过去，没有就这一轮失败，
并给出可执行提示（换供应商 / 提高额度 / 明天再说）。

不做"自动降级到更便宜的模型"：那需要一份"谁比谁便宜"的表，而错判会把贵的
当便宜的用，账单比失败更难受。

## 记账的准确性

- 供应商回了 usage 就用它（`prompt_tokens + completion_tokens`）。
- 没回就**估算**，并把这一笔记成"估算"（`estimated=True`），界面上可以据此
  说明"这个数不是供应商给的"。不估算的话，不支持 usage 的兼容端点会永远
  显示 0 用量，额度形同虚设——那比不准更糟。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, TypedDict

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ling.infra.models import ProviderTokenUsage, utcnow
from ling.infra.security import new_id
from ling.ports.config import ProviderConfig

logger = logging.getLogger("ling.models.quota")


def local_day(now: datetime | None = None, timezone: str | None = None) -> date:
    """额度用的"今天"。

    用**本地日历日**，不是 UTC 日：东八区的 00:00–08:00 若按 UTC 算，
    "今天"会退回前一天，用户在早上八点看到的"今天已用"其实是昨天的账。
    """
    moment = now or utcnow()
    if timezone:
        try:
            from zoneinfo import ZoneInfo

            return moment.astimezone(ZoneInfo(timezone)).date()
        except Exception:  # noqa: BLE001 - 时区名非法时退回 UTC，不让记账崩掉
            logger.warning("额度记账的时区 %r 无效，退回 UTC", timezone)
    return moment.astimezone().date()


class _Counts(TypedDict):
    calls: int
    tokens: int
    estimated: bool
    cache_input_tokens: int
    cached_tokens: int


def _add(
    rows: dict[str, _Counts],
    key: str,
    *,
    calls: int,
    tokens: int,
    estimated: bool,
    cache_input_tokens: int = 0,
    cached_tokens: int = 0,
) -> None:
    item = rows.setdefault(
        key,
        {"calls": 0, "tokens": 0, "estimated": False, "cache_input_tokens": 0, "cached_tokens": 0},
    )
    item["calls"] += calls
    item["tokens"] += tokens
    item["estimated"] |= estimated
    item["cache_input_tokens"] += cache_input_tokens
    item["cached_tokens"] += cached_tokens


def _cache_ratio(item: _Counts) -> float | None:
    if not item["cache_input_tokens"]:
        return None
    # 保留原始比值，明细和跨供应商汇总在展示百分数时统一舍入。
    return item["cached_tokens"] / item["cache_input_tokens"]


@dataclass
class _Pending:
    tokens: int = 0
    estimated: bool = False
    profiles: dict[str, _Counts] = field(default_factory=dict)


def _increment(provider_id: str, day: date, delta: _Pending):
    """One atomic write, including concurrent updates by API and worker processes."""
    table = ProviderTokenUsage
    stmt = insert(table).values(
        id=new_id("tok"),
        provider_id=provider_id,
        day=day,
        tokens=delta.tokens,
        estimated=delta.estimated,
        profile_usage=delta.profiles,
    )
    changes = {
        "tokens": table.tokens + stmt.excluded.tokens,
        "estimated": table.estimated | stmt.excluded.estimated,
        "updated_at": utcnow(),
    }
    if delta.profiles:
        # Replace only the affected keys. All additions read the locked, current row,
        # so a concurrent process cannot overwrite another role's increments.
        pairs: list[Any] = []
        for profile, item in delta.profiles.items():
            old = table.profile_usage[profile]
            pairs.extend(
                (
                    profile,
                    func.jsonb_build_object(
                        "calls",
                        func.coalesce(old["calls"].as_integer(), 0) + item["calls"],
                        "tokens",
                        func.coalesce(old["tokens"].as_integer(), 0) + item["tokens"],
                        "cache_input_tokens",
                        func.coalesce(old["cache_input_tokens"].as_integer(), 0)
                        + item["cache_input_tokens"],
                        "cached_tokens",
                        func.coalesce(old["cached_tokens"].as_integer(), 0) + item["cached_tokens"],
                        "estimated",
                        func.coalesce(old["estimated"].as_boolean(), False) | item["estimated"],
                    ),
                )
            )
        changes["profile_usage"] = table.profile_usage.concat(func.jsonb_build_object(*pairs))
    return stmt.on_conflict_do_update(
        index_elements=[table.provider_id, table.day],
        set_=changes,
    ).returning(table.tokens)


class TokenQuotaStore:
    """按 (供应商, 本地日) 累计已用 token。

    每次调用前读一次、调用后写一次。表很小（每供应商每天一行，带唯一约束），
    两个查询都是索引命中，不值得为此加进程内缓存——缓存会让多副本部署时
    "这台觉得还有额度、那台已经把额度用完了"。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        timezone: str | None = None,
        timezone_loader: Callable[[AsyncSession], Awaitable[str]] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._timezone = timezone
        self._timezone_loader = timezone_loader
        # 还没成功写进库的增量，按 (供应商, 日) 累计。
        #
        # 保留未落库增量，使额度判断立即包含本轮用量，并允许后续调用重试写入。
        self._pending: dict[tuple[str, date], _Pending] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._flusher: asyncio.Task[None] | None = None

    def set_timezone(self, timezone: str) -> None:
        # 已写入和待补写的账仍归原日，切换时保留锁、增量和补写任务。
        self._timezone = timezone

    def today(self) -> date:
        return local_day(timezone=self._timezone)

    async def current_day(self, session: AsyncSession | None = None) -> date:
        """跨副本按最新偏好确定本次操作的日期。偏好修改不会发布模型配置。"""
        if self._timezone_loader is not None:
            if session is not None:
                self.set_timezone(await self._timezone_loader(session))
            else:
                try:
                    async with self._session_factory() as db:
                        self.set_timezone(await self._timezone_loader(db))
                except Exception as exc:  # noqa: BLE001
                    # 即使准备暂存未写入增量时数据库不可用，也保留这笔账。
                    logger.warning("暂用上次额度时区：%s", type(exc).__name__)
        return self.today()

    async def used(self, provider_id: str) -> int:
        """供展示和记账使用。读库失败时仍返回本进程能确认的增量。"""
        total, _ = await self._usage(provider_id)
        return total

    async def verified_used(self, provider_id: str) -> int | None:
        """准入必须包含已落库的用量。写入暂时失败但查询成功时仍可核实。"""
        total, complete = await self._usage(provider_id)
        return total if complete else None

    async def _usage(self, provider_id: str) -> tuple[int, bool]:
        day = await self.current_day()
        async with self._locks.setdefault(provider_id, asyncio.Lock()):
            return await self._total_locked(provider_id, day)

    async def _total_locked(self, provider_id: str, day: date) -> tuple[int, bool]:
        """Use RETURNING on success, otherwise read the stored total and add pending usage."""
        key = (provider_id, day)
        if key in self._pending:
            total = await self._flush_locked(provider_id, day)
            if total is not None:
                return total, True
            self._ensure_flusher()
        pending = self._pending[key].tokens if key in self._pending else 0
        try:
            async with self._session_factory() as session:
                tokens = await session.scalar(
                    select(ProviderTokenUsage.tokens).where(
                        ProviderTokenUsage.provider_id == provider_id,
                        ProviderTokenUsage.day == day,
                    )
                )
                return int(tokens or 0) + pending, True
        except Exception as exc:  # noqa: BLE001
            logger.warning("无法核实供应商今日用量 provider=%s type=%s", provider_id, type(exc).__name__)
            return pending, False

    async def record(
        self,
        provider_id: str,
        tokens: int,
        *,
        estimated: bool = False,
        profile: str | None = None,
        prompt_tokens: int = 0,
        cached_tokens: int | None = None,
    ) -> int:
        """累加一次调用的 token，返回当天累计值。

        调用方未给职责时只更新供应商额度。一个成功请求即使估算为零也可计次。
        """
        if tokens < 0 or (not tokens and not profile):
            return await self.used(provider_id)
        day = await self.current_day()
        async with self._locks.setdefault(provider_id, asyncio.Lock()):
            delta = self._pending.setdefault((provider_id, day), _Pending())
            delta.tokens += tokens
            delta.estimated |= estimated
            if profile:
                # 只累计回执能同时确认的分子与分母。未上报、估算和历史用量仍计次。
                if estimated or cached_tokens is None or not 0 <= cached_tokens <= prompt_tokens:
                    prompt_tokens = cached_tokens = 0
                _add(
                    delta.profiles,
                    profile,
                    calls=1,
                    tokens=tokens,
                    estimated=estimated,
                    cache_input_tokens=prompt_tokens,
                    cached_tokens=cached_tokens,
                )
            total, _ = await self._total_locked(provider_id, day)
            return total

    def _ensure_flusher(self) -> None:
        """确保有一个后台任务在补写。

        只起**一个**常驻任务，而不是每次记账起一个：每轮一个任务时，
        一次长对话会攒下几十个几乎同时在重试的任务，它们互相抢写锁，
        反而让每一次都失败。
        """
        task = self._flusher
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._flusher = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        """等本轮事务提交后把内存里的账写进库，直到内存清空。"""
        try:
            for _ in range(24):
                await asyncio.sleep(0.5)
                if not self._pending:
                    return
                for provider_id, day in list(self._pending):
                    async with self._locks[provider_id]:
                        await self._flush_locked(provider_id, day)
                if not self._pending:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常抛给事件循环
            logger.warning("额度后台落库任务异常退出：%s", exc)

    async def _flush_locked(self, provider_id: str, day: date) -> int | None:
        """把内存里的增量写进库；失败就留着，下次再来。

        不在这里重试等待：记账发生在流式回复的末尾，阻塞会让用户多等；
        下一次调用（读或写）自然会再试一次。
        """
        key = (provider_id, day)
        delta = self._pending.get(key)
        if delta is None:
            return None
        try:
            async with self._session_factory() as session:
                total = (await session.execute(_increment(provider_id, day, delta))).scalar_one()
                await session.commit()
                del self._pending[key]
                return int(total)
        except Exception as exc:  # noqa: BLE001 - 落库失败不影响本次判断
            logger.warning(
                "token 用量落库失败（%s, %s，%d tokens 暂存在内存）：%s",
                provider_id,
                day.isoformat(),
                delta.tokens,
                type(exc).__name__,
            )
            return None

    async def aclose(self) -> None:
        """停掉后台任务并尽力把暂存的账写进去。

        进程退出前调用：否则"最后一轮的用量"只留在内存里，下次启动就没了。
        写不进去也无所谓——那时已经没有额度判断要做了。
        """
        task = self._flusher
        self._flusher = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for provider_id, day in list(self._pending):
            async with self._locks[provider_id]:
                await self._flush_locked(provider_id, day)

    async def snapshot(
        self, provider_ids: Sequence[str] | None = None
    ) -> dict[str, dict[str, object]]:
        providers, _ = await self.usage_today(provider_ids)
        return providers

    async def profile_usage_today(self) -> list[dict]:
        """按职责汇总路由请求和实时通话合成的用量，包含声线试听。

        手工调整的供应商额度不计入职责。读取失败与当天没有记录要分开处理。
        """
        _, profiles = await self.usage_today()
        if profiles is None:
            raise RuntimeError("读取今日职责用量失败")
        return profiles

    async def usage_today(
        self, provider_ids: Sequence[str] | None = None, *, day: date | None = None
    ) -> tuple[dict[str, dict[str, object]], list[dict] | None]:
        """一次查询得到同一时刻的两种统计。下线供应商的用量仍计入职责。"""
        day = day or await self.current_day()
        totals: dict[str, _Counts] = {}
        by_provider: dict[str, _Counts] = {}
        # 只等已有待写增量的供应商。若提交发生在读库与合并内存之间，同一笔会重复。
        pending = sorted(pid for pid, d in self._pending if d == day)
        async with contextlib.AsyncExitStack() as stack:
            for pid in pending:
                await stack.enter_async_context(self._locks[pid])
            try:
                async with self._session_factory() as session:
                    table = ProviderTokenUsage
                    rows = (
                        await session.execute(
                            select(
                                table.provider_id,
                                table.tokens,
                                table.estimated,
                                table.profile_usage,
                            ).where(table.day == day)
                        )
                    ).all()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "无法读取每日用量，仅显示本进程暂存的供应商用量：%s", type(exc).__name__
                )
                rows = None

            def merge(pid: str, tokens: int, estimated: bool, profiles: dict) -> None:
                if not provider_ids or pid in provider_ids:
                    # 额度包含人工调整，调用与缓存只来自正常结束的职责记录。
                    _add(
                        by_provider,
                        pid,
                        tokens=tokens,
                        estimated=estimated,
                        calls=sum(c["calls"] for c in profiles.values()),
                        cache_input_tokens=sum(
                            c.get("cache_input_tokens", 0) for c in profiles.values()
                        ),
                        cached_tokens=sum(c.get("cached_tokens", 0) for c in profiles.values()),
                    )
                for profile, counts in profiles.items():
                    _add(
                        totals,
                        profile,
                        calls=counts["calls"],
                        tokens=counts["tokens"],
                        estimated=counts["estimated"],
                        cache_input_tokens=counts.get("cache_input_tokens", 0),
                        cached_tokens=counts.get("cached_tokens", 0),
                    )

            for row in rows or ():
                merge(row.provider_id, row.tokens, row.estimated, row.profile_usage)
            for pid in pending:
                delta = self._pending.get((pid, day))
                if delta is not None:
                    merge(pid, delta.tokens, delta.estimated, delta.profiles)
        providers: dict[str, dict[str, object]] = {
            pid: {
                "day": day.isoformat(),
                "used_tokens": item["tokens"],
                "estimated": item["estimated"],
                "calls": item["calls"] or None,
                "cache_input_tokens": item["cache_input_tokens"],
                "cached_tokens": item["cached_tokens"],
                "cache_hit_ratio": _cache_ratio(item),
            }
            for pid, item in by_provider.items()
        }
        if rows is None:
            return providers, None
        return providers, [
            {"profile": profile, **item, "cache_hit_ratio": _cache_ratio(item)}
            for profile, item in sorted(totals.items())
        ]


def total_tokens(usage: dict[str, dict[str, object]]) -> int:
    # 和配置的供应商清单无关。改名、移除连接均不重置当日用量。
    return sum(v for row in usage.values() if isinstance(v := row.get("used_tokens"), int))


@dataclass(frozen=True)
class QuotaDenial:
    shared: bool
    used: int | None
    limit: int

    @property
    def reason(self) -> str:
        if self.used is None:
            return "暂时无法核实今日用量，请稍后重试"
        scope = "全局" if self.shared else "此供应商"
        return f"{scope}今日 token 额度已用完（已用 {self.used} / 上限 {self.limit}）"


async def quota_denial(quota: TokenQuotaStore | None, provider: ProviderConfig) -> QuotaDenial | None:
    """有共享日额时，同一份读数检查两个限额，含尚在等待写入的增量。"""
    if quota is None:
        return None
    shared = provider.global_policy.daily_limit_effective()
    local = provider.daily_limit_effective()
    if shared is not None:
        snapshot, profiles = await quota.usage_today()
        if profiles is None:
            return QuotaDenial(True, None, shared)
        used = total_tokens(snapshot)
        if used >= shared:
            return QuotaDenial(True, used, shared)
        used = total_tokens({provider.provider_id: snapshot.get(provider.provider_id, {})})
    elif local is not None:
        # In-memory meters supply their complete total through used() alone.
        read = getattr(quota, "verified_used", quota.used)
        verified = await read(provider.provider_id)
        if verified is None:
            return QuotaDenial(False, None, local)
        used = verified
    else:
        return None
    if local is not None and used >= local:
        return QuotaDenial(False, used, local)
    return None


def estimate_tokens_for(messages: Sequence[object], reply: str) -> int:
    """供应商没给 usage 时的估算。

    复用上下文预算那套粗略算法（中文 1 字≈1 token，英文≈4 字符/token），
    避免两处估算口径不同——否则"预算裁剪说放得下"和"记账说超了"会互相矛盾。
    """
    from ling.kernel.context import estimate_tokens

    prompt = 0
    for message in messages:
        prompt += estimate_tokens(str(getattr(message, "content", "") or ""))
    return prompt + estimate_tokens(reply)


__all__ = ["TokenQuotaStore", "estimate_tokens_for", "local_day"]
