"""Retention cleanup — the periodic sweeps of the hourly heartbeat block.

The retention policy runs **once per hour** from the heartbeat aggregator
(when ``now.minute == 0``) and owns exactly two sweeps:

* :func:`cleanup_old_task_runs` — row pruning over the two
  operational-history tables:

  - ``task_run`` rows whose ``created_at`` predates the window **and**
    whose status is terminal (
    :data:`src.services.dispatch.constants.TERMINAL_TASK_STATUSES`).
    Non-terminal (``pending`` / ``running``) rows are **never** deleted
    regardless of age — lease / recovery policies own their lifecycle,
    not retention.
  - terminal (``published`` / ``failed``) ``outbox_event`` rows past the
    same threshold. ``outbox_event`` carries a ``task_run_id`` FK with
    ``ON DELETE SET NULL`` (it used to be ``RESTRICT``, which made every
    hourly heartbeat raise ``ForeignKeyViolation`` and permanently kill
    both the retention and the missing-file sweep), so those rows are
    pruned **before** the TaskRun sweep and the retired delivery ledger
    cannot grow forever. ``daily_summary_attempt`` rows also carry a
    SET NULL FK and outlive the window on purpose (append-only audit).

  **Business facts are not logs and are never cleaned here.** The
  historical "delete old log rows" behaviour is retired together with
  the dropped log tables; nothing may re-add it for the surviving
  business-fact tables:

  - :class:`src.models.chat_query.ChatQuery` is the family Q&A history
    surfaced by the chat history page — a business record, not a log.
  - :class:`src.models.llm_usage.LLMUsage` is the accounting source for
    per-provider daily token quotas
    (:func:`src.services.llm_qos.enforce_token_quota` sums these rows)
    and the usage dashboards — a business record, not a log.

  The threshold is :data:`src.services.maintenance.constants.CLEANUP_DAYS`
  (``7``); ``cleanup_old_task_runs`` accepts ``now`` as an explicit
  parameter so tests can pin the deletion window deterministically.

  The bulk ``DELETE`` uses ``synchronize_session=False`` so SQLAlchemy
  does not try to fetch every matched row into the session's identity
  map.

* :func:`cleanup_merged_playback_cache` — a filesystem-only sweep bounding
  the merged session playback cache (``PLAYBACK_CACHE_ROOT/session_merged``)
  by idle TTL and total size (LRU). It never touches the HLS manifests or
  the frame-sampling caches (different namespaces of the same root) and
  never deletes a file inside the in-use grace window.
"""

from __future__ import annotations

import logging
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.outbox import OutboxEvent
from src.models.task_run import TaskRun
from src.services.dispatch.constants import TERMINAL_TASK_STATUSES
from src.services.maintenance.constants import cleanup_threshold
from src.services.session_video import MERGED_CACHE_DIR_NAME

logger = logging.getLogger(__name__)

#: Outbox lifecycle states that never change again and may be pruned.
TERMINAL_OUTBOX_STATUSES: tuple[str, ...] = ("published", "failed")


def cleanup_old_task_runs(db: Session, now: datetime) -> int:
    """Delete terminal TaskRun rows whose ``created_at`` is older than 7 days.

    Prunes terminal ``outbox_event`` rows past the same threshold first
    so the TaskRun bulk DELETE cannot be blocked by a RESTRICT-style
    reference, then deletes the TaskRun rows. Only the terminal status
    set is eligible; ``pending`` / ``running`` rows survive any age.
    Business facts (``ChatQuery`` / ``LLMUsage``) are deliberately
    outside this sweep — see the module docstring. Returns the
    deterministic count of deleted ``task_run`` rows (the heartbeat
    aggregator reports it as ``logs_deleted``).
    """
    threshold = cleanup_threshold(now)
    outbox_deleted = (
        db.query(OutboxEvent)
        .filter(
            OutboxEvent.created_at < threshold,
            OutboxEvent.status.in_(TERMINAL_OUTBOX_STATUSES),
        )
        .delete(synchronize_session=False)
    )
    outbox_deleted = int(outbox_deleted or 0)
    if outbox_deleted:
        logger.info(
            "Retention deleted %s terminal outbox_event rows older than %s",
            outbox_deleted,
            threshold,
        )
    # Terminal-only: the status filter is the load-bearing guard that
    # keeps live (pending/running) runs out of the sweep. ChatQuery and
    # LLMUsage are business facts (chat history / token-quota
    # accounting), not logs — they are intentionally absent here.
    deleted = (
        db.query(TaskRun)
        .filter(
            TaskRun.created_at < threshold,
            TaskRun.status.in_(TERMINAL_TASK_STATUSES),
        )
        .delete(synchronize_session=False)
    )
    return int(deleted or 0)


def _merged_entry_lstat(path: Path) -> os.stat_result | None:
    """``lstat`` for one merged-cache entry; ``None`` when it raced away."""
    try:
        return path.lstat()
    except OSError:
        return None


def _unlink_merged_entry(path: Path) -> int:
    """Delete one cache file; return its size on success, ``0`` otherwise.

    An individual failure (permission, concurrent disappearance) must not
    abort the sweep — the next hourly run gets another chance.
    """
    entry_stat = _merged_entry_lstat(path)
    size = int(entry_stat.st_size) if entry_stat is not None else 0
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("merged playback cache delete failed for %s: %s", path, exc)
        return 0
    return size


def _scan_merged_entries(merged_dir: Path) -> list[tuple[Path, datetime, int]]:
    """Top-level regular files of ``merged_dir`` as ``(path, mtime, size)``.

    ``*.lock`` files (the per-target merge flock anchors) are never
    included — unlinking one would silently split mutual exclusion across
    inodes. Subdirectories are skipped, never descended, which is also
    why the HLS / frames namespaces (outside this directory) are safe.
    """
    entries: list[tuple[Path, datetime, int]] = []
    for path in sorted(merged_dir.iterdir()):
        if path.name.endswith(".lock"):
            continue
        entry_stat = _merged_entry_lstat(path)
        if entry_stat is None or not stat.S_ISREG(entry_stat.st_mode):
            continue
        entries.append(
            (
                path,
                datetime.fromtimestamp(entry_stat.st_mtime, tz=timezone.utc),
                int(entry_stat.st_size),
            )
        )
    return entries


def _delete_expired_merged_entries(
    entries: list[tuple[Path, datetime, int]],
    ttl_cutoff: datetime,
    grace_cutoff: datetime,
) -> tuple[int, int, list[tuple[Path, datetime, int]]]:
    """TTL sweep; returns ``(deleted, freed_bytes, survivors)``.

    The grace window overrides the TTL: an entry idle past the TTL but
    modified inside the grace window survives (both cutoffs must be
    passed).
    """
    deleted = 0
    freed_bytes = 0
    survivors: list[tuple[Path, datetime, int]] = []
    for path, mtime, size in entries:
        if mtime <= ttl_cutoff and mtime <= grace_cutoff:
            freed_bytes += _unlink_merged_entry(path)
            deleted += 1
        else:
            survivors.append((path, mtime, size))
    return deleted, freed_bytes, survivors


def _evict_merged_lru(
    survivors: list[tuple[Path, datetime, int]],
    cap: int,
    grace_cutoff: datetime,
) -> tuple[int, int, int]:
    """LRU sweep over the TTL survivors; returns ``(deleted, freed, total_left)``.

    Oldest-mtime-first, entries still inside the grace window are skipped.
    When only protected entries remain the cap is deliberately exceeded
    (never delete a file that could be streaming) and the caller warns.
    """
    total_bytes = sum(size for _, _, size in survivors)
    deleted = 0
    freed_bytes = 0
    if total_bytes <= cap:
        return 0, 0, total_bytes
    for path, mtime, size in sorted(survivors, key=lambda entry: entry[1]):
        if total_bytes <= cap:
            break
        if mtime > grace_cutoff:
            continue
        freed_bytes += _unlink_merged_entry(path)
        deleted += 1
        total_bytes -= size
    return deleted, freed_bytes, total_bytes


def cleanup_merged_playback_cache(
    now: datetime,
    *,
    cache_root: Path | str | None = None,
    ttl_seconds: int | None = None,
    max_bytes: int | None = None,
    grace_seconds: int | None = None,
) -> int:
    """Bound the merged playback cache by idle TTL and total size (LRU).

    Scans **only** ``<cache_root>/session_merged`` (one directory level, no
    recursion), so the HLS manifests and the frame-sampling caches that live
    in sibling namespaces of ``PLAYBACK_CACHE_ROOT`` are never touched.
    ``now`` is explicit (same convention as :func:`cleanup_old_task_runs`)
    so tests pin the window deterministically; ``cache_root`` /
    ``ttl_seconds`` / ``max_bytes`` / ``grace_seconds`` default to
    ``settings`` (see the ``src.core.config`` module docstring).

    Entry clock is **mtime**, which ``ensure_merged_video`` refreshes on
    every stream, so age means "idle time":

    * TTL: entries idle for at least ``ttl_seconds`` are deleted.
    * LRU: while the surviving total exceeds ``max_bytes``, entries are
      deleted oldest-mtime-first.
    * Grace: entries modified less than ``grace_seconds`` ago are skipped
      by **both** sweeps — a file being streamed, or a merge still
      writing its tmp file, is never deleted. (On Linux an already-open fd
      would survive an unlink anyway; the grace window additionally keeps
      the *path* stable for follow-up range requests.)

    Returns the number of deleted files.
    """
    root = Path(cache_root) if cache_root is not None else Path(settings.PLAYBACK_CACHE_ROOT)
    ttl = settings.MERGED_CACHE_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
    cap = settings.MERGED_CACHE_MAX_BYTES if max_bytes is None else int(max_bytes)
    grace = settings.MERGED_CACHE_GRACE_SECONDS if grace_seconds is None else int(grace_seconds)

    merged_dir = root / MERGED_CACHE_DIR_NAME
    if not merged_dir.is_dir():
        return 0

    deleted, freed_bytes, survivors = _delete_expired_merged_entries(
        _scan_merged_entries(merged_dir),
        now - timedelta(seconds=ttl),
        now - timedelta(seconds=grace),
    )
    evicted, lru_freed, total_left = _evict_merged_lru(
        survivors, cap, now - timedelta(seconds=grace)
    )
    deleted += evicted
    freed_bytes += lru_freed
    if deleted:
        logger.info(
            "Merged playback cache cleanup deleted %s file(s), freed %s bytes "
            "(ttl=%ss cap=%ss grace=%ss)",
            deleted,
            freed_bytes,
            ttl,
            cap,
            grace,
        )
    if total_left > cap:
        logger.warning(
            "merged playback cache still %s bytes over the %s byte cap "
            "after LRU eviction (all remaining entries are inside the "
            "%s second in-use grace window)",
            total_left - cap,
            cap,
            grace,
        )
    return deleted


__all__ = [
    "TERMINAL_OUTBOX_STATUSES",
    "cleanup_merged_playback_cache",
    "cleanup_old_task_runs",
]
