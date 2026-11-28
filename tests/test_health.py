from fastapi.testclient import TestClient

from backend.main import app


def test_health_check() -> None:
    """Verify GET /health returns status ok."""
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
