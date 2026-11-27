"""Per-purpose contracts for the single provider runtime."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy.orm import Session

from src.models.llm_provider import LLMProvider
from src.models.llm_usage import LLMUsage
from src.orchestration.qa import errors as legacy_qa_errors
from src.services import provider_runtime
from src.services.provider_runtime import (
    PURPOSE_SPECS,
    ProviderPurpose,
    QAProviderNotConfiguredError,
    open_runtime,
)

PLAINTEXT_API_KEY = "provider-runtime-plaintext-key"


class _RecordingGateway:
    def __init__(self, *, supports_tool_calling: bool) -> None:
        self.supports_tool_calling = supports_tool_calling
        self.calls: list[str] = []

    def chat_completion(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("chat_completion")
        return "unexpected LLM call"

    def chat_completion_with_tools(
        self, *_args: Any, **_kwargs: Any
    ) -> tuple[str, list[dict[str, Any]]]:
        self.calls.append("chat_completion_with_tools")
        return "unexpected LLM call", []

    def get_last_usage(self) -> dict[str, int] | None:
        self.calls.append("get_last_usage")
        return None

    def get_last_raw_response_text(self) -> str | None:
        self.calls.append("get_last_raw_response_text")
        return None

    def probe_vision(self, *_args: Any, **_kwargs: Any) -> bool:
        self.calls.append("probe_vision")
        return False

    def probe_tool_calling(self, *_args: Any, **_kwargs: Any) -> bool:
        self.calls.append("probe_tool_calling")
        return False

    def close(self) -> None:
        self.calls.append("close")


class _RecordingFactory:
    def __init__(self, *, on_build: Callable[[], None] | None = None) -> None:
        self.on_build = on_build
        self.calls: list[dict[str, Any]] = []
        self.gateways: list[_RecordingGateway] = []

    def build(self, **kwargs: Any) -> _RecordingGateway:
        self.calls.append(dict(kwargs))
        if self.on_build is not None:
            self.on_build()
        gateway = _RecordingGateway(
            supports_tool_calling=bool(kwargs.get("supports_tool_calling", False))
        )
        self.gateways.append(gateway)
        return gateway


def _seed_provider(
    db: Session,
    purpose: ProviderPurpose,
    *,
    supports_tool_calling: bool = True,
) -> LLMProvider:
    is_vision = purpose in {ProviderPurpose.VISION, ProviderPurpose.PROBE}
    provider = LLMProvider(
        provider_name=f"{purpose.value}-runtime",
        provider_type="vision_provider" if is_vision else "qa_provider",
        api_base_url=f"https://{purpose.value}.example/v1",
        api_key=PLAINTEXT_API_KEY,
        model_name=f"model-{purpose.value}",
        timeout_seconds=37,
        extra_config_json={"daily_token_quota": 1_000_000},
        enabled=True,
        supports_vision=is_vision,
        supports_qa=not is_vision,
        supports_tool_calling=supports_tool_calling if not is_vision else False,
        is_default_vision=is_vision,
        is_default_qa=not is_vision,
    )
    db.add(provider)
    db.flush()
    return provider


def _expected_kwargs(provider: LLMProvider, purpose: ProviderPurpose) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "api_base_url": provider.api_base_url,
        "api_key": PLAINTEXT_API_KEY,
        "model_name": provider.model_name,
        "timeout_seconds": provider.timeout_seconds,
    }
    if purpose is ProviderPurpose.QA:
        expected["supports_tool_calling"] = True
    return expected


def test_purpose_matrix_makes_provider_contract_differences_explicit() -> None:
    actual = {
        purpose: (
            spec.provider_type,
            spec.lookup is not None,
            spec.requires_tool_calling,
            spec.checks_quota,
            spec.passes_tool_calling_to_factory,
        )
        for purpose, spec in PURPOSE_SPECS.items()
    }

    assert actual == {
        ProviderPurpose.VISION: ("vision_provider", True, False, False, False),
        ProviderPurpose.QA: ("qa_provider", True, True, True, True),
        ProviderPurpose.SUMMARY: ("qa_provider", True, False, False, False),
        ProviderPurpose.PROBE: (None, False, False, False, False),
    }


@pytest.mark.parametrize(
    ("purpose", "expected_quota_calls"),
    [
        (ProviderPurpose.VISION, 0),
        (ProviderPurpose.QA, 1),
        (ProviderPurpose.SUMMARY, 0),
        (ProviderPurpose.PROBE, 0),
    ],
)
def test_open_runtime_preserves_selection_kwargs_quota_and_no_llm_call(
    pg_db: Session,
    monkeypatch: pytest.MonkeyPatch,
    purpose: ProviderPurpose,
    expected_quota_calls: int,
) -> None:
    provider = _seed_provider(pg_db, purpose)
    events: list[str] = []

    def _record_quota(db: Session, selected: LLMProvider) -> None:
        assert db is pg_db
        assert selected is provider
        events.append("quota")

    monkeypatch.setattr(provider_runtime, "enforce_token_quota", _record_quota)
    factory = _RecordingFactory(on_build=lambda: events.append("build"))

    gateway, selected = open_runtime(
        pg_db,
        purpose,
        llm_factory=factory,
        provider=provider if purpose is ProviderPurpose.PROBE else None,
    )

    assert selected is provider
    assert gateway is factory.gateways[0]
    assert gateway.calls == []
    assert provider.api_key.startswith("pk:v1:")
    assert provider.api_key != PLAINTEXT_API_KEY
    assert factory.calls == [_expected_kwargs(provider, purpose)]
    assert events.count("quota") == expected_quota_calls
    assert events == (["quota", "build"] if expected_quota_calls else ["build"])


@pytest.mark.parametrize(
    ("purpose", "error_type", "expected_message"),
    [
        (
            ProviderPurpose.VISION,
            ValueError,
            "No enabled vision_provider found",
        ),
        (
            ProviderPurpose.QA,
            QAProviderNotConfiguredError,
            "No QA provider configured",
        ),
        (
            ProviderPurpose.SUMMARY,
            ValueError,
            "No enabled qa_provider found",
        ),
        (
            ProviderPurpose.PROBE,
            ValueError,
            "probe provider must be supplied by the caller",
        ),
    ],
)
def test_open_runtime_rejects_missing_provider_before_quota_or_build(
    pg_db: Session,
    monkeypatch: pytest.MonkeyPatch,
    purpose: ProviderPurpose,
    error_type: type[Exception],
    expected_message: str,
) -> None:
    quota_calls: list[LLMProvider] = []
    monkeypatch.setattr(
        provider_runtime,
        "enforce_token_quota",
        lambda _db, provider: quota_calls.append(provider),
    )
    factory = _RecordingFactory()

    with pytest.raises(error_type) as caught:
        open_runtime(pg_db, purpose, llm_factory=factory)

    assert str(caught.value) == expected_message
    assert quota_calls == []
    assert factory.calls == []


def test_qa_rejects_missing_tool_calling_before_quota_or_build(
    pg_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _seed_provider(
        pg_db,
        ProviderPurpose.QA,
        supports_tool_calling=False,
    )
    events: list[str] = []
    monkeypatch.setattr(
        provider_runtime,
        "enforce_token_quota",
        lambda _db, _provider: events.append("quota"),
    )
    factory = _RecordingFactory(on_build=lambda: events.append("build"))

    with pytest.raises(QAProviderNotConfiguredError) as caught:
        open_runtime(pg_db, ProviderPurpose.QA, llm_factory=factory)

    assert str(caught.value) == "QA provider does not support tool calling"
    assert events == []
    assert factory.calls == []
    assert provider.api_key.startswith("pk:v1:")


def test_qa_real_quota_failure_happens_once_and_never_builds(
    pg_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _seed_provider(pg_db, ProviderPurpose.QA)
    provider.extra_config_json = {"daily_token_quota": 1}
    pg_db.add(
        LLMUsage(
            provider_id=provider.id,
            provider_name_snapshot=provider.provider_name,
            usage_date=datetime.now(timezone.utc).date(),
            scene="provider_runtime_test",
            prompt_tokens=1,
            completion_tokens=0,
            total_tokens=1,
        )
    )
    pg_db.flush()
    events: list[str] = []
    real_enforce_quota = provider_runtime.enforce_token_quota

    def _record_quota(db: Session, selected: LLMProvider) -> None:
        events.append("quota")
        real_enforce_quota(db, selected)

    monkeypatch.setattr(provider_runtime, "enforce_token_quota", _record_quota)
    factory = _RecordingFactory(on_build=lambda: events.append("build"))

    with pytest.raises(ValueError) as caught:
        open_runtime(pg_db, ProviderPurpose.QA, llm_factory=factory)

    assert str(caught.value) == f"Provider {provider.id} daily token quota exceeded"
    assert events == ["quota"]
    assert factory.calls == []


def test_legacy_qa_error_import_is_the_same_class_object() -> None:
    assert legacy_qa_errors.QAProviderNotConfiguredError is QAProviderNotConfiguredError
    assert issubclass(QAProviderNotConfiguredError, ValueError)
