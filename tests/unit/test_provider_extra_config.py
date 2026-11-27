"""Canonical typed reads of provider ``extra_config_json`` (plan todo 33)."""

from __future__ import annotations

import ast
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from src.models.llm_provider import LLMProvider
from src.orchestration.llm_providers.use_cases import update_provider_use_case
from src.services import (
    llm_qos,
    provider_extra_config,
    provider_generation_limits,
    provider_request_flags,
)
from src.services.frame_sampling import policy as frame_policy_module
from src.services.frame_sampling.mode import INPUT_MODE_VIDEO, resolve_input_mode
from src.services.frame_sampling.policy import FramePolicy, parse_frame_policy
from src.services.provider_extra_config import (
    FRAME_SAMPLING_KEY,
    KEY_DAILY_TOKEN_QUOTA,
    KEY_MAX_MODEL_LEN,
    KEY_MAX_OUTPUT_TOKENS,
    KEY_NUM_FRAMES,
    KEY_STRATA_CHECKPOINT,
    bounded_int,
    dict_config,
    extra_config,
    flag_is_false,
    non_negative_int,
    positive_int,
)
from src.services.provider_generation_limits import (
    GenerationLimits,
    get_generation_limits,
    resolve_image_output_tokens,
)
from src.services.provider_request_flags import resolve_one_shot_request_extras

PROJECT_ROOT = Path(__file__).resolve().parents[2]
KEY_CONSTANTS = (
    "KEY_MAX_MODEL_LEN",
    "KEY_MAX_OUTPUT_TOKENS",
    "KEY_NUM_FRAMES",
    "KEY_STRATA_CHECKPOINT",
    "FRAME_SAMPLING_KEY",
    "KEY_DAILY_TOKEN_QUOTA",
)


def _provider(extra: Any = None) -> SimpleNamespace:
    return SimpleNamespace(extra_config_json=extra)


def test_legacy_modules_reexport_the_canonical_key_constants() -> None:
    assert provider_generation_limits.KEY_MAX_MODEL_LEN is provider_extra_config.KEY_MAX_MODEL_LEN
    assert (
        provider_generation_limits.KEY_MAX_OUTPUT_TOKENS
        is provider_extra_config.KEY_MAX_OUTPUT_TOKENS
    )
    assert provider_generation_limits.KEY_NUM_FRAMES is provider_extra_config.KEY_NUM_FRAMES
    assert (
        provider_request_flags.KEY_STRATA_CHECKPOINT is provider_extra_config.KEY_STRATA_CHECKPOINT
    )
    assert frame_policy_module.FRAME_SAMPLING_KEY is provider_extra_config.FRAME_SAMPLING_KEY
    assert llm_qos.KEY_DAILY_TOKEN_QUOTA is provider_extra_config.KEY_DAILY_TOKEN_QUOTA


def test_key_constants_have_exactly_one_source_definition() -> None:
    definitions: list[tuple[str, str]] = []
    for path in (PROJECT_ROOT / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names = [node.target.id]
            else:
                continue
            definitions.extend(
                (path.relative_to(PROJECT_ROOT).as_posix(), name)
                for name in names
                if name in KEY_CONSTANTS
            )

    assert sorted(definitions) == sorted(
        ("src/services/provider_extra_config.py", name) for name in KEY_CONSTANTS
    )


@pytest.mark.parametrize("extra", [None, [], "str", 42, object()])
def test_extra_config_tolerates_non_dict_values(extra: Any) -> None:
    assert extra_config(_provider(extra)) == {}


def test_extra_config_returns_the_original_dict_without_mutating_it() -> None:
    blob = {
        "max_model_len": 8192,
        "frame_sampling": {"enabled": False, "future_nested": [1, 2]},
        "future_unknown": {"kept": True},
    }
    original = deepcopy(blob)
    provider = _provider(blob)

    assert extra_config(provider) is blob
    get_generation_limits(provider)
    resolve_image_output_tokens(provider)
    resolve_one_shot_request_extras(provider)
    resolve_input_mode(provider)
    parse_frame_policy(provider)
    non_negative_int(provider, KEY_DAILY_TOKEN_QUOTA)

    assert blob == original


@pytest.mark.parametrize("key", [KEY_MAX_MODEL_LEN, KEY_MAX_OUTPUT_TOKENS])
@pytest.mark.parametrize(
    ("value", "expected"),
    [("abc", None), (0, None), (-1, None), (True, None), (" 128 ", 128), (128, 128), (1.0, None)],
)
def test_positive_int_preserves_generation_limit_coercion(
    key: str, value: Any, expected: int | None
) -> None:
    assert positive_int(_provider({key: value}), key) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, None), (10_000, 600), ("800", 600), ("60", 60), (-1, None), (True, None)],
)
def test_bounded_int_preserves_num_frames_fallback_and_clamping(
    value: Any, expected: int | None
) -> None:
    assert bounded_int(_provider({KEY_NUM_FRAMES: value}), KEY_NUM_FRAMES, 1, 600) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 0), ("abc", 0), (-1, -1), (0, 0), (False, 0), (True, 1), (" 12 ", 12), (1.9, 1)],
)
def test_non_negative_int_preserves_legacy_quota_coercion(value: Any, expected: int) -> None:
    provider = _provider({KEY_DAILY_TOKEN_QUOTA: value})
    assert non_negative_int(provider, KEY_DAILY_TOKEN_QUOTA) == expected


def test_non_negative_int_distinguishes_absent_from_explicit_zero() -> None:
    assert non_negative_int(_provider({}), KEY_DAILY_TOKEN_QUOTA) is None
    assert non_negative_int(_provider({KEY_DAILY_TOKEN_QUOTA: 0}), KEY_DAILY_TOKEN_QUOTA) == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [(False, True), (0, False), ("false", False), (True, False), (None, False)],
)
def test_flag_is_false_requires_the_literal_boolean(value: Any, expected: bool) -> None:
    provider = _provider({KEY_STRATA_CHECKPOINT: value})
    assert flag_is_false(provider, KEY_STRATA_CHECKPOINT) is expected


def test_dict_config_returns_only_real_nested_dicts() -> None:
    nested: dict[str, Any] = {"enabled": False}
    assert dict_config(_provider({FRAME_SAMPLING_KEY: nested}), FRAME_SAMPLING_KEY) is nested
    assert dict_config(_provider({FRAME_SAMPLING_KEY: []}), FRAME_SAMPLING_KEY) == {}
    assert dict_config(_provider({}), FRAME_SAMPLING_KEY) == {}


@pytest.mark.parametrize(
    ("extra", "expected_limits", "expected_quota"),
    [
        pytest.param(None, GenerationLimits(), None, id="extra-none"),
        pytest.param([], GenerationLimits(), None, id="extra-list"),
        pytest.param("str", GenerationLimits(), None, id="extra-string"),
        pytest.param({"max_model_len": "abc"}, GenerationLimits(), None, id="bad-max-model-len"),
        pytest.param({"num_frames": 0}, GenerationLimits(), None, id="zero-num-frames"),
        pytest.param(
            {"num_frames": 10_000}, GenerationLimits(num_frames=600), None, id="large-num-frames"
        ),
        pytest.param({"daily_token_quota": -1}, GenerationLimits(), -1, id="negative-quota"),
        pytest.param({"frame_sampling": []}, GenerationLimits(), None, id="bad-frame-sampling"),
        pytest.param({"strata_checkpoint": 0}, GenerationLimits(), None, id="zero-strata-flag"),
    ],
)
def test_malformed_input_matrix_matches_legacy_consumer_results(
    extra: Any, expected_limits: GenerationLimits, expected_quota: int | None
) -> None:
    provider = _provider(extra)

    assert get_generation_limits(provider) == expected_limits
    assert resolve_one_shot_request_extras(provider) == {}
    assert resolve_input_mode(provider) == INPUT_MODE_VIDEO
    assert parse_frame_policy(provider) == FramePolicy()
    assert non_negative_int(provider, KEY_DAILY_TOKEN_QUOTA) == expected_quota


def test_daily_quota_falls_back_only_when_the_key_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm_qos, "_get_int_config", lambda _db, _key: 777)

    assert llm_qos._provider_daily_quota(None, _provider(None)) == 777  # type: ignore[arg-type]
    assert llm_qos._provider_daily_quota(None, _provider([])) == 777  # type: ignore[arg-type]
    assert llm_qos._provider_daily_quota(None, _provider({})) == 777  # type: ignore[arg-type]
    assert llm_qos._provider_daily_quota(None, _provider({"daily_token_quota": 0})) == 0  # type: ignore[arg-type]
    assert llm_qos._provider_daily_quota(None, _provider({"daily_token_quota": -1})) == -1  # type: ignore[arg-type]
    assert llm_qos._provider_daily_quota(None, _provider({"daily_token_quota": "bad"})) == 0  # type: ignore[arg-type]


def test_provider_update_round_trip_preserves_unknown_keys(pg_db: Session) -> None:
    provider = LLMProvider(
        provider_name="extra-config-round-trip",
        provider_type="vision_provider",
        api_base_url="http://example.invalid/v1",
        api_key="",
        model_name="vision-test",
        timeout_seconds=30,
        enabled=True,
        supports_vision=True,
        supports_qa=False,
        supports_tool_calling=False,
        is_default_vision=False,
        is_default_qa=False,
    )
    pg_db.add(provider)
    pg_db.flush()
    blob = {
        "max_model_len": 8192,
        "frame_sampling": {"enabled": False, "future_nested": [1, {"kept": True}]},
        "future_unknown": {"vendor": "untouched", "values": [None, False, 3]},
    }

    result = update_provider_use_case(
        pg_db, int(provider.id), {"extra_config_json": deepcopy(blob)}, "zh-CN"
    )

    assert result.error_code == 0
    assert result.provider is provider
    pg_db.expire(provider, ["extra_config_json"])
    assert provider.extra_config_json == blob
