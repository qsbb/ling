"""B 站轮询限流与恢复。独立采集进程与服务端共用，依赖仅限标准库。"""

from __future__ import annotations

_RATE_LIMIT_CODES = frozenset({-509, -412, -799})
_RATE_LIMIT_KEYWORDS = ("-509", "rate limit", "too many requests", "请求过于频繁", "过于频繁", "限流")


class BiliPollBackoff:
    """Bilibili 轮询限流（``-509``）指数退避与平滑恢复状态机。"""

    def __init__(
        self,
        min_interval_sec: float = 60.0,
        max_interval_sec: float = 1800.0,
        *,
        factor: float = 2.0,
        clean_polls_to_relax: int = 2,
        quiet_hours: tuple[int, ...] = (1, 2, 3, 4, 5, 6),
    ) -> None:
        min_iv = float(min_interval_sec)
        max_iv = float(max_interval_sec)
        if min_iv <= 0:
            raise ValueError("min_interval_sec must be positive")
        if max_iv < min_iv:
            raise ValueError("max_interval_sec must be >= min_interval_sec")
        if factor <= 1.0:
            raise ValueError("factor must be > 1.0")

        self.min_interval_sec = min_iv
        self.max_interval_sec = max_iv
        self._factor = float(factor)
        self._clean_polls_to_relax = max(1, int(clean_polls_to_relax))
        self._quiet_hours = frozenset(int(h) % 24 for h in quiet_hours)

        self._current_interval_sec = min_iv
        self._consecutive_rate_limits = 0
        self._consecutive_clean_polls = 0

    @property
    def current_interval_sec(self) -> float:
        return self._current_interval_sec

    @property
    def consecutive_rate_limits(self) -> int:
        return self._consecutive_rate_limits

    @property
    def consecutive_clean_polls(self) -> int:
        return self._consecutive_clean_polls

    @staticmethod
    def is_rate_limit_error(
        code: int | str | None = None,
        *,
        status_code: int | None = None,
        message: str = "",
    ) -> bool:
        if status_code == 429:
            return True
        if code is not None:
            try:
                if int(code) in _RATE_LIMIT_CODES:
                    return True
            except (TypeError, ValueError):
                if "-509" in str(code):
                    return True
        lowered = (message or "").lower()
        return any(kw in lowered for kw in _RATE_LIMIT_KEYWORDS)

    def record_error(
        self,
        code: int | str | None = -509,
        *,
        status_code: int | None = None,
        message: str = "",
    ) -> float:
        """记录一次轮询错误；命中 ``-509`` 等限流信号时指数退避至最高 ``max_interval_sec``。"""
        self._consecutive_clean_polls = 0
        if self.is_rate_limit_error(code, status_code=status_code, message=message):
            self._consecutive_rate_limits += 1
            escalated = self._current_interval_sec * self._factor
            self._current_interval_sec = min(
                self.max_interval_sec,
                max(self.min_interval_sec, escalated),
            )
        return self._current_interval_sec

    def on_rate_limit(self) -> float:
        """显式触发一次 ``-509`` 限流指数退避。"""
        return self.record_error(code=-509)

    def record_success(
        self,
        *,
        is_quiet_hour: bool = False,
        local_hour: int | None = None,
        elapsed_quiet_sec: float = 0.0,
    ) -> float:
        """记录一次正常轮询；在连续干净轮询或静默时段后向 ``min_interval_sec`` 回落。"""
        self._consecutive_clean_polls += 1
        in_quiet = is_quiet_hour or (
            local_hour is not None and (int(local_hour) % 24) in self._quiet_hours
        )

        if elapsed_quiet_sec >= self.max_interval_sec:
            self._current_interval_sec = self.min_interval_sec
            self._consecutive_rate_limits = 0
            return self._current_interval_sec

        if in_quiet:
            # 静默时段风控压力低，单次干净轮询即可减半退避，连续干净轮询加速恢复至基线。
            divisor = (
                self._factor * 2.0
                if self._consecutive_clean_polls >= self._clean_polls_to_relax
                else self._factor
            )
            self._current_interval_sec = max(
                self.min_interval_sec,
                self._current_interval_sec / divisor,
            )
        elif self._consecutive_clean_polls >= self._clean_polls_to_relax:
            self._current_interval_sec = max(
                self.min_interval_sec,
                self._current_interval_sec / self._factor,
            )

        if self._current_interval_sec <= self.min_interval_sec:
            self._current_interval_sec = self.min_interval_sec
            self._consecutive_rate_limits = 0
        return self._current_interval_sec

    on_clean_poll = record_success

    def relax_for_quiet_hours(self, quiet_hours_elapsed: float = 1.0) -> float:
        """经历静默时段后按时长平滑释放退避窗口。"""
        hours = max(0.0, float(quiet_hours_elapsed))
        if hours <= 0.0:
            return self._current_interval_sec
        steps = max(1, int(hours))
        relaxed = self._current_interval_sec / (self._factor**steps)
        self._current_interval_sec = max(self.min_interval_sec, relaxed)
        if self._current_interval_sec <= self.min_interval_sec:
            self._current_interval_sec = self.min_interval_sec
            self._consecutive_rate_limits = 0
        return self._current_interval_sec
