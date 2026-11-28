"""Task-maintenance heartbeat orchestration — the heartbeat body.

The Celery task in :mod:`src.tasks.task_maintenance` is a thin
delegate. This module owns the whole heartbeat lifetime: it opens a
:func:`task_db_session`, runs the sweep, and keeps the top-level
commit / rollback / failure envelope. Each policy (hot scheduling /
running-lease recovery / orphan-pending recovery / hourly retention +
missing-file sweep) lives in :mod:`src.services.maintenance`; this
module only aggregates their deterministic counters into the heartbeat
report and persists them for the /metrics surface.

Helper names (``datetime``, ``dispatch_hot_builds``,
``mark_missing_video_files``, ...) are module-level imports called
directly; tests that need to stub one monkeypatch the name in this
module's namespace
(``src.orchestration.pipeline.maintenance.X``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.db.session import task_db_session
from src.orchestration.container_holder import get_container
from src.orchestration.daily_summary.attempt_repository import DailySummaryAttemptRepository
from src.services.dispatch.outbox import (
    flush_task_deliveries,
    pending_deliveries,
    replay_retired_outbox,
    retry_failed_deliveries,
)
from src.services.maintenance import (
    cleanup_merged_playback_cache,
    cleanup_old_task_runs,
    dispatch_hot_builds,
    mark_missing_video_files,
    recover_orphan_pending_tasks,
    recover_timed_out_tasks,
)
from src.services.maintenance.running_lease_recovery import (
    DailySummaryTerminalCallback,
    DailySummaryTerminalOutcome,
)

logger = logging.getLogger(__name__)


def make_daily_summary_terminal_callback(db: Any) -> DailySummaryTerminalCallback:
    """Build the lease-sweep → attempt-terminalization bridge.

    The recovery policy (services layer) owns the ``TaskRun`` flip; the
    correlated ``DailySummaryGenerationAttempt`` lives behind the
    application-layer repository the services layer must not import.
    This closure is what the heartbeat injects: it resolves the
    terminalized ``task_run_id`` to the active attempt (if any — a row
    can die before its claim commits) and drives it to ``timed_out`` /
    ``cancelled`` through the repository's guarded transitions. Runs
    inside the sweep's per-row SAVEPOINT on the heartbeat's session;
    the heartbeat owns the single commit.
    """

    def on_daily_summary_terminal(
        task_run_id: int,
        outcome: DailySummaryTerminalOutcome,
    ) -> None:
        repo = DailySummaryAttemptRepository(db)
        attempt = repo.find_active_for_task_run(task_run_id)
        if attempt is None:
            return
        if outcome == "timed_out":
            repo.mark_timed_out(
                int(attempt.id),
                last_error=(
                    f"Recovery sweep terminalized task_run_id={task_run_id} before it reported"
                ),
            )
        else:
            repo.mark_cancelled(
                int(attempt.id),
                last_error=f"Recovery sweep cancelled task_run_id={task_run_id} after lease expiry",
            )

    return on_daily_summary_terminal


def _persist_heartbeat_counters(db: Any, counters: dict[str, int]) -> None:
    """Upsert the heartbeat counters into AppRuntimeState for the /metrics surface.

    The maintenance policies report deterministic per-sweep counters
    (``timed_out`` = leases recovered, ``pending_recovered`` = unleased
    recovered). Persisting them lets the /metrics endpoint surface the
    recovery counters without any cross-process state. Runs inside the
    heartbeat transaction; guarded to be a no-op when the table is not
    present.
    """
    from sqlalchemy import inspect

    from src.models.app_runtime_state import AppRuntimeState
    from src.services.observability.metrics import HEARTBEAT_COUNTERS_KEY

    if db.bind is None or not inspect(db.bind).has_table(AppRuntimeState.__tablename__):
        return
    row = db.query(AppRuntimeState).filter_by(state_key=HEARTBEAT_COUNTERS_KEY).first()
    if row is None:
        db.add(AppRuntimeState(state_key=HEARTBEAT_COUNTERS_KEY, state_value=dict(counters)))
    else:
        row.state_value = dict(counters)


def run_heartbeat() -> dict[str, int]:
    """Run every maintenance policy in turn; report deterministic counters.

    Zero complex branching: each policy call returns a deterministic
    counter, the hourly-only cleanup / missing-file sweeps are gated on
    ``now.minute == 0`` and isolated behind per-policy SAVEPOINTs (a
    failing hourly sweep logs, keeps its counter at 0, and never fails
    the heartbeat), and the final result dict is the contract the
    supervisor / dashboard consumes. On any other policy failure the
    sweep rolls back and re-raises; the per-policy try / except for the
    non-hourly stages lives inside the policy module itself (a single
    bad source cannot poison the hot-build sweep, for example).
    """
    with pending_deliveries() as staged:
        with task_db_session() as db:
            settled = 0
            try:
                now = datetime.now(timezone.utc)
                dispatcher = get_container().dispatcher
                dispatched_hot = dispatch_hot_builds(db, dispatcher=dispatcher)
                leases_recovered = recover_timed_out_tasks(
                    db,
                    now,
                    dispatcher=dispatcher,
                    on_daily_summary_terminal=make_daily_summary_terminal_callback(db),
                )
                pending_recovered = recover_orphan_pending_tasks(db, now, dispatcher=dispatcher)
                redelivered = _redeliver(db)

                logs_deleted = 0
                missing_marked = 0
                if now.minute == 0:
                    # Each hourly sweep gets its own SAVEPOINT: a failure
                    # rolls back only that policy's writes, the counter
                    # stays at 0, and the outer heartbeat transaction
                    # remains usable (never call db.rollback() here — it
                    # would poison the outer transaction and the final
                    # commit). mark_missing_video_files is always
                    # attempted even when retention fails.
                    try:
                        with db.begin_nested():
                            logs_deleted = cleanup_old_task_runs(db, now)
                    except Exception:
                        logger.exception("Retention cleanup failed; heartbeat continues")
                        logs_deleted = 0
                    try:
                        with db.begin_nested():
                            missing_marked = mark_missing_video_files(db)
                    except Exception:
                        logger.exception("Missing-file sweep failed; heartbeat continues")
                        missing_marked = 0
                    # Filesystem-only sweep (no DB writes, hence no
                    # SAVEPOINT). Its result reaches the structured JSON log
                    # inside the policy; the persisted counter dict stays
                    # the frozen dashboard contract.
                    try:
                        cleanup_merged_playback_cache(now)
                    except Exception:
                        logger.exception(
                            "Merged playback cache cleanup failed; heartbeat continues"
                        )

                counters: dict[str, int] = {
                    "dispatched_hot": len(dispatched_hot),
                    "timed_out": leases_recovered,
                    "pending_recovered": pending_recovered,
                    "redelivered": redelivered,
                    "logs_deleted": logs_deleted,
                    "missing_marked": missing_marked,
                }
                _persist_heartbeat_counters(db, counters)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("Heartbeat failed")
                raise
            # Intents collected during this sweep must reach the broker only
            # after the TaskRun/TaskDelivery rows above are committed.
            settled = flush_task_deliveries(db, staged)
    counters["redelivered"] += settled
    return counters


def _redeliver(db: Any) -> int:
    """Re-send dispatch intents the broker never accepted, then replay the ledger."""
    resent = retry_failed_deliveries(db)
    return resent + replay_retired_outbox(db)


__all__ = [
    "_persist_heartbeat_counters",
    "make_daily_summary_terminal_callback",
    "run_heartbeat",
]
