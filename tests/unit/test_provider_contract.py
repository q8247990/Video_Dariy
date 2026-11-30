"""End-to-end provider behaviour contracts across the five migrated call sites.

The declarative ``PURPOSE_SPECS`` table and exact factory kwargs are already
frozen elsewhere. This file deliberately exercises the public runtime and real
call-site flows instead: default selection, quota ownership/order, one build and
one logical LLM operation per unit of work, and the persisted token ledger.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from src.models.event_record import EventRecord
from src.models.home_entity_profile import HomeEntityProfile
from src.models.llm_provider import LLMProvider
from src.models.llm_usage import LLMUsage
from src.models.task_run import TaskRun
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration import container_holder
from src.orchestration.home_profile.use_case_vision import generate_entity_appearance_use_case
from src.orchestration.pipeline import analyzer as analyzer_orchestration
from src.orchestration.pipeline import summarizer as summarizer_orchestration
from src.orchestration.pipeline.summarizer import run_daily_summary_generation
from src.orchestration.qa import errors as qa_errors
from src.orchestration.qa.schemas import QARequest
from src.orchestration.qa.service import QAService
from src.services import provider_runtime
from src.services.analysis.execute import build_provider_client
from src.services.llm_provider_tester import check_provider_connectivity
from src.services.provider_runtime import (
    ProviderPurpose,
    QAProviderNotConfiguredError,
    open_runtime,
)
from src.services.video_analysis.schemas import RecognitionResultDTO, SessionSummaryDTO
from src.tasks import analyzer as analyzer_task
from tests.fakes.bootstrap_fakes import FakeAnalysisPorts
from tests.support.bootstrap import bootstrap_for_tests


class _RecordingGateway:
    """Gateway fake whose invocation list excludes usage/raw-response reads."""

    def __init__(
        self,
        *,
        completion_replies: list[str],
        tool_replies: list[tuple[str | None, list[dict[str, Any]] | None]],
        supports_tool_calling: bool,
        probe_vision_result: bool,
        probe_tool_calling_result: bool,
    ) -> None:
        self._completion_replies = list(completion_replies)
        self._tool_replies = list(tool_replies)
        self.supports_tool_calling = supports_tool_calling
        self._probe_vision_result = probe_vision_result
        self._probe_tool_calling_result = probe_tool_calling_result
        self.llm_calls: list[str] = []
        self.close_calls = 0
        self._last_raw_response_text: str | None = None

    def chat_completion(
        self, messages: list[dict[str, Any]] | None = None, **_kwargs: Any
    ) -> str | None:
        del messages
        self.llm_calls.append("chat_completion")
        response = self._completion_replies.pop(0) if self._completion_replies else "pong"
        self._last_raw_response_text = response
        return response

    def chat_completion_with_tools(
        self, messages: list[dict[str, Any]] | None = None, **_kwargs: Any
    ) -> tuple[str | None, list[dict[str, Any]] | None]:
        del messages
        self.llm_calls.append("chat_completion_with_tools")
        if self._tool_replies:
            return self._tool_replies.pop(0)
        return None, None

    def get_last_usage(self) -> dict[str, int]:
        return {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}

    def get_last_raw_response_text(self) -> str | None:
        return self._last_raw_response_text

    def probe_vision(self, *, messages: list[dict[str, Any]] | None = None) -> bool:
        del messages
        self.llm_calls.append("probe_vision")
        return self._probe_vision_result

    def probe_tool_calling(self, *, messages: list[dict[str, Any]] | None = None) -> bool:
        del messages
        self.llm_calls.append("probe_tool_calling")
        return self._probe_tool_calling_result

    def close(self) -> None:
        self.close_calls += 1


class _RecordingFactory:
    def __init__(
        self,
        *,
        completion_replies: list[str] | None = None,
        tool_replies: list[tuple[str | None, list[dict[str, Any]] | None]] | None = None,
        on_build: Callable[[], None] | None = None,
        probe_vision_result: bool = True,
        probe_tool_calling_result: bool = True,
    ) -> None:
        self._completion_replies = list(completion_replies or [])
        self._tool_replies = list(tool_replies or [])
        self._on_build = on_build
        self._probe_vision_result = probe_vision_result
        self._probe_tool_calling_result = probe_tool_calling_result
        self.build_calls: list[dict[str, Any]] = []
        self.gateways: list[_RecordingGateway] = []

    def build(self, **kwargs: Any) -> _RecordingGateway:
        self.build_calls.append(dict(kwargs))
        if self._on_build is not None:
            self._on_build()
        gateway = _RecordingGateway(
            completion_replies=self._completion_replies,
            tool_replies=self._tool_replies,
            supports_tool_calling=bool(kwargs.get("supports_tool_calling", False)),
            probe_vision_result=self._probe_vision_result,
            probe_tool_calling_result=self._probe_tool_calling_result,
        )
        self.gateways.append(gateway)
        return gateway


def _seed_provider(
    db: Session,
    *,
    role: str,
    name: str,
    is_default: bool,
    supports_tool_calling: bool = True,
) -> LLMProvider:
    is_vision = role == "vision"
    provider = LLMProvider(
        provider_name=name,
        provider_type="vision_provider" if is_vision else "qa_provider",
        api_base_url=f"https://{name}.example/v1",
        api_key="provider-contract-key",
        model_name=f"model-{name}",
        timeout_seconds=23,
        extra_config_json={"daily_token_quota": 1_000_000},
        enabled=True,
        supports_vision=is_vision,
        supports_qa=not is_vision,
        supports_tool_calling=supports_tool_calling if not is_vision else False,
        is_default_vision=is_vision and is_default,
        is_default_qa=not is_vision and is_default,
    )
    db.add(provider)
    db.flush()
    return provider


def _seed_entity_with_image(db: Session, image_path: Path) -> HomeEntityProfile:
    image_path.write_bytes(b"provider-contract-image")
    entity = HomeEntityProfile(
        entity_type="pet",
        name="契约猫",
        role_type="cat",
        image_path=str(image_path),
        appearance_desc="",
    )
    db.add(entity)
    db.flush()
    return entity


def _qa_request() -> QARequest:
    return QARequest(
        question="provider contract",
        now=datetime(2026, 11, 27, 8, 0, 0),
        timezone="Asia/Shanghai",
        write_query_log=False,
    )


class TestRuntimeSelectionAndQuota:
    @pytest.mark.parametrize(
        ("purpose", "role", "expected_quota_calls"),
        [
            (ProviderPurpose.VISION, "vision", 0),
            (ProviderPurpose.QA, "qa", 1),
            (ProviderPurpose.SUMMARY, "qa", 0),
        ],
    )
    def test_default_provider_wins_and_only_qa_checks_quota(
        self,
        pg_db: Session,
        monkeypatch: pytest.MonkeyPatch,
        purpose: ProviderPurpose,
        role: str,
        expected_quota_calls: int,
    ) -> None:
        _seed_provider(pg_db, role=role, name=f"{purpose.value}-fallback", is_default=False)
        default = _seed_provider(pg_db, role=role, name=f"{purpose.value}-default", is_default=True)
        events: list[str] = []

        def _record_quota(_db: Session, selected: LLMProvider) -> None:
            assert selected is default
            events.append("quota")

        monkeypatch.setattr(provider_runtime, "enforce_token_quota", _record_quota)
        factory = _RecordingFactory(on_build=lambda: events.append("build"))

        gateway, selected = open_runtime(pg_db, purpose, llm_factory=factory)

        assert selected is default
        assert factory.build_calls[0]["model_name"] == default.model_name
        assert len(factory.build_calls) == 1
        assert gateway.llm_calls == []
        assert events.count("quota") == expected_quota_calls
        assert events == (["quota", "build"] if expected_quota_calls else ["build"])

    def test_probe_uses_only_the_caller_supplied_provider(
        self, pg_db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        supplied = _seed_provider(pg_db, role="vision", name="probe", is_default=False)

        def _unexpected_lookup(*_args: Any, **_kwargs: Any) -> LLMProvider:
            raise AssertionError("PROBE must not perform provider lookup")

        quota_calls: list[int] = []
        monkeypatch.setattr(provider_runtime, "resolve_provider", _unexpected_lookup)
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, provider: quota_calls.append(int(provider.id)),
        )
        factory = _RecordingFactory()

        gateway, selected = open_runtime(
            pg_db,
            ProviderPurpose.PROBE,
            llm_factory=factory,
            provider=supplied,
        )

        assert selected is supplied
        assert len(factory.build_calls) == 1
        assert gateway.llm_calls == []
        assert quota_calls == []

    def test_qa_capability_failure_precedes_quota_and_build(
        self, pg_db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_provider(
            pg_db,
            role="qa",
            name="qa-without-tools",
            is_default=True,
            supports_tool_calling=False,
        )
        quota_calls: list[int] = []
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, provider: quota_calls.append(int(provider.id)),
        )
        factory = _RecordingFactory()

        with pytest.raises(QAProviderNotConfiguredError) as caught:
            QAService(pg_db, llm_factory=factory).answer(_qa_request())

        assert str(caught.value) == "QA provider does not support tool calling"
        assert quota_calls == []
        assert factory.build_calls == []


class TestCallSiteErrorShapes:
    def test_analysis_missing_provider_preserves_value_error(self, pg_db: Session) -> None:
        factory = _RecordingFactory()

        with pytest.raises(ValueError) as caught:
            build_provider_client(pg_db, llm_factory=factory)

        assert str(caught.value) == "No enabled vision_provider found"
        assert factory.build_calls == []

    def test_qa_missing_provider_preserves_relocated_error_identity(
        self, pg_db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        quota_calls: list[int] = []
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, provider: quota_calls.append(int(provider.id)),
        )
        factory = _RecordingFactory()

        with pytest.raises(QAProviderNotConfiguredError) as caught:
            QAService(pg_db, llm_factory=factory).answer(_qa_request())

        assert str(caught.value) == "No QA provider configured"
        assert qa_errors.QAProviderNotConfiguredError is QAProviderNotConfiguredError
        assert provider_runtime.QAProviderNotConfiguredError is QAProviderNotConfiguredError
        assert quota_calls == []
        assert factory.build_calls == []

    def test_summary_missing_provider_preserves_value_error(self, pg_db: Session) -> None:
        task_run = TaskRun(task_type="daily_summary_generation", status="running")
        pg_db.add(task_run)
        pg_db.flush()
        factory = _RecordingFactory()

        with pytest.raises(ValueError) as caught:
            run_daily_summary_generation(
                db=pg_db,
                target_date=date(2026, 11, 26),
                queue_task_id=None,
                container=SimpleNamespace(llm_factory=factory),
                task_run=task_run,
            )

        assert str(caught.value) == "No enabled qa_provider found"
        assert factory.build_calls == []

    def test_entity_appearance_missing_provider_returns_business_5000(
        self, pg_db: Session, tmp_path: Path
    ) -> None:
        entity = _seed_entity_with_image(pg_db, tmp_path / "missing-provider.jpg")
        factory = _RecordingFactory()

        result = generate_entity_appearance_use_case(
            db=pg_db,
            entity_id=int(entity.id),
            locale="zh-CN",
            container=SimpleNamespace(llm_factory=factory),  # type: ignore[arg-type]
            entity_image_path_resolver=lambda _entity_id: str(entity.image_path),
            entity_response_builder=lambda row: row,  # type: ignore[arg-type,return-value]
        )

        assert result.error_code == 5000
        assert factory.build_calls == []


class TestProbeCallSite:
    def test_tester_builds_once_and_keeps_the_three_legacy_probes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = LLMProvider(
            provider_name="tester-contract",
            provider_type="qa_provider",
            api_base_url="https://tester-contract.example/v1",
            api_key="provider-contract-key",
            model_name="tester-model",
            timeout_seconds=19,
            enabled=True,
            supports_vision=True,
            supports_qa=True,
            supports_tool_calling=True,
        )
        quota_calls: list[int] = []

        def _unexpected_lookup(*_args: Any, **_kwargs: Any) -> LLMProvider:
            raise AssertionError("tester must use its caller-supplied provider")

        monkeypatch.setattr(provider_runtime, "resolve_provider", _unexpected_lookup)
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, selected: quota_calls.append(int(selected.id)),
        )
        factory = _RecordingFactory()

        result = check_provider_connectivity(provider, llm_factory=factory)

        assert result.success is True
        assert len(factory.build_calls) == 1
        assert factory.gateways[0].llm_calls == [
            "chat_completion",
            "probe_vision",
            "probe_tool_calling",
        ]
        assert factory.gateways[0].close_calls == 1
        assert quota_calls == []


class TestRealCallSitesAndTokenLedger:
    def test_analysis_builds_calls_and_ledgers_exactly_once(
        self,
        pg_db_factory: Callable[[], Session],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recognition_json = RecognitionResultDTO(
            session_summary=SessionSummaryDTO(
                summary_text="provider contract analysis",
                activity_level="low",
                main_subjects=[],
            ),
            events=[],
            analysis_notes=[],
        ).model_dump_json()
        factory = _RecordingFactory(completion_replies=[recognition_json])
        container_holder.set_container_for_tests(bootstrap_for_tests(llm_factory=factory))
        container_holder.set_analysis_ports_for_tests(
            FakeAnalysisPorts(chunks=1, sub_chunks_per_chunk=1)
        )
        try:

            @contextmanager
            def _task_session() -> Iterator[Session]:
                db = pg_db_factory()
                try:
                    yield db
                finally:
                    db.close()

            monkeypatch.setattr(analyzer_orchestration, "task_db_session", _task_session)
            monkeypatch.setattr(analyzer_task, "task_db_session", _task_session)
            runtime_quota_calls: list[int] = []
            analyzer_quota_calls: list[int] = []
            monkeypatch.setattr(
                provider_runtime,
                "enforce_token_quota",
                lambda _db, provider: runtime_quota_calls.append(int(provider.id)),
            )
            real_analyzer_quota = analyzer_orchestration.enforce_token_quota

            def _record_analyzer_quota(db: Session, provider: LLMProvider) -> None:
                analyzer_quota_calls.append(int(provider.id))
                real_analyzer_quota(db, provider)

            monkeypatch.setattr(
                analyzer_orchestration, "enforce_token_quota", _record_analyzer_quota
            )

            db = pg_db_factory()
            try:
                provider = _seed_provider(
                    db, role="vision", name="analysis-contract", is_default=True
                )
                provider_id = int(provider.id)
                source = VideoSource(
                    source_name="analysis-contract",
                    camera_name="analysis-contract-camera",
                    location_name="contract",
                    source_type="local_directory",
                    config_json={"root_path": "/tmp"},
                    enabled=True,
                )
                db.add(source)
                db.flush()
                video_session = VideoSession(
                    source_id=source.id,
                    session_start_time=datetime(2026, 11, 26, 1, 0, 0, tzinfo=timezone.utc),
                    session_end_time=datetime(2026, 11, 26, 1, 1, 0, tzinfo=timezone.utc),
                    total_duration_seconds=60,
                    analysis_status="sealed",
                )
                db.add(video_session)
                db.flush()
                session_id = int(video_session.id)
                db.commit()
            finally:
                db.close()

            result = analyzer_task.analyze_session_task.run(session_id=session_id)
        finally:
            container_holder.reset_container_for_tests()
            container_holder.reset_analysis_ports_for_tests()

        assert result["events_created"] == 0
        assert len(factory.build_calls) == 1
        assert factory.gateways[0].llm_calls == ["chat_completion"]
        assert runtime_quota_calls == []
        assert analyzer_quota_calls == [provider_id]

        verify = pg_db_factory()
        try:
            usage = verify.query(LLMUsage).one()
            assert usage.provider_id == provider_id
            assert usage.scene == "video_analysis"
            assert usage.session_id == session_id
            assert usage.analysis_checkpoint_id is not None
            assert usage.total_tokens == 18
        finally:
            verify.close()

    def test_qa_builds_calls_and_ledgers_exactly_once(
        self, pg_db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = _seed_provider(pg_db, role="qa", name="qa-contract", is_default=True)
        runtime_quota_calls: list[int] = []
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, selected: runtime_quota_calls.append(int(selected.id)),
        )
        factory = _RecordingFactory(tool_replies=[("QA contract answer", None)])

        result = QAService(pg_db, llm_factory=factory).answer(_qa_request())

        assert result.answer_text == "QA contract answer"
        assert len(factory.build_calls) == 1
        assert factory.gateways[0].llm_calls == ["chat_completion_with_tools"]
        assert factory.gateways[0].close_calls == 1
        assert runtime_quota_calls == [int(provider.id)]
        usage = pg_db.query(LLMUsage).one()
        assert usage.provider_id == provider.id
        assert usage.scene == "qa_agent_loop"
        assert usage.total_tokens == 18

    def test_summary_claim_owns_quota_and_single_pass_ledgers_once(
        self, pg_db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = _seed_provider(pg_db, role="qa", name="summary-contract", is_default=True)
        target_date = date(2026, 11, 26)
        source = VideoSource(
            source_name="summary-contract",
            camera_name="summary-contract-camera",
            location_name="contract",
            source_type="local_directory",
            enabled=True,
        )
        pg_db.add(source)
        pg_db.flush()
        video_session = VideoSession(
            source_id=source.id,
            session_start_time=datetime(2026, 11, 26, 0, 0, 0, tzinfo=timezone.utc),
            session_end_time=datetime(2026, 11, 26, 23, 59, 59, tzinfo=timezone.utc),
            analysis_status="success",
        )
        pg_db.add(video_session)
        pg_db.flush()
        pg_db.add(
            EventRecord(
                source_id=source.id,
                session_id=video_session.id,
                event_start_time=datetime(2026, 11, 26, 1, 0, 0, tzinfo=timezone.utc),
                description="provider contract summary event",
                event_type="member_appear",
                title="contract event",
                summary="contract event",
                related_entities_json=[],
            )
        )
        task_run = TaskRun(task_type="daily_summary_generation", status="running")
        pg_db.add(task_run)
        pg_db.flush()

        runtime_quota_calls: list[int] = []
        summary_quota_calls: list[int] = []
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, selected: runtime_quota_calls.append(int(selected.id)),
        )
        real_summary_quota = summarizer_orchestration.enforce_token_quota

        def _record_summary_quota(db: Session, selected: LLMProvider) -> None:
            summary_quota_calls.append(int(selected.id))
            real_summary_quota(db, selected)

        monkeypatch.setattr(summarizer_orchestration, "enforce_token_quota", _record_summary_quota)
        summary_response = json.dumps(
            {
                "overall_summary": "契约日报。",
                "subject_sections": [],
                "attention_items": [],
            },
            ensure_ascii=False,
        )
        factory = _RecordingFactory(completion_replies=[summary_response])

        result = run_daily_summary_generation(
            db=pg_db,
            target_date=target_date,
            queue_task_id=None,
            container=SimpleNamespace(llm_factory=factory),
            task_run=task_run,
        )

        assert result == {"summary_date": "2026-11-26", "event_count": 1}
        assert len(factory.build_calls) == 1
        assert factory.gateways[0].llm_calls == ["chat_completion"]
        assert factory.gateways[0].close_calls == 1
        assert runtime_quota_calls == []
        assert summary_quota_calls == [int(provider.id)]
        usage = pg_db.query(LLMUsage).one()
        assert usage.provider_id == provider.id
        assert usage.scene == "daily_summary"
        assert usage.total_tokens == 18

    def test_entity_appearance_owns_lookup_and_builds_calls_once(
        self,
        pg_db: Session,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed_provider(pg_db, role="vision", name="entity-fallback", is_default=False)
        default = _seed_provider(pg_db, role="vision", name="entity-default", is_default=True)
        image_path = tmp_path / "entity-contract.jpg"
        entity = _seed_entity_with_image(pg_db, image_path)
        quota_calls: list[int] = []

        def _unexpected_runtime_stage(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("entity appearance must use the runtime for build only")

        monkeypatch.setattr(provider_runtime, "resolve_provider", _unexpected_runtime_stage)
        monkeypatch.setattr(provider_runtime, "ensure_usable", _unexpected_runtime_stage)
        monkeypatch.setattr(
            provider_runtime,
            "enforce_token_quota",
            lambda _db, selected: quota_calls.append(int(selected.id)),
        )
        factory = _RecordingFactory(completion_replies=["橘色短毛猫"])

        result = generate_entity_appearance_use_case(
            db=pg_db,
            entity_id=int(entity.id),
            locale="zh-CN",
            container=SimpleNamespace(llm_factory=factory),  # type: ignore[arg-type]
            entity_image_path_resolver=lambda _entity_id: str(image_path),
            entity_response_builder=lambda row: row,  # type: ignore[arg-type,return-value]
        )

        assert result.error_code == 0
        assert entity.appearance_desc == "橘色短毛猫"
        assert len(factory.build_calls) == 1
        assert factory.build_calls[0]["model_name"] == default.model_name
        assert factory.gateways[0].llm_calls == ["chat_completion"]
        assert factory.gateways[0].close_calls == 1
        assert quota_calls == []
