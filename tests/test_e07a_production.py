import pytest

from app.core.config import validate_runtime_config
from tests import project_support as support


def test_ready_reports_ready_with_database(project_database: str, run_async) -> None:
    async def scenario() -> None:
        async with support._client() as client:
            response = await client.get("/ready")
            assert response.status_code == 200
            assert response.json() == {"status": "ready"}
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

    run_async(scenario())


def test_ready_returns_503_without_database(
    project_database: str, run_async, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.main as main_module

    def broken_factory():
        raise RuntimeError("database connection is unavailable")

    monkeypatch.setattr(main_module, "get_session_factory", broken_factory)

    async def scenario() -> None:
        async with support._client() as client:
            response = await client.get("/ready")
            assert response.status_code == 503
            assert response.json() == {"status": "unavailable"}
            assert "database connection" not in response.text

    run_async(scenario())


def test_production_startup_requires_secrets_and_allowed_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@postgres/brighttodo")
    monkeypatch.delenv("CSRF_SECRET", raising=False)
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://example.com")
    with pytest.raises(RuntimeError, match="CSRF_SECRET"):
        validate_runtime_config()

    monkeypatch.setenv("CSRF_SECRET", "s" * 32)
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    with pytest.raises(RuntimeError, match="ALLOWED_ORIGINS"):
        validate_runtime_config()

    monkeypatch.setenv("ALLOWED_ORIGINS", "https://example.com")
    validate_runtime_config()
