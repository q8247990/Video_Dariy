"""Wire-fidelity tests for the shared ``frame_sampling_contract`` package (todo 61).

These pin the contract to the two definitions it replaces —
``sampler/app/main.py`` (``SampleRequest`` / ``FrameOut`` / ``SampleResponse``)
and ``src/infrastructure/frame_sampler/client.py`` (``_build_request_body``
key order + ``_parse_frames`` / ``_parse_response`` strictness) — so todo 62's
migration can only swap implementations, never semantics.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest
from frame_sampling_contract import (
    SAMPLING_MODES,
    FrameOut,
    SampleRequest,
    SamplerError,
    SampleResponse,
)
from pydantic import ValidationError

SAMPLE_B64 = base64.b64encode(b"\xff\xd8 fake jpeg \xff\xd9").decode("ascii")

#: Historical ``FrameSamplerClient._build_request_body`` insertion order —
#: the byte order every ``/sample`` request has carried on the wire.
EXPECTED_REQUEST_KEYS: tuple[str, ...] = (
    "video_path",
    "probe_fps",
    "min_frames",
    "max_frames",
    "max_edge",
    "jpeg_quality",
    "mode",
    "dedupe_phash_distance",
    "window_pre_seconds",
    "window_post_seconds",
    "max_event_windows",
    "mad_threshold",
    "periodic_anchor_seconds",
    "activity_gate",
    "static_change_ratio",
    "static_max_frames",
)


def _frame(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"t_seconds": 0.0, "jpeg_base64": SAMPLE_B64}
    payload.update(overrides)
    return payload


def _body(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"frames": [_frame()], "elapsed_ms": 5}
    payload.update(overrides)
    return payload


class TestSampleRequest:
    def test_dump_key_order_matches_legacy_request_body(self) -> None:
        body = SampleRequest(video_path="/data/videos/clip.mp4").model_dump()

        assert tuple(body) == EXPECTED_REQUEST_KEYS

    def test_wire_defaults_match_sampler_service(self) -> None:
        body = SampleRequest(video_path="/data/videos/clip.mp4").model_dump()

        assert body["probe_fps"] == 2.0
        assert body["min_frames"] == 4
        assert body["max_frames"] == 120
        assert body["max_edge"] == 640
        assert body["jpeg_quality"] == 85
        assert body["mode"] == "uniform"
        assert body["dedupe_phash_distance"] is None
        assert body["window_pre_seconds"] == 5.0
        assert body["window_post_seconds"] == 10.0
        assert body["max_event_windows"] == 4
        assert body["mad_threshold"] == 1.0
        assert body["periodic_anchor_seconds"] == 8.0
        assert body["activity_gate"] is True
        assert body["static_change_ratio"] == 0.05
        assert body["static_max_frames"] == 2

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("video_path", ""),
            ("probe_fps", 0.0),
            ("min_frames", 0),
            ("max_frames", 0),
            ("max_edge", 0),
            ("jpeg_quality", 0),
            ("jpeg_quality", 101),
            ("mode", "baseline"),
            ("dedupe_phash_distance", -1),
            ("window_pre_seconds", -0.1),
            ("window_post_seconds", -0.1),
            ("max_event_windows", 0),
            ("mad_threshold", -1.0),
            ("periodic_anchor_seconds", -1.0),
            ("static_change_ratio", 1.5),
            ("static_max_frames", 0),
            ("static_max_frames", 61),
        ],
    )
    def test_rejects_out_of_range_fields(self, field: str, value: Any) -> None:
        kwargs: dict[str, Any] = {"video_path": "/data/videos/clip.mp4"}
        kwargs[field] = value

        with pytest.raises(ValidationError):
            SampleRequest(**kwargs)

    def test_max_edge_and_dedupe_threshold_are_optional(self) -> None:
        request = SampleRequest(
            video_path="/data/videos/clip.mp4",
            max_edge=None,
            dedupe_phash_distance=None,
        )

        body = request.model_dump()
        assert body["max_edge"] is None
        assert body["dedupe_phash_distance"] is None

    def test_ignores_unknown_fields(self) -> None:
        request = SampleRequest(
            video_path="/data/videos/clip.mp4",
            legacy_key="ignored",
        )

        assert "legacy_key" not in request.model_dump()


class TestModes:
    def test_modes_match_wire_literal(self) -> None:
        assert SAMPLING_MODES == ("uniform", "dedupe", "event", "keyframe")

        for mode in SAMPLING_MODES:
            request = SampleRequest(video_path="/data/videos/clip.mp4", mode=mode)  # type: ignore[arg-type]
            assert request.mode == mode


class TestSampleResponse:
    def test_parses_frames_and_ignores_legacy_extra_keys(self) -> None:
        response = SampleResponse.model_validate(
            _body(
                frames=[
                    _frame(t_seconds=0, jpeg_base64=SAMPLE_B64, extra="x"),
                    _frame(t_seconds=20.5),
                    _frame(t_seconds=20.5),
                ],
                candidates=[{"start": 0.0, "end": 1.0}],
                duration_seconds=120.0,
            )
        )

        assert isinstance(response.frames[0], FrameOut)
        assert response.frames[1].t_seconds == 20.5
        assert response.elapsed_ms == 5

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"elapsed_ms": 5}, id="frames-missing"),
            pytest.param({"frames": "nope", "elapsed_ms": 5}, id="frames-not-a-list"),
            pytest.param({"frames": [{}], "elapsed_ms": 5}, id="frame-empty-object"),
            pytest.param({"frames": [{"t_seconds": 0.0}], "elapsed_ms": 5}, id="jpeg-missing"),
            pytest.param(_body(frames=[{"jpeg_base64": SAMPLE_B64}]), id="t-seconds-missing"),
            pytest.param(_body(frames=[_frame(t_seconds=-0.5)]), id="t-seconds-negative"),
            pytest.param(_body(frames=[_frame(t_seconds="soon")]), id="t-seconds-string"),
            pytest.param(_body(frames=[_frame(t_seconds=True)]), id="t-seconds-bool"),
            pytest.param(_body(frames=[_frame(t_seconds=None)]), id="t-seconds-none"),
            pytest.param(_body(frames=[_frame(t_seconds=float("nan"))]), id="t-seconds-nan"),
            pytest.param(_body(frames=[_frame(t_seconds=float("inf"))]), id="t-seconds-inf"),
            pytest.param(
                _body(frames=[_frame(t_seconds=10.0), _frame(t_seconds=5.0)]),
                id="t-seconds-decreasing",
            ),
            pytest.param(
                _body(frames=[_frame(jpeg_base64="!!!not-base64")]),
                id="jpeg-invalid-base64",
            ),
            pytest.param(_body(frames=[_frame(jpeg_base64=123)]), id="jpeg-not-a-string"),
            pytest.param({"frames": [_frame()]}, id="elapsed-missing"),
            pytest.param(_body(elapsed_ms=True), id="elapsed-bool"),
            pytest.param(_body(elapsed_ms=12.0), id="elapsed-float"),
            pytest.param(_body(elapsed_ms="12"), id="elapsed-string"),
            pytest.param(_body(elapsed_ms=None), id="elapsed-none"),
        ],
    )
    def test_rejects_malformed_payloads(self, payload: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            SampleResponse.model_validate(payload)

    def test_empty_frames_list_is_valid(self) -> None:
        # The legacy client parser accepted an empty ``frames`` list (a clip
        # with zero selected frames is a sampler outcome, not malformed data).
        response = SampleResponse.model_validate({"frames": [], "elapsed_ms": 5})

        assert response.frames == []

    def test_server_style_construction_roundtrips_to_wire(self) -> None:
        response = SampleResponse(
            frames=[FrameOut(t_seconds=0.0, jpeg_base64=SAMPLE_B64)],
            elapsed_ms=123,
        )

        dump = response.model_dump()
        assert dump == {
            "frames": [{"t_seconds": 0.0, "jpeg_base64": SAMPLE_B64}],
            "elapsed_ms": 123,
        }


class TestSamplerError:
    def test_parses_string_detail(self) -> None:
        error = SamplerError.model_validate({"detail": "video_path is outside the allowed roots"})

        assert error.detail == "video_path is outside the allowed roots"

    def test_parses_validation_issue_list(self) -> None:
        issues = [
            {
                "type": "greater_than",
                "loc": ["body", "probe_fps"],
                "msg": "Input should be greater than 0",
                "input": 0,
                "ctx": {"gt": 0.0},
            }
        ]

        error = SamplerError.model_validate({"detail": issues})

        assert isinstance(error.detail, list)
        assert error.detail[0]["loc"] == ["body", "probe_fps"]
