from app.services.settings_service import (
    get_settings,
    normalize_retrieval_channels,
    typed_settings,
)
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session


def test_normalize_retrieval_channels() -> None:
    assert normalize_retrieval_channels("lexical") == "lexical"
    assert normalize_retrieval_channels("VECTOR") == "vector"
    assert normalize_retrieval_channels("bogus") == "hybrid"
    assert normalize_retrieval_channels(None) == "hybrid"
    assert normalize_retrieval_channels("") == "hybrid"


def test_default_settings_include_hybrid_channels(db_session: Session) -> None:
    assert get_settings(db_session)["retrieval_channels"] == "hybrid"
    assert typed_settings(db_session)["retrieval_channels"] == "hybrid"


def test_patch_channels_roundtrip(client: TestClient) -> None:
    response = client.patch("/api/admin/settings", json={"retrieval_channels": "lexical"})

    assert response.status_code == 200
    assert response.json()["retrieval_channels"] == "lexical"
    assert client.get("/api/admin/settings").json()["retrieval_channels"] == "lexical"


def test_patch_invalid_channels_normalizes_to_hybrid(client: TestClient) -> None:
    response = client.patch("/api/admin/settings", json={"retrieval_channels": "bogus"})

    assert response.status_code == 200
    assert response.json()["retrieval_channels"] == "hybrid"


def test_typed_settings_normalizes_hand_edited_value(db_session: Session) -> None:
    from app.models.system_setting import SystemSetting

    db_session.add(
        SystemSetting(key="retrieval_channels", value="VECTOR", description="hand-edited")
    )
    db_session.commit()

    assert typed_settings(db_session)["retrieval_channels"] == "vector"


def test_patch_unknown_setting_key_returns_422(client: TestClient) -> None:
    response = client.patch("/api/admin/settings", json={"unknown_key": "x"})

    assert response.status_code == 422


def test_typed_settings_falls_back_to_defaults_for_corrupted_values(db_session: Session) -> None:
    from app.models.system_setting import SystemSetting

    db_session.add(SystemSetting(key="top_k", value="abc", description="corrupted"))
    db_session.add(SystemSetting(key="score_threshold", value="oops", description="corrupted"))
    db_session.add(SystemSetting(key="temperature", value="hot", description="corrupted"))
    db_session.commit()

    values = typed_settings(db_session)

    assert values["top_k"] == 5
    assert values["score_threshold"] == 0.0
    assert values["temperature"] == 0.2


def test_rerank_and_context_expand_settings_roundtrip_and_fallback(
    client: TestClient, db_session: Session
) -> None:
    from app.models.system_setting import SystemSetting

    initial = client.get("/api/admin/settings").json()
    assert initial["rerank_enabled"] is True
    assert initial["context_expand_enabled"] is True

    updated = client.patch(
        "/api/admin/settings",
        json={"rerank_enabled": False, "context_expand_enabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["rerank_enabled"] is False
    assert updated.json()["context_expand_enabled"] is False

    db_session.get(SystemSetting, "rerank_enabled").value = "not-a-bool"  # type: ignore[union-attr]
    db_session.commit()
    assert typed_settings(db_session)["rerank_enabled"] is True


def test_providers_and_health_expose_rerank_fields(client: TestClient) -> None:
    providers = client.get("/api/admin/providers")
    health = client.get("/api/health")

    assert providers.status_code == 200
    assert health.status_code == 200
    p_json = providers.json()
    h_json = health.json()
    for field in (
        "rerank_provider",
        "rerank_model",
        "rerank_available",
        "rerank_degraded",
        "rerank_notice",
        "rerank_is_local",
    ):
        assert field in p_json
    for field in ("rerank_provider", "rerank_available", "rerank_degraded"):
        assert field in h_json


def test_local_privacy_mode_blocks_remote_rerank_but_allows_loopback(
    client: TestClient, monkeypatch
) -> None:
    from app.services import rerank_service as rerank_module
    from app.services.rerank_service import ResilientRerankService

    calls: list[str] = []

    class _CountingClient:
        def score(self, query: str, passages: list[str]) -> list[tuple[int, float]]:
            calls.append(query)
            return [(idx, 0.9) for idx in range(len(passages))]

    kb = client.post("/api/kbs", json={"name": "local-privacy-kb"}).json()
    client.patch("/api/admin/settings", json={"privacy_mode": "local", "rerank_enabled": True})

    # Remote endpoint must be blocked in local mode.
    monkeypatch.setattr(
        rerank_module,
        "rerank_service",
        ResilientRerankService(
            provider="dashscope",
            model="gte-rerank-v2",
            api_key="sk-test",
            base_url="https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
            client=_CountingClient(),
        ),
    )
    assert client.post(f"/api/kbs/{kb['id']}/search", json={"query": "测试"}).status_code == 200
    assert client.post("/api/chat", json={"kb_id": kb["id"], "question": "测试"}).status_code == 200
    assert calls == []

    # Loopback endpoint is allowed in local mode (if hits exist).
    loopback = ResilientRerankService(
        provider="standard",
        model="bge-reranker",
        api_key="",
        base_url="http://127.0.0.1:9997/v1/rerank",
        client=_CountingClient(),
    )
    assert loopback.allow_for_privacy_mode("local") is True
