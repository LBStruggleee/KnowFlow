import json
from types import SimpleNamespace

import httpx
import pytest
from app.services.rerank_service import (
    DashScopeRerankClient,
    RerankError,
    ResilientRerankService,
    StandardRerankClient,
    build_passage,
    build_rerank_service,
)


def _hit(chunk_id: int, score: float, content: str, section_path: str = "") -> dict:
    return {
        "chunk_id": chunk_id,
        "document_id": 1,
        "kb_id": 1,
        "chunk_index": chunk_id,
        "content": content,
        "score": score,
        "section_path": section_path,
    }


def test_build_passage_prepends_section_path() -> None:
    passage = build_passage(_hit(1, 0.5, "Raft 通过领导人选举保证一致性", "第三章 / 共识算法"))
    assert passage.startswith("第三章 / 共识算法\nRaft")


def test_dashscope_client_builds_payload_and_clamps_scores() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "output": {
                    "results": [
                        {"index": 1, "relevance_score": 1.25},
                        {"index": 0, "relevance_score": -0.1},
                    ]
                }
            },
        )

    client = DashScopeRerankClient(
        api_key="sk-real-key",
        model="gte-rerank-v2",
        base_url="https://example.test/rerank",
        transport=httpx.MockTransport(handler),
    )

    ranked = client.score("什么是 Raft", ["旧文本", "Raft 是共识算法"])

    assert captured["url"] == "https://example.test/rerank"
    assert captured["auth"] == "Bearer sk-real-key"
    assert captured["body"]["model"] == "gte-rerank-v2"
    assert captured["body"]["input"] == {
        "query": "什么是 Raft",
        "documents": ["旧文本", "Raft 是共识算法"],
    }
    assert captured["body"]["parameters"] == {"top_n": 2, "return_documents": False}
    assert ranked == [(1, 1.0), (0, 0.0)]


def test_standard_client_supports_remote_and_loopback_without_key() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "score": 0.35},
                    {"index": 1, "relevance_score": 0.88},
                ]
            },
        )

    client = StandardRerankClient(
        api_key="",
        model="BAAI/bge-reranker-v2-m3",
        base_url="http://127.0.0.1:9997/v1/rerank",
        transport=httpx.MockTransport(handler),
    )

    ranked = client.score("查询", ["文本 A", "文本 B"])

    assert captured["auth"] is None
    assert captured["body"] == {
        "model": "BAAI/bge-reranker-v2-m3",
        "query": "查询",
        "documents": ["文本 A", "文本 B"],
        "top_n": 2,
    }
    assert ranked == [(1, 0.88), (0, 0.35)]


@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (502, {"error": "bad gateway"}),
        (200, {"output": {"results": []}}),
        (200, {"output": {"results": [{"index": 99, "relevance_score": 0.5}]}}),
        (
            200,
            {
                "output": {
                    "results": [
                        {"index": 0, "relevance_score": 0.5},
                        {"index": 0, "relevance_score": 0.4},
                    ]
                }
            },
        ),
    ],
)
def test_dashscope_client_raises_rerank_error_on_bad_response(
    status_code: int, payload: dict
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=payload)

    client = DashScopeRerankClient(
        api_key="sk-real-key",
        model="gte-rerank-v2",
        base_url="https://example.test/rerank",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RerankError):
        client.score("query", ["doc"])


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _StubClient:
    def __init__(self, responses: list[list[tuple[int, float]] | Exception]) -> None:
        self._responses = list(responses)
        self.calls: int = 0

    def score(self, query: str, passages: list[str]) -> list[tuple[int, float]]:
        self.calls += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_resilient_rerank_reorders_preserves_retrieval_score_and_recovers() -> None:
    clock = _FakeClock(100.0)
    client = _StubClient([RerankError("timeout"), [(1, 0.91), (0, 0.22)]])
    service = ResilientRerankService(
        provider="dashscope",
        model="gte-rerank-v2",
        api_key="sk-real",
        base_url="https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        client=client,
        cooldown_seconds=60.0,
        clock=clock,
    )
    hits = [_hit(10, 0.8, "第一条"), _hit(20, 0.6, "第二条", "章节 A")]

    failed = service.rerank("查询", hits, enabled=True)
    assert failed.applied is False
    assert failed.outcome == "error"
    assert service.degraded is True
    assert service.available is False
    assert "降级" in service.status()["rerank_notice"]

    during_cooldown = service.rerank("查询", hits, enabled=True)
    assert during_cooldown.outcome == "cooldown"
    assert client.calls == 1

    clock.now += 61.0
    recovered = service.rerank("查询", hits, enabled=True)
    assert recovered.applied is True
    assert [h["chunk_id"] for h in recovered.hits] == [20, 10]
    assert recovered.hits[0]["score"] == pytest.approx(0.91)
    assert recovered.hits[0]["retrieval_score"] == pytest.approx(0.6)
    assert hits[0]["score"] == pytest.approx(0.8)
    assert service.degraded is False
    assert service.status()["rerank_notice"] == ""


def test_privacy_mode_allows_loopback_standard_rerank_only() -> None:
    local_svc = build_rerank_service(
        SimpleNamespace(
            rerank_provider="standard",
            rerank_model="bge-reranker-v2-m3",
            rerank_base_url="http://127.0.0.1:9997/v1/rerank",
            rerank_api_key="",
            rerank_timeout_seconds=10,
        )
    )
    remote_svc = build_rerank_service(
        SimpleNamespace(
            rerank_provider="standard",
            rerank_model="BAAI/bge-reranker-v2-m3",
            rerank_base_url="https://api.siliconflow.cn/v1/rerank",
            rerank_api_key="sk-test",
            rerank_timeout_seconds=10,
        )
    )

    assert local_svc.configured is True
    assert local_svc.is_local_endpoint is True
    assert local_svc.allow_for_privacy_mode("local") is True

    assert remote_svc.configured is True
    assert remote_svc.is_local_endpoint is False
    assert remote_svc.allow_for_privacy_mode("local") is False
    assert remote_svc.allow_for_privacy_mode("hybrid") is True


def test_resilient_rerank_short_circuits_when_disabled_or_unconfigured() -> None:
    service = ResilientRerankService(provider="dashscope", model="gte-rerank-v2", api_key="")
    hits = [_hit(1, 0.5, "文本")]

    disabled = service.rerank("q", hits, enabled=False)
    unavailable = service.rerank("q", hits, enabled=True)

    assert disabled.outcome == "disabled"
    assert unavailable.outcome == "unavailable"
    assert service.status()["rerank_provider"] == "none"
    assert service.status()["rerank_available"] is False
