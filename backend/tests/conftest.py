import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.core.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.services import rerank_service as rerank_module  # noqa: E402
from app.services.rerank_service import ResilientRerankService  # noqa: E402


@pytest.fixture(autouse=True)
def _disable_live_rerank(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the test suite offline even when a real API key is configured."""
    monkeypatch.setattr(
        rerank_module,
        "rerank_service",
        ResilientRerankService(provider="none", model="none", api_key=""),
    )


@pytest.fixture
def db_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection: object, _: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    # Exercise the real startup migration path (fresh-database branch) so the
    # suite always runs against the same schema a fresh deployment gets.
    from app.core.migrations import run_migrations

    run_migrations(engine)
    testing_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = testing_session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture
def client(db_session: Session) -> TestClient:
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
