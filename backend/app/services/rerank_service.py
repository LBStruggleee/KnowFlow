import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx
from app.core.config import is_api_key_configured, is_loopback_url, settings
from pydantic import BaseModel

RERANK_COOLDOWN_SECONDS = 60.0
MAX_RERANK_CANDIDATES = 40
MAX_PASSAGE_CHARS = 2000

logger = logging.getLogger(__name__)


class RerankError(RuntimeError):
    """Raised when the upstream rerank provider fails or returns invalid data."""


class RerankResult(BaseModel):
    hits: list[dict[str, Any]]
    applied: bool
    outcome: str
    provider: str
    model: str
    candidates: int = 0
    error: str | None = None


class RerankClient(Protocol):
    def score(self, query: str, passages: list[str]) -> list[tuple[int, float]]: ...


def build_passage(hit: dict[str, Any]) -> str:
    content = str(hit.get("content") or "").strip()
    section_path = str(hit.get("section_path") or "").strip()
    if section_path and content:
        return f"{section_path}\n{content}"[:MAX_PASSAGE_CHARS]
    return (content or section_path)[:MAX_PASSAGE_CHARS]


def _parse_ranked_results(
    results: Any,
    passage_count: int,
    *,
    label: str,
) -> list[tuple[int, float]]:
    if not isinstance(results, list) or not results:
        raise RerankError(f"{label} returned empty results")

    scored: list[tuple[int, float]] = []
    seen: set[int] = set()
    for item in results:
        if not isinstance(item, dict):
            raise RerankError(f"{label} result item is not an object")
        raw_index = item.get("index")
        raw_score = item.get("relevance_score")
        if raw_score is None:
            raw_score = item.get("score")
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            raise RerankError(f"{label} result missing integer index")
        if raw_index < 0 or raw_index >= passage_count or raw_index in seen:
            raise RerankError(f"{label} returned invalid index {raw_index}")
        if isinstance(raw_score, bool) or not isinstance(raw_score, int | float):
            raise RerankError(f"{label} result missing numeric score")
        seen.add(raw_index)
        clamped = max(0.0, min(1.0, float(raw_score)))
        scored.append((raw_index, clamped))

    scored.sort(key=lambda pair: (-pair[1], pair[0]))
    return scored


class _HttpRerankClient:
    """Shared HTTP POST helper for DashScope and standard /rerank providers."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout_seconds: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    def _post_json(self, payload: dict[str, Any], *, label: str) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if is_api_key_configured(self.api_key):
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            with httpx.Client(timeout=self.timeout_seconds, transport=self._transport) as http:
                response = http.post(self.base_url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise RerankError(f"{label} request failed: {exc}") from exc

        if response.status_code < 200 or response.status_code >= 300:
            raise RerankError(f"{label} HTTP {response.status_code}")

        try:
            body = response.json()
        except ValueError as exc:
            raise RerankError(f"{label} returned invalid JSON") from exc

        if not isinstance(body, dict):
            raise RerankError(f"{label} returned non-object JSON")
        return body


class DashScopeRerankClient(_HttpRerankClient):
    """Rerank passages via DashScope's native text-rerank endpoint."""

    def score(self, query: str, passages: list[str]) -> list[tuple[int, float]]:
        if not passages:
            return []
        payload = {
            "model": self.model,
            "input": {
                "query": query,
                "documents": passages,
            },
            "parameters": {
                "top_n": len(passages),
                "return_documents": False,
            },
        }
        body = self._post_json(payload, label="DashScope rerank")
        results = (body.get("output") or {}).get("results")
        return _parse_ranked_results(results, len(passages), label="DashScope rerank")


class StandardRerankClient(_HttpRerankClient):
    """Rerank passages via standard /rerank API (SiliconFlow, Jina, Xinference, vLLM)."""

    def score(self, query: str, passages: list[str]) -> list[tuple[int, float]]:
        if not passages:
            return []
        payload = {
            "model": self.model,
            "query": query,
            "documents": passages,
            "top_n": len(passages),
        }
        body = self._post_json(payload, label="Standard rerank")
        results = body.get("results")
        return _parse_ranked_results(results, len(passages), label="Standard rerank")


class ResilientRerankService:
    """Rerank candidates with automatic cooldown fallback on failure."""

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        base_url: str = "",
        client: RerankClient | None = None,
        cooldown_seconds: float = RERANK_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider = provider.lower()
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.client = client
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._degraded_since: float | None = None
        self._last_error: str | None = None

    @property
    def is_local_endpoint(self) -> bool:
        return is_loopback_url(self.base_url)

    @property
    def configured(self) -> bool:
        if self.provider not in {"dashscope", "standard"} or self.client is None:
            return False
        return is_api_key_configured(self.api_key) or (
            self.provider == "standard" and self.is_local_endpoint
        )

    def _cooldown_elapsed(self) -> bool:
        if self._degraded_since is None:
            return False
        return self._clock() - self._degraded_since >= self._cooldown_seconds

    @property
    def degraded(self) -> bool:
        return self._degraded_since is not None and not self._cooldown_elapsed()

    @property
    def available(self) -> bool:
        return self.configured and not self.degraded

    def allow_for_privacy_mode(self, privacy_mode: str) -> bool:
        """Allow remote endpoints only outside local mode; allow loopback always."""
        return privacy_mode != "local" or self.is_local_endpoint

    def rerank(
        self,
        query: str,
        hits: list[dict[str, Any]],
        *,
        enabled: bool = True,
    ) -> RerankResult:
        if not enabled:
            return RerankResult(
                hits=list(hits),
                applied=False,
                outcome="disabled",
                provider=self.provider,
                model=self.model,
            )
        if not hits or not query.strip():
            return RerankResult(
                hits=list(hits),
                applied=False,
                outcome="no_candidates",
                provider=self.provider,
                model=self.model,
            )
        if not self.configured:
            return RerankResult(
                hits=list(hits),
                applied=False,
                outcome="unavailable",
                provider=self.provider,
                model=self.model,
            )
        if self.degraded:
            return RerankResult(
                hits=list(hits),
                applied=False,
                outcome="cooldown",
                provider=self.provider,
                model=self.model,
                candidates=min(len(hits), MAX_RERANK_CANDIDATES),
                error=self._last_error,
            )

        candidates = hits[:MAX_RERANK_CANDIDATES]
        passages = [build_passage(hit) for hit in candidates]
        assert self.client is not None
        try:
            ranked = self.client.score(query, passages)
        except RerankError as exc:
            self._degraded_since = self._clock()
            self._last_error = str(exc)
            logger.warning(
                "Rerank provider %s (%s) failed; falling back to retrieval order: %s",
                self.provider,
                self.model,
                exc,
            )
            return RerankResult(
                hits=list(hits),
                applied=False,
                outcome="error",
                provider=self.provider,
                model=self.model,
                candidates=len(candidates),
                error=str(exc),
            )

        if self._degraded_since is not None:
            logger.warning(
                "Rerank provider %s (%s) recovered; resuming reranking",
                self.provider,
                self.model,
            )
            self._degraded_since = None
            self._last_error = None

        reranked: list[dict[str, Any]] = []
        for idx, score in ranked:
            orig = candidates[idx]
            reranked.append(
                {
                    **orig,
                    "retrieval_score": float(orig["score"]),
                    "score": score,
                }
            )
        return RerankResult(
            hits=reranked,
            applied=True,
            outcome="applied",
            provider=self.provider,
            model=self.model,
            candidates=len(candidates),
        )

    def status(self) -> dict[str, Any]:
        if not self.configured:
            notice = "未配置可用 Rerank 服务或已禁用，检索结果保持融合排序。"
        elif self.degraded:
            notice = "Rerank 服务近期调用失败，已自动降级并进入冷却期。"
        else:
            notice = ""
        return {
            "rerank_provider": self.provider if self.configured else "none",
            "rerank_model": self.model if self.configured else "none",
            "rerank_available": self.available,
            "rerank_degraded": self.degraded,
            "rerank_notice": notice,
            "rerank_is_local": self.is_local_endpoint,
        }


def build_rerank_service(cfg: Any = settings) -> ResilientRerankService:
    provider = str(getattr(cfg, "rerank_provider", "none")).lower()
    model = str(getattr(cfg, "rerank_model", "gte-rerank-v2"))
    base_url = str(getattr(cfg, "rerank_base_url", ""))
    api_key = str(getattr(cfg, "rerank_api_key", ""))
    timeout_seconds = float(getattr(cfg, "rerank_timeout_seconds", 15))

    client: RerankClient | None = None
    has_key = is_api_key_configured(api_key)
    if provider == "dashscope" and has_key:
        client = DashScopeRerankClient(
            api_key=api_key,
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
        )
    elif provider == "standard" and base_url and (has_key or is_loopback_url(base_url)):
        client = StandardRerankClient(
            api_key=api_key,
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
        )

    return ResilientRerankService(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        client=client,
    )


rerank_service = build_rerank_service()


def rerank_status() -> dict[str, Any]:
    return rerank_service.status()
