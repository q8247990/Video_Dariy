"""System config HTTP contract tests: secret masking and validation."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from src.api.error_status import ResponseStatusMiddleware
from src.api.v1.endpoints import system_config
from src.core.config import settings
from src.models.system_config import SystemConfig
from src.services.system_config_registry import set_config


@pytest.fixture
def client(pg_db: Session, make_http_client):
    with make_http_client(
        [(system_config.router, "/api/v1/system-config")],
        middleware=[ResponseStatusMiddleware],
    ) as test_client:
        yield test_client


def test_get_system_config_masks_mcp_token(client, pg_db: Session) -> None:
    set_config(pg_db, "mcp_token", "super-secret-mcp-token")
    pg_db.flush()

    response = client.get("/api/v1/system-config")

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    # The raw secret must never serialise back to a browser session.
    assert "super-secret-mcp-token" not in response.text
    assert "mcp_token" not in body["data"]
    assert body["data"]["mcp_token_set"] is True


def test_get_system_config_reports_missing_mcp_token(client) -> None:
    response = client.get("/api/v1/system-config")

    assert response.status_code == 200
    body = response.json()
    # With no DB row the token falls back to the MCP_TOKEN env value.
    assert body["data"]["mcp_token_set"] is bool(settings.MCP_TOKEN.strip())
    assert "mcp_token" not in body["data"]


def test_update_system_config_rejects_invalid_timezone(client, pg_db: Session) -> None:
    response = client.put("/api/v1/system-config", json={"home_timezone": "Mars/Olympus"})

    assert response.status_code == 400
    assert response.json()["code"] == 4000
    # The invalid value must not be persisted.
    row = pg_db.query(SystemConfig).filter(SystemConfig.config_key == "home_timezone").first()
    assert row is None or row.config_value != "Mars/Olympus"


def test_update_system_config_rejects_invalid_scan_interval(client) -> None:
    response = client.put("/api/v1/system-config", json={"scan_interval_seconds": -5})

    assert response.status_code == 400
    assert response.json()["code"] == 4000


def test_update_system_config_applies_valid_value(client) -> None:
    response = client.put("/api/v1/system-config", json={"scan_interval_seconds": 120})

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["scan_interval_seconds"] == 120
