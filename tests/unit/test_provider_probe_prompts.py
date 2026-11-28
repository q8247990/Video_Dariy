"""Provider-probe prompt ownership and backwards-compatible client contracts."""

from types import SimpleNamespace
from typing import Any

import pytest

from src.core.provider_key_crypto import encrypt_provider_api_key
from src.infrastructure.llm.openai_gateway import OpenAICompatGateway
from src.providers.openai_client import OpenAIClient
from src.services import llm_provider_tester as tester_module
from src.services.llm_provider_tester import check_provider_connectivity
from src.services.prompt_builder.v2.provider_probe import build_connectivity_probe_messages

_LEGACY_CONNECTIVITY_MESSAGES = [
    {"role": "system", "content": "You are a connectivity test assistant."},
    {"role": "user", "content": "Reply with 'pong'."},
]
_LEGACY_TOOL_MESSAGES = [
    {"role": "system", "content": "You are a helpful assistant. Use tools when needed."},
    {"role": "user", "content": "What time is it now?"},
]
_LEGACY_VISION_MESSAGES = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "Describe this image in one word."},
            {
                "type": "image_url",
                "image_url": {
                    "url": (
                        "data:image/png;base64,"
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
                        "nGP4z8BQDwAEgAF/pooBPQAAAABJRU5ErkJggg=="
                    )
                },
            },
        ],
    }
]


def _make_client() -> OpenAIClient:
    return OpenAIClient(
        api_base_url="http://example.invalid/v1",
        api_key="test-key",
        model_name="test-model",
    )


def test_connectivity_probe_builder_uses_legacy_messages() -> None:
    assert build_connectivity_probe_messages() == _LEGACY_CONNECTIVITY_MESSAGES


def test_gateway_tool_probe_no_args_uses_legacy_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Todo 58：providers 不再反向 import services，无参兜底归属网关层（ADR 0018 §4）。"""

    client = _make_client()
    captured: dict[str, Any] = {}

    def fake_chat_completion_with_tools(**kwargs: Any) -> tuple[None, list[dict[str, Any]]]:
        captured.update(kwargs)
        return None, [{"id": "tool-call"}]

    monkeypatch.setattr(client, "chat_completion_with_tools", fake_chat_completion_with_tools)
    gateway = OpenAICompatGateway(client)
    try:
        result = gateway.probe_tool_calling()
    finally:
        client.close()

    assert result is True
    assert captured["messages"] == _LEGACY_TOOL_MESSAGES


def test_gateway_vision_probe_no_args_uses_legacy_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Todo 58：无参 vision 探测在网关层兜底，消息文案单源仍是 prompt_builder。"""

    client = _make_client()
    captured: dict[str, Any] = {}

    def fake_chat_completion(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "white"

    monkeypatch.setattr(client, "chat_completion", fake_chat_completion)
    gateway = OpenAICompatGateway(client)
    try:
        result = gateway.probe_vision()
    finally:
        client.close()

    assert result is True
    assert captured["messages"] == _LEGACY_VISION_MESSAGES


def test_provider_tester_passes_builder_messages_through_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connectivity_messages = [{"role": "user", "content": "custom connectivity probe"}]
    vision_messages = [{"role": "user", "content": "custom vision probe"}]
    tool_messages = [{"role": "user", "content": "custom tool probe"}]
    monkeypatch.setattr(
        tester_module,
        "build_connectivity_probe_messages",
        lambda: connectivity_messages,
    )
    monkeypatch.setattr(tester_module, "build_vision_probe_messages", lambda: vision_messages)
    monkeypatch.setattr(
        tester_module,
        "build_tool_calling_probe_messages",
        lambda: tool_messages,
    )

    client = _make_client()
    chat_messages: list[list[dict[str, Any]]] = []
    tool_call_messages: list[list[dict[str, Any]]] = []

    def fake_chat_completion(**kwargs: Any) -> str:
        chat_messages.append(kwargs["messages"])
        return "pong"

    def fake_chat_completion_with_tools(**kwargs: Any) -> tuple[None, list[dict[str, Any]]]:
        tool_call_messages.append(kwargs["messages"])
        return None, [{"id": "tool-call"}]

    monkeypatch.setattr(client, "chat_completion", fake_chat_completion)
    monkeypatch.setattr(client, "chat_completion_with_tools", fake_chat_completion_with_tools)
    gateway = OpenAICompatGateway(client)
    factory = SimpleNamespace(build=lambda **_kwargs: gateway)
    provider = SimpleNamespace(
        api_base_url="http://example.invalid/v1",
        api_key=encrypt_provider_api_key("test-key"),
        model_name="test-model",
        timeout_seconds=30,
    )

    result = check_provider_connectivity(provider, llm_factory=factory)

    assert result.success is True
    assert result.supports_vision is True
    assert result.supports_tool_calling is True
    assert chat_messages == [connectivity_messages, vision_messages]
    assert tool_call_messages == [tool_messages]
