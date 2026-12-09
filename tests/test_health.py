from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_health_ok():
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.parametrize("failed", [None, "redis", "storage", "db"])
def test_readiness(monkeypatch, failed):
    async def ping(*_):
        if failed == "redis":
            raise ConnectionError

    def head_bucket(**_):
        if failed == "storage":
            raise ConnectionError

    async def fetchval(_):
        if failed == "db":
            raise ConnectionError
        return 1

    monkeypatch.setattr("app.main.get_redis", lambda: SimpleNamespace(ping=ping))
    monkeypatch.setattr("app.main.get_storage_client", lambda: SimpleNamespace(head_bucket=head_bucket))
    monkeypatch.setattr(app.state, "db_pool", SimpleNamespace(fetchval=fetchval), raising=False)
    response = TestClient(app).get("/ready")
    assert response.status_code == (503 if failed else 200)
    assert response.json()["status"] == ("degraded" if failed else "ok")
    if failed:
        assert response.json()[failed] == "unreachable"
