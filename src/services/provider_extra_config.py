"""Tolerant typed reads of ``LLMProvider.extra_config_json``.

The provider form stores a small set of application-specific keys in one JSON
blob. This module is their canonical read path: malformed container shapes are
treated as absent, unknown keys are never modified, and each key keeps the
coercion behaviour that existed before this module was introduced.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

KEY_MAX_MODEL_LEN = "max_model_len"
KEY_MAX_OUTPUT_TOKENS = "max_output_tokens"
KEY_NUM_FRAMES = "num_frames"
KEY_STRATA_CHECKPOINT = "strata_checkpoint"
FRAME_SAMPLING_KEY = "frame_sampling"
KEY_DAILY_TOKEN_QUOTA = "daily_token_quota"


def extra_config(provider: Any) -> Mapping[str, Any]:
    """Return the provider JSON object, or an empty mapping when it is not a dict."""
    value = getattr(provider, "extra_config_json", None)
    return value if isinstance(value, dict) else {}


def _positive_int(value: Any) -> int | None:
    """Parse a positive int from JSON; ignore bools / garbage / non-positives."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            parsed = int(text)
            return parsed if parsed > 0 else None
    return None


def positive_int(provider: Any, key: str) -> int | None:
    """Read a positive integer; absent, boolean, malformed, or non-positive -> ``None``."""
    return _positive_int(extra_config(provider).get(key))


def bounded_int(provider: Any, key: str, minimum: int, maximum: int) -> int | None:
    """Read a positive integer and clamp it into ``[minimum, maximum]``.

    Non-positive and malformed values remain unset (``None``); they are not
    clamped to ``minimum``. This distinction is required by ``num_frames``.
    """
    parsed = _positive_int(extra_config(provider).get(key))
    if parsed is None:
        return None
    return max(minimum, min(maximum, parsed))


def non_negative_int(provider: Any, key: str) -> int | None:
    """Read the legacy daily-quota integer, distinguishing absence from explicit zero.

    The historical quota reader uses ``int(value or 0)`` and converts malformed
    present values to zero. It also passes negative values through; quota
    enforcement treats every non-positive value as unlimited. Those behaviours
    are deliberately preserved here rather than narrowed by new validation.
    ``None`` therefore means only that the key (or the whole JSON object) is
    absent, which allows the consumer to apply its system-config fallback.
    """
    config = extra_config(provider)
    if key not in config:
        return None
    try:
        return int(config.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def flag_is_false(provider: Any, key: str) -> bool:
    """Return true only for the literal JSON boolean ``False`` (not ``0``)."""
    return extra_config(provider).get(key) is False


def dict_config(provider: Any, key: str) -> dict[str, Any]:
    """Read a nested JSON object; absent or non-dict values -> an empty dict."""
    value = extra_config(provider).get(key)
    return value if isinstance(value, dict) else {}


__all__ = [
    "FRAME_SAMPLING_KEY",
    "KEY_DAILY_TOKEN_QUOTA",
    "KEY_MAX_MODEL_LEN",
    "KEY_MAX_OUTPUT_TOKENS",
    "KEY_NUM_FRAMES",
    "KEY_STRATA_CHECKPOINT",
    "bounded_int",
    "dict_config",
    "extra_config",
    "flag_is_false",
    "non_negative_int",
    "positive_int",
]
