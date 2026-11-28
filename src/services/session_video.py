from __future__ import annotations

import fcntl
import logging
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.models.video_session_file_rel import VideoSessionFileRel
from src.services.ffmpeg_utils import run_ffmpeg_concat_to_file
from src.services.media_signing import capability_url

logger = logging.getLogger(__name__)


class SessionVideoUnavailableError(ValueError):
    pass


#: Namespace of the merged session playback cache under ``PLAYBACK_CACHE_ROOT``.
#: The other two namespaces in that root are HLS manifests (``session_<id>/``)
#: and sampled frame sets (``frames/``); the retention cleaner only ever
#: touches this one directory.
MERGED_CACHE_DIR_NAME = "session_merged"


def resolve_video_file_path(video_file: VideoFile) -> Path | None:
    root = Path(settings.VIDEO_ROOT_PATH).resolve()
    candidate = Path(video_file.file_path)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    return resolved


def is_video_file_available(video_file: VideoFile) -> bool:
    path = resolve_video_file_path(video_file)
    return path is not None and path.is_file()


def resolve_file_duration_seconds(video_file: VideoFile) -> int:
    duration = video_file.duration_seconds
    if isinstance(duration, (int, float)) and duration > 0:
        return int(duration)
    span = int((video_file.end_time - video_file.start_time).total_seconds())
    return span if span > 0 else 60


def mark_missing_video_file(video_file: VideoFile) -> None:
    if not video_file.file_missing:
        video_file.file_missing = True
        video_file.missing_at = datetime.now(timezone.utc)


def mark_missing_source_video_files(db: Session, source_id: int) -> int:
    marked_count = 0
    video_files = db.query(VideoFile).filter(VideoFile.source_id == source_id).all()
    for video_file in video_files:
        if not is_video_file_available(video_file):
            was_missing = video_file.file_missing
            mark_missing_video_file(video_file)
            marked_count += int(not was_missing)
    return marked_count


def is_file_in_session(db: Session, session_id: int, file_id: int) -> bool:
    """Return ``True`` when ``file_id`` is attached to ``session_id``.

    Used by the media streaming endpoints to reject capability tokens whose
    ``session_parent_id`` scope does not cover the requested file.
    """
    relation = (
        db.query(VideoSessionFileRel)
        .filter(
            VideoSessionFileRel.session_id == session_id,
            VideoSessionFileRel.video_file_id == file_id,
        )
        .first()
    )
    return relation is not None


def build_session_files_availability(
    db: Session, session: VideoSession, *, segment_ttl_seconds: int
) -> tuple[list[dict[str, Any]], str]:
    """Resolve playback availability for every file attached to ``session``.

    Loads the session relations and video files in one batched query and
    returns ``(files_data, availability)``:

    - ``files_data`` carries ``file_id`` / ``file_name`` / ``stream_url`` /
      ``sort_index`` / ``available`` / ``unavailable_reason`` / ``missing_at``;
      ``stream_url`` is only signed for physically available files.
    - ``availability`` is the session rollup: ``available`` / ``partial`` /
      ``unavailable``.
    - Physically missing files are marked (``file_missing`` / ``missing_at``)
      and the mark is committed, preserving the MARK_MISSING contract while
      playback still reports partial availability.
    """
    rels = (
        db.query(VideoSessionFileRel)
        .filter(VideoSessionFileRel.session_id == session.id)
        .order_by(VideoSessionFileRel.sort_index)
        .all()
    )

    video_file_ids = [rel.video_file_id for rel in rels]
    video_files = (
        db.query(VideoFile).filter(VideoFile.id.in_(video_file_ids)).all() if video_file_ids else []
    )
    video_files_by_id = {video_file.id: video_file for video_file in video_files}

    files_data: list[dict[str, Any]] = []
    for rel in rels:
        vf = video_files_by_id.get(rel.video_file_id)
        if vf is None:
            files_data.append(
                {
                    "file_id": rel.video_file_id,
                    "file_name": None,
                    "stream_url": None,
                    "sort_index": rel.sort_index,
                    "available": False,
                    "unavailable_reason": "video_file_record_missing",
                }
            )
            continue
        available = is_video_file_available(vf)
        if not available:
            mark_missing_video_file(vf)
        missing_at: datetime | None = vf.missing_at
        files_data.append(
            {
                "file_id": vf.id,
                "file_name": vf.file_name,
                "stream_url": (
                    capability_url(
                        f"/media/files/{vf.id}/stream",
                        "file",
                        vf.id,
                        segment_ttl_seconds,
                        session.id,
                    )
                    if available
                    else None
                ),
                "sort_index": rel.sort_index,
                "available": available,
                "unavailable_reason": None if available else "physical_file_unavailable",
                "missing_at": missing_at.isoformat() if missing_at else None,
            }
        )

    available_count = sum(1 for file_data in files_data if file_data["available"])
    if available_count != len(files_data):
        db.commit()
    availability = "available"
    if available_count == 0:
        availability = "unavailable"
    elif available_count != len(files_data):
        availability = "partial"
    return files_data, availability


def get_session_video_files(db: Session, session_id: int) -> list[VideoFile]:
    session = db.query(VideoSession).filter(VideoSession.id == session_id).first()
    if not session:
        raise SessionVideoUnavailableError(f"Session {session_id} not found")

    rel_rows = (
        db.query(VideoSessionFileRel)
        .filter(VideoSessionFileRel.session_id == session_id)
        .order_by(VideoSessionFileRel.sort_index.asc())
        .all()
    )
    if not rel_rows:
        raise SessionVideoUnavailableError(f"Session {session_id} has no related video files")

    video_file_ids = [rel.video_file_id for rel in rel_rows]
    video_files = db.query(VideoFile).filter(VideoFile.id.in_(video_file_ids)).all()
    video_files_by_id = {video_file.id: video_file for video_file in video_files}

    files: list[VideoFile] = []
    for rel in rel_rows:
        video = video_files_by_id.get(rel.video_file_id)
        if video is not None:
            if not is_video_file_available(video):
                mark_missing_video_file(video)
            files.append(video)

    if not files:
        raise SessionVideoUnavailableError(f"Session {session_id} has no video file records")
    return files


def get_available_session_video_files(db: Session, session_id: int) -> list[VideoFile]:
    files = get_session_video_files(db, session_id)
    available = [video for video in files if is_video_file_available(video)]
    if not available:
        raise SessionVideoUnavailableError(f"Session {session_id} has no available video files")
    return available


def get_merged_cache_dir() -> Path:
    """Return (creating if needed) the local-disk merged playback cache directory.

    The merged cache lives in the ``session_merged`` namespace of
    ``PLAYBACK_CACHE_ROOT`` — never under ``VIDEO_ROOT_PATH`` (the NAS share
    must not be written to). Unlike the retired NAS layout there is no
    ``/tmp`` fallback: every merged file must sit under one root so the
    retention cleaner can see and bound it.
    """
    merged_dir = Path(settings.PLAYBACK_CACHE_ROOT) / MERGED_CACHE_DIR_NAME
    merged_dir.mkdir(parents=True, exist_ok=True)
    return merged_dir


def get_merged_video_path(session_id: int) -> Path:
    return get_merged_cache_dir() / f"session_{session_id}.mp4"


def _merged_cache_entry_ready(path: Path) -> bool:
    """True when ``path`` is a complete cache entry (flock + tmp-rename make existence atomic)."""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


@contextmanager
def _merged_cache_lock(target_path: Path) -> Iterator[None]:
    """Serialize merges for one target file across processes and threads.

    ``flock`` is held on ``session_<id>.lock``; two racers would otherwise
    both run ffmpeg and write the same ``.tmp.mp4``. The holder's tmp+rename
    makes the entry appear atomically, so the waiter re-checks and returns.
    """
    lock_path = target_path.with_suffix(".lock")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _touch_merged_cache_entry(path: Path) -> None:
    """Refresh ``path``'s mtime as the merged cache's last-use clock.

    Best-effort: the retention cleaner orders LRU eviction by mtime and its
    grace window protects a file being streamed, but a failed touch must
    never fail the playback request itself.
    """
    try:
        os.utime(path, None)
    except OSError as exc:
        logger.debug("could not refresh merged cache entry %s: %s", path, exc)


def ensure_merged_video(db: Session, session_id: int) -> str:
    target_path = get_merged_video_path(session_id)
    if _merged_cache_entry_ready(target_path):
        _touch_merged_cache_entry(target_path)
        return str(target_path)

    video_files = get_available_session_video_files(db, session_id)
    source_paths: list[str] = []
    for video in video_files:
        path = resolve_video_file_path(video)
        if path is not None:
            source_paths.append(str(path))
    if len(source_paths) == 1:
        return source_paths[0]

    with _merged_cache_lock(target_path):
        if _merged_cache_entry_ready(target_path):
            _touch_merged_cache_entry(target_path)
            return str(target_path)
        run_ffmpeg_concat_to_file(source_paths, str(target_path))
        return str(target_path)
