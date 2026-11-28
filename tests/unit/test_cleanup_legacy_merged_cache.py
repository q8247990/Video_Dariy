"""Unit tests for the legacy NAS merged cache cleaner (wave-6 todo 64).

Pure ``tmp_path`` filesystem tests: no database, no settings, no ffmpeg.
Proves the tool deletes ONLY ``<video_root>/session_merged`` (sibling
directories survive) and refuses every path-escape / whitelist / layout
violation without removing anything.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.cleanup_legacy_merged_cache import (
    EXIT_GUARD,
    LEGACY_MERGED_DIRNAME,
    CleanupGuardError,
    cleanup_legacy_merged_cache,
    main,
    resolve_legacy_merged_target,
)


def _build_merged_tree(video_root: Path) -> Path:
    merged = video_root / LEGACY_MERGED_DIRNAME
    (merged / "nested").mkdir(parents=True)
    (merged / "session_1.mp4").write_bytes(b"a" * 10)
    (merged / "nested" / "session_2.mp4").write_bytes(b"b" * 20)
    return merged


def test_deletes_only_target_under_tmp_root(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    merged = _build_merged_tree(video_root)
    # Siblings that must survive: real camera footage and an unrelated cache dir.
    (video_root / "2026010100").mkdir()
    (video_root / "2026010100" / "real_video.mp4").write_bytes(b"v" * 5)
    (video_root / "other_cache").mkdir()
    (video_root / "other_cache" / "keep.bin").write_bytes(b"k" * 7)

    stats = cleanup_legacy_merged_cache(video_root, dry_run=False)

    assert stats["action"] == "deleted"
    assert stats["files"] == 2
    assert stats["dirs"] == 1
    assert stats["bytes"] == 30
    assert not merged.exists()
    assert (video_root / "2026010100" / "real_video.mp4").read_bytes() == b"v" * 5
    assert (video_root / "other_cache" / "keep.bin").read_bytes() == b"k" * 7


def test_dry_run_keeps_target(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    merged = _build_merged_tree(video_root)

    stats = cleanup_legacy_merged_cache(video_root, dry_run=True)

    assert stats["action"] == "would_delete"
    assert stats["bytes"] == 30
    assert merged.is_dir()
    assert (merged / "session_1.mp4").exists()


def test_missing_target_is_noop(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_root.mkdir()

    stats = cleanup_legacy_merged_cache(video_root, dry_run=False)

    assert stats["action"] == "nothing_to_delete"
    assert stats["files"] == 0


def test_symlink_escape_is_refused(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_root.mkdir()
    outside = tmp_path / "outside" / LEGACY_MERGED_DIRNAME
    outside.mkdir(parents=True)
    (outside / "precious.bin").write_bytes(b"p" * 9)
    (video_root / LEGACY_MERGED_DIRNAME).symlink_to(outside, target_is_directory=True)

    with pytest.raises(CleanupGuardError, match="symlink escape"):
        resolve_legacy_merged_target(video_root)
    with pytest.raises(CleanupGuardError):
        cleanup_legacy_merged_cache(video_root, dry_run=False)

    # Nothing outside was touched; the symlink itself survives (refusal ≠ deletion).
    assert (outside / "precious.bin").read_bytes() == b"p" * 9
    assert (video_root / LEGACY_MERGED_DIRNAME).is_symlink()


def test_target_outside_allowed_roots_is_refused(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    merged = _build_merged_tree(video_root)
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()

    with pytest.raises(CleanupGuardError, match="not inside any allowed root"):
        resolve_legacy_merged_target(video_root, [unrelated])

    assert merged.is_dir()


def test_allowed_root_covering_video_root_passes(tmp_path: Path) -> None:
    video_root = tmp_path / "mnt" / "nas" / "videos"
    merged = _build_merged_tree(video_root)

    stats = cleanup_legacy_merged_cache(video_root, [tmp_path / "mnt"], dry_run=True)

    assert stats["action"] == "would_delete"
    assert Path(stats["target"]) == merged.resolve()


def test_filesystem_root_is_refused() -> None:
    with pytest.raises(CleanupGuardError, match="filesystem root"):
        resolve_legacy_merged_target("/")


def test_relative_video_root_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CleanupGuardError, match="absolute path"):
        resolve_legacy_merged_target("relative/videos")


def test_same_named_non_directory_is_refused(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_root.mkdir()
    (video_root / LEGACY_MERGED_DIRNAME).write_bytes(b"not a directory")

    with pytest.raises(CleanupGuardError, match="not a directory"):
        cleanup_legacy_merged_cache(video_root, dry_run=False)

    assert (video_root / LEGACY_MERGED_DIRNAME).is_file()


def test_cli_defaults_to_dry_run_and_deletes_with_yes(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    merged = _build_merged_tree(video_root)

    assert main(["--video-root", str(video_root)]) == 0
    assert merged.is_dir()
    assert main(["--video-root", str(video_root), "--dry-run", "--yes"]) == EXIT_GUARD
    assert merged.is_dir()
    assert main(["--video-root", str(video_root), "--yes"]) == 0
    assert not merged.exists()


def test_cli_refuses_escape_with_guard_exit(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_root.mkdir()
    outside = tmp_path / "outside"
    (outside / LEGACY_MERGED_DIRNAME).mkdir(parents=True)
    (video_root / LEGACY_MERGED_DIRNAME).symlink_to(
        outside / LEGACY_MERGED_DIRNAME, target_is_directory=True
    )

    assert main(["--video-root", str(video_root), "--yes"]) == EXIT_GUARD
    assert (outside / LEGACY_MERGED_DIRNAME).is_dir()
