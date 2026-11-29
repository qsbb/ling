"""现实位置配置与真实天气感知（World 域）。

硬规则：
- 未开启或未配置经纬度时返回 ``status="unconfigured"``。
- 调用 Open-Meteo 公开免费端点失败（断网、超时、非 200、响应异常）时返回
  ``status="unavailable"``，**绝不编造虚假天气**。
- 成功获取的天气快照缓存 30 分钟；位置配置变更时自动失效旧缓存。
- 持久化采用同目录临时文件 + ``os.replace`` 原子写入。
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import httpx

REALITY_FILENAME = "reality.json"
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
DEFAULT_CACHE_TTL_SECONDS = 30 * 60
WeatherStatus = Literal["ready", "unconfigured", "unavailable"]

# WMO Weather interpretation codes (WW) 中文映射
WMO_WEATHER_CODE_MAP: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "小雨",
    55: "绵密细雨",
    56: "冻毛毛雨",
    57: "较强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "小冻雨",
    67: "大冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "大阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "雷阵雨伴大冰雹",
}


def describe_wmo_weather_code(code: int | float | None) -> str:
    """将 WMO weather_code 映射为简洁中文天气描述。"""
    if code is None:
        return "未知天气"
    try:
        numeric = int(code)
    except (TypeError, ValueError):
        return "未知天气"
    return WMO_WEATHER_CODE_MAP.get(numeric, f"天气代码 {numeric}")


@dataclass(frozen=True)
class LocationConfig:
    """现实位置配置。"""

    city: str = ""
    latitude: float | None = None
    longitude: float | None = None
    enabled: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "city", (self.city or "").strip()[:80])
        object.__setattr__(self, "enabled", bool(self.enabled))
        if self.latitude is not None:
            lat = float(self.latitude)
            if not math.isfinite(lat) or lat < -90.0 or lat > 90.0:
                raise ValueError("纬度必须在 -90 到 90 之间")
            object.__setattr__(self, "latitude", lat)
        if self.longitude is not None:
            lon = float(self.longitude)
            if not math.isfinite(lon) or lon < -180.0 or lon > 180.0:
                raise ValueError("经度必须在 -180 到 180 之间")
            object.__setattr__(self, "longitude", lon)

    @property
    def is_configured(self) -> bool:
        return self.enabled and self.latitude is not None and self.longitude is not None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LocationConfig:
        raw_lat = data.get("latitude")
        raw_lon = data.get("longitude")
        return cls(
            city=str(data.get("city") or ""),
            latitude=float(raw_lat) if raw_lat is not None else None,
            longitude=float(raw_lon) if raw_lon is not None else None,
            enabled=bool(data.get("enabled", False)),
        )


@dataclass(frozen=True)
class WeatherSnapshot:
    """现实天气快照。"""

    city: str
    condition: str
    temperature_c: float | None
    is_day: bool | None
    observed_at: str | None
    status: WeatherStatus
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WeatherSnapshot:
        raw_status = str(data.get("status") or "unavailable")
        status: WeatherStatus = (
            cast(WeatherStatus, raw_status)
            if raw_status in ("ready", "unconfigured", "unavailable") else "unavailable"
        )
        raw_temp = data.get("temperature_c")
        raw_is_day = data.get("is_day")
        raw_obs = data.get("observed_at")
        return cls(
            city=str(data.get("city") or ""),
            condition=str(data.get("condition") or ""),
            temperature_c=float(raw_temp) if raw_temp is not None else None,
            is_day=bool(raw_is_day) if raw_is_day is not None else None,
            observed_at=str(raw_obs) if raw_obs is not None else None,
            status=status,
            note=str(data.get("note") or ""),
        )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


class RealityStore:
    """现实位置配置与天气缓存的原子 JSON 存储。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def _load_raw(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return dict(raw) if isinstance(raw, Mapping) else {}

    def get_config(self) -> LocationConfig:
        raw = self._load_raw()
        cfg_data = raw.get("location")
        if not isinstance(cfg_data, Mapping):
            return LocationConfig()
        try:
            return LocationConfig.from_dict(cfg_data)
        except (TypeError, ValueError):
            return LocationConfig()

    def save_config(self, config: LocationConfig) -> LocationConfig:
        """保存位置配置，并清除旧天气缓存以避免跨城市串用。"""
        payload = {
            "version": 1,
            "location": config.to_dict(),
            "cache": None,
        }
        _atomic_write_json(self._path, payload)
        return config

    def get_cached_weather(self) -> tuple[WeatherSnapshot, dict[str, Any]] | None:
        raw = self._load_raw()
        cache = raw.get("cache")
        if not isinstance(cache, Mapping):
            return None
        snap_data = cache.get("snapshot")
        if not isinstance(snap_data, Mapping):
            return None
        try:
            snapshot = WeatherSnapshot.from_dict(snap_data)
        except (TypeError, ValueError):
            return None
        meta = {
            "cached_at": str(cache.get("cached_at") or ""),
            "latitude": cache.get("latitude"),
            "longitude": cache.get("longitude"),
        }
        return snapshot, meta

    def save_cached_weather(
        self,
        snapshot: WeatherSnapshot,
        *,
        latitude: float,
        longitude: float,
        cached_at: datetime,
    ) -> None:
        raw = self._load_raw()
        location = raw.get("location")
        if not isinstance(location, Mapping):
            location = LocationConfig().to_dict()
        payload = {
            "version": 1,
            "location": dict(location),
            "cache": {
                "cached_at": cached_at.astimezone(UTC).isoformat(),
                "latitude": latitude,
                "longitude": longitude,
                "snapshot": snapshot.to_dict(),
            },
        }
        _atomic_write_json(self._path, payload)


class RealityService:
    """现实位置与真实天气查询服务（Open-Meteo + 30 分钟缓存）。"""

    def __init__(
        self,
        store: RealityStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._transport = transport
        self._cache_ttl = timedelta(seconds=max(0, int(cache_ttl_seconds)))
        self._clock = clock or (lambda: datetime.now(UTC))

    def get_location(self) -> LocationConfig:
        return self._store.get_config()

    def update_location(self, config: LocationConfig) -> LocationConfig:
        return self._store.save_config(config)

    def _valid_cache(self, config: LocationConfig, now: datetime) -> WeatherSnapshot | None:
        cached = self._store.get_cached_weather()
        if cached is None:
            return None
        snapshot, meta = cached
        if snapshot.status != "ready":
            return None
        if meta.get("latitude") != config.latitude or meta.get("longitude") != config.longitude:
            return None
        cached_at_str = meta.get("cached_at") or ""
        if not cached_at_str:
            return None
        try:
            cached_at = datetime.fromisoformat(cached_at_str)
            if cached_at.tzinfo is None:
                cached_at = cached_at.replace(tzinfo=UTC)
        except ValueError:
            return None
        if now - cached_at <= self._cache_ttl:
            return snapshot
        return None

    async def get_weather(self, *, force_refresh: bool = False) -> WeatherSnapshot:
        """查询当前现实天气；未配置返回 unconfigured，异常返回 unavailable，绝不编造。"""
        config = self._store.get_config()
        if not config.is_configured or config.latitude is None or config.longitude is None:
            return WeatherSnapshot(
                city=config.city,
                condition="",
                temperature_c=None,
                is_day=None,
                observed_at=None,
                status="unconfigured",
                note="尚未开启现实位置感知或未填写经纬度",
            )

        now = self._clock()
        if not force_refresh:
            cached = self._valid_cache(config, now)
            if cached is not None:
                return cached

        params = {
            "latitude": f"{config.latitude:.6f}",
            "longitude": f"{config.longitude:.6f}",
            "current": "temperature_2m,weather_code,is_day",
        }
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=8.0) as client:
                response = await client.get(OPEN_METEO_FORECAST_URL, params=params)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return WeatherSnapshot(
                city=config.city,
                condition="",
                temperature_c=None,
                is_day=None,
                observed_at=None,
                status="unavailable",
                note=f"真实天气服务暂不可用（{type(exc).__name__}）",
            )

        current = payload.get("current") if isinstance(payload, Mapping) else None
        if not isinstance(current, Mapping):
            return WeatherSnapshot(
                city=config.city,
                condition="",
                temperature_c=None,
                is_day=None,
                observed_at=None,
                status="unavailable",
                note="真实天气返回缺少 current 字段",
            )

        raw_temp = current.get("temperature_2m")
        raw_code = current.get("weather_code")
        raw_is_day = current.get("is_day")
        if raw_temp is None or raw_code is None:
            return WeatherSnapshot(
                city=config.city,
                condition="",
                temperature_c=None,
                is_day=None,
                observed_at=None,
                status="unavailable",
                note="真实天气返回缺少温度或天气代码",
            )

        try:
            temperature_c = round(float(raw_temp), 1)
        except (TypeError, ValueError):
            return WeatherSnapshot(
                city=config.city,
                condition="",
                temperature_c=None,
                is_day=None,
                observed_at=None,
                status="unavailable",
                note="真实天气温度字段格式异常",
            )

        is_day = bool(int(raw_is_day)) if raw_is_day is not None else None
        observed_at = str(current.get("time") or now.astimezone(UTC).isoformat())
        snapshot = WeatherSnapshot(
            city=config.city,
            condition=describe_wmo_weather_code(raw_code),
            temperature_c=temperature_c,
            is_day=is_day,
            observed_at=observed_at,
            status="ready",
            note="",
        )
        self._store.save_cached_weather(
            snapshot,
            latitude=config.latitude,
            longitude=config.longitude,
            cached_at=now,
        )
        return snapshot


def render_reality_prompt_block(snapshot: WeatherSnapshot) -> str:
    """将可用天气快照渲染为简洁客观环境提示行；不可用或未配置时返回空字符串。"""
    if snapshot.status != "ready":
        return ""
    parts: list[str] = []
    if snapshot.city:
        parts.append(snapshot.city)
    if snapshot.condition:
        parts.append(snapshot.condition)
    if snapshot.temperature_c is not None:
        parts.append(f"{snapshot.temperature_c:.1f}°C")
    if snapshot.is_day is not None:
        parts.append("白天" if snapshot.is_day else "夜间")
    if not parts:
        return ""
    return f"现实环境参考：{'，'.join(parts)}。"


__all__ = [
    "DEFAULT_CACHE_TTL_SECONDS",
    "LocationConfig",
    "OPEN_METEO_FORECAST_URL",
    "REALITY_FILENAME",
    "RealityService",
    "RealityStore",
    "WMO_WEATHER_CODE_MAP",
    "WeatherSnapshot",
    "WeatherStatus",
    "describe_wmo_weather_code",
    "render_reality_prompt_block",
]
