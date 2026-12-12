from typing import Any

from app.services.query_rewriter import (
    heuristic_combine,
    needs_context_rewrite,
    rewrite_retrieval_query,
)


class _StubLLM:
    def __init__(self, content: str = "", exc: Exception | None = None, available: bool = True):
        self.available = available
        self._content = content
        self._exc = exc
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "history": history,
                "model": model,
                "temperature": temperature,
            }
        )
        if self._exc is not None:
            raise self._exc
        return {"content": self._content, "usage": None}


def test_needs_context_rewrite_skips_standalone_new_topics() -> None:
    history = [
        {"role": "user", "content": "Spark RDD 是什么？"},
        {"role": "assistant", "content": "弹性分布式数据集。"},
    ]

    assert needs_context_rewrite("Raft 的日志复制和安全性是如何保证的？", history) is False
    assert needs_context_rewrite("什么是 Paxos？", history) is False
    assert needs_context_rewrite("它有什么特点？", history) is True
    assert needs_context_rewrite("举个例子", history) is True
    assert needs_context_rewrite("为什么？", history) is True
    assert needs_context_rewrite("它有什么特点？", []) is False


def test_heuristic_combine_has_no_noisy_labels() -> None:
    combined = heuristic_combine("Spark RDD 是什么？", "它有什么特点？")
    assert "上轮问题" not in combined
    assert "当前问题" not in combined
    assert "Spark RDD 是什么" in combined
    assert "它有什么特点" in combined


def test_rewrite_retrieval_query_respects_privacy_and_falls_back_cleanly() -> None:
    history = [
        {"role": "user", "content": "Spark RDD 是什么？"},
        {"role": "assistant", "content": "RDD 是弹性分布式数据集。"},
    ]

    llm = _StubLLM("Spark RDD 特点")
    q_direct, trace_direct = rewrite_retrieval_query(
        "Raft 共识算法如何选主？", history, privacy_mode="hybrid", llm_client=llm
    )
    assert q_direct == "Raft 共识算法如何选主？"
    assert trace_direct["method"] == "none"
    assert llm.calls == []

    q_local, trace_local = rewrite_retrieval_query(
        "它有什么特点？", history, privacy_mode="local", llm_client=llm, allow_local_llm=False
    )
    assert trace_local["method"] == "heuristic"
    assert "Spark RDD" in q_local
    assert llm.calls == []

    q_loopback, trace_loopback = rewrite_retrieval_query(
        "它有什么特点？", history, privacy_mode="local", llm_client=llm, allow_local_llm=True
    )
    assert q_loopback == "Spark RDD 特点"
    assert trace_loopback["method"] == "llm"
    assert len(llm.calls) == 1

    broken = _StubLLM(exc=RuntimeError("boom"))
    q_err, trace_err = rewrite_retrieval_query(
        "它有什么特点？", history, privacy_mode="cloud", llm_client=broken
    )
    assert trace_err["method"] == "llm_fallback"
    assert "Spark RDD" in q_err

    verbose = _StubLLM("长篇大论 " * 100)
    q_long, trace_long = rewrite_retrieval_query(
        "它有什么特点？", history, privacy_mode="cloud", llm_client=verbose
    )
    assert trace_long["method"] == "llm_fallback"
    assert len(q_long) < 100
