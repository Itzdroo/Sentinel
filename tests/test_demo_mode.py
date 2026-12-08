from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def demo_client(monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLIC_DEMO", "true")
    monkeypatch.setenv("PERSISTENCE_PATH", str(tmp_path / "demo.sqlite3"))
    return TestClient(create_app())


@pytest.fixture()
def normal_client(monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLIC_DEMO", "false")
    monkeypatch.setenv("PERSISTENCE_PATH", str(tmp_path / "normal.sqlite3"))
    return TestClient(create_app())


def test_demo_status_reports_mode(demo_client, normal_client):
    assert demo_client.get("/api/demo-status").json() == {"public_demo": True}
    assert normal_client.get("/api/demo-status").json() == {"public_demo": False}


def test_stateful_endpoints_blocked_in_demo(demo_client):
    blocked = [
        demo_client.get("/api/cases"),
        demo_client.post("/api/cases", json={}),
        demo_client.get("/api/cases/abc123"),
        demo_client.delete("/api/cases/abc123"),
        demo_client.post("/api/complaint-report", json={}),
        demo_client.get("/api/watchlist"),
        demo_client.post("/api/watchlist", json={}),
        demo_client.delete("/api/watchlist/abc123"),
        demo_client.post("/api/watchlist/check"),
        demo_client.get("/api/watchlist/alerts"),
    ]
    for response in blocked:
        assert response.status_code == 403, response.request.url
        assert response.json()["detail"]["details"]["public_demo"] is True


def test_stateful_endpoints_open_when_not_demo(normal_client):
    # Read-only listing endpoints work without touching the chain.
    assert normal_client.get("/api/cases").status_code == 200
    assert normal_client.get("/api/watchlist").status_code == 200
    assert normal_client.get("/api/watchlist/alerts").status_code == 200


def test_docs_hidden_in_demo(demo_client, normal_client):
    assert demo_client.get("/docs").status_code == 404
    assert demo_client.get("/openapi.json").status_code == 404
    assert normal_client.get("/openapi.json").status_code == 200


def test_analyze_surface_still_up_in_demo(demo_client):
    assert demo_client.get("/api/health").status_code == 200
    assert demo_client.get("/api/chains").status_code == 200
