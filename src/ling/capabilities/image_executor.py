"""真实生图执行器与计费安全故障切换（Capabilities 域）。

硬规则：
- 调用 OpenAI 兼容端点 ``POST {base_url}/images/generations`` 生成图像。
- 将当日穿搭标签（``outfit_tags``）稳定并入画面提示词，并在 ``recipe_metadata`` 中完整留档。
- 故障切换严格受 ``ling.ports.provider_failover.is_billing_safe_failover`` 约束：
  - 仅在连接失败（请求未发出）或明确未扣费的网关/鉴权/限流状态码（401/403/429）时切换到备用端点；
  - 遇到超时（timeout）、400 参数拒绝、或 200 后响应体异常（可能已计费）时，**绝不重试或切换**，立即返回失败。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from ling.ports.provider_failover import is_billing_safe_failover

DEFAULT_IMAGE_SIZE = "1024x1024"


@dataclass(frozen=True)
class ImageProviderEndpoint:
    """单个 OpenAI 兼容生图服务端点配置。"""

    name: str
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 45.0

    def __post_init__(self) -> None:
        cleaned_name = (self.name or "").strip()
        cleaned_url = (self.base_url or "").strip().rstrip("/")
        cleaned_model = (self.model or "").strip()
        if not cleaned_name:
            raise ValueError("endpoint name must not be empty")
        if not cleaned_url:
            raise ValueError("endpoint base_url must not be empty")
        if not cleaned_model:
            raise ValueError("endpoint model must not be empty")
        timeout = float(self.timeout_seconds)
        if timeout <= 0:
            raise ValueError("timeout_seconds must be positive")
        object.__setattr__(self, "name", cleaned_name)
        object.__setattr__(self, "base_url", cleaned_url)
        object.__setattr__(self, "api_key", (self.api_key or "").strip())
        object.__setattr__(self, "model", cleaned_model)
        object.__setattr__(self, "timeout_seconds", timeout)


@dataclass(frozen=True)
class ImageGenerationResult:
    """生图执行结果与配方元数据。"""

    ok: bool
    provider_name: str
    image_url_or_b64: str | None
    revised_prompt: str
    recipe_metadata: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    failover_attempted: bool = False


def _merge_visual_prompt(
    draft_prompt: str,
    *,
    outfit_tags: str = "",
    negative_prompt: str = "",
) -> tuple[str, str, str]:
    """将穿搭标签与负向约束干净地合并进生图提示词。"""
    base = " ".join((draft_prompt or "").split()).strip()
    clean_outfit = " ".join((outfit_tags or "").split()).strip().strip(",;，；")
    clean_neg = " ".join((negative_prompt or "").split()).strip()

    if not base:
        return "", clean_outfit, clean_neg

    merged = base
    if clean_outfit and clean_outfit.lower() not in base.lower():
        base_trimmed = merged.rstrip(",;，；.。")
        merged = f"{base_trimmed}, outfit: {clean_outfit}"

    if clean_neg:
        merged = f"{merged}. Avoid: {clean_neg}"

    return merged, clean_outfit, clean_neg


def _build_recipe_metadata(
    *,
    model: str,
    size: str,
    prompt: str,
    draft_prompt: str,
    outfit_tags: str,
    negative_prompt: str,
    provider_name: str,
    timestamp: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "size": size,
        "prompt": prompt,
        "draft_prompt": draft_prompt,
        "outfit_tags": outfit_tags,
        "negative_prompt": negative_prompt,
        "provider": provider_name,
        "timestamp": timestamp,
    }


def _extract_image_payload(payload: object) -> tuple[str | None, str | None]:
    """从 OpenAI 兼容响应中提取图片 URL 或 base64 及修订提示词。"""
    if not isinstance(payload, Mapping):
        return None, None
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None, None
    first = data[0]
    if not isinstance(first, Mapping):
        return None, None

    raw_url = first.get("url")
    raw_b64 = first.get("b64_json")
    image_value: str | None = None
    if isinstance(raw_url, str) and raw_url.strip():
        image_value = raw_url.strip()
    elif isinstance(raw_b64, str) and raw_b64.strip():
        image_value = raw_b64.strip()

    if image_value is None:
        return None, None

    raw_revised = first.get("revised_prompt")
    revised = raw_revised.strip() if isinstance(raw_revised, str) and raw_revised.strip() else None
    return image_value, revised


async def execute_creative_image(
    draft_prompt: str,
    endpoints: Sequence[ImageProviderEndpoint],
    *,
    outfit_tags: str = "",
    character_prompt: str = "",
    reference_png: bytes | None = None,
    negative_prompt: str = "",
    size: str = DEFAULT_IMAGE_SIZE,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ImageGenerationResult:
    """调用 OpenAI 兼容生图接口并执行计费安全的主备切换。"""
    timestamp = datetime.now(UTC).isoformat()
    prompt = draft_prompt
    if prompt.strip() and character_prompt.strip():
        prompt += ", character: " + character_prompt.strip()
    final_prompt, clean_outfit, clean_neg = _merge_visual_prompt(
        prompt,
        outfit_tags=outfit_tags,
        negative_prompt=negative_prompt,
    )
    clean_draft = " ".join((draft_prompt or "").split()).strip()
    clean_size = (size or DEFAULT_IMAGE_SIZE).strip() or DEFAULT_IMAGE_SIZE

    if not final_prompt:
        return ImageGenerationResult(
            ok=False,
            provider_name="",
            image_url_or_b64=None,
            revised_prompt="",
            recipe_metadata=_build_recipe_metadata(
                model="",
                size=clean_size,
                prompt="",
                draft_prompt="",
                outfit_tags=clean_outfit,
                negative_prompt=clean_neg,
                provider_name="",
                timestamp=timestamp,
            ),
            error_code="empty_prompt",
            failover_attempted=False,
        )

    if not endpoints:
        return ImageGenerationResult(
            ok=False,
            provider_name="",
            image_url_or_b64=None,
            revised_prompt=final_prompt,
            recipe_metadata=_build_recipe_metadata(
                model="",
                size=clean_size,
                prompt=final_prompt,
                draft_prompt=clean_draft,
                outfit_tags=clean_outfit,
                negative_prompt=clean_neg,
                provider_name="",
                timestamp=timestamp,
            ),
            error_code="no_endpoints",
            failover_attempted=False,
        )

    failover_attempted = False
    total = len(endpoints)

    for idx, endpoint in enumerate(endpoints):
        if idx > 0:
            failover_attempted = True
        has_next = idx + 1 < total
        recipe = _build_recipe_metadata(
            model=endpoint.model,
            size=clean_size,
            prompt=final_prompt,
            draft_prompt=clean_draft,
            outfit_tags=clean_outfit,
            negative_prompt=clean_neg,
            provider_name=endpoint.name,
            timestamp=timestamp,
        )

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"

        request_body: dict[str, Any] = {
            "model": endpoint.model,
            "prompt": final_prompt,
            "n": 1,
            "size": clean_size,
        }
        url = f"{endpoint.base_url}/images/generations"

        try:
            async with httpx.AsyncClient(
                transport=transport,
                timeout=httpx.Timeout(endpoint.timeout_seconds),
            ) as client:
                if reference_png is not None:
                    # Never silently drop a reference or retry a rejected edit as a new generation.
                    headers.pop("Content-Type")
                    response = await client.post(
                        f"{endpoint.base_url}/images/edits", headers=headers,
                        data={k: str(v) for k, v in request_body.items()},
                        files={"image": ("reference.png", reference_png, "image/png")},
                    )
                else:
                    response = await client.post(url, headers=headers, json=request_body)
        except httpx.TimeoutException:
            # 超时意味着上游可能已接收请求并产生计费，绝不重试或切换。
            if is_billing_safe_failover(status_code=None, is_timeout=True) and has_next:
                continue
            return ImageGenerationResult(
                ok=False,
                provider_name=endpoint.name,
                image_url_or_b64=None,
                revised_prompt=final_prompt,
                recipe_metadata=recipe,
                error_code="timeout",
                failover_attempted=failover_attempted,
            )
        except httpx.ConnectError:
            if is_billing_safe_failover(status_code=None, is_connect_error=True) and has_next:
                continue
            return ImageGenerationResult(
                ok=False,
                provider_name=endpoint.name,
                image_url_or_b64=None,
                revised_prompt=final_prompt,
                recipe_metadata=recipe,
                error_code="connect_error",
                failover_attempted=failover_attempted,
            )
        except httpx.HTTPError:
            if is_billing_safe_failover(status_code=None, is_connect_error=False) and has_next:
                continue
            return ImageGenerationResult(
                ok=False,
                provider_name=endpoint.name,
                image_url_or_b64=None,
                revised_prompt=final_prompt,
                recipe_metadata=recipe,
                error_code="transport_error",
                failover_attempted=failover_attempted,
            )

        status_code = response.status_code
        if 200 <= status_code < 300:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            image_value, revised = _extract_image_payload(payload)
            if image_value is None:
                # 2xx 响应代表服务端可能已完成生成并扣费，响应格式损坏时绝不切换重试。
                if (
                    is_billing_safe_failover(status_code=status_code, post_charge=True)
                    and has_next
                ):
                    continue
                return ImageGenerationResult(
                    ok=False,
                    provider_name=endpoint.name,
                    image_url_or_b64=None,
                    revised_prompt=final_prompt,
                    recipe_metadata=recipe,
                    error_code="malformed_post_200_payload",
                    failover_attempted=failover_attempted,
                )
            return ImageGenerationResult(
                ok=True,
                provider_name=endpoint.name,
                image_url_or_b64=image_value,
                revised_prompt=revised or final_prompt,
                recipe_metadata=recipe,
                error_code=None,
                failover_attempted=failover_attempted,
            )

        # 非 2xx 状态码：仅在明确未扣费状态（401/403/429）且存在备用端点时切换。
        if is_billing_safe_failover(status_code=status_code) and has_next:
            continue
        return ImageGenerationResult(
            ok=False,
            provider_name=endpoint.name,
            image_url_or_b64=None,
            revised_prompt=final_prompt,
            recipe_metadata=recipe,
            error_code=f"http_{status_code}",
            failover_attempted=failover_attempted,
        )

    # 理论上循环内已全部返回，兜底防御。
    return ImageGenerationResult(
        ok=False,
        provider_name="",
        image_url_or_b64=None,
        revised_prompt=final_prompt,
        recipe_metadata={},
        error_code="exhausted_endpoints",
        failover_attempted=failover_attempted,
    )


__all__ = [
    "DEFAULT_IMAGE_SIZE",
    "ImageGenerationResult",
    "ImageProviderEndpoint",
    "execute_creative_image",
]
