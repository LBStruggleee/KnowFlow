import logging
from typing import Any

from app.core.config import is_api_key_configured, is_loopback_url, settings
from fastapi import HTTPException, status
from openai import APIConnectionError, APIStatusError, OpenAI
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionUserMessageParam,
)

logger = logging.getLogger(__name__)


class QwenLLMService:
    def __init__(self) -> None:
        self.model = settings.qwen_model
        self.base_url = settings.qwen_base_url
        self.api_key = settings.dashscope_api_key
        self.client: OpenAI | None = None
        if is_api_key_configured(self.api_key):
            self.client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=settings.llm_timeout_seconds,
            )

    @property
    def is_local_endpoint(self) -> bool:
        return is_loopback_url(self.base_url)

    @property
    def available(self) -> bool:
        return self.client is not None and (
            is_api_key_configured(self.api_key) or self.is_local_endpoint
        )

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        if not self.available:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="DASHSCOPE_API_KEY is not configured. Please set it in backend/.env.",
            )

        # available() above guarantees a configured client; the assert narrows
        # the Optional for the type checker without a runtime branch.
        assert self.client is not None
        try:
            safe_history = [
                ChatCompletionUserMessageParam(role="user", content=message["content"])
                if message["role"] == "user"
                else ChatCompletionAssistantMessageParam(
                    role="assistant", content=message["content"]
                )
                for message in (history or [])
                if message.get("role") in {"user", "assistant"} and message.get("content")
            ]
            response = self.client.chat.completions.create(
                model=model or self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    *safe_history,
                    {"role": "user", "content": user_prompt},
                ],
                temperature=temperature,
            )
        except APIStatusError as exc:
            logger.exception("Qwen API returned status %s", exc.status_code)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Qwen API error: {exc.status_code}",
            ) from exc
        except APIConnectionError as exc:
            logger.exception("Could not connect to Qwen API")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not connect to Qwen API.",
            ) from exc

        usage = response.usage.model_dump() if response.usage else None
        return {
            "content": response.choices[0].message.content or "",
            "usage": usage,
        }


llm_service = QwenLLMService()
