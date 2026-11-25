"""Unit tests for the file-level session analysis helpers.

Session analysis is now one file = one sub-chunk; these tests pin that
shape (never merging short files, never splitting a long file).
"""

from __future__ import annotations

import base64
import inspect
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.models.video_session_file_rel import VideoSessionFileRel
from src.models.video_source import VideoSource
from src.services.analysis.plan import build_analysis_plan
from src.services.session_analysis_video import (
    build_file_sub_chunks,
    build_video_data_url,
)


def _seed_session(db: Session, durations: list[int], root: Path) -> VideoSession:
    source = VideoSource(
        source_name="chunk-test",
        camera_name="cam",
        location_name="loc",
        source_type="local_directory",
    )
    db.add(source)
    db.flush()
    start = datetime(2026, 3, 14, 9, 0, 0)
    session = VideoSession(
        source_id=source.id,
        session_start_time=start,
        session_end_time=start + timedelta(seconds=sum(durations)),
        total_duration_seconds=sum(durations),
        analysis_status="sealed",
    )
    db.add(session)
    db.flush()

    base = start
    for index, duration in enumerate(durations):
        file_path = root / f"{index:04d}.mp4"
        file_path.write_bytes(b"\x00\x01")
        video_file = VideoFile(
            source_id=source.id,
            file_name=file_path.name,
            file_path=str(file_path),
            storage_type="local_file",
            file_format="mp4",
            start_time=base,
            end_time=base + timedelta(seconds=duration),
            duration_seconds=duration,
            parse_status="parsed",
        )
        db.add(video_file)
        db.flush()
        db.add(
            VideoSessionFileRel(
                session_id=session.id,
                video_file_id=video_file.id,
                sort_index=index,
            )
        )
        base = base + timedelta(seconds=duration)
    db.commit()
    return session


def test_build_file_sub_chunks_one_per_file(pg_db: Session, tmp_path: Path) -> None:
    session = _seed_session(pg_db, [60, 60, 60], tmp_path)

    sub_chunks = build_file_sub_chunks(pg_db, session.id)

    assert [sub.sub_chunk_index for sub in sub_chunks] == [0, 1, 2]
    assert [sub.chunk_index for sub in sub_chunks] == [0, 0, 0]
    assert [sub.start_offset_seconds for sub in sub_chunks] == [0, 60, 120]
    assert [sub.duration_seconds for sub in sub_chunks] == [60, 60, 60]
    assert all(len(sub.file_paths) == 1 for sub in sub_chunks)


def test_build_file_sub_chunks_never_merges_short_files(pg_db: Session, tmp_path: Path) -> None:
    session = _seed_session(pg_db, [58, 2, 20], tmp_path)

    sub_chunks = build_file_sub_chunks(pg_db, session.id)

    assert len(sub_chunks) == 3
    assert all(len(sub.file_paths) == 1 for sub in sub_chunks)
    assert [sub.duration_seconds for sub in sub_chunks] == [58, 2, 20]
    assert [sub.start_offset_seconds for sub in sub_chunks] == [0, 58, 60]


def test_missing_file_is_skipped_but_keeps_later_offsets(pg_db: Session, tmp_path: Path) -> None:
    """One absent recording must not block the rest of the session.

    The missing file's duration still advances the offset cursor (the
    session clock is physical), and sub-chunk indices keep the original
    file ordinals so a file reappearing later does not renumber existing
    checkpoints.
    """
    session = _seed_session(pg_db, [60, 60, 60], tmp_path)
    (tmp_path / "0001.mp4").unlink()

    sub_chunks = build_file_sub_chunks(pg_db, session.id)

    assert [sub.sub_chunk_index for sub in sub_chunks] == [0, 2]
    assert [sub.start_offset_seconds for sub in sub_chunks] == [0, 120]
    assert [sub.duration_seconds for sub in sub_chunks] == [60, 60]
    missing_row = pg_db.query(VideoFile).filter(VideoFile.file_name == "0001.mp4").one()
    assert missing_row.file_missing is True


def test_one_file_yields_exactly_one_sub_chunk_in_both_payload_modes(
    pg_db: Session, tmp_path: Path
) -> None:
    """One file => exactly one sub-chunk carrying that file's path.

    "No merge, no crop, no slicing" holds in image mode as well as
    video mode: ``build_file_sub_chunks`` / ``build_analysis_plan``
    take no provider or mode argument, so they cannot know the payload
    mode — both payload modes consume the identical file-level plan.
    """
    session = _seed_session(pg_db, [60], tmp_path)
    file_path = str(tmp_path / "0000.mp4")

    sub_chunks = build_file_sub_chunks(pg_db, session.id)

    # No merge, no crop, no slicing: exactly one sub-chunk for the one
    # file, carrying exactly that file's path.
    assert len(sub_chunks) == 1
    assert sub_chunks[0].file_paths == (file_path,)

    # The tuple form is what the analyzer consumes in both payload
    # modes (``SubChunkPlan.file_paths``).
    plan = build_analysis_plan(pg_db, session.id)
    assert len(plan.sub_chunks) == 1
    assert plan.sub_chunks[0].file_paths == (file_path,)

    # The planning functions must not know about payload modes: no
    # provider / mode surface in either signature.
    assert set(inspect.signature(build_file_sub_chunks).parameters) == {"db", "session_id"}
    assert set(inspect.signature(build_analysis_plan).parameters) == {"db", "session_id"}


def test_build_video_data_url_wraps_single_file(tmp_path) -> None:
    mp4_path = tmp_path / "fake.mp4"
    mp4_path.write_bytes(b"\x00\x01\x02\x03")

    url = build_video_data_url(str(mp4_path))

    assert url.startswith("data:video/mp4;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == b"\x00\x01\x02\x03"


@pytest.fixture(autouse=True)
def _isolated_video_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Availability checks resolve files under ``VIDEO_ROOT_PATH``."""
    monkeypatch.setattr(settings, "VIDEO_ROOT_PATH", str(tmp_path))
