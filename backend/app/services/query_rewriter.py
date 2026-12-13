import logging
import re
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)

_ANAPHORA_RE = re.compile(
    r"(?:它们|她们|他们|它|这个|那个|这些|那些|前者|后者|上面|上述|刚才|之前|其中|两者|二者|"
    r"区别|对比|展开|举例|举个例子|继续|详细|再说说|还有呢|为什么呢|怎么理解)"
    r"|\b(?:it|its|they|them|their|this|that|these|those|former|latter|above|previous)\b",
    re.IGNORECASE,
)
_STANDALONE_WHAT_IS_RE = re.compile(
    r"^(?:什么是|请问什么是).{2,}|.{2,}是什么[？?]?$",
)
_FOLLOWUP_SHORT_RE = re.compile(r"(?:为什么|怎么|如何|原理|作用|特点|优缺点|举例|例子|呢[？?]?$)")

REWRITE_SYSTEM_PROMPT = (
    "你是检索查询改写器。根据对话历史把当前追问改写成一句独立、完整、可直接用于知识库检索的查询词。"
    "只输出改写后的查询词本身，不要解释、不要编号、不要加引号。"
)


def _latest_user_message(history: list[dict[str, str]]) -> str:
    return next(
        (
            str(message["content"]).strip()
            for message in reversed(history)
            if message.get("role") == "user" and str(message.get("content") or "").strip()
        ),
        "",
    )


def needs_context_rewrite(question: str, history: list[dict[str, str]]) -> bool:
    """Return True only when the current question relies on prior conversation context."""
    if not _latest_user_message(history):
        return False
    stripped = (question or "").strip()
    if not stripped:
        return False
    if _ANAPHORA_RE.search(stripped):
        return True
    if len(stripped) <= 12 and not _STANDALONE_WHAT_IS_RE.search(stripped):
        return stripped.endswith(("？", "?")) or bool(_FOLLOWUP_SHORT_RE.search(stripped))
    return False


def heuristic_combine(previous_user_message: str, question: str) -> str:
    """Cleanly merge previous user query and follow-up without noisy labels."""
    prev = (previous_user_message or "")[-200:].strip()
    curr = (question or "").strip()
    if not prev:
        return curr
    if not curr:
        return prev
    return f"{prev} {curr}"


def rewrite_retrieval_query(
    question: str,
    history: list[dict[str, str]],
    *,
    privacy_mode: str = "hybrid",
    llm_client: Any = None,
    model: str | None = None,
    allow_local_llm: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Rewrite a follow-up question into a standalone search query when needed."""
    if not needs_context_rewrite(question, history):
        return question, {
            "original": question,
            "effective": question,
            "rewritten": False,
            "method": "none",
        }

    previous_user = _latest_user_message(history)
    fallback_query = heuristic_combine(previous_user, question)

    llm_allowed = (privacy_mode != "local" or allow_local_llm) and bool(
        getattr(llm_client, "available", False)
    )
    if not llm_allowed:
        return fallback_query, {
            "original": question,
            "effective": fallback_query,
            "rewritten": True,
            "method": "heuristic",
        }

    recent_history = [
        {
            "role": str(message["role"]),
            "content": str(message["content"])[-300:],
        }
        for message in history[-4:]
        if message.get("role") in {"user", "assistant"} and message.get("content")
    ]
    effective_model = settings.query_rewrite_model or model
    try:
        result = llm_client.chat(
            REWRITE_SYSTEM_PROMPT,
            f"当前追问：{question}",
            history=recent_history,
            model=effective_model,
            temperature=0.0,
        )
        candidate = str(result.get("content") or "").strip().strip("\"'“”‘’")
        candidate = " ".join(candidate.splitlines()).strip()
        max_len = max(len(question) * 4, 300)
        if not candidate or len(candidate) > max_len:
            raise ValueError("Rewritten query is empty or oversized")
    except Exception as exc:
        logger.warning("Query rewrite failed; falling back to heuristic merge: %s", exc)
        return fallback_query, {
            "original": question,
            "effective": fallback_query,
            "rewritten": True,
            "method": "llm_fallback",
        }

    return candidate, {
        "original": question,
        "effective": candidate,
        "rewritten": True,
        "method": "llm",
    }
