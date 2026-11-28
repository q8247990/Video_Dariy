"""Daily-summary orchestration — the generation pipeline body.

The Celery tasks in :mod:`src.tasks.summarizer` are thin transport
wrappers: they register the task, parse arguments and call the
entry points in this module. The entire orchestration (one-shot
dispatch gate / TaskRun binding + cancellation / claim + evidence /
single-or-serial LLM phase / publish + finalize) lives here — see
:func:`run_dispatch_scheduled` and :func:`execute_generate_daily_summary`.

Every helper this module calls is imported at module top level and
called directly; tests that need to stub one monkeypatch the name in
this module's namespace
(``src.orchestration.pipeline.summarizer.X``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from src.contracts.commands import (
    GenerateDailySummaryCommand,
)
from src.core.i18n import get_system_default_locale
from src.db.session import task_db_session
from src.domain.enums import TaskStatus, TaskType
from src.models.task_run import TaskRun
from src.orchestration.container_holder import get_container
from src.orchestration.daily_summary.attempt_repository import DailySummaryAttemptRepository
from src.orchestration.daily_summary.publication import (
    AttemptNotInValidStateError,
    PublishDailySummaryCommand,
    publish_daily_summary,
)
from src.services.dispatch import (
    TaskCancellationRequested,
    bind_or_create_running_task_run,
    ensure_task_not_cancelled,
    finalize_cancelled_task_run,
    finalize_task_run,
    get_task_run_for_update,
)
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries
from src.services.home_timezone import home_now
from src.services.llm_qos import enforce_token_quota, record_token_usage
from src.services.pipeline_state import finalize_task_run_cas
from src.services.prompt_builder.compiler import compile_daily_summary_prompt
from src.services.prompt_builder.contracts import DailySummaryPromptInput
from src.services.prompt_builder.locale_directive import get_summary_title
from src.services.provider_generation_limits import (
    SCENE_OUTPUT_TOKENS_SUMMARY,
    resolve_max_output_tokens,
)
from src.services.provider_request_flags import resolve_one_shot_request_extras
from src.services.provider_runtime import ProviderPurpose, build_gateway
from src.services.provider_selector import (
    PROVIDER_TYPE_QA,
    find_required_enabled_provider,
)
from src.services.summarizer import (
    SERIAL_SPLIT_PROMPT_THRESHOLD,
    attempt_already_running,
    build_evidence,
    claim_attempt,
    clamp_summary_payload,
    generate_serial_summary_payload,
    generate_single_pass_summary_payload,
    get_daily_schedule,
    get_home_timezone,
    has_generation_attempt_or_summary,
    parse_schedule_time,
    resolve_target_date,
    scheduled_local_datetime,
)
from src.services.summarizer import (
    mark_failed as mark_attempt_failed,
)
from src.services.summarizer import (
    mark_running as mark_attempt_running,
)

logger = logging.getLogger(__name__)


@dataclass
class GenerationOutcome:
    """Return shape of the generation pipeline."""

    summary_date: date
    event_count: int
    attempt_no: int = 0
    attempt_status: str = "unknown"
    summary_id: int | None = None
    cancelled: bool = False
    skipped: bool = False
    skip_reason: str | None = None


def _close_gateway_safely(client: Any) -> None:
    """Close ``client`` if it implements ``close()``.

    Mirrors the analyzer's pattern. A bare test stub may not
    implement ``close``; calling :func:`getattr` keeps the
    orchestrator robust to misbehaving fakes.
    """
    close = getattr(client, "close", None)
    if close is None:
        return
    close()


def run_dispatch_scheduled(db: Session, *, container: Any, now: datetime) -> dict[str, Any]:
    """Resolve dispatch eligibility and enqueue when due.

    Thin entry point mirroring the legacy
    ``dispatch_scheduled_daily_summary_task`` contract.
    """
    return _dispatch_scheduled(db, container=container, now=now)


def _dispatch_scheduled(
    db: Any,
    *,
    container: Any,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resolve the dispatch eligibility; enqueue when due."""
    zone = get_home_timezone(db)
    if now is None:
        now = datetime.now(tz=zone)
    target_date = resolve_target_date(now)

    try:
        schedule_text = get_daily_schedule(db)
        hour, minute = parse_schedule_time(schedule_text)
    except ValueError as exc:
        logger.warning("Invalid daily summary schedule, skip dispatch: %s", exc)
        return {"scheduled": False, "reason": "invalid_schedule"}

    scheduled_at = scheduled_local_datetime(now, schedule_text, zone)
    if now < scheduled_at:
        return {"scheduled": False, "reason": "before_schedule"}

    if has_generation_attempt_or_summary(db, target_date):
        return {
            "scheduled": False,
            "reason": "already_exists",
            "target_date": str(target_date),
        }

    try:
        task_id = get_container().dispatcher.dispatch_generate_daily_summary(
            db,
            GenerateDailySummaryCommand(target_date_str=str(target_date)),
        )
        db.commit()
        return {"scheduled": True, "target_date": str(target_date), "task_id": task_id}
    except Exception as exc:
        db.rollback()
        logger.exception("Failed to dispatch scheduled daily summary for %s", now.date())
        return {
            "scheduled": False,
            "reason": "dispatch_failed",
            "error": str(exc),
            "target_date": str(target_date),
        }


def _skip_duplicate_task_run(
    db: Any,
    task_run: TaskRun,
    *,
    target_date: date,
    reason: str,
    message: str,
) -> None:
    """Finalize a duplicate run's own TaskRun as SKIPPED via one CAS.

    A duplicate must never masquerade as a successful generation, so
    the terminal write is the single-CAS ``RUNNING -> SKIPPED``
    (``lease_owner``-pinned): if recovery already terminalized the
    row, the CAS simply does not apply and the zombie writes nothing.
    """
    finalized = finalize_task_run_cas(
        db,
        int(task_run.id),
        TaskStatus.RUNNING,
        TaskStatus.SKIPPED,
        reason=reason,
        source="generate_daily_summary_task",
        message=message,
        detail_json={
            "target_date": str(target_date),
            "skipped_duplicate": True,
            "reason": reason,
        },
        lease_owner=task_run.lease_owner,
    )
    if not finalized.applied:
        logger.warning(
            "Duplicate daily-summary run task_run_id=%s already terminalized elsewhere (%s)",
            task_run.id,
            reason,
        )


def _claim_and_evidence(
    *,
    db: Any,
    repo: Any,
    target_date: date,
    task_run: TaskRun,
    locale: str,
    forced: bool,
) -> tuple[
    GenerationOutcome | None,
    Any | None,
    Any | None,
    Any | None,
    Any | None,
]:
    """Run the pre-LLM phase: skip-if-active, claim, evidence, mark running.

    Returns ``(early_outcome, claim, evidence, provider, zone)``. When
    ``early_outcome`` is not ``None`` the caller should return it
    directly — the other values are unset.

    Both duplicate shapes finalize the loser's own TaskRun as SKIPPED
    (never SUCCESS): the pre-claim ``find_active_for_date`` check and
    the lost ``claim`` race (``created=False``). ``mark_running`` /
    evidence building are reserved for the winner that actually owns
    the attempt.
    """
    if not forced:
        existing = attempt_already_running(repo, target_date)
        if existing is not None:
            logger.info(
                "Active daily-summary attempt already exists for %s (attempt_id=%s); skipping",
                target_date,
                existing.id,
            )
            _skip_duplicate_task_run(
                db,
                task_run,
                target_date=target_date,
                reason="already_running",
                message=f"Skipped duplicate summary generation for {target_date}.",
            )
            return (
                GenerationOutcome(
                    summary_date=target_date,
                    event_count=0,
                    attempt_no=int(existing.attempt_no),
                    attempt_status=str(existing.status),
                    skipped=True,
                    skip_reason="already_running",
                ),
                None,
                None,
                None,
                None,
            )

    claim = claim_attempt(
        repo,
        summary_date=target_date,
        triggered_by="manual" if forced else "schedule",
        task_run_id=int(task_run.id),
    )

    if not claim.created:
        # The per-date partial unique index said another run owns the
        # active slot (a live run, or the narrow race the pre-check
        # missed). Never drive the winner's attempt: skip this loser.
        logger.info(
            "Daily-summary claim lost the race for %s (attempt_id=%s, attempt_no=%s); "
            "task_run_id=%s skipped",
            target_date,
            claim.attempt.id,
            claim.attempt.attempt_no,
            task_run.id,
        )
        _skip_duplicate_task_run(
            db,
            task_run,
            target_date=target_date,
            reason="attempt_race",
            message=f"Skipped daily summary for {target_date}: another attempt owns the date.",
        )
        db.commit()
        return (
            GenerationOutcome(
                summary_date=target_date,
                event_count=0,
                attempt_no=int(claim.attempt.attempt_no),
                attempt_status=str(claim.attempt.status),
                skipped=True,
                skip_reason="attempt_race",
            ),
            None,
            None,
            None,
            None,
        )

    ensure_task_not_cancelled(
        db,
        task_run.id,
        default_message=f"Daily summary cancelled for {target_date}",
    )

    provider = find_required_enabled_provider(db, PROVIDER_TYPE_QA)
    enforce_token_quota(db, provider)

    zone = get_home_timezone(db)
    evidence = build_evidence(
        db,
        target_date=target_date,
        zone=zone,
        prompt_builder=compile_daily_summary_prompt,
        prompt_input_factory=DailySummaryPromptInput,
        locale=locale,
    )

    mark_attempt_running(
        repo,
        attempt_id=int(claim.attempt.id),
        events_count=len(evidence.events),
        input_token_estimate=evidence.prompt_chars,
    )

    ensure_task_not_cancelled(
        db,
        task_run.id,
        default_message=f"Daily summary cancelled for {target_date}",
    )

    db.commit()

    return None, claim, evidence, provider, zone


def _run_llm_phase(
    *,
    db: Any,
    client: Any,
    provider: Any,
    target_date: date,
    evidence: Any,
    locale: str,
    serial_split_prompt_threshold: int,
) -> tuple[str, list[Any], list[Any], int, bool, str]:
    """Pick the single/serial path, run the LLM, return the parsed payload."""
    # One-shot calls: nothing resumes them, so a provider that supports
    # strata_checkpoint may skip parking a snapshot for them.
    request_extra_body = resolve_one_shot_request_extras(provider)
    if evidence.single_pass_user_prompt_chars > serial_split_prompt_threshold:
        summary_mode = "split_serial"
        result = generate_serial_summary_payload(
            db=db,
            client=client,
            provider_id=provider.id,
            provider_name_snapshot=provider.provider_name,
            max_tokens=(
                resolve_max_output_tokens(provider, scene_default=SCENE_OUTPUT_TOKENS_SUMMARY)
                or SCENE_OUTPUT_TOKENS_SUMMARY
            ),
            request_extra_body=request_extra_body,
            target_date=target_date,
            time_range_start=evidence.time_range_start,
            time_range_end=evidence.time_range_end,
            events=evidence.events,
            home_context=evidence.home_context,
            known_subjects=evidence.known_subjects,
            subject_sections_payload=evidence.subject_sections,
            missing_subjects=evidence.missing_subjects,
            attention_candidates_payload=evidence.attention_candidates,
            locale=locale,
        )
    else:
        summary_mode = "single_pass"
        result = generate_single_pass_summary_payload(
            db=db,
            client=client,
            provider_id=provider.id,
            provider_name_snapshot=provider.provider_name,
            max_tokens=(
                resolve_max_output_tokens(provider, scene_default=SCENE_OUTPUT_TOKENS_SUMMARY)
                or SCENE_OUTPUT_TOKENS_SUMMARY
            ),
            request_extra_body=request_extra_body,
            events=evidence.events,
            prompt=evidence.prompt,
            known_subjects=evidence.known_subjects,
            subject_sections_payload=evidence.subject_sections,
            locale=locale,
        )
    overall, sections, attention, prompt_chars, parse_retried = result
    return overall, sections, attention, prompt_chars, parse_retried, summary_mode


def _handle_llm_failure(
    *,
    db: Any,
    repo: Any,
    client: Any,
    provider: Any,
    claim: Any,
    task_run: TaskRun,
    target_date: date,
    exc: BaseException,
) -> None:
    """Finalise the attempt + task run on an LLM-phase exception."""
    try:
        record_token_usage(
            db,
            provider_id=provider.id,
            provider_name_snapshot=provider.provider_name,
            scene="daily_summary",
            usage=client.get_last_usage(),
        )
    except Exception:
        pass
    mark_attempt_failed(
        repo,
        attempt_id=int(claim.attempt.id),
        error_type=type(exc).__name__,
        last_error=str(exc)[:1024],
        failure_reason="llm_error",
    )
    finalize_task_run(
        db,
        task_run,
        TaskStatus.FAILED,
        f"Failed to generate summary for {target_date}: {exc}",
    )


def run_daily_summary_generation(
    db: Session,
    *,
    target_date: date,
    queue_task_id: str | None,
    container: Any,
    task_run: TaskRun,
    serial_split_prompt_threshold: int | None = None,
) -> dict[str, Any]:
    """Drive the full single-day generation flow and serialise the outcome.

    Thin entry point consumed by :func:`execute_generate_daily_summary`.
    The execute entry opens the session, binds the ``TaskRun`` and keeps
    the top-level commit / cancellation exception envelope; this
    function owns the pipeline and returns the legacy response payload
    via :func:`_outcome_to_response`.

    ``serial_split_prompt_threshold`` is an optional test seam that
    overrides :data:`~src.services.summarizer.contracts.SERIAL_SPLIT_PROMPT_THRESHOLD`
    for the single-vs-serial decision in :func:`_run_llm_phase`. It
    defaults to ``None`` and falls through to the production constant,
    preserving existing behaviour for the Celery wrapper. Tests
    exercising the serial path (which the natural data-input cap makes
    unreachable in production) pass an explicit low value here — same
    pattern as :class:`~src.orchestration.qa.use_case_query.AnswerQuestionUseCase`'s
    optional ``qa_service_factory`` port.
    """
    outcome = _run_generation_pipeline(
        db=db,
        target_date=target_date,
        queue_task_id=queue_task_id,
        container=container,
        task_run=task_run,
        serial_split_prompt_threshold=serial_split_prompt_threshold,
    )
    return _outcome_to_response(outcome)


def execute_generate_daily_summary(
    *,
    target_date_str: str | None,
    queue_task_id: str,
    container: Any,
) -> dict[str, Any]:
    """Drive one ``generate_daily_summary_task`` execution end to end.

    Owns what used to live in the Celery wrapper body: resolve the
    target date (explicit ISO date, else "yesterday" in the home
    timezone), bind the ``TaskRun``, run the generation pipeline and
    keep the top-level commit / cancellation envelope. On
    :class:`TaskCancellationRequested` the cancelled run and a committed
    active attempt are terminalized in the SAME transaction so the date
    slot is never left reserved. Returns the legacy response payload
    (``{"skipped": ...}`` / ``{"cancelled": ...}`` / success dict).
    """
    with task_db_session() as db:
        if target_date_str:
            target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()
        else:
            zone = get_home_timezone(db)
            target_date = home_now(zone).date() - timedelta(days=1)

        task_run = bind_or_create_running_task_run(
            db,
            queue_task_id=queue_task_id or None,
            task_type=TaskType.DAILY_SUMMARY_GENERATION,
            task_target_id=None,
            detail_json={"target_date": str(target_date)},
        )
        if task_run is None:
            logger.warning(
                "Stale daily summary message %s for %s; task run already finalized, skipping",
                queue_task_id,
                target_date,
            )
            return {"skipped": True, "reason": "stale_message"}
        db.commit()

        with pending_deliveries() as deliveries:
            try:
                response = run_daily_summary_generation(
                    db=db,
                    target_date=target_date,
                    queue_task_id=queue_task_id,
                    container=container,
                    task_run=task_run,
                )
            except TaskCancellationRequested as exc:
                logger.info("Daily summary task cancelled for %s", target_date)
                db.rollback()
                # Cancellation only terminates this attempt. A previously published
                # summary for the same date must survive so a user can cancel a
                # retry without losing already-visible content.
                refreshed = get_task_run_for_update(db, task_run.id)
                if refreshed is not None:
                    finalize_cancelled_task_run(
                        db,
                        refreshed,
                        str(exc),
                        {"target_date": str(target_date), "cancelled": True},
                    )
                # A committed active attempt correlated to this TaskRun
                # (claim already flushed + committed by an earlier stage)
                # must reach a terminal status in the SAME transaction:
                # otherwise the date slot stays reserved and the
                # watchdog sweep is the only recovery.
                attempt_repo = DailySummaryAttemptRepository(db)
                active_attempt = attempt_repo.find_active_for_task_run(int(task_run.id))
                if active_attempt is not None:
                    attempt_repo.mark_cancelled(
                        int(active_attempt.id),
                        last_error=str(exc)[:1024],
                    )
                db.commit()
                return {"cancelled": True, "summary_date": str(target_date)}

            db.commit()
            flush_task_deliveries(db, deliveries)
        return response


def _run_generation_pipeline(
    *,
    db: Any,
    target_date: date,
    queue_task_id: str | None,
    container: Any,
    task_run: TaskRun,
    locale: str | None = None,
    forced: bool = False,
    serial_split_prompt_threshold: int | None = None,
) -> GenerationOutcome:
    """Drive the full single-day generation flow.

    ``serial_split_prompt_threshold`` defaults to
    ``SERIAL_SPLIT_PROMPT_THRESHOLD`` (a module-level import, patchable
    in this module's namespace).
    """
    if locale is None:
        locale = get_system_default_locale()

    if serial_split_prompt_threshold is None:
        serial_split_prompt_threshold = int(SERIAL_SPLIT_PROMPT_THRESHOLD)

    outcome = GenerationOutcome(summary_date=target_date, event_count=0)

    try:
        get_home_timezone(db)
    except Exception as exc:
        logger.exception("Failed to resolve home timezone for %s", target_date)
        finalize_task_run(db, task_run, TaskStatus.FAILED, str(exc))
        return outcome

    repo = DailySummaryAttemptRepository(db)

    early, claim, evidence, provider, _zone = _claim_and_evidence(
        db=db,
        repo=repo,
        target_date=target_date,
        task_run=task_run,
        locale=locale,
        forced=forced,
    )
    if early is not None:
        return early
    assert claim is not None and evidence is not None and provider is not None
    claim_obj: Any = claim
    evidence_obj: Any = evidence
    provider_obj: Any = provider
    outcome.event_count = len(evidence_obj.events)
    outcome.attempt_no = int(claim_obj.attempt.attempt_no)

    client = build_gateway(
        provider_obj,
        llm_factory=container.llm_factory,
        purpose=ProviderPurpose.SUMMARY,
    )

    try:
        (
            overall_summary,
            structured_subject_sections,
            structured_attention_items,
            prompt_chars_total,
            parse_retried,
            summary_mode,
        ) = _run_llm_phase(
            db=db,
            client=client,
            provider=provider_obj,
            target_date=target_date,
            evidence=evidence_obj,
            locale=locale,
            serial_split_prompt_threshold=serial_split_prompt_threshold,
        )
    except TaskCancellationRequested:
        raise
    except Exception as exc:
        _handle_llm_failure(
            db=db,
            repo=repo,
            client=client,
            provider=provider_obj,
            claim=claim_obj,
            task_run=task_run,
            target_date=target_date,
            exc=exc,
        )
        outcome.attempt_status = "failed"
        return outcome
    finally:
        _close_gateway_safely(client)

    overall_summary, structured_subject_sections, structured_attention_items = (
        clamp_summary_payload(
            overall_summary,
            structured_subject_sections,
            structured_attention_items,
        )
    )

    summary_title = get_summary_title(target_date.strftime("%Y-%m-%d"), locale)

    try:
        publish_outcome = publish_daily_summary(
            db,
            PublishDailySummaryCommand(
                summary_date=target_date,
                attempt_id=int(claim_obj.attempt.id),
                task_run_id=int(task_run.id),
                summary_content_json={
                    "summary_title": summary_title,
                    "overall_summary": overall_summary,
                    "subject_sections": structured_subject_sections,
                    "attention_items": structured_attention_items,
                    "events_count": outcome.event_count,
                    "provider_id": provider_obj.id,
                    "provider_name_snapshot": provider_obj.provider_name,
                },
            ),
        )
        outcome.summary_id = int(publish_outcome.summary_id)
        outcome.attempt_status = str(publish_outcome.attempt_status.value)
    except AttemptNotInValidStateError as exc:
        db.rollback()
        finalize_task_run(
            db,
            task_run,
            TaskStatus.FAILED,
            f"Daily summary publish rejected: {exc}",
        )
        outcome.attempt_status = "failed"
        return outcome
    except Exception as exc:
        db.rollback()
        mark_attempt_failed(
            repo,
            attempt_id=int(claim_obj.attempt.id),
            error_type=type(exc).__name__,
            last_error=str(exc)[:1024],
            failure_reason="publish_error",
        )
        finalize_task_run(
            db,
            task_run,
            TaskStatus.FAILED,
            f"Failed to publish summary for {target_date}: {exc}",
        )
        outcome.attempt_status = "failed"
        return outcome

    detail = _build_task_run_detail(
        task_run=task_run,
        prompt_chars_total=prompt_chars_total,
        single_pass_prompt_chars=evidence_obj.single_pass_user_prompt_chars,
        summary_mode=summary_mode,
        split_threshold=serial_split_prompt_threshold,
        subject_sections_count=len(evidence_obj.subject_sections),
        attention_candidates_count=len(evidence_obj.attention_candidates),
        parse_retried=parse_retried,
    )
    finalize_task_run(
        db,
        task_run,
        TaskStatus.SUCCESS,
        f"Generated summary for {target_date} with {outcome.event_count} events.",
        detail,
    )

    return outcome


def _build_task_run_detail(
    *,
    task_run: TaskRun,
    prompt_chars_total: int,
    single_pass_prompt_chars: int,
    summary_mode: str,
    split_threshold: int,
    subject_sections_count: int,
    attention_candidates_count: int,
    parse_retried: bool,
) -> dict[str, Any]:
    detail: dict[str, Any] = {}
    raw_detail = task_run.detail_json
    if isinstance(raw_detail, dict):
        detail = {str(key): value for key, value in raw_detail.items()}
    detail.update(
        {
            "prompt_chars": prompt_chars_total,
            "single_pass_prompt_chars": single_pass_prompt_chars,
            "summary_mode": summary_mode,
            "split_threshold": split_threshold,
            "subject_sections_count": subject_sections_count,
            "attention_candidates_count": attention_candidates_count,
            "parse_retried": parse_retried,
        }
    )
    return detail


def _outcome_to_response(outcome: GenerationOutcome) -> dict[str, Any]:
    """Translate :class:`GenerationOutcome` to the legacy response payload."""
    if outcome.skipped:
        return {
            "skipped": True,
            "reason": outcome.skip_reason or "already_generated",
            "summary_date": str(outcome.summary_date),
        }
    if outcome.cancelled:
        return {"cancelled": True, "summary_date": str(outcome.summary_date)}
    return {
        "summary_date": str(outcome.summary_date),
        "event_count": outcome.event_count,
    }
