from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.pipeline import FlowAnalyzer

ADDR = "0x" + "ab" * 20


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLIC_DEMO", "true")
    monkeypatch.setenv("PERSISTENCE_PATH", str(tmp_path / "cache.sqlite3"))
    monkeypatch.setenv("ANALYTICS_DB_PATH", str(tmp_path / "analytics.sqlite3"))
    monkeypatch.setenv("ADMIN_KEY", "test-admin-key")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return TestClient(create_app())


@pytest.fixture()
def no_key_client(monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLIC_DEMO", "false")
    monkeypatch.setenv("PERSISTENCE_PATH", str(tmp_path / "cache.sqlite3"))
    monkeypatch.setenv("ANALYTICS_DB_PATH", str(tmp_path / "analytics.sqlite3"))
    monkeypatch.delenv("ADMIN_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return TestClient(create_app())


def test_visit_recorded_on_home_page(client):
    assert client.get("/").status_code == 200
    summary = client.get("/api/analytics/summary", headers={"X-Admin-Key": "test-admin-key"}).json()
    assert summary["visits"] == 1
    assert summary["unique_visitors"] == 1
    assert summary["backend"] == "sqlite"


def test_analysis_event_recorded(client, monkeypatch, empty_payload):
    monkeypatch.setattr(FlowAnalyzer, "analyze", lambda self, request: empty_payload)
    response = client.get("/api/analyze", params={"target": ADDR, "from_block": 0})
    assert response.status_code == 200
    summary = client.get("/api/analytics/summary", headers={"X-Admin-Key": "test-admin-key"}).json()
    assert summary["analyses"] == 1
    assert summary["unique_analysts"] == 1


def test_failed_analysis_not_recorded(client):
    response = client.get("/api/analyze", params={"target": "0x123", "from_block": 0})
    assert response.status_code == 422
    summary = client.get("/api/analytics/summary", headers={"X-Admin-Key": "test-admin-key"}).json()
    assert summary["analyses"] == 0


def test_signup_success_and_duplicate(client):
    first = client.post("/api/signup", json={"email": "Person@Example.com", "consent": True})
    assert first.status_code == 201
    assert first.json() == {"ok": True, "already_registered": False}
    second = client.post("/api/signup", json={"email": "person@example.com"})
    assert second.status_code == 201
    assert second.json()["already_registered"] is True


def test_signup_invalid_email(client):
    assert client.post("/api/signup", json={"email": "not-an-email"}).status_code == 422


def test_signup_stays_open_in_demo_mode(client):
    assert client.get("/api/cases").status_code == 403
    assert client.post("/api/signup", json={"email": "demo@example.com"}).status_code == 201


def test_signups_export_requires_admin_key(client):
    client.post("/api/signup", json={"email": "a@example.com"})
    assert client.get("/api/signups").status_code == 403
    assert client.get("/api/signups", headers={"X-Admin-Key": "wrong"}).status_code == 403
    ok = client.get("/api/signups", headers={"X-Admin-Key": "test-admin-key"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["count"] == 1
    assert body["signups"][0]["email"] == "a@example.com"
    csv_response = client.get("/api/signups?format=csv&key=test-admin-key")
    assert csv_response.status_code == 200
    assert "a@example.com" in csv_response.text


def test_admin_views_disabled_without_admin_key(no_key_client):
    assert no_key_client.get("/api/analytics/summary").status_code == 404
    assert no_key_client.get("/api/signups").status_code == 404


def test_summary_daily_breakdown(client):
    client.get("/")
    summary = client.get("/api/analytics/summary", headers={"X-Admin-Key": "test-admin-key"}).json()
    assert any(row["event_type"] == "visit" for row in summary["daily"])
