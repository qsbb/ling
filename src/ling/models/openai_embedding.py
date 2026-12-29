"""通用 OpenAI 兼容向量化（Embedding）与重排（Rerank）适配器。

支持所有遵循 OpenAI 标准协议的嵌入与重排服务端点（OpenAI / Ollama / vLLM /
硅基流动 / OneAPI / LiteLLM 等）：
- Embedding: ``POST {base_url}/embeddings``
- Rerank: ``POST {base_url}/rerank``

所有网络异常、非 200 状态码、空响应或非法格式均转换为 ``EmbeddingError``，
由调用方决定降级路径（如退回 BM25+RRF）。
"""

from __future__ import annotations

import math

import httpx

from ling.models.http_evidence import observe_http
from ling.ports.embedding import EmbeddingError, EmbeddingInputError

MAX_BATCH = 32


class OpenAICompatibleEmbedding:
    """通用 OpenAI 兼容 ``/embeddings`` 向量化适配器。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        dim: int = 1024,
        timeout_seconds: float = 20.0,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned_base = (base_url or "").strip()
        cleaned_model = (model or "").strip()
        if not cleaned_base:
            raise ValueError("base_url 不能为空")
        if not cleaned_model:
            raise ValueError("model 不能为空")
        self.model_id = cleaned_model
        self.dim = dim
        self._key = api_key
        self._base = cleaned_base
        self._timeout = timeout_seconds
        self._http = http

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        out: list[list[float]] = []
        client = self._http
        owns = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=self._timeout)
        try:
            for start in range(0, len(texts), MAX_BATCH):
                batch = texts[start : start + MAX_BATCH]
                try:
                    response = await observe_http(
                        client.post(
                            f"{self._base.rstrip('/')}/embeddings",
                            headers={"Authorization": f"Bearer {self._key}"},
                            json={"model": self.model_id, "input": batch},
                        ), "memory", "embed",
                        timeout=self._timeout, provider_id="openai_compatible", model_id=self.model_id,
                    )
                except httpx.HTTPError as exc:
                    raise EmbeddingError(
                        f"向量化不可达: {type(exc).__name__}"
                    ) from exc
                if response.status_code in {400, 413, 422}:
                    raise EmbeddingInputError(f"向量化输入被拒绝 {response.status_code}")
                if response.status_code != 200:
                    raise EmbeddingError(f"向量化失败 {response.status_code}")
                try:
                    body = response.json()
                    data = body.get("data")
                    if not isinstance(data, list) or not data:
                        raise EmbeddingError("向量化响应 data 为空或格式无效")
                    ordered = sorted(data, key=lambda d: int(d.get("index", 0)))
                    for item in ordered:
                        vec = item["embedding"]
                        if not isinstance(vec, list) or not vec:
                            raise EmbeddingError("向量化响应包含空向量")
                        out.append([float(v) for v in vec])
                except EmbeddingError:
                    raise
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise EmbeddingError("向量化响应格式不可解析") from exc
        finally:
            if owns:
                await client.aclose()
        if len(out) != len(texts):
            raise EmbeddingError(f"向量条数不匹配: 期望 {len(texts)}，得到 {len(out)}")
        if out and out[0]:
            self.dim = len(out[0])
        return out


class OpenAICompatibleRerank:
    """通用 OpenAI 兼容 ``/rerank`` 重排适配器。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float = 20.0,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        cleaned_base = (base_url or "").strip()
        cleaned_model = (model or "").strip()
        if not cleaned_base:
            raise ValueError("base_url 不能为空")
        if not cleaned_model:
            raise ValueError("model 不能为空")
        self.model_id = cleaned_model
        self._key = api_key
        self._base = cleaned_base
        self._timeout = timeout_seconds
        self._http = http

    async def rerank(
        self, query: str, documents: list[str], *, top_n: int | None = None
    ) -> list[tuple[int, float]]:
        if not documents:
            return []
        client = self._http
        owns = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=self._timeout)
        try:
            try:
                response = await observe_http(
                    client.post(
                        f"{self._base.rstrip('/')}/rerank",
                        headers={"Authorization": f"Bearer {self._key}"},
                        json={
                            "model": self.model_id,
                            "query": query,
                            "documents": documents,
                            "top_n": top_n or len(documents),
                        },
                    ), "memory", "rerank",
                    timeout=self._timeout, provider_id="openai_compatible", model_id=self.model_id,
                )
            except httpx.HTTPError as exc:
                raise EmbeddingError(f"重排不可达: {type(exc).__name__}") from exc
            if response.status_code != 200:
                raise EmbeddingError(
                    f"重排失败 {response.status_code}"
                )
            try:
                body = response.json()
                results = body.get("results")
                if not isinstance(results, list):
                    raise EmbeddingError("重排响应 results 格式无效")
                pairs: list[tuple[int, float]] = []
                for item in results:
                    idx = int(item["index"])
                    score = float(item["relevance_score"])
                    if not (0 <= idx < len(documents)) or not math.isfinite(score):
                        raise EmbeddingError("重排响应包含非法下标或分数")
                    pairs.append((idx, score))
            except EmbeddingError:
                raise
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise EmbeddingError("重排响应格式不可解析") from exc
        finally:
            if owns:
                await client.aclose()
        pairs.sort(key=lambda p: -p[1])
        return pairs


__all__ = ["OpenAICompatibleEmbedding", "OpenAICompatibleRerank"]
