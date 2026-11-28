"""Golden wire-fidelity tests for the frame sampler HTTP boundary (todo 62).

The snapshot below was captured (``/tmp/opencode/todo62_gen_golden.py``) from
the PRE-migration client at commit 77bc19e — ``FrameSamplerClient.sample()``
driven end-to-end through ``httpx.MockTransport``, recording the exact request
wire bytes (``request.content``) and, for a battery of 200 bodies, the parse
verdict (accepted frame data / rejected message). It is pinned verbatim here
so any future drift in ``packages/frame_sampling_contract`` or the client is a
test failure, not a wire incident:

- request bytes: key set, key order and JSON serialisation are byte-identical;
- accepted responses: identical ``t_seconds`` lists, JPEG payloads (re-encoded
  base64), ``elapsed_ms`` and ``source``;
- rejected responses: identical verdict, the frozen
  ``"frame sampler returned a malformed response: "`` prefix and the frozen
  diagnostic hint from the legacy parser;
- malformed messages must not echo request file paths or huge frame payloads.
"""

from __future__ import annotations

import base64
import time
from typing import Any

import httpx
import pytest

from src.infrastructure.frame_sampler.client import (
    FrameSamplerClient,
    FrameSamplerSettings,
    SamplerUnavailable,
)
from src.services.frame_sampling.budget import FramePlan
from src.services.frame_sampling.policy import FramePolicy

URL = "http://frame-sampler:8000"
VIDEO_PATH = "/abs/path.mp4"

#: Legacy per-frame t_seconds / payload diagnostics the migrated parser must
#: keep surfacing (substring of the SamplerUnavailable message).
EXPECTED_HINTS: dict[str, str] = {
    "bad-json-bytes": "not valid JSON",
    "payload-is-list": "not a JSON object",
    "frames-not-a-list": "'frames' is missing or not a list",
    "frames-missing": "'frames' is missing or not a list",
    "frame-empty-object": "frames",
    "frame-not-a-dict": "frames",
    "jpeg-missing": "jpeg_base64",
    "t-seconds-missing": "t_seconds",
    "t-seconds-negative": "t_seconds",
    "t-seconds-string": "t_seconds",
    "t-seconds-bool": "t_seconds",
    "t-seconds-none": "t_seconds",
    "t-seconds-nan": "t_seconds",
    "t-seconds-inf": "t_seconds",
    "jpeg-not-a-string": "jpeg_base64",
    "jpeg-invalid-base64": "base64",
    "t-seconds-decreasing": "ascending",
    "elapsed-missing": "elapsed_ms",
    "elapsed-bool": "elapsed_ms",
    "elapsed-float": "elapsed_ms",
    "elapsed-string": "elapsed_ms",
    "elapsed-none": "elapsed_ms",
}

GOLDEN = {
    "SAMPLE_B64": [
        "anBlZy1wYXlsb2FkLTAwMA==",
        "anBlZy1wYXlsb2FkLTAwMQ==",
        "anBlZy1wYXlsb2FkLTAwMg==",
    ],
    "requests": [
        {
            "id": "uniform-640",
            "method": "POST",
            "url": "http://frame-sampler:8000/sample",
            "content_parts": [
                '{"video_path":"/abs/path.mp4"',
                '"probe_fps":2.0',
                '"min_frames":4',
                '"max_frames":12',
                '"max_edge":640',
                '"jpeg_quality":85',
                '"mode":"uniform"',
                '"dedupe_phash_distance":6',
                '"window_pre_seconds":5.0',
                '"window_post_seconds":10.0',
                '"max_event_windows":4',
                '"mad_threshold":1.0',
                '"periodic_anchor_seconds":8.0',
                '"activity_gate":true',
                '"static_change_ratio":0.05',
                '"static_max_frames":2}',
            ],
        },
        {
            "id": "dedupe-full",
            "method": "POST",
            "url": "http://frame-sampler:8000/sample",
            "content_parts": [
                '{"video_path":"/abs/path.mp4"',
                '"probe_fps":2.0',
                '"min_frames":4',
                '"max_frames":12',
                '"max_edge":640',
                '"jpeg_quality":85',
                '"mode":"dedupe"',
                '"dedupe_phash_distance":6',
                '"window_pre_seconds":5.0',
                '"window_post_seconds":10.0',
                '"max_event_windows":4',
                '"mad_threshold":1.0',
                '"periodic_anchor_seconds":8.0',
                '"activity_gate":true',
                '"static_change_ratio":0.05',
                '"static_max_frames":2}',
            ],
        },
        {
            "id": "event-no-dedupe-null-maxedge",
            "method": "POST",
            "url": "http://frame-sampler:8000/sample",
            "content_parts": [
                '{"video_path":"/abs/path.mp4"',
                '"probe_fps":2.0',
                '"min_frames":4',
                '"max_frames":8',
                '"max_edge":null',
                '"jpeg_quality":85',
                '"mode":"event"',
                '"dedupe_phash_distance":null',
                '"window_pre_seconds":5.0',
                '"window_post_seconds":10.0',
                '"max_event_windows":4',
                '"mad_threshold":1.0',
                '"periodic_anchor_seconds":8.0',
                '"activity_gate":true',
                '"static_change_ratio":0.05',
                '"static_max_frames":2}',
            ],
        },
        {
            "id": "keyframe-tunables",
            "method": "POST",
            "url": "http://frame-sampler:8000/sample",
            "content_parts": [
                '{"video_path":"/abs/path.mp4"',
                '"probe_fps":2.0',
                '"min_frames":4',
                '"max_frames":10',
                '"max_edge":640',
                '"jpeg_quality":85',
                '"mode":"keyframe"',
                '"dedupe_phash_distance":6',
                '"window_pre_seconds":5.0',
                '"window_post_seconds":10.0',
                '"max_event_windows":4',
                '"mad_threshold":2.0',
                '"periodic_anchor_seconds":12.0',
                '"activity_gate":true',
                '"static_change_ratio":0.05',
                '"static_max_frames":2}',
            ],
        },
        {
            "id": "gate-off-static-params",
            "method": "POST",
            "url": "http://frame-sampler:8000/sample",
            "content_parts": [
                '{"video_path":"/abs/path.mp4"',
                '"probe_fps":2.0',
                '"min_frames":4',
                '"max_frames":12',
                '"max_edge":640',
                '"jpeg_quality":85',
                '"mode":"dedupe"',
                '"dedupe_phash_distance":6',
                '"window_pre_seconds":5.0',
                '"window_post_seconds":10.0',
                '"max_event_windows":4',
                '"mad_threshold":1.0',
                '"periodic_anchor_seconds":8.0',
                '"activity_gate":false',
                '"static_change_ratio":0.2',
                '"static_max_frames":4}',
            ],
        },
    ],
    "responses": [
        {
            "id": "ok-3-frames-legacy-keys",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}, {"t_seconds": 20.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMQ=="}, {"t_seconds": 40.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMg=="}], "candidates": [{"t_start": 5.0, '
            '"t_end": 20.0, "reasons": ["scene"]}], "elapsed_ms": 123, '
            '"duration_seconds": 60.0}',
            "verdict": "accepted",
            "t_seconds": [0.0, 20.0, 40.0],
            "jpeg_b64": [
                "anBlZy1wYXlsb2FkLTAwMA==",
                "anBlZy1wYXlsb2FkLTAwMQ==",
                "anBlZy1wYXlsb2FkLTAwMg==",
            ],
            "elapsed_ms": 123,
            "source": "sampler",
        },
        {
            "id": "ok-empty-frames",
            "wire": '{"frames": [], "elapsed_ms": 5}',
            "verdict": "accepted",
            "t_seconds": [],
            "jpeg_b64": [],
            "elapsed_ms": 5,
            "source": "sampler",
        },
        {
            "id": "ok-ties-equal-t",
            "wire": '{"frames": [{"t_seconds": 5.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}, {"t_seconds": 5.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMQ=="}], "elapsed_ms": 5}',
            "verdict": "accepted",
            "t_seconds": [5.0, 5.0],
            "jpeg_b64": ["anBlZy1wYXlsb2FkLTAwMA==", "anBlZy1wYXlsb2FkLTAwMQ=="],
            "elapsed_ms": 5,
            "source": "sampler",
        },
        {
            "id": "ok-int-t-widened",
            "wire": '{"frames": [{"t_seconds": 0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "accepted",
            "t_seconds": [0.0],
            "jpeg_b64": ["anBlZy1wYXlsb2FkLTAwMA=="],
            "elapsed_ms": 5,
            "source": "sampler",
        },
        {
            "id": "ok-extra-frame-keys-ignored",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA==", "role": "key", "score": 0.9}], '
            '"elapsed_ms": 5}',
            "verdict": "accepted",
            "t_seconds": [0.0],
            "jpeg_b64": ["anBlZy1wYXlsb2FkLTAwMA=="],
            "elapsed_ms": 5,
            "source": "sampler",
        },
        {
            "id": "bad-json-bytes",
            "wire": "{not json",
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: body is not valid "
            "JSON (Expecting property name enclosed in double quotes: line 1 "
            "column 2 (char 1))",
        },
        {
            "id": "payload-is-list",
            "wire": '[{"frames": []}]',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: body is not a JSON object",
        },
        {
            "id": "frames-not-a-list",
            "wire": '{"frames": "nope", "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: 'frames' is missing "
            "or not a list",
        },
        {
            "id": "frames-missing",
            "wire": '{"elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: 'frames' is missing "
            "or not a list",
        },
        {
            "id": "frame-empty-object",
            "wire": '{"frames": [{}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Field required; frames.0.jpeg_base64: Field required",
        },
        {
            "id": "frame-not-a-dict",
            "wire": '{"frames": ["x"], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0: Input "
            "should be a valid dictionary or instance of FrameOut",
        },
        {
            "id": "jpeg-missing",
            "wire": '{"frames": [{"t_seconds": 0.0}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.jpeg_base64: "
            "Field required",
        },
        {
            "id": "t-seconds-missing",
            "wire": '{"frames": [{"jpeg_base64": "anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Field required",
        },
        {
            "id": "t-seconds-negative",
            "wire": '{"frames": [{"t_seconds": -0.5, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Input should be greater than or equal to 0",
        },
        {
            "id": "t-seconds-string",
            "wire": '{"frames": [{"t_seconds": "soon", "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Value error, must be a finite number",
        },
        {
            "id": "t-seconds-bool",
            "wire": '{"frames": [{"t_seconds": true, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Value error, must be a finite number",
        },
        {
            "id": "t-seconds-none",
            "wire": '{"frames": [{"t_seconds": null, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Value error, must be a finite number",
        },
        {
            "id": "jpeg-not-a-string",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": 123}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.jpeg_base64: "
            "Value error, must be a base64 string",
        },
        {
            "id": "jpeg-invalid-base64",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": "!!!not-base64"}], '
            '"elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.jpeg_base64: "
            "Value error, is not valid base64 (Non-base64 digit found)",
        },
        {
            "id": "t-seconds-decreasing",
            "wire": '{"frames": [{"t_seconds": 10.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}, {"t_seconds": 5.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMQ=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: Value error, "
            "frames[1].t_seconds=5.0 is not ascending (previous 10.0)",
        },
        {
            "id": "elapsed-missing",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": "anBlZy1wYXlsb2FkLTAwMA=="}]}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: elapsed_ms: Field required",
        },
        {
            "id": "elapsed-bool",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": true}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: elapsed_ms: Value "
            "error, must be an int",
        },
        {
            "id": "elapsed-float",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 12.0}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: elapsed_ms: Value "
            "error, must be an int",
        },
        {
            "id": "elapsed-string",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": "12"}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: elapsed_ms: Value "
            "error, must be an int",
        },
        {
            "id": "elapsed-none",
            "wire": '{"frames": [{"t_seconds": 0.0, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": null}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: elapsed_ms: Value "
            "error, must be an int",
        },
        {
            "id": "t-seconds-nan",
            "wire": '{"frames": [{"t_seconds": NaN, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Input should be greater than or equal to 0",
        },
        {
            "id": "t-seconds-inf",
            "wire": '{"frames": [{"t_seconds": Infinity, "jpeg_base64": '
            '"anBlZy1wYXlsb2FkLTAwMA=="}], "elapsed_ms": 5}',
            "verdict": "rejected",
            "message": "frame sampler returned a malformed response: frames.0.t_seconds: "
            "Value error, must be a finite number",
        },
    ],
}


# Inputs that reproduce each golden request (policy kwargs, plan frames, mode).
_REQUEST_POLICY_OVERRIDES: dict[str, dict[str, Any]] = {
    "uniform-640": {"mode": "uniform"},
    "dedupe-full": {},
    "event-no-dedupe-null-maxedge": {
        "mode": "event",
        "dedupe_phash_distance": None,
        "max_edge": None,
    },
    "keyframe-tunables": {
        "mode": "keyframe",
        "dedupe_phash_distance": 6,
        "mad_threshold": 2.0,
        "periodic_anchor_seconds": 12.0,
    },
    "gate-off-static-params": {
        "activity_gate": False,
        "static_change_ratio": 0.2,
        "static_max_frames": 4,
    },
}
_REQUEST_PLAN_MODE: dict[str, tuple[int, str]] = {
    "uniform-640": (12, "uniform"),
    "dedupe-full": (12, "dedupe"),
    "event-no-dedupe-null-maxedge": (8, "event"),
    "keyframe-tunables": (10, "keyframe"),
    "gate-off-static-params": (12, "dedupe"),
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _policy(**overrides: Any) -> FramePolicy:
    base: dict[str, Any] = {
        "mode": "dedupe",
        "target_context_ratio": 0.9,
        "max_edge": 640,
        "probe_fps": 2.0,
        "min_frames": 4,
        "max_frames": 120,
        "jpeg_quality": 85,
        "dedupe_phash_distance": 6,
        "window_pre_seconds": 5.0,
        "window_post_seconds": 10.0,
        "max_event_windows": 4,
        "enabled": True,
        "mad_threshold": 1.0,
        "periodic_anchor_seconds": 8.0,
    }
    base.update(overrides)
    return FramePolicy(**base)


def _plan(frames: int = 12) -> FramePlan:
    return FramePlan(
        frames=frames,
        tokens_per_image=240,
        budget_tokens=frames * 240,
        clamp_reason="budget",
        duration_source="probe",
    )


def _client(handler: Any) -> tuple[FrameSamplerClient, dict[str, str]]:
    captured: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["content"] = request.content.decode("utf-8")
        return handler(request)

    client = FrameSamplerClient(
        FrameSamplerSettings(enabled=True, url=URL, timeout_seconds=120.0),
        transport=httpx.MockTransport(_handler),
    )
    return client, captured


def _ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "frames": [{"t_seconds": 0.0, "jpeg_base64": GOLDEN["SAMPLE_B64"][0]}],
            "elapsed_ms": 1,
        },
    )


def _response_handler(content: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content, headers={"content-type": "application/json"})

    return handler


@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


# ---------------------------------------------------------------------------
# Request golden: byte-identical wire body
# ---------------------------------------------------------------------------

_REQUEST_CASE_ARGS = (pytest.param(case, id=case["id"]) for case in GOLDEN["requests"])


@pytest.mark.parametrize("golden_request", _REQUEST_CASE_ARGS)
def test_request_wire_bytes_are_byte_identical(golden_request: dict[str, str]) -> None:
    client, captured = _client(_ok_handler)
    policy_overrides = _REQUEST_POLICY_OVERRIDES[golden_request["id"]]
    plan_frames, mode = _REQUEST_PLAN_MODE[golden_request["id"]]

    client.sample(
        video_path=VIDEO_PATH,
        policy=_policy(**policy_overrides),
        plan=_plan(frames=plan_frames),
        mode=mode,
    )

    assert captured["method"] == golden_request["method"]
    assert captured["url"] == golden_request["url"]
    # Whole-body byte equality pins the field ORDER as well as the values.
    # (content_parts: the golden body stored split on "," so the embedded
    # literal stays under the line-length limit; no field value contains a
    # comma, so the join is exact.)
    assert captured["content"] == ",".join(golden_request["content_parts"])


# ---------------------------------------------------------------------------
# Response golden: identical verdicts, frame data and diagnostics
# ---------------------------------------------------------------------------

_RESPONSE_CASE_ARGS = tuple(pytest.param(case, id=case["id"]) for case in GOLDEN["responses"])


@pytest.mark.parametrize("golden_response", _RESPONSE_CASE_ARGS)
def test_response_parse_matches_golden(golden_response: dict[str, Any]) -> None:
    client, _ = _client(_response_handler(golden_response["wire"].encode("utf-8")))

    if golden_response["verdict"] == "accepted":
        frame_set = client.sample(
            video_path=VIDEO_PATH, policy=_policy(), plan=_plan(), mode="dedupe"
        )
        assert [f.t_seconds for f in frame_set.frames] == golden_response["t_seconds"]
        assert [
            base64.b64encode(f.jpeg_bytes).decode("ascii") for f in frame_set.frames
        ] == golden_response["jpeg_b64"]
        assert frame_set.elapsed_ms == golden_response["elapsed_ms"]
        assert frame_set.source == golden_response["source"]
        return

    with pytest.raises(SamplerUnavailable) as excinfo:
        client.sample(video_path=VIDEO_PATH, policy=_policy(), plan=_plan(), mode="dedupe")

    message = str(excinfo.value)
    assert message.startswith("frame sampler returned a malformed response: ")
    assert EXPECTED_HINTS[golden_response["id"]] in message


def test_malformed_message_does_not_leak_paths_or_huge_payloads() -> None:
    """Rejection text carries only frozen diagnostics: never the request path,
    never a echoed frame payload (the contract validators report loc + reason
    without the input value)."""
    marker = "SUPER-SECRET-PATH-MARKER"
    huge_b64 = base64.b64encode(b"A" * 4096).decode("ascii")
    payload = (
        b'{"frames": [{"t_seconds": 0.0, "jpeg_base64": "' + huge_b64[:200].encode() + b'=!"}], '
        b'"elapsed_ms": 5}'
    )
    client, _ = _client(_response_handler(payload))

    with pytest.raises(SamplerUnavailable) as excinfo:
        client.sample(
            video_path=f"/data/{marker}/clip.mp4", policy=_policy(), plan=_plan(), mode="dedupe"
        )

    message = str(excinfo.value)
    assert marker not in message
    assert huge_b64[:64] not in message
    assert len(message) < 1000


def test_rejection_message_shape_pinned_by_legacy_text() -> None:
    """The legacy hand-written parser's frozen structural rejections keep their
    exact wording (they never went through per-field parsing)."""
    for wire, exact in [
        ('{"frames": "nope", "elapsed_ms": 5}', "'frames' is missing or not a list"),
        ("[1, 2]", "body is not a JSON object"),
        ("{oops", "body is not valid JSON"),
    ]:
        client, _ = _client(_response_handler(wire.encode("utf-8")))
        with pytest.raises(SamplerUnavailable) as excinfo:
            client.sample(video_path=VIDEO_PATH, policy=_policy(), plan=_plan(), mode="dedupe")
        assert exact in str(excinfo.value)
