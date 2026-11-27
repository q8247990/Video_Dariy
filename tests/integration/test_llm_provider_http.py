"""LLM provider HTTP contract tests: CRUD, test-connection, default flags, key masking.

Connectivity probes are driven through the in-memory
:class:`FakeLLMGatewayFactory`, so no test reaches a real provider.
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

import src.api.deps as api_deps
from src.api.error_status import ResponseStatusMiddleware
from src.api.v1.endpoints import llm_providers
from src.core.provider_key_crypto import encrypt_provider_api_key
from src.models.llm_provider import LLMProvider
from tests.fakes.bootstrap_fakes import FakeLLMGatewayFactory


@pytest.fixture
def client(pg_db: Session, make_http_client):
    container = _ContainerDouble(FakeLLMGatewayFactory(supports_tool_calling=True))
    with make_http_client(
        [(llm_providers.router, "/api/v1/providers")],
        middleware=[ResponseStatusMiddleware],
        extra_overrides={api_deps.get_container_dep: lambda: container},
    ) as test_client:
        yield test_client


class _ContainerDouble:
    """Minimal container double: endpoints only read ``llm_factory``."""

    def __init__(self, llm_factory: FakeLLMGatewayFactory) -> None:
        self.llm_factory = llm_factory


def _seed_provider(
    *,
    name: str,
    supports_vision: bool = False,
    supports_qa: bool = True,
    supports_tool_calling: bool = True,
    is_default_vision: bool = False,
    is_default_qa: bool = False,
    encrypted_key: bool = True,
) -> LLMProvider:
    return LLMProvider(
        provider_name=name,
        provider_type="vision_provider" if supports_vision and not supports_qa else "qa_provider",
        api_base_url="https://example.com/v1",
        api_key=encrypt_provider_api_key("dummy-key") if encrypted_key else "",
        model_name="fake-model",
        timeout_seconds=30,
        retry_count=1,
        enabled=True,
        supports_vision=supports_vision,
        supports_qa=supports_qa,
        supports_tool_calling=supports_tool_calling,
        is_default_vision=is_default_vision,
        is_default_qa=is_default_qa,
    )


def test_list_providers_exposes_default_flags_and_masked_api_key(client, pg_db: Session) -> None:
    pg_db.add_all(
        [
            _seed_provider(name="qa-default", is_default_qa=True),
            _seed_provider(
                name="vision-default",
                supports_vision=True,
                supports_qa=False,
                supports_tool_calling=False,
                is_default_vision=True,
            ),
        ]
    )
    pg_db.flush()

    response = client.get("/api/v1/providers")

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    items = {item["provider_name"]: item for item in body["data"]["list"]}
    assert set(items) == {"qa-default", "vision-default"}

    assert items["qa-default"]["is_default_qa"] is True
    assert items["qa-default"]["is_default_vision"] is False
    assert items["vision-default"]["is_default_vision"] is True
    assert items["vision-default"]["is_default_qa"] is False
    # API keys never serialise back in plaintext or ciphertext form.
    assert items["qa-default"]["api_key"] == "configured****"
    assert items["vision-default"]["api_key"] == "configured****"
    assert body["data"]["pagination"]["total"] == 2


def test_create_provider_round_trip(client, pg_db: Session) -> None:
    response = client.post(
        "/api/v1/providers",
        json={
            "provider_name": "new-qa",
            "api_base_url": "https://example.com/v1",
            "api_key": "sk-plain-secret",
            "model_name": "fake-model",
            "timeout_seconds": 30,
            "retry_count": 1,
            "enabled": True,
            "supports_vision": False,
            "supports_qa": True,
            "supports_tool_calling": True,
            "is_default_qa": True,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["id"] > 0
    assert body["data"]["api_key"] == "configured****"
    assert body["data"]["is_default_qa"] is True

    stored = pg_db.query(LLMProvider).filter(LLMProvider.provider_name == "new-qa").one()
    assert stored.api_key != "sk-plain-secret"
    assert stored.is_default_qa is True


def test_create_provider_rejects_qa_without_tool_calling(client, pg_db: Session) -> None:
    response = client.post(
        "/api/v1/providers",
        json={
            "provider_name": "qa-no-tools",
            "api_base_url": "https://example.com/v1",
            "api_key": "sk-plain-secret",
            "model_name": "fake-model",
            "timeout_seconds": 30,
            "retry_count": 1,
            "enabled": True,
            "supports_vision": False,
            "supports_qa": True,
            "supports_tool_calling": False,
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == 4001
    assert pg_db.query(LLMProvider).count() == 0


def test_update_provider_renames(client, pg_db: Session) -> None:
    provider = _seed_provider(name="before-rename")
    pg_db.add(provider)
    pg_db.flush()

    response = client.put(
        f"/api/v1/providers/{provider.id}",
        json={
            "provider_name": "after-rename",
            "api_base_url": "https://example.com/v1",
            "model_name": "fake-model",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["provider_name"] == "after-rename"
    assert pg_db.get(LLMProvider, provider.id).provider_name == "after-rename"


def test_update_provider_default_enables_provider_and_resets_sibling(
    client, pg_db: Session
) -> None:
    previous_default = _seed_provider(
        name="previous-vision-default",
        supports_vision=True,
        supports_qa=False,
        supports_tool_calling=False,
        is_default_vision=True,
    )
    next_default = _seed_provider(
        name="next-vision-default",
        supports_vision=True,
        supports_qa=False,
        supports_tool_calling=False,
    )
    next_default.enabled = False
    pg_db.add_all([previous_default, next_default])
    pg_db.flush()

    response = client.put(
        f"/api/v1/providers/{next_default.id}",
        json={"is_default_vision": True},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["provider_name"] == "next-vision-default"
    assert body["data"]["supports_vision"] is True
    assert body["data"]["enabled"] is True
    assert body["data"]["is_default_vision"] is True

    list_response = client.get("/api/v1/providers")
    assert list_response.status_code == 200
    items = {item["provider_name"]: item for item in list_response.json()["data"]["list"]}
    assert items["previous-vision-default"]["is_default_vision"] is False
    assert items["next-vision-default"]["is_default_vision"] is True

    pg_db.expire_all()
    stored = pg_db.query(LLMProvider).order_by(LLMProvider.id).all()
    assert [provider.is_default_vision for provider in stored] == [False, True]


def test_update_provider_rejects_default_for_unsupported_capability(client, pg_db: Session) -> None:
    provider = _seed_provider(name="qa-only")
    pg_db.add(provider)
    pg_db.flush()

    response = client.put(
        f"/api/v1/providers/{provider.id}",
        json={"is_default_vision": True},
    )

    assert response.status_code == 409
    assert response.json()["code"] == 4004
    pg_db.refresh(provider)
    assert provider.supports_vision is False
    assert provider.is_default_vision is False


def test_set_default_routes_return_404(client) -> None:
    for capability in ("vision", "qa"):
        response = client.post(f"/api/v1/providers/1/set-default-{capability}")
        assert response.status_code == 404


def test_update_unknown_provider_returns_404_business_code(client) -> None:
    response = client.put(
        "/api/v1/providers/999999",
        json={
            "provider_name": "ghost",
            "api_base_url": "https://example.com/v1",
            "model_name": "fake-model",
        },
    )

    assert response.status_code == 404
    assert response.json()["code"] == 4002


def test_delete_unknown_provider_is_idempotent_success(client) -> None:
    response = client.delete("/api/v1/providers/999999")

    assert response.status_code == 200
    assert response.json()["code"] == 0


def test_delete_default_provider_returns_403_business_code(client, pg_db: Session) -> None:
    provider = _seed_provider(name="default-qa", is_default_qa=True)
    pg_db.add(provider)
    pg_db.flush()

    response = client.delete(f"/api/v1/providers/{provider.id}")

    # 4003 has no HTTP mapping in ResponseStatusMiddleware, so the envelope
    # stays HTTP 200 while carrying the business code.
    assert response.status_code == 200
    assert response.json()["code"] == 4003
    assert pg_db.query(LLMProvider).filter(LLMProvider.id == provider.id).first() is not None


def test_test_connection_reports_success_and_capabilities(client, pg_db: Session) -> None:
    provider = _seed_provider(name="probe-target")
    pg_db.add(provider)
    pg_db.flush()

    response = client.post(f"/api/v1/providers/{provider.id}/test")

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    payload = body["data"]
    assert payload["success"] is True
    assert payload["last_test_status"] == "success"
    # FakeLLMGateway probes: vision False, tool calling True (factory flag).
    assert payload["supports_vision"] is False
    assert payload["supports_tool_calling"] is True

    stored = pg_db.query(LLMProvider).filter(LLMProvider.id == provider.id).one()
    assert stored.last_test_status == "success"


def test_test_connection_unknown_provider_returns_404_business_code(client) -> None:
    response = client.post("/api/v1/providers/999999/test")

    assert response.status_code == 404
    assert response.json()["code"] == 4002
