"""Wave-6 merged playback cache: local root, lock, TTL, LRU, grace window.

DB-backed cases (``pg_db``, real PostgreSQL) freeze where ``ensure_merged_video``
writes and its cache-hit semantics; filesystem cases drive
``cleanup_merged_playback_cache`` against pinned ``now`` with no DB at all.
The concurrency case stubs the DB seam (SQLAlchemy sessions are not
thread-safe) to exercise the flock + double-check mechanism itself.
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.models.video_session_file_rel import VideoSessionFileRel
from src.models.video_source import VideoSource
from src.services.maintenance.retention import cleanup_merged_playback_cache
from src.services.session_video import MERGED_CACHE_DIR_NAME, ensure_merged_video

PINNED_NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def cache_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """把 ``VIDEO_ROOT_PATH`` 与 ``PLAYBACK_CACHE_ROOT`` 切到互不包含的隔离目录。"""
    video_root = tmp_path / "videos"
    cache_root = tmp_path / "cache"
    video_root.mkdir()
    cache_root.mkdir()
    monkeypatch.setattr(settings, "VIDEO_ROOT_PATH", str(video_root))
    monkeypatch.setattr(settings, "PLAYBACK_CACHE_ROOT", str(cache_root))
    return video_root, cache_root


def _seed_session(db: Session, file_paths: list[Path]) -> int:
    source = VideoSource(
        source_name="merged-cache",
        camera_name="cam",
        location_name="loc",
        source_type="local_directory",
    )
    db.add(source)
    db.flush()
    session = VideoSession(
        source_id=source.id,
        session_start_time=datetime(2026, 3, 14, 8, 0, 0),
        session_end_time=datetime(2026, 3, 14, 8, 2, 0),
        total_duration_seconds=120,
        analysis_status="sealed",
    )
    db.add(session)
    db.flush()
    for index, file_path in enumerate(file_paths):
        video_file = VideoFile(
            source_id=source.id,
            file_name=file_path.name,
            file_path=str(file_path),
            storage_type="local_file",
            file_format="mp4",
            start_time=datetime(2026, 3, 14, 8, index, 0),
            end_time=datetime(2026, 3, 14, 8, index + 1, 0),
            duration_seconds=60,
            parse_status="parsed",
        )
        db.add(video_file)
        db.flush()
        db.add(
            VideoSessionFileRel(
                session_id=session.id, video_file_id=video_file.id, sort_index=index
            )
        )
    db.commit()
    return session.id


def _two_clips(video_root: Path) -> list[Path]:
    paths = []
    for name in ("0800.mp4", "0801.mp4"):
        path = video_root / name
        path.write_bytes(b"clip-" + name.encode())
        paths.append(path)
    return paths


def _age_file(path: Path, age_seconds: float, now: datetime = PINNED_NOW) -> None:
    stamp = (now - timedelta(seconds=age_seconds)).timestamp()
    os.utime(path, (stamp, stamp))


def _merged_names(cache_root: Path) -> list[str]:
    merged_dir = cache_root / MERGED_CACHE_DIR_NAME
    return sorted(p.name for p in merged_dir.iterdir())


# ---------------------------------------------------------------------------
# ensure_merged_video: location, hit semantics, concurrency
# ---------------------------------------------------------------------------


def test_merged_cache_written_under_playback_cache_root(
    pg_db: Session, cache_workspace: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    video_root, cache_root = cache_workspace
    session_id = _seed_session(pg_db, _two_clips(video_root))

    def fake_concat(source_paths: list[str], output_path: str, timeout: int = 300) -> None:
        assert len(source_paths) == 2
        Path(output_path).write_bytes(b"merged-payload")

    monkeypatch.setattr("src.services.session_video.run_ffmpeg_concat_to_file", fake_concat)

    path = ensure_merged_video(pg_db, session_id)

    assert Path(path) == cache_root / MERGED_CACHE_DIR_NAME / f"session_{session_id}.mp4"
    assert Path(path).read_bytes() == b"merged-payload"
    assert not (video_root / MERGED_CACHE_DIR_NAME).exists()
    assert _merged_names(cache_root) == sorted(
        [f"session_{session_id}.mp4", f"session_{session_id}.lock"]
    )


def test_merged_cache_hit_refreshes_recency_without_ffmpeg(
    pg_db: Session, cache_workspace: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    video_root, cache_root = cache_workspace
    session_id = _seed_session(pg_db, _two_clips(video_root))
    target = cache_root / MERGED_CACHE_DIR_NAME / f"session_{session_id}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"cached")
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=3)).timestamp()
    os.utime(target, (old_stamp, old_stamp))

    def _unexpected_ffmpeg(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cache hit must not invoke ffmpeg")

    monkeypatch.setattr("src.services.session_video.run_ffmpeg_concat_to_file", _unexpected_ffmpeg)

    path = ensure_merged_video(pg_db, session_id)

    assert path == str(target)
    last_used = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc)
    idle_seconds = (datetime.now(timezone.utc) - last_used).total_seconds()
    assert 0 <= idle_seconds < 60


def test_merged_cache_single_available_file_bypasses_cache(
    pg_db: Session, cache_workspace: tuple[Path, Path]
) -> None:
    video_root, cache_root = cache_workspace
    only = video_root / "only.mp4"
    only.write_bytes(b"single")
    session_id = _seed_session(pg_db, [only])

    path = ensure_merged_video(pg_db, session_id)

    assert path == str(only)
    assert _merged_names(cache_root) == []


def test_merged_cache_concurrent_merge_produces_single_file(
    cache_workspace: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two racing merges yield exactly one file and exactly one ffmpeg run.

    The DB seam is stubbed (sessions are not thread-safe); the mechanism
    under test is the flock + post-lock re-check around the concat.
    """
    video_root, cache_root = cache_workspace
    monkeypatch.setattr(
        "src.services.session_video.get_available_session_video_files",
        lambda db, session_id: [SimpleNamespace(), SimpleNamespace()],
    )
    monkeypatch.setattr(
        "src.services.session_video.resolve_video_file_path",
        lambda vf: video_root / "clip.mp4",
    )

    calls: list[str] = []
    concat_entered = threading.Event()

    def slow_concat(source_paths: list[str], output_path: str, timeout: int = 300) -> None:
        calls.append(threading.current_thread().name)
        concat_entered.set()
        Path(output_path).write_bytes(b"merged-payload")

    monkeypatch.setattr("src.services.session_video.run_ffmpeg_concat_to_file", slow_concat)

    results: list[str] = []

    def worker() -> None:
        if threading.current_thread().name == "merger-b":
            # Only race for the flock once merger-a demonstrably holds it
            # and is inside the concat — no wall-clock staging.
            assert concat_entered.wait(timeout=10)
        results.append(ensure_merged_video(None, 42))  # type: ignore[arg-type]

    first = threading.Thread(target=worker, name="merger-a")
    first.start()
    second = threading.Thread(target=worker, name="merger-b")
    second.start()
    first.join(timeout=10)
    second.join(timeout=10)

    assert len(results) == 2
    assert calls == ["merger-a"]
    assert len(results[0]) > 0 and results[0] == results[1]
    assert Path(results[0]).read_bytes() == b"merged-payload"
    assert list((cache_root / MERGED_CACHE_DIR_NAME).glob("*.mp4")) == [Path(results[0])]


# ---------------------------------------------------------------------------
# cleanup_merged_playback_cache: TTL, LRU, grace, scope guards
# ---------------------------------------------------------------------------


def _merged_dir(cache_root: Path) -> Path:
    merged_dir = cache_root / MERGED_CACHE_DIR_NAME
    merged_dir.mkdir(parents=True, exist_ok=True)
    return merged_dir


def test_merged_cache_ttl_sweep_deletes_expired_only(tmp_path: Path) -> None:
    merged_dir = _merged_dir(tmp_path)
    expired = merged_dir / "session_1.mp4"
    expired.write_bytes(b"x" * 100)
    _age_file(expired, 90_000)
    stale_tmp = merged_dir / "session_9.mp4.tmp.mp4"
    stale_tmp.write_bytes(b"y" * 100)
    _age_file(stale_tmp, 90_000)
    fresh = merged_dir / "session_2.mp4"
    fresh.write_bytes(b"z" * 100)
    _age_file(fresh, 3_600)

    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=10**9, grace_seconds=60
    )

    assert deleted == 2
    assert not expired.exists()
    assert not stale_tmp.exists()
    assert fresh.exists()


def test_merged_cache_lru_evicts_oldest_over_cap(tmp_path: Path) -> None:
    merged_dir = _merged_dir(tmp_path)
    sizes = {"session_1.mp4": 100, "session_2.mp4": 100, "session_3.mp4": 100}
    ages = {"session_1.mp4": 3_000, "session_2.mp4": 2_000, "session_3.mp4": 1_000}
    for name, size in sizes.items():
        path = merged_dir / name
        path.write_bytes(b"x" * size)
        _age_file(path, ages[name])

    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=250, grace_seconds=60
    )

    assert deleted == 1
    assert not (merged_dir / "session_1.mp4").exists()
    assert (merged_dir / "session_2.mp4").exists()
    assert (merged_dir / "session_3.mp4").exists()


def test_merged_cache_grace_window_protects_in_use_file(tmp_path: Path) -> None:
    """Over-cap pressure evicts the idle file and never the just-streamed one."""
    merged_dir = _merged_dir(tmp_path)
    idle = merged_dir / "session_1.mp4"
    idle.write_bytes(b"x" * 100)
    _age_file(idle, 5_000)
    streaming = merged_dir / "session_2.mp4"
    streaming.write_bytes(b"y" * 100)
    _age_file(streaming, 5)

    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=120, grace_seconds=60
    )

    assert deleted == 1
    assert not idle.exists()
    assert streaming.exists()

    deleted_again = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=40, grace_seconds=60
    )
    assert deleted_again == 0
    assert streaming.exists()

    expired_but_hot = merged_dir / "session_3.mp4"
    expired_but_hot.write_bytes(b"z" * 10)
    _age_file(expired_but_hot, 5)
    deleted_ttl = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=1, max_bytes=10**9, grace_seconds=60
    )
    assert deleted_ttl == 0
    assert expired_but_hot.exists()


def test_merged_cache_cleaner_skips_lock_hls_and_frames(tmp_path: Path) -> None:
    merged_dir = _merged_dir(tmp_path)
    expired = merged_dir / "session_1.mp4"
    expired.write_bytes(b"x" * 10)
    _age_file(expired, 90_000)
    lock = merged_dir / "session_1.lock"
    lock.write_bytes(b"")
    _age_file(lock, 90_000)

    hls_index = tmp_path / "session_5" / "index.m3u8"
    hls_index.parent.mkdir(parents=True)
    hls_index.write_text("#EXTM3U\n")
    _age_file(hls_index, 90_000)
    frames_file = tmp_path / "frames" / "hash" / "sig" / "policy" / "frames.json"
    frames_file.parent.mkdir(parents=True)
    frames_file.write_text("{}")
    _age_file(frames_file, 90_000)

    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=10**9, grace_seconds=60
    )

    assert deleted == 1
    assert not expired.exists()
    assert lock.exists()
    assert hls_index.exists()
    assert frames_file.exists()
    assert (tmp_path / "session_5").is_dir()
    assert (tmp_path / "frames").is_dir()


def test_merged_cache_cleaner_preserves_stale_lock_files(tmp_path: Path) -> None:
    merged_dir = _merged_dir(tmp_path)
    lock = merged_dir / "session_1.lock"
    lock.write_bytes(b"")
    _age_file(lock, 90_000)

    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=1, grace_seconds=0
    )

    assert deleted == 0
    assert lock.exists()


def test_merged_cache_cleaner_ignores_nested_directories(tmp_path: Path) -> None:
    merged_dir = _merged_dir(tmp_path)
    nested = merged_dir / "session_7" / "deep.mp4"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"x" * 10)
    _age_file(nested, 90_000)
    _age_file(nested.parent, 90_000)

    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=86_400, max_bytes=1, grace_seconds=60
    )

    assert deleted == 0
    assert nested.exists()
    assert nested.parent.is_dir()


def test_merged_cache_cleaner_noop_when_dir_missing(tmp_path: Path) -> None:
    deleted = cleanup_merged_playback_cache(
        PINNED_NOW, cache_root=tmp_path, ttl_seconds=1, grace_seconds=0
    )
    assert deleted == 0


def test_merged_cache_cleaner_uses_settings_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PLAYBACK_CACHE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "MERGED_CACHE_TTL_SECONDS", 10)
    monkeypatch.setattr(settings, "MERGED_CACHE_MAX_BYTES", 10**9)
    monkeypatch.setattr(settings, "MERGED_CACHE_GRACE_SECONDS", 0)
    merged_dir = _merged_dir(tmp_path)
    old = merged_dir / "session_1.mp4"
    old.write_bytes(b"x" * 10)
    _age_file(old, 60)

    assert cleanup_merged_playback_cache(PINNED_NOW) == 1
    assert not old.exists()
