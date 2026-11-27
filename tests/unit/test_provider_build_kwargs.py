"""Freeze every provider ``build(...)`` call site's outbound kwargs.

The recording factory is the boundary under test: production selection and
Provider-key decryption stay real, while no gateway can reach a real LLM.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from src.models.home_entity_profile import HomeEntityProfile
from src.models.llm_provider import LLMProvider
from src.models.llm_usage import LLMUsage
from src.models.task_run import TaskRun
from src.orchestration.home_profile.use_case_vision import generate_entity_appearance_use_case
from src.orchestration.qa import service as qa_service_module
from src.orchestration.qa.schemas import QARequest
from src.orchestration.qa.service import QAService
from src.services.analysis.execute import build_provider_client
from src.services.llm_provider_tester import check_provider_connectivity
from src.tasks import _summarizer_orchestration as summarizer
from src.tasks._summarizer_orchestration import run_daily_summary_generation

PLAINTEXT_API_KEY = "todo-7-plaintext-provider-key"


class _RecordingGateway:
    supports_tool_calling: bool

    def __init__(
        self,
        *,
        completion: str = "pong",
        completion_error: Exception | None = None,
        supports_tool_calling: bool = False,
    ) -> None:
        self.completion = completion
        self.completion_error = completion_error
        self.supports_tool_calling = supports_tool_calling
        self.closed = False

    def chat_completion(self, **_kwargs: Any) -> str:
        if self.completion_error is not None:
            raise self.completion_error
        return self.completion

    def chat_completion_with_tools(
        self, **_kwargs: Any
    ) -> tuple[str | None, list[dict[str, Any]] | None]:
        return "frozen QA answer", None

    def get_last_usage(self) -> dict[str, int] | None:
        return None

    def get_last_raw_response_text(self) -> str | None:
        return None

    def probe_vision(self, *, messages: list[dict[str, Any]] | None = None) -> bool:
        del messages
        return False

    def probe_tool_calling(self, *, messages: list[dict[str, Any]] | None = None) -> bool:
        del messages
        return self.supports_tool_calling

    def close(self) -> None:
        self.closed = True


class _RecordingFactory:
    """A real factory-port test double that preserves the exact kwarg key set."""

    def __init__(
        self,
        *,
        completion: str = "pong",
        completion_error: Exception | None = None,
        on_build: Callable[[], None] | None = None,
    ) -> None:
        self.completion = completion
        self.completion_error = completion_error
        self.on_build = on_build
        self.calls: list[dict[str, Any]] = []
        self.gateways: list[_RecordingGateway] = []

    def build(self, **kwargs: Any) -> _RecordingGateway:
        self.calls.append(dict(kwargs))
        if self.on_build is not None:
            self.on_build()
        gateway = _RecordingGateway(
            completion=self.completion,
            completion_error=self.completion_error,
            supports_tool_calling=bool(kwargs.get("supports_tool_calling", False)),
        )
        self.gateways.append(gateway)
        return gateway


def _seed_provider(db: Session, *, name: str, purpose: str) -> LLMProvider:
    is_vision = purpose == "vision"
    provider = LLMProvider(
        provider_name=name,
        provider_type="vision_provider" if is_vision else "qa_provider",
        api_base_url=f"https://{name}.example/v1",
        api_key=PLAINTEXT_API_KEY,
        model_name=f"model-{name}",
        timeout_seconds=37,
        extra_config_json={"daily_token_quota": 1_000_000},
        enabled=True,
        supports_vision=is_vision,
        supports_qa=not is_vision,
        supports_tool_calling=not is_vision,
        is_default_vision=is_vision,
        is_default_qa=not is_vision,
    )
    db.add(provider)
    db.flush()
    return provider


def _exhaust_provider_quota(db: Session, provider: LLMProvider) -> None:
    provider.extra_config_json = {"daily_token_quota": 1}
    db.add(
        LLMUsage(
            provider_id=provider.id,
            provider_name_snapshot=provider.provider_name,
            usage_date=datetime.now(timezone.utc).date(),
            scene="preexisting_usage",
            prompt_tokens=1,
            completion_tokens=0,
            total_tokens=1,
        )
    )
    db.flush()


def _expected_kwargs(
    provider: LLMProvider, *, supports_tool_calling: bool | None = None
) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "api_base_url": provider.api_base_url,
        "api_key": PLAINTEXT_API_KEY,
        "model_name": provider.model_name,
        "timeout_seconds": provider.timeout_seconds,
    }
    if supports_tool_calling is not None:
        expected["supports_tool_calling"] = supports_tool_calling
    return expected


def _assert_only_decrypted_kwargs(
    factory: _RecordingFactory, provider: LLMProvider, expected: dict[str, Any]
) -> None:
    assert provider.api_key.startswith("pk:v1:")
    assert provider.api_key != PLAINTEXT_API_KEY
    assert factory.calls == [expected]
    assert factory.calls[0]["api_key"] != provider.api_key


def test_analysis_builds_vision_gateway_with_exact_decrypted_kwargs(pg_db: Session) -> None:
    provider = _seed_provider(pg_db, name="analysis", purpose="vision")
    _exhaust_provider_quota(pg_db, provider)
    factory = _RecordingFactory()

    _client, selected = build_provider_client(pg_db, llm_factory=factory)

    assert selected is provider
    _assert_only_decrypted_kwargs(factory, provider, _expected_kwargs(provider))


def test_qa_builds_tool_gateway_after_quota_check(
    pg_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _seed_provider(pg_db, name="qa", purpose="qa")
    events: list[str] = []
    real_enforce_quota = qa_service_module.enforce_token_quota

    def _record_quota(db: Session, selected: LLMProvider) -> None:
        events.append("quota")
        real_enforce_quota(db, selected)

    monkeypatch.setattr(qa_service_module, "enforce_token_quota", _record_quota)
    factory = _RecordingFactory(on_build=lambda: events.append("build"))

    result = QAService(pg_db, llm_factory=factory).answer(
        QARequest(
            question="冻结构建参数",
            now=datetime(2026, 11, 26, 8, 0, 0),
            timezone="Asia/Shanghai",
            write_query_log=False,
        )
    )

    assert result.answer_text == "frozen QA answer"
    assert events == ["quota", "build"]
    _assert_only_decrypted_kwargs(
        factory,
        provider,
        _expected_kwargs(provider, supports_tool_calling=True),
    )


def test_home_profile_builds_vision_gateway_without_tool_flag_or_quota(
    pg_db: Session, tmp_path: Path
) -> None:
    provider = _seed_provider(pg_db, name="home-profile", purpose="vision")
    _exhaust_provider_quota(pg_db, provider)
    image_path = tmp_path / "entity.jpg"
    image_path.write_bytes(b"frozen-image-bytes")
    entity = HomeEntityProfile(
        entity_type="pet",
        name="豆豆",
        role_type="cat",
        image_path=str(image_path),
        appearance_desc="",
    )
    pg_db.add(entity)
    pg_db.flush()
    factory = _RecordingFactory(completion="橘色短毛猫")

    result = generate_entity_appearance_use_case(
        db=pg_db,
        entity_id=int(entity.id),
        locale="zh-CN",
        container=SimpleNamespace(llm_factory=factory),  # type: ignore[arg-type]
        entity_image_path_resolver=lambda _entity_id: str(image_path),
        entity_response_builder=lambda row: row,  # type: ignore[arg-type,return-value]
    )

    assert result.error_code == 0
    assert factory.gateways[0].closed is True
    _assert_only_decrypted_kwargs(factory, provider, _expected_kwargs(provider))


def test_summarizer_selects_and_checks_quota_then_builds_exact_gateway(
    pg_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _seed_provider(pg_db, name="summary", purpose="qa")
    task_run = TaskRun(
        task_type="daily_summary_generation",
        status="running",
        lease_owner="todo-7-provider-freeze",
    )
    pg_db.add(task_run)
    pg_db.flush()
    events: list[str] = []
    real_enforce_quota = summarizer.enforce_token_quota

    def _record_quota(db: Session, selected: LLMProvider) -> None:
        events.append("quota")
        real_enforce_quota(db, selected)

    monkeypatch.setattr(summarizer, "enforce_token_quota", _record_quota)
    factory = _RecordingFactory(
        completion_error=RuntimeError("stop immediately after the frozen build"),
        on_build=lambda: events.append("build"),
    )

    response = run_daily_summary_generation(
        db=pg_db,
        target_date=date(2026, 11, 25),
        queue_task_id=None,
        container=SimpleNamespace(llm_factory=factory),
        task_run=task_run,
    )

    assert response == {"summary_date": "2026-11-25", "event_count": 0}
    assert events == ["quota", "build"]
    assert factory.gateways[0].closed is True
    _assert_only_decrypted_kwargs(factory, provider, _expected_kwargs(provider))


def test_provider_tester_builds_probe_gateway_with_exact_decrypted_kwargs() -> None:
    provider = LLMProvider(
        provider_name="tester",
        provider_type="vision_provider",
        api_base_url="https://tester.example/v1",
        api_key=PLAINTEXT_API_KEY,
        model_name="model-tester",
        timeout_seconds=19,
        enabled=True,
        supports_vision=True,
        supports_qa=False,
    )
    factory = _RecordingFactory()

    result = check_provider_connectivity(provider, llm_factory=factory)

    assert result.success is True
    assert factory.gateways[0].closed is True
    _assert_only_decrypted_kwargs(factory, provider, _expected_kwargs(provider))
