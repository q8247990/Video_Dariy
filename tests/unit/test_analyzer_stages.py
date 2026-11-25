"""Unit tests for the analysis-stage modules split out in Wave 5 (Todo 18).

白盒测试：直接调用内部 stage 函数/类，断言绑定实现细节，随实现重构，不作为接口契约回归基线。

These tests exercise the public API of
:mod:`src.services.analysis` end-to-end against the PG test schema
(``tests/conftest.py`` ``pg_db`` fixture) — every model is already
created by ``alembic upgrade head``, so each test only seeds the
rows it actually exercises.

They cover the contracts that the slim Celery task and the
final aggregator / finalize stages depend on:

* :func:`chunk_plan.build_analysis_plan` — the deterministic
  ``analysis_run_id`` / per-sub-chunk fingerprint contract.
* :func:`sub_chunk_runner.build_sub_chunk_video_url`` /
  :func:`sub_chunk_runner.build_sub_chunk_extra_body` — the
  raw_mp4-only payload contract and the
  ``media_io_kwargs.video.num_frames`` setting.
* :func:`video_analysis.output_parser.parse_video_recognition_output`
  — the LLM-output -> DTO contract.
* :func:`checkpoint_writer.write_sub_chunk_checkpoint` /
  :func:`checkpoint_failure.enforce_fencing` — the late-worker fencing
  gate (the worker's own TaskLog row must still be ``running`` and
  owned by the claim's ``lease_owner``; once recovery terminalizes the
  row the stale worker is rejected with
  :class:`LateWorkerFencingError`).
* :func:`checkpoint_failure.mark_checkpoint_error` /
  :func:`checkpoint_failure.record_recovery_failure` — the failure
  path that flips a checkpoint to ``state=error`` and finalises the
  TaskLog as ``FAILED``.
* :func:`checkpoint_writer.get_or_create_checkpoint` — the resumed
  run skips sub-chunks that are already ``state=success`` (no
  re-charge).

The PostgreSQL-specific concurrency / deadlock / connection-pooling
tests live in ``tests/integration/test_analyzer_stages_postgres.py``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.pipeline_constants import TaskStatus
from src.models.event_record import EventRecord
from src.models.pipeline_transition_log import PipelineTransitionLog
from src.models.session_analysis_checkpoint import SessionAnalysisCheckpoint
from src.models.task_log import TaskLog
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.models.video_session_file_rel import VideoSessionFileRel
from src.models.video_source import VideoSource
from src.services.analysis import (
    PROVISIONAL_FRAMES_FINGERPRINT,
    RAW_MP4_NUM_FRAMES,
    ClaimGuards,
    LateWorkerFencingError,
    build_analysis_plan,
    build_sub_chunk_extra_body,
    build_sub_chunk_video_url,
    claim_checkpoint_before_sampling,
    finalize_session_success,
    frames_mode_frame_fingerprint,
    get_or_create_checkpoint,
    mark_checkpoint_error,
    mark_checkpoint_processing,
    record_recovery_failure,
    sub_chunk_fingerprint,
    video_mode_frame_fingerprint,
    write_sub_chunk_checkpoint,
    write_token_usage,
)
from src.services.analysis.plan import SubChunkPlan
from src.services.frame_sampling.policy import FramePolicy
from src.services.frame_sampling.types import FrameSample
from src.services.video_analysis.output_parser import parse_video_recognition_output
from src.services.video_analysis.schemas import (
    RecognitionResultDTO,
    RecognizedEventDTO,
    SessionSummaryDTO,
)

# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------


def _seed_source_with_video_files(
    db: Session,
    *,
    file_count: int = 3,
    file_duration_seconds: int = 60,
) -> tuple[int, int]:
    """Seed a VideoSource, a sealed VideoSession, and ``file_count`` VideoFile rows.

    Returns ``(source_id, session_id)``. The VideoFiles are linked to the
    session via ``VideoSessionFileRel`` rows in ``sort_index`` order so
    the chunk / sub-chunk planner produces a deterministic plan.
    """
    source = VideoSource(
        source_name="客厅",
        camera_name="cam1",
        location_name="客厅",
        source_type="local_directory",
        config_json={"root_path": "/tmp"},
        enabled=True,
    )
    db.add(source)
    db.flush()

    base = datetime(2026, 3, 15, 10, 0, 0)
    total = file_count * file_duration_seconds
    session = VideoSession(
        source_id=source.id,
        session_start_time=base,
        session_end_time=base + timedelta(seconds=total),
        total_duration_seconds=total,
        analysis_status="sealed",
    )
    db.add(session)
    db.flush()

    file_ids: list[int] = []
    video_root = Path(settings.VIDEO_ROOT_PATH) / "fake"
    video_root.mkdir(parents=True, exist_ok=True)
    for index in range(file_count):
        clip_path = video_root / f"clip-{index:04d}.mp4"
        clip_path.write_bytes(b"\x00\x01fake-mp4-bytes")
        vf = VideoFile(
            source_id=source.id,
            file_name=clip_path.name,
            file_path=str(clip_path),
            storage_type="local_file",
            file_format="mp4",
            start_time=base + timedelta(seconds=index * file_duration_seconds),
            end_time=base + timedelta(seconds=(index + 1) * file_duration_seconds),
            duration_seconds=file_duration_seconds,
            parse_status="parsed",
        )
        db.add(vf)
        db.flush()
        file_ids.append(vf.id)
        db.add(
            VideoSessionFileRel(
                session_id=session.id,
                video_file_id=vf.id,
                sort_index=index,
            )
        )
    db.commit()
    return source.id, session.id


def _bind_running_task_log(
    db: Session,
    *,
    session_id: int,
    queue_task_id: str,
) -> TaskLog:
    """Insert + commit a RUNNING ``TaskLog`` that mirrors the claim stage."""
    task_log = TaskLog(
        task_type="session_analysis",
        task_target_id=session_id,
        queue_task_id=queue_task_id,
        dedupe_key=f"session_analysis|{session_id}",
        status=TaskStatus.RUNNING,
        lease_owner=queue_task_id,
        detail_json={
            "priority": "hot",
            "analysis_run_id": "test-run",
        },
    )
    db.add(task_log)
    db.commit()
    db.refresh(task_log)
    return task_log


def _recognition_result(index: int) -> RecognitionResultDTO:
    """Build a minimal ``RecognitionResultDTO`` for ``index``."""
    return RecognitionResultDTO(
        session_summary=SessionSummaryDTO(
            summary_text=f"summary-{index}",
            activity_level="medium",
            main_subjects=["爸爸"],
        ),
        events=[
            RecognizedEventDTO(
                offset_start_sec=1.0,
                offset_end_sec=5.0,
                event_type="member_appear",
                title=f"event-{index}",
                summary=f"event-{index}",
                detail=f"event-{index}",
                related_entities=[],
                observed_actions=[],
                interpreted_state=[],
                confidence=0.9,
            )
        ],
        analysis_notes=[],
    )


def _build_guards(task_log: TaskLog) -> ClaimGuards:
    """Capture ClaimGuards from the seeded ``TaskLog``.

    Mirrors what :func:`claim_session_for_analysis` returns after a
    successful claim (TaskLog row carries ``analysis_run_id`` in its
    ``detail_json`` and ``lease_owner`` on the column).
    """
    detail = task_log.detail_json if isinstance(task_log.detail_json, dict) else {}
    return ClaimGuards(
        task_log_id=task_log.id,
        analysis_run_id=str(detail.get("analysis_run_id") or "test-run"),
        lease_owner=task_log.lease_owner,
    )


# ---------------------------------------------------------------------------
# chunk_plan
# ---------------------------------------------------------------------------


def test_analysis_plan_computes_expected_offsets_and_fingerprints(pg_db: Session) -> None:
    """``build_analysis_plan`` produces the deterministic offsets /
    per-sub-chunk ``analysis_run_id`` / ``input_fingerprint`` contract
    that the checkpoint writer relies on.

    Three 60-second files produce three file-level sub-chunks; the
    plan's analysis_run_id must be stable across repeated calls and the
    per-sub-chunk fingerprint must change when the input changes.
    """
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)

    plan_first = build_analysis_plan(pg_db, session_id)
    plan_second = build_analysis_plan(pg_db, session_id)

    assert plan_first.session_id == session_id
    assert plan_first.analysis_run_id == plan_second.analysis_run_id
    assert len(plan_first.sub_chunks) == 3
    assert [sc.start_offset_seconds for sc in plan_first.sub_chunks] == [0, 60, 120]
    assert [sc.duration_seconds for sc in plan_first.sub_chunks] == [60, 60, 60]
    assert [sc.chunk_index for sc in plan_first.sub_chunks] == [0, 0, 0]

    plan_item = plan_first.sub_chunks[0]
    fingerprint_a = sub_chunk_fingerprint(
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
        sub_chunk=plan_item,
    )
    fingerprint_b = sub_chunk_fingerprint(
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,BBB"),
        sub_chunk=plan_item,
    )
    assert fingerprint_a != fingerprint_b
    assert len(fingerprint_a) == 64


# ---------------------------------------------------------------------------
# sub_chunk_runner — raw_mp4 payload contract
# ---------------------------------------------------------------------------


def test_single_sub_chunk_builds_raw_mp4_payload_with_120_frames(tmp_path) -> None:
    """The sub-chunk runner emits a ``data:video/mp4;base64,...`` URL and a
    ``media_io_kwargs.video.num_frames == RAW_MP4_NUM_FRAMES`` (== 120).

    Pinning both halves of the raw_mp4-only contract in one place so
    the keyframe re-introduction regression test is single-source.
    """
    fake_mp4 = tmp_path / "fake.mp4"
    fake_mp4.write_bytes(b"\x00\x01\x02\x03")
    plan_item = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=(str(fake_mp4),),
    )

    url = build_sub_chunk_video_url(plan_item)
    extra_body = build_sub_chunk_extra_body(RAW_MP4_NUM_FRAMES)

    assert url.startswith("data:video/mp4;base64,")
    import base64 as _b64

    assert _b64.b64decode(url.split(",", 1)[1]) == b"\x00\x01\x02\x03"
    assert RAW_MP4_NUM_FRAMES == 120
    assert extra_body == {"media_io_kwargs": {"video": {"num_frames": 120}}}


# ---------------------------------------------------------------------------
# video_analysis.output_parser — raw LLM output -> DTO
# ---------------------------------------------------------------------------


def test_single_sub_chunk_parses_llm_output_into_dto() -> None:
    """A minimal but realistic LLM JSON payload parses into a
    ``RecognitionResultDTO`` carrying one ``RecognizedEventDTO``.

    Pins the public contract that ``sub_chunk_runner.execute_sub_chunk``
    consumes. If the schema ever drifts (a new required field, an enum
    tightening) this test fails before the orchestration does.
    """
    raw = json.dumps(
        {
            "session_summary": {
                "summary_text": "客厅有人走过",
                "activity_level": "medium",
                "main_subjects": ["爸爸"],
            },
            "events": [
                {
                    "offset_start_sec": 0.5,
                    "offset_end_sec": 3.5,
                    "event_type": "member_appear",
                    "title": "成员出现",
                    "summary": "爸爸进入客厅",
                    "detail": "10:00:01 爸爸从门口进入客厅",
                    "related_entities": [],
                    "observed_actions": ["walking"],
                    "interpreted_state": ["standing"],
                    "confidence": 0.92,
                }
            ],
            "analysis_notes": [],
        }
    )

    parsed = parse_video_recognition_output(raw)

    assert isinstance(parsed, RecognitionResultDTO)
    assert parsed.session_summary.summary_text == "客厅有人走过"
    assert parsed.session_summary.activity_level == "medium"
    assert len(parsed.events) == 1
    event = parsed.events[0]
    assert isinstance(event, RecognizedEventDTO)
    assert event.event_type == "member_appear"
    assert event.title == "成员出现"
    assert event.offset_start_sec == 0.5
    assert event.offset_end_sec == 3.5
    assert event.confidence == pytest.approx(0.92)


# ---------------------------------------------------------------------------
# checkpoint_writer — fencing guards
# ---------------------------------------------------------------------------


def test_checkpoint_write_requires_matching_run_id_and_lease_owner(
    pg_db: Session,
) -> None:
    """A checkpoint write whose TaskLog gate still matches (``running`` +
    own ``lease_owner``) succeeds and persists the success row. The
    gate also pushes ``lease_expires_at`` forward."""
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-1")
    guards = _build_guards(task_log)

    sub_chunk = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=("/tmp/fake/clip-0000.mp4",),
    )
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    assert checkpoint.state == "pending"
    pg_db.commit()

    write_sub_chunk_checkpoint(
        pg_db,
        claim=guards,
        checkpoint=checkpoint,
        recognition_result=_recognition_result(0),
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
    )
    pg_db.commit()

    refreshed = (
        pg_db.query(SessionAnalysisCheckpoint)
        .filter(SessionAnalysisCheckpoint.id == checkpoint.id)
        .one()
    )
    assert refreshed.state == "success"
    assert refreshed.event_payload is not None
    assert refreshed.total_tokens == 15
    assert refreshed.prompt_tokens == 10
    assert refreshed.completion_tokens == 5


def test_checkpoint_write_rejects_stale_worker_fencing_mismatch(
    pg_db: Session,
) -> None:
    """When a recovery take-over terminalizes the old TaskLog row, the
    stale worker's gate fails and ``enforce_fencing`` raises
    :class:`LateWorkerFencingError`.

    Mirrors the heartbeat recovery path: the lease expired, the
    maintenance task flipped the row RUNNING -> TIMEOUT and dispatched
    a fresh TaskLog for the new worker. The previous worker's
    :class:`ClaimGuards` can no longer match the row's status, so it
    must be rejected and cannot write.
    """
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-stale")

    stale_guards = _build_guards(task_log)

    sub_chunk = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=("/tmp/fake/clip-0000.mp4",),
    )
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=stale_guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    pg_db.commit()

    # Simulate the recovery take-over: the old row is terminalized
    # exactly as ``resume_lost_analysis`` leaves it (lease_owner
    # untouched — status is the linearization fact). Wrap in a SAVEPOINT
    # so the rollback after the fencing raise only discards the bump and
    # any in-flight write; setup rows in the outer transaction survive.
    task_log.status = TaskStatus.TIMEOUT
    pg_db.commit()

    sp = pg_db.connection().begin_nested()
    try:
        with pytest.raises(LateWorkerFencingError):
            write_sub_chunk_checkpoint(
                pg_db,
                claim=stale_guards,
                checkpoint=checkpoint,
                recognition_result=_recognition_result(0),
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            )
    finally:
        sp.rollback()

    refreshed = (
        pg_db.query(SessionAnalysisCheckpoint)
        .filter(SessionAnalysisCheckpoint.id == checkpoint.id)
        .one()
    )
    assert refreshed.state == "pending"
    assert refreshed.event_payload is None


# ---------------------------------------------------------------------------
# checkpoint_writer — image-mode pre-sampler claim (frames:pending placeholder)
# ---------------------------------------------------------------------------


def _image_mode_real_frame_fingerprint() -> str:
    """Real image-mode frame fingerprint used by the placeholder tests."""
    frames = [FrameSample(t_seconds=0.0, jpeg_bytes=b"\xff\xd8frame\xff\xd9")]
    return frames_mode_frame_fingerprint(frames, FramePolicy(), content_signature="test-signature")


def test_provisional_frames_checkpoint_transitions_to_real_fingerprint(
    pg_db: Session,
) -> None:
    """Image mode: the same worker that created the pre-sampler
    ``frames:pending`` checkpoint can move it to the real fingerprint and
    drive it to ``processing``.

    Production uses ``SessionLocal(autoflush=False)``. A pure ORM mutation
    of ``input_fingerprint`` leaves the DB row at ``frames:pending``, so the
    fencing UPDATE in :func:`mark_checkpoint_processing` (filtered on the
    real fingerprint) matches 0 rows and raises
    :class:`LateWorkerFencingError` — the F3 "late worker" zombie. The
    reset must be durable before that UPDATE runs.
    """
    pg_db.autoflush = False
    _, session_id = _seed_source_with_video_files(pg_db, file_count=1, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-image")
    guards = _build_guards(task_log)
    sub_chunk = build_analysis_plan(pg_db, session_id).sub_chunks[0]

    provisional = claim_checkpoint_before_sampling(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunk,
    )
    assert provisional is not None
    pg_db.commit()
    assert provisional.input_fingerprint == PROVISIONAL_FRAMES_FINGERPRINT
    assert provisional.state == "processing"

    real_frame_fingerprint = _image_mode_real_frame_fingerprint()
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=real_frame_fingerprint,
    )

    # Must not raise: the provisional -> real transition is durably persisted
    # before the fencing UPDATE.
    mark_checkpoint_processing(
        pg_db,
        claim=guards,
        checkpoint=checkpoint,
    )
    pg_db.commit()

    expected_fingerprint = sub_chunk_fingerprint(
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=real_frame_fingerprint,
        sub_chunk=sub_chunk,
    )
    pg_db.expire_all()
    stored = pg_db.query(SessionAnalysisCheckpoint).filter_by(id=checkpoint.id).one()
    assert stored.state == "processing"
    assert stored.input_fingerprint == expected_fingerprint
    assert stored.input_fingerprint != PROVISIONAL_FRAMES_FINGERPRINT
    assert stored.attempt_count >= 1


def test_provisional_frames_checkpoint_rejected_after_lease_takeover(
    pg_db: Session,
) -> None:
    """The durable provisional -> real transition must not bypass the
    TaskLog fence: a genuinely late worker (row terminalized by a
    recovery take-over) is still rejected by
    :func:`mark_checkpoint_processing` and leaves the row untouched.
    """
    pg_db.autoflush = False
    _, session_id = _seed_source_with_video_files(pg_db, file_count=1, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-image-old")
    stale_guards = _build_guards(task_log)
    sub_chunk = build_analysis_plan(pg_db, session_id).sub_chunks[0]

    provisional = claim_checkpoint_before_sampling(
        pg_db,
        session_id=session_id,
        claim=stale_guards,
        sub_chunk=sub_chunk,
    )
    assert provisional is not None
    pg_db.commit()

    # Recovery take-over: the old row is terminalized, so no gate on it
    # can apply again.
    task_log = pg_db.query(TaskLog).filter(TaskLog.id == task_log.id).one()
    task_log.status = TaskStatus.TIMEOUT
    pg_db.commit()

    sp = pg_db.connection().begin_nested()
    try:
        checkpoint = get_or_create_checkpoint(
            pg_db,
            session_id=session_id,
            claim=stale_guards,
            sub_chunk=sub_chunk,
            system_prompt="sys",
            user_prompt="user",
            frame_fingerprint=_image_mode_real_frame_fingerprint(),
        )
        with pytest.raises(LateWorkerFencingError):
            mark_checkpoint_processing(
                pg_db,
                claim=stale_guards,
                checkpoint=checkpoint,
            )
    finally:
        sp.rollback()

    pg_db.expire_all()
    stored = pg_db.query(SessionAnalysisCheckpoint).filter_by(id=provisional.id).one()
    assert stored.input_fingerprint == PROVISIONAL_FRAMES_FINGERPRINT
    assert stored.state == "processing"


# ---------------------------------------------------------------------------
# checkpoint_failure — late-worker isolation + failure bookkeeping
# ---------------------------------------------------------------------------


def test_late_worker_cannot_write_checkpoint_or_event(
    pg_db: Session,
) -> None:
    """After a recovery take-over the old worker's write is rejected and
    no :class:`EventRecord` lands — the production fencing guarantee.

    Walks the full path: a checkpoint exists in ``pending``, the
    recovery terminalizes the old TaskLog row, the old worker tries
    to finalise. The fencing rejection means no event row can be
    written either (the events table is owned by the new worker via
    the canonical finalize path).
    """
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-old")
    stale_guards = _build_guards(task_log)

    sub_chunk = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=("/tmp/fake/clip-0000.mp4",),
    )
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=stale_guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    pg_db.commit()

    task_log.status = TaskStatus.TIMEOUT
    pg_db.commit()

    sp = pg_db.connection().begin_nested()
    try:
        with pytest.raises(LateWorkerFencingError):
            write_sub_chunk_checkpoint(
                pg_db,
                claim=stale_guards,
                checkpoint=checkpoint,
                recognition_result=_recognition_result(0),
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            )
    finally:
        sp.rollback()

    assert pg_db.query(EventRecord).filter(EventRecord.session_id == session_id).count() == 0
    refreshed = (
        pg_db.query(SessionAnalysisCheckpoint)
        .filter(SessionAnalysisCheckpoint.id == checkpoint.id)
        .one()
    )
    assert refreshed.state == "pending"


def test_zombie_fenced_after_recovery_terminalize_and_fresh_dispatch(
    pg_db: Session,
) -> None:
    """Case A (zombie fencing): after recovery terminalizes the old TaskLog
    to TIMEOUT and dispatches a fresh RUNNING row, the old worker's
    checkpoint write gate raises :class:`LateWorkerFencingError`; the
    session is unchanged and no event is written.

    Simulates the full ``resume_lost_analysis`` hand-off: old row
    ``RUNNING -> TIMEOUT`` (lease_owner left untouched), then a new
    ``RUNNING`` TaskLog row for the recovery worker. The TaskLog row's
    status is the single ownership fact — the zombie's guard values
    (run id + lease_owner) all still "match" its own row, and it is
    still fenced.
    """
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    old_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-zombie")
    zombie_guards = _build_guards(old_log)

    sub_chunk = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=("/tmp/fake/clip-0000.mp4",),
    )
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=zombie_guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    pg_db.commit()

    # Recovery hand-off: terminalize the old row, then dispatch a fresh
    # RUNNING row owned by the recovery worker.
    old_log.status = TaskStatus.TIMEOUT
    fresh_log = TaskLog(
        task_type="session_analysis",
        task_target_id=session_id,
        queue_task_id="q-recovery",
        dedupe_key=f"session_analysis|{session_id}",
        status=TaskStatus.RUNNING,
        lease_owner="q-recovery",
        detail_json={"priority": "hot", "analysis_run_id": "test-run"},
    )
    pg_db.add(fresh_log)
    pg_db.commit()

    sp = pg_db.connection().begin_nested()
    try:
        with pytest.raises(LateWorkerFencingError):
            write_sub_chunk_checkpoint(
                pg_db,
                claim=zombie_guards,
                checkpoint=checkpoint,
                recognition_result=_recognition_result(0),
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            )
    finally:
        sp.rollback()

    assert pg_db.query(EventRecord).filter(EventRecord.session_id == session_id).count() == 0
    refreshed_checkpoint = (
        pg_db.query(SessionAnalysisCheckpoint)
        .filter(SessionAnalysisCheckpoint.id == checkpoint.id)
        .one()
    )
    assert refreshed_checkpoint.state == "pending"
    assert refreshed_checkpoint.event_payload is None
    old_log_row = pg_db.query(TaskLog).filter(TaskLog.id == old_log.id).one()
    assert old_log_row.status == TaskStatus.TIMEOUT
    fresh_row = pg_db.query(TaskLog).filter(TaskLog.id == fresh_log.id).one()
    assert fresh_row.status == TaskStatus.RUNNING
    session = pg_db.query(VideoSession).filter(VideoSession.id == session_id).one()
    assert session.analysis_status == "sealed"


def test_finalize_session_success_not_applied_when_task_log_terminal(
    pg_db: Session,
) -> None:
    """Case B (terminal CAS): the heartbeat flipped the TaskLog to TIMEOUT,
    so ``finalize_session_success`` with the stale claim reports the
    conflict skip without touching anything.

    The row stays ``timeout`` (no SUCCESS stamps), the append-only
    ``PipelineTransitionLog`` carries no fake ``running -> success``
    edge for that task_log, the session is not transitioned, and no
    ``EventRecord`` replaces happen.
    """
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-ghost")
    session = pg_db.query(VideoSession).filter(VideoSession.id == session_id).one()
    session.analysis_status = "analyzing"
    pg_db.commit()
    # Heartbeat recovery terminalized the row before the worker finished.
    task_log.status = TaskStatus.TIMEOUT
    pg_db.commit()
    guards = _build_guards(task_log)

    result = finalize_session_success(
        pg_db,
        claim=guards,
        session=session,
        task_log=task_log,
        analysis_run_id="test-run",
        file_count=1,
        sub_chunk_count=1,
        priority="hot",
        raw_mp4_num_frames=120,
        parse_modes=["json_object"],
    )

    assert result["skipped"] is True
    assert result["reason"] == "task_log_fencing_conflict"
    assert result["events_created"] == 0
    refreshed = pg_db.query(TaskLog).filter(TaskLog.id == task_log.id).one()
    assert refreshed.status == TaskStatus.TIMEOUT
    assert refreshed.message is None
    assert refreshed.finished_at is None
    assert (
        pg_db.query(PipelineTransitionLog)
        .filter(
            PipelineTransitionLog.aggregate_type == "TaskLog",
            PipelineTransitionLog.aggregate_id == task_log.id,
            PipelineTransitionLog.from_status == "running",
            PipelineTransitionLog.to_status == "success",
        )
        .count()
        == 0
    )
    refreshed_session = pg_db.query(VideoSession).filter(VideoSession.id == session_id).one()
    assert refreshed_session.analysis_status == "analyzing"
    assert pg_db.query(EventRecord).filter(EventRecord.session_id == session_id).count() == 0


def test_failure_marks_checkpoint_failed_and_returns_recovery_signal(
    pg_db: Session,
) -> None:
    """A LLM / parse exception leaves the checkpoint in ``state=error`` and
    finalises the TaskLog as ``FAILED`` so the orchestrator can decide
    between PARTIAL (resume) and FAILED (give up)."""
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-fail")
    guards = _build_guards(task_log)

    sub_chunk = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=("/tmp/fake/clip-0000.mp4",),
    )
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    pg_db.commit()

    exc = RuntimeError("provider failed")
    mark_checkpoint_error(pg_db, claim=guards, checkpoint=checkpoint, error=exc)
    record_recovery_failure(
        pg_db,
        claim=guards,
        error=exc,
        failed_chunk_index=0,
        failed_sub_chunk_index=0,
        last_prompt_text=None,
        last_response_text=None,
        last_raw_response_text=None,
        priority="hot",
        session_id=session_id,
    )
    pg_db.commit()

    refreshed = (
        pg_db.query(SessionAnalysisCheckpoint)
        .filter(SessionAnalysisCheckpoint.id == checkpoint.id)
        .one()
    )
    assert refreshed.state == "error"
    assert refreshed.last_error == "provider failed"
    assert refreshed.error_type == "RuntimeError"

    refreshed_task_log = pg_db.query(TaskLog).filter(TaskLog.id == task_log.id).one()
    assert refreshed_task_log.status == TaskStatus.FAILED
    assert refreshed_task_log.message == "provider failed"
    assert refreshed_task_log.finished_at is not None
    assert refreshed_task_log.detail_json["failed_chunk_index"] == 0
    assert refreshed_task_log.detail_json["failed_sub_chunk_index"] == 0
    assert refreshed_task_log.detail_json["error_type"] == "RuntimeError"

    assert (
        pg_db.query(PipelineTransitionLog)
        .filter(
            PipelineTransitionLog.aggregate_id == session_id,
            PipelineTransitionLog.aggregate_type == "VideoSession",
        )
        .count()
        == 0
    )


# ---------------------------------------------------------------------------
# Resumed run: state=success sub-chunks are skipped
# ---------------------------------------------------------------------------


def test_partial_resume_skips_successful_sub_chunks(pg_db: Session) -> None:
    """When a resumed run calls ``get_or_create_checkpoint`` on a sub-chunk
    that the previous run already wrote ``state=success`` the function
    returns the row untouched so the orchestrator can skip the LLM
    call (no re-charge). A previously-failed sub-chunk stays in
    ``state=error`` so the orchestrator's :func:`mark_checkpoint_processing`
    can flip it back to ``processing`` (via ``RESUMABLE_STATES``) and
    retry only the failed sub-chunks."""
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-resume")
    guards = _build_guards(task_log)

    sub_chunks = [
        SubChunkPlan(
            chunk_index=0,
            sub_chunk_index=index,
            start_offset_seconds=index * 60,
            duration_seconds=60,
            file_paths=(f"/tmp/fake/clip-{index:04d}.mp4",),
        )
        for index in range(3)
    ]

    # First pass: sub-chunk 0 succeeds, sub-chunk 1 fails.
    success_checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunks[0],
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    pg_db.commit()
    write_sub_chunk_checkpoint(
        pg_db,
        claim=guards,
        checkpoint=success_checkpoint,
        recognition_result=_recognition_result(0),
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
    )
    pg_db.commit()

    failed_checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunks[1],
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,BBB"),
    )
    pg_db.commit()
    mark_checkpoint_error(
        pg_db,
        claim=guards,
        checkpoint=failed_checkpoint,
        error=RuntimeError("provider failed"),
    )
    pg_db.commit()

    # Resumed run: the success row is returned untouched so the caller
    # skips the LLM call. The failed row stays in ``state=error`` — the
    # orchestrator checks ``state != 'success'`` to decide whether to
    # call the LLM. A brand-new sub-chunk comes back in ``pending``.
    resumed_success = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunks[0],
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    resumed_failed = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunks[1],
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,BBB"),
    )
    fresh = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunks[2],
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,CCC"),
    )

    assert resumed_success.id == success_checkpoint.id
    assert resumed_success.state == "success"
    assert resumed_success.total_tokens == 15

    assert resumed_failed.id == failed_checkpoint.id
    assert resumed_failed.state == "error"
    assert resumed_failed.last_error == "provider failed"

    assert fresh.id != success_checkpoint.id and fresh.id != failed_checkpoint.id
    assert fresh.state == "pending"


# ---------------------------------------------------------------------------
# write_token_usage — checkpoint -> LLMUsageLog wiring
# ---------------------------------------------------------------------------


def test_write_token_usage_persists_llm_usage_log(pg_db: Session, monkeypatch) -> None:
    """The checkpoint writer can persist the LLMUsageLog row bound to the
    checkpoint via the existing ``record_token_usage`` helper."""
    _, session_id = _seed_source_with_video_files(pg_db, file_count=3, file_duration_seconds=60)
    task_log = _bind_running_task_log(pg_db, session_id=session_id, queue_task_id="q-tok")
    guards = _build_guards(task_log)

    sub_chunk = SubChunkPlan(
        chunk_index=0,
        sub_chunk_index=0,
        start_offset_seconds=0,
        duration_seconds=60,
        file_paths=("/tmp/fake/clip-0000.mp4",),
    )
    checkpoint = get_or_create_checkpoint(
        pg_db,
        session_id=session_id,
        claim=guards,
        sub_chunk=sub_chunk,
        system_prompt="sys",
        user_prompt="user",
        frame_fingerprint=video_mode_frame_fingerprint("data:video/mp4;base64,AAA"),
    )
    pg_db.commit()

    captured: dict[str, object] = {}

    def _fake_record_token_usage(
        db: Session,
        *,
        provider_id: int,
        provider_name_snapshot: str,
        scene: str,
        usage: dict[str, int],
        session_id: int,
        analysis_checkpoint_id: int | None = None,
    ) -> None:
        captured["provider_id"] = provider_id
        captured["provider_name_snapshot"] = provider_name_snapshot
        captured["scene"] = scene
        captured["usage"] = usage
        captured["session_id"] = session_id
        captured["analysis_checkpoint_id"] = analysis_checkpoint_id

    from types import SimpleNamespace

    provider = SimpleNamespace(id=42, provider_name="local")

    write_token_usage(
        pg_db,
        provider=provider,
        checkpoint=checkpoint,
        session_id=session_id,
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        record_token_usage_fn=_fake_record_token_usage,
    )

    assert captured["provider_id"] == 42
    assert captured["provider_name_snapshot"] == "local"
    assert captured["scene"] == "video_analysis"
    assert captured["usage"]["total_tokens"] == 15
    assert captured["session_id"] == session_id
    assert captured["analysis_checkpoint_id"] == checkpoint.id


@pytest.fixture(autouse=True)
def _isolated_video_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Availability checks resolve files under ``VIDEO_ROOT_PATH``."""
    monkeypatch.setattr(settings, "VIDEO_ROOT_PATH", str(tmp_path))
