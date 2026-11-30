"""Tests for the frame-sampling value types (src.services.frame_sampling.types)."""

from __future__ import annotations

import pytest

from src.services.frame_sampling import (
    FRAME_SET_SOURCES,
    FrameSample,
    FrameSet,
)


def test_frame_set_applies_default_values() -> None:
    frame_set = FrameSet(frames=(FrameSample(t_seconds=0.0, jpeg_bytes=b"x"),))

    assert frame_set.source == "sampler"
    assert frame_set.elapsed_ms == 0


@pytest.mark.parametrize("source", FRAME_SET_SOURCES)
def test_frame_set_accepts_known_sources(source: str) -> None:
    frame_set = FrameSet(frames=(), source=source)

    assert frame_set.source == source


def test_frame_set_unknown_source_raises_value_error() -> None:
    with pytest.raises(ValueError):
        FrameSet(frames=(), source="mystery")
