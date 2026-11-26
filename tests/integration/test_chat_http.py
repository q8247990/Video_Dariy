"""Chat HTTP contract tests: ask happy path, provider errors, history shape.

The QA pipeline is driven through a scripted in-memory LLM gateway
(:class:`FakeLLMGatewayFactory` from ``bootstrap_fakes``), so no test
ever reaches a real provider endpoint.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

import src.api.deps as api_deps
from src.api.error_status import ResponseStatusMiddleware
from src.api.v1.endpoints import chat
from src.core.provider_key_crypto import encrypt_provider_api_key
from src.models.chat_query_log import ChatQueryLog
from src.models.llm_provider import LLMProvider
from src.orchestration.bootstrap_fakes import FakeLLMGateway, FakeLLMGatewayFactory


class _ScriptedToolCallGateway(FakeLLMGateway):
    """Returns scripted ``(content, tool_calls)`` payloads in order."""

    def __init__(
        self,
        payloads: list[tuple[str | None, list[dict[str, Any]] | None]],
        *,
        model_name: str = "fake-model",
        supports_tool_calling: bool = False,
    ) -> None:
        super().__init__(model_name=model_name, supports_tool_calling=supports_tool_calling)
        self._payloads = list(payloads)

    def chat_completion_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> tuple[str | None, list[dict[str, Any]] | None]:
        self.tool_calls.append({"messages": messages, "tools": tools})
        if self._payloads:
            return self._payloads.pop(0)
        return (None, None)


class _ScriptedFactory(FakeLLMGatewayFactory):
    """Factory whose every gateway replays the scripted tool-call payloads."""

    def __init__(
        self,
        payloads: list[tuple[str | None, list[dict[str, Any]] | None]],
        *,
        supports_tool_calling: bool = True,
    ) -> None:
        super().__init__(supports_tool_calling=supports_tool_calling)
        self._payloads = list(payloads)

    def build(self, **kwargs: Any) -> FakeLLMGateway:
        gateway = _ScriptedToolCallGateway(
            self._payloads,
            model_name=str(kwargs.get("model_name", "fake-model")),
            supports_tool_calling=bool(kwargs.get("supports_tool_calling", False))
            or self.supports_tool_calling,
        )
        self.gateways.append(gateway)
        self.build_calls.append(kwargs)
        return gateway


def _seed_qa_provider(db: Session) -> LLMProvider:
    provider = LLMProvider(
        provider_name="qa-fake",
        provider_type="qa_provider",
        api_base_url="https://example.com/v1",
        api_key=encrypt_provider_api_key("dummy-key"),
        model_name="fake-model",
        timeout_seconds=30,
        retry_count=1,
        enabled=True,
        supports_vision=False,
        supports_qa=True,
        supports_tool_calling=True,
        is_default_qa=True,
    )
    db.add(provider)
    db.flush()
    return provider


def _make_client(make_http_client, factory: FakeLLMGatewayFactory):
    container = _ContainerDouble(factory)
    return make_http_client(
        [(chat.router, "/api/v1/chat")],
        middleware=[ResponseStatusMiddleware],
        extra_overrides={api_deps.get_container_dep: lambda: container},
    )


class _ContainerDouble:
    """Minimal container double: the chat endpoint only reads ``llm_factory``."""

    def __init__(self, llm_factory: FakeLLMGatewayFactory) -> None:
        self.llm_factory = llm_factory


def test_ask_happy_path_returns_answer(pg_db: Session, make_http_client) -> None:
    _seed_qa_provider(pg_db)
    factory = _ScriptedFactory([("家里一切正常。", None)])

    with _make_client(make_http_client, factory) as client:
        response = client.post("/api/v1/chat/ask", json={"question": "昨天发生了什么？"})

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["question"] == "昨天发生了什么？"
    assert body["data"]["answer_text"] == "家里一切正常。"
    # The scripted gateway was actually driven through the container dep.
    assert factory.gateways, "QA pipeline should have built a gateway via the container"

    log = pg_db.query(ChatQueryLog).one()
    assert log.user_question == "昨天发生了什么？"
    assert log.answer_text == "家里一切正常。"


def test_ask_without_qa_provider_returns_business_code_5000(
    pg_db: Session, make_http_client
) -> None:
    # No provider seeded: QAService raises QAProviderNotConfiguredError.
    factory = _ScriptedFactory([])

    with _make_client(make_http_client, factory) as client:
        response = client.post("/api/v1/chat/ask", json={"question": "昨天发生了什么？"})

    assert response.status_code == 500
    assert response.json()["code"] == 5000


def test_ask_rejects_missing_question_with_422(pg_db: Session, make_http_client) -> None:
    factory = _ScriptedFactory([])

    with _make_client(make_http_client, factory) as client:
        response = client.post("/api/v1/chat/ask", json={})

    assert response.status_code == 422


def test_ask_rejects_empty_question_with_business_code_4000(
    pg_db: Session, make_http_client
) -> None:
    factory = _ScriptedFactory([])

    with _make_client(make_http_client, factory) as client:
        response = client.post("/api/v1/chat/ask", json={"question": "   "})

    assert response.status_code == 400
    assert response.json()["code"] == 4000


def test_chat_history_returns_paginated_log_shape(pg_db: Session, make_http_client) -> None:
    provider = _seed_qa_provider(pg_db)
    pg_db.add_all(
        [
            ChatQueryLog(
                user_question="早上有人来吗？",
                parsed_condition_json={"scene": "qa"},
                answer_text="没有访客。",
                referenced_event_ids_json=[],
                provider_id=provider.id,
                provider_name_snapshot=provider.provider_name,
                created_at=datetime(2026, 3, 24, 8, 0, 0, tzinfo=timezone.utc),
            ),
            ChatQueryLog(
                user_question="晚上发生了什么？",
                parsed_condition_json={"scene": "qa"},
                answer_text="一切平稳。",
                referenced_event_ids_json=[1, 2],
                provider_id=provider.id,
                provider_name_snapshot=provider.provider_name,
                created_at=datetime(2026, 3, 25, 9, 0, 0, tzinfo=timezone.utc),
            ),
        ]
    )
    pg_db.flush()

    factory = _ScriptedFactory([])
    with _make_client(make_http_client, factory) as client:
        response = client.get("/api/v1/chat/history")

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    items = body["data"]["list"]
    assert len(items) == 2
    # Newest first (ordered by created_at desc).
    assert items[0]["user_question"] == "晚上发生了什么？"
    assert items[1]["user_question"] == "早上有人来吗？"
    for item in items:
        assert {"id", "user_question", "answer_text", "created_at", "provider_id"} <= set(item)
    assert body["data"]["pagination"]["total"] == 2
    assert body["data"]["pagination"]["page"] == 1
