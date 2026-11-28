"""Shared constants for the maintenance policy modules.

The maintenance package splits the monolithic
``src/tasks/task_maintenance.py`` heartbeat body (~373 LOC) into
discrete policy modules + a thin aggregator. The constants here are
the per-policy tunables (timeout windows, retention thresholds,
recovery budgets) that several policies share.

Behavioural notes:

* Recovery timeouts must satisfy ``soft_time_limit < RECOVERY_TIMEOUT < hard_time_limit``
  for their task type, so the heartbeat never terminalizes a row whose
  worker is still inside its own time budget — the soft limit fires
  first and the task wrapper finalizes FAILED; the recovery timeout is
  the backstop for a worker that ignores the soft limit, and the hard
  kill bounds it from above.
* ``HOT_BUILD_TIMEOUT_SECONDS = 3500`` — between the global soft limit
  (3300) and the hot task's hard limit (3600).
* ``FULL_BUILD_TIMEOUT_SECONDS = 258900`` — between the FULL task's own
  soft limit (258000) and its hard limit (259200 = 3 days). The global
  soft limit must never apply to a legitimate multi-day FULL.
* ``DAILY_SUMMARY_TIMEOUT_SECONDS = 3350`` — between the summarizer's
  inherited soft limit (3300) and hard limit (3600). The daily-summary
  worker never renews its lease, so a window below the soft limit
  terminalizes live summary work.
* ``ANALYSIS_BASE_TIMEOUT_SECONDS = 600`` — the floor for the
  analysis lease-expiry timeout (the actual value scales with the
  recovery budget: ``ANALYSIS_PROGRESS_GRACE_SECONDS + retry_count * 60``).
  Stays above ``ANALYSIS_LEASE_SECONDS`` (300).
* ``ANALYSIS_RECOVERY_MAX_ATTEMPTS`` — sourced from
  :data:`src.core.config.settings` so operators can tune it via env.
* ``CLEANUP_DAYS = 7`` — the TaskRun retention window. The
  ``daily_summary_attempt`` audit rows outlive this window because
  their FK is ``ON DELETE SET NULL`` rather than ``CASCADE`` /
  ``RESTRICT``. Business facts (``ChatQuery`` / ``LLMUsage``) are not
  logs: no retention window applies to them and the sweep in
  :mod:`.retention` must never target them.
"""

from __future__ import annotations

from datetime import datetime, timedelta

CLEANUP_DAYS: int = 7
HOT_BUILD_TIMEOUT_SECONDS: int = 3500
FULL_BUILD_TIMEOUT_SECONDS: int = 258900  # 3 days - 5 min
ANALYSIS_BASE_TIMEOUT_SECONDS: int = 600
DAILY_SUMMARY_TIMEOUT_SECONDS: int = 3350
ANALYSIS_RETRY_GRACE_SECONDS: int = 60


def cleanup_threshold(now: datetime) -> datetime:
    """Return the wall-clock instant older than which terminal TaskRuns are deleted.

    Helper exposed as a function (rather than a constant) so tests can
    pin ``now`` deterministically.
    """
    return now - timedelta(days=CLEANUP_DAYS)


__all__ = [
    "ANALYSIS_BASE_TIMEOUT_SECONDS",
    "ANALYSIS_RETRY_GRACE_SECONDS",
    "CLEANUP_DAYS",
    "DAILY_SUMMARY_TIMEOUT_SECONDS",
    "FULL_BUILD_TIMEOUT_SECONDS",
    "HOT_BUILD_TIMEOUT_SECONDS",
    "cleanup_threshold",
]
