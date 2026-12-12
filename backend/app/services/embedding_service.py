import hashlib
import logging
import math
import re
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

from app.core.config import is_api_key_configured, is_loopback_url, settings
from fastapi import HTTPException, status
from openai import APIConnectionError, APIStatusError, OpenAI

EMBEDDING_DIMENSION = 384
FALLBACK_COOLDOWN_SECONDS = 60.0
HASHING_INDEX_NAME = "hashing_v1"
EMBEDDING_MODE_SEMANTIC = "semantic"
EMBEDDING_MODE_HASHING = "hashing"
type EmbeddingMode = Literal["semantic", "hashing"]
EMBEDDING_DEGRADED_NOTICE = (
    "当前向量通道使用本地哈希词袋（非语义检索）：未配置 DashScope API Key 或调用失败。"
    "此模式下“语义检索”实际是词袋相似度，召回质量与评测结论都会受影响。"
)
logger = logging.getLogger(__name__)


class EmbeddingProvider(Protocol):
    def embed_text(self, text: str) -> list[float]: ...

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...

    @property
    def index_name(self) -> str: ...


class HashingEmbeddingService:
    """Lightweight local embedding for MVP verification.

    It produces deterministic vectors without external model downloads. The
    service boundary lets us replace it with bge or DashScope embeddings later.
    """

    def embed_text(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMENSION
        for token in _tokenize(text):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSION
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[index] += sign

        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return vector
        return [value / norm for value in vector]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_text(text) for text in texts]

    @property
    def index_name(self) -> str:
        return HASHING_INDEX_NAME


class OpenAICompatibleEmbeddingService:
    """Semantic embeddings through any OpenAI-compatible /embeddings endpoint."""

    def __init__(
        self,
        *,
        provider_slug: str = "openai_compatible",
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        batch_size: int | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.provider_slug = (
            re.sub(r"[^a-z0-9]+", "_", provider_slug.lower()).strip("_") or "custom"
        )
        self.model = model or settings.embedding_model
        self.base_url = base_url or settings.embedding_base_url
        self.batch_size = batch_size or settings.embedding_batch_size
        resolved_key = api_key if api_key is not None else settings.embedding_api_key
        if not is_api_key_configured(resolved_key) and is_loopback_url(self.base_url):
            resolved_key = "local-no-key"
        self.client = OpenAI(
            api_key=resolved_key,
            base_url=self.base_url,
            timeout=timeout_seconds or settings.llm_timeout_seconds,
        )

    def embed_text(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        embeddings: list[list[float]] = []
        try:
            for start in range(0, len(texts), self.batch_size):
                batch = texts[start : start + self.batch_size]
                response = self.client.embeddings.create(model=self.model, input=batch)
                ordered = sorted(response.data, key=lambda item: item.index)
                embeddings.extend(item.embedding for item in ordered)
        except APIStatusError as exc:
            logger.exception(
                "Embedding API (%s) returned status %s", self.provider_slug, exc.status_code
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Embedding API error: {exc.status_code}",
            ) from exc
        except APIConnectionError as exc:
            logger.exception("Could not connect to embedding API (%s)", self.provider_slug)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not connect to the embedding service.",
            ) from exc
        return embeddings

    @property
    def index_name(self) -> str:
        model_slug = re.sub(r"[^a-z0-9]+", "_", self.model.lower()).strip("_")
        return f"{self.provider_slug}_{model_slug}"


class DashScopeEmbeddingService(OpenAICompatibleEmbeddingService):
    """Semantic embeddings through DashScope's OpenAI-compatible endpoint."""

    def __init__(self) -> None:
        super().__init__(
            provider_slug="dashscope",
            model=settings.embedding_model,
            base_url=settings.embedding_base_url,
            api_key=settings.embedding_api_key,
            batch_size=settings.embedding_batch_size,
            timeout_seconds=settings.llm_timeout_seconds,
        )


class ResilientEmbeddingService:
    """Use the configured provider, fall back locally, and probe for recovery.

    After a failure the service serves requests with the local hashing
    provider for ``cooldown_seconds``; once the cooldown elapses the next
    request probes the primary again and switches back when it answers.
    """

    def __init__(
        self,
        primary: EmbeddingProvider,
        fallback: EmbeddingProvider | None = None,
        *,
        cooldown_seconds: float = FALLBACK_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.primary = primary
        self.fallback = fallback or HashingEmbeddingService()
        self.active: EmbeddingProvider = primary
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._fallback_since: float | None = None

    def use_fallback(self) -> None:
        if self.active is self.fallback:
            return
        logger.warning(
            "Embedding provider %s unavailable; switching to local hashing vectors",
            self.primary.index_name,
        )
        self.active = self.fallback
        self._fallback_since = self._clock()

    def _cooldown_elapsed(self) -> bool:
        if self._fallback_since is None:
            return False
        return self._clock() - self._fallback_since >= self._cooldown_seconds

    def embed_text(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if self.active is self.fallback and self._cooldown_elapsed():
            recovered = self._probe_primary(texts)
            if recovered is not None:
                return recovered
        try:
            return self.active.embed_texts(texts)
        except HTTPException:
            if self.active is self.fallback:
                raise
            self.use_fallback()
            return self.active.embed_texts(texts)

    def _probe_primary(self, texts: list[str]) -> list[list[float]] | None:
        """Give the primary provider one request to prove it recovered."""
        try:
            vectors = self.primary.embed_texts(texts)
        except HTTPException:
            logger.warning(
                "Embedding primary provider %s is still unavailable; staying on local hashing",
                self.primary.index_name,
            )
            self._fallback_since = self._clock()
            return None
        logger.warning(
            "Embedding primary provider %s recovered; switching back from local hashing",
            self.primary.index_name,
        )
        self.active = self.primary
        self._fallback_since = None
        return vectors

    @property
    def index_name(self) -> str:
        return self.active.index_name

    @property
    def mode(self) -> str:
        """``semantic`` when a real embedding model serves requests.

        The hashing fallback is a bag-of-words projection, not a semantic
        model, so callers that report or evaluate retrieval quality must say
        which one is live instead of assuming "vector channel == semantic".
        """
        if self.active.index_name == HASHING_INDEX_NAME:
            return EMBEDDING_MODE_HASHING
        return EMBEDDING_MODE_SEMANTIC

    @property
    def degraded(self) -> bool:
        return self.mode == EMBEDDING_MODE_HASHING


def embedding_status() -> dict[str, Any]:
    """Machine-readable view of which embedding backend is actually serving."""
    mode = embedding_service.mode
    degraded = mode == EMBEDDING_MODE_HASHING
    return {
        "embedding_provider": embedding_service.index_name,
        "embedding_mode": mode,
        "embedding_degraded": degraded,
        "embedding_notice": EMBEDDING_DEGRADED_NOTICE if degraded else "",
    }


def _tokenize(text: str) -> list[str]:
    normalized = text.lower()
    words = re.findall(r"[a-z0-9_]+", normalized)
    chinese_chars = re.findall(r"[\u4e00-\u9fff]", normalized)
    chinese_bigrams = [
        "".join(chinese_chars[index : index + 2]) for index in range(max(0, len(chinese_chars) - 1))
    ]
    return words + chinese_chars + chinese_bigrams


def build_embedding_service(cfg: Any = settings) -> ResilientEmbeddingService:
    provider = str(getattr(cfg, "embedding_provider", "dashscope")).lower()
    base_url = str(getattr(cfg, "embedding_base_url", "") or getattr(cfg, "qwen_base_url", ""))
    api_key = str(getattr(cfg, "embedding_api_key", "") or getattr(cfg, "dashscope_api_key", ""))
    model = str(getattr(cfg, "embedding_model", "text-embedding-v3"))
    batch_size = int(getattr(cfg, "embedding_batch_size", 10))
    timeout_seconds = float(getattr(cfg, "llm_timeout_seconds", 60))

    has_key = is_api_key_configured(api_key)
    is_local = provider == "openai_compatible" and is_loopback_url(base_url)
    if provider in {"dashscope", "openai_compatible"} and (has_key or is_local):
        return ResilientEmbeddingService(
            OpenAICompatibleEmbeddingService(
                provider_slug=provider,
                model=model,
                base_url=base_url,
                api_key=api_key,
                batch_size=batch_size,
                timeout_seconds=timeout_seconds,
            )
        )
    return ResilientEmbeddingService(HashingEmbeddingService())


embedding_service = build_embedding_service()
