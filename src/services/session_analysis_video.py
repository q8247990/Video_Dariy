"""File-level session analysis helpers.

Session analysis treats every video file as exactly one work unit:
**one file per sub-chunk, one vision-model call per sub-chunk**. The
historical two-level split — a 600 s ``SessionVideoChunk`` layer that
was then packed into ``<= 60 s`` sub-chunks with a cross-file
``ffmpeg concat`` fallback — was removed: the 600 s layer never
reached the model, and the packing merged short files into a single
call.

Payloads are always ``data:video/mp4`` with a ``num_frames`` hint
(``RAW_MP4_NUM_FRAMES``). The historical keyframe path lives only in
ADR ``0009-remove-keyframe-pipeline.md``; nothing here imports ``cv2``
or ``numpy``.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from src.services.session_video import (
    get_session_video_files,
    is_video_file_available,
    resolve_file_duration_seconds,
)

if TYPE_CHECKING:
    pass


@dataclass(frozen=True)
class SubChunkPlan:
    """One work unit: a single video file and its session-relative span.

    This is the single plan-item type; the former mutable ``SubChunk``
    build type and its conversion step are gone. ``file_paths`` is a tuple
    so a frozen plan cannot be mutated by consumers.

    ``chunk_index`` is retained (always ``0``) so the persisted
    ``session_analysis_checkpoint`` work key keeps its existing
    ``(session_id, analysis_run_id, chunk_index, sub_chunk_index)``
    shape without a schema migration; ``sub_chunk_index`` is the file's
    ordinal position inside the session.

    ``duration_source`` records the provenance of
    :attr:`duration_seconds`: ``"probe"`` when it is the ffprobe-measured
    ``VideoFile.duration_seconds`` stored at scan time, ``"fallback"`` when
    that column is NULL (or non-positive) and the value was derived from
    the file's time span / the 60 s fallback instead. Image-mode frame
    plans persist it in ``TaskLog.detail_json["frame_plan"]`` so an
    operator can see when a budget was computed from an unmeasured
    duration. It is deliberately NOT part of the checkpoint / run-id
    fingerprint payloads: a duration re-measurement does not by itself
    invalidate stored checkpoints, and ``PLAN_VERSION`` stays at ``2``.
    """

    chunk_index: int
    sub_chunk_index: int
    start_offset_seconds: int
    duration_seconds: int
    file_paths: tuple[str, ...]
    duration_source: str = "probe"


def build_file_sub_chunks(db: Session, session_id: int) -> list[SubChunkPlan]:
    """Return one :class:`SubChunkPlan` per session video file, in order.

    Each sub-chunk carries exactly one file path and the session-relative
    start offset accumulated from the preceding files' durations. No file
    is ever split and no two files are ever merged.
    """
    # Missing files are skipped (and flagged ``file_missing`` by
    # ``get_session_video_files``) so one absent recording cannot block the
    # files that are still on disk. Their durations still advance the
    # offset cursor, because the session clock is physical: file N+1 starts
    # where file N ended whether or not file N is readable. Sub-chunk
    # indices keep the original file ordinals so a file reappearing on a
    # re-run does not renumber (and invalidate) existing checkpoints.
    video_files = get_session_video_files(db, session_id)
    sub_chunks: list[SubChunkPlan] = []
    accumulated_offset = 0
    for index, video_file in enumerate(video_files):
        if not video_file.file_path:
            raise ValueError(f"Video file path is empty: {video_file.id}")
        duration_seconds = resolve_file_duration_seconds(video_file)
        if not is_video_file_available(video_file):
            accumulated_offset += duration_seconds
            continue
        # Mirrors ``resolve_file_duration_seconds``: the stored value is only
        # "probe" provenance when it is positive; NULL / non-positive falls
        # back to the time span (or the 60 s floor), hence "fallback".
        stored_duration = video_file.duration_seconds
        duration_source = (
            "probe" if stored_duration is not None and stored_duration > 0 else "fallback"
        )
        sub_chunks.append(
            SubChunkPlan(
                chunk_index=0,
                sub_chunk_index=index,
                start_offset_seconds=accumulated_offset,
                duration_seconds=duration_seconds,
                file_paths=(video_file.file_path,),
                duration_source=duration_source,
            )
        )
        accumulated_offset += duration_seconds
    if not sub_chunks:
        raise ValueError(f"Session {session_id} has no playable video files")
    return sub_chunks


def build_video_data_url(file_path: str) -> str:
    """Read one mp4 from disk and wrap it as a ``data:video/mp4`` URL."""
    video_bytes = Path(file_path).read_bytes()
    if not video_bytes:
        raise ValueError(f"video file {file_path} produced empty video bytes")
    video_base64 = base64.b64encode(video_bytes).decode("utf-8")
    return f"data:video/mp4;base64,{video_base64}"


__all__ = [
    "SubChunkPlan",
    "build_file_sub_chunks",
    "build_video_data_url",
]
