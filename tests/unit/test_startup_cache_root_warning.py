"""Unit tests for the startup guard on ``PLAYBACK_CACHE_ROOT``.

``_warn_if_playback_cache_under_video_root`` warns (non-fatal) when the
playback cache root is nested inside the video root, so merged playback
caches never silently inflate the NAS video share. The containment check
must be robust to ``..`` and symlinks (both roots are resolved).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

import src.main as main_module
from src.core.config import settings


def _patch_roots(monkeypatch: pytest.MonkeyPatch, video_root: Path, cache_root: Path) -> None:
    monkeypatch.setattr(settings, "VIDEO_ROOT_PATH", str(video_root), raising=False)
    monkeypatch.setattr(settings, "PLAYBACK_CACHE_ROOT", str(cache_root), raising=False)


def test_warns_when_cache_root_inside_video_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    video_root = tmp_path / "videos"
    cache_root = video_root / "hls"
    cache_root.mkdir(parents=True)
    _patch_roots(monkeypatch, video_root, cache_root)

    with caplog.at_level(logging.WARNING, logger=main_module.__name__):
        main_module._warn_if_playback_cache_under_video_root()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert str(video_root) in message
    assert str(cache_root) in message


def test_warns_through_dotdot_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    video_root = tmp_path / "videos"
    cache_root = video_root / "hls"
    cache_root.mkdir(parents=True)
    # Spell the cache root with a ``..`` hop; resolve() must still collapse it.
    tricky_cache_root = tmp_path / "videos" / "sub" / ".." / "hls"
    (tmp_path / "videos" / "sub").mkdir()
    _patch_roots(monkeypatch, video_root, tricky_cache_root)

    with caplog.at_level(logging.WARNING, logger=main_module.__name__):
        main_module._warn_if_playback_cache_under_video_root()

    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_warns_through_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    video_root = tmp_path / "videos"
    cache_root = video_root / "hls"
    cache_root.mkdir(parents=True)
    symlink = tmp_path / "cache_link"
    symlink.symlink_to(cache_root)
    _patch_roots(monkeypatch, video_root, symlink)

    with caplog.at_level(logging.WARNING, logger=main_module.__name__):
        main_module._warn_if_playback_cache_under_video_root()

    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_no_warning_when_cache_root_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    video_root = tmp_path / "videos"
    cache_root = tmp_path / "hls"
    video_root.mkdir()
    cache_root.mkdir()
    _patch_roots(monkeypatch, video_root, cache_root)

    with caplog.at_level(logging.WARNING, logger=main_module.__name__):
        main_module._warn_if_playback_cache_under_video_root()

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_no_warning_when_roots_equal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    _patch_roots(monkeypatch, root, root)

    with caplog.at_level(logging.WARNING, logger=main_module.__name__):
        main_module._warn_if_playback_cache_under_video_root()

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
