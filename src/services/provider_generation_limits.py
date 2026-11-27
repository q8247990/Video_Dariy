"""Provider-level generation limits (``max_model_len`` / ``max_output_tokens``).

Both keys live in :attr:`src.models.llm_provider.LLMProvider.extra_config_json`
so they can be edited from the provider form without a schema migration:

* ``max_model_len`` — total context window (input + output).
* ``max_output_tokens`` — per-call output cap.

Both are optional and backward-compatible: when unset the caller keeps its own
scene default (the analyzer / summarizer pass ``8192``; QA stays uncapped; the
entity-appearance vision call keeps ``300``; the image frame-sampling plan
defaults to ``4096`` via :func:`resolve_image_output_tokens`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.services.provider_extra_config import (
    FRAME_SAMPLING_KEY,
    KEY_MAX_MODEL_LEN,
    KEY_MAX_OUTPUT_TOKENS,
    KEY_NUM_FRAMES,
    _positive_int,
    bounded_int,
    dict_config,
    positive_int,
)

NUM_FRAMES_MIN = 1
NUM_FRAMES_MAX = 600

SCENE_OUTPUT_TOKENS_ANALYSIS = 8192
SCENE_OUTPUT_TOKENS_SUMMARY = 8192
SCENE_OUTPUT_TOKENS_ENTITY_APPEARANCE = 300
SCENE_OUTPUT_TOKENS_IMAGE = 4096


@dataclass(frozen=True)
class GenerationLimits:
    """Resolved provider generation limits (``None`` = not configured)."""

    max_model_len: int | None = None
    max_output_tokens: int | None = None
    num_frames: int | None = None

    def output_tokens(self, *, scene_default: int | None) -> int | None:
        """Configured output cap, clamped to ``max_model_len`` when both set."""
        if self.max_output_tokens is None:
            return scene_default
        if self.max_model_len is not None:
            return min(self.max_output_tokens, self.max_model_len)
        return self.max_output_tokens

    def input_tokens(self, *, scene_default: int | None) -> int | None:
        """Remaining input budget (``max_model_len`` minus the output cap).

        ``None`` when ``max_model_len`` is unset. Used for pre-call validation
        and as the future basis for frame-count reduction.
        """
        if self.max_model_len is None:
            return None
        output = self.output_tokens(scene_default=scene_default) or 0
        return max(self.max_model_len - output, 0)


def get_generation_limits(provider: Any) -> GenerationLimits:
    """Read the limits off a provider row (tolerates ``None``/non-dict JSON)."""
    return GenerationLimits(
        max_model_len=positive_int(provider, KEY_MAX_MODEL_LEN),
        max_output_tokens=positive_int(provider, KEY_MAX_OUTPUT_TOKENS),
        num_frames=bounded_int(provider, KEY_NUM_FRAMES, NUM_FRAMES_MIN, NUM_FRAMES_MAX),
    )


def resolve_max_output_tokens(provider: Any, *, scene_default: int | None) -> int | None:
    """The output cap to send for ``provider`` in a scene (``None`` = uncapped)."""
    return get_generation_limits(provider).output_tokens(scene_default=scene_default)


def resolve_image_output_tokens(
    provider: Any, *, scene_default: int = SCENE_OUTPUT_TOKENS_IMAGE
) -> int:
    """The output cap for the image frame-sampling plan (single source of truth).

    Reads ``frame_sampling.max_output_tokens`` first, then the top-level
    ``max_output_tokens`` (positive int only; bools / garbage are ignored),
    and falls back to ``scene_default``. Clamped to ``max_model_len`` when
    set. Both the budget derivation (``frame_sampling.budget``) and the
    execute path must call this — the plan formula must never contain a
    literal output budget.
    """
    limits = get_generation_limits(provider)
    frame_sampling = dict_config(provider, FRAME_SAMPLING_KEY)
    configured = _positive_int(frame_sampling.get(KEY_MAX_OUTPUT_TOKENS))
    if configured is None:
        configured = limits.max_output_tokens
    if configured is None:
        configured = scene_default
    if limits.max_model_len is not None:
        configured = min(configured, limits.max_model_len)
    return configured


def resolve_num_frames(provider: Any, *, scene_default: int) -> int:
    """The video ``num_frames`` to sample for ``provider``.

    Configured ``num_frames`` (clamped to ``[NUM_FRAMES_MIN, NUM_FRAMES_MAX]``)
    when set, otherwise the caller's ``scene_default``.
    """
    configured = get_generation_limits(provider).num_frames
    return configured if configured is not None else scene_default


__all__ = [
    "GenerationLimits",
    "KEY_MAX_MODEL_LEN",
    "KEY_MAX_OUTPUT_TOKENS",
    "KEY_NUM_FRAMES",
    "NUM_FRAMES_MAX",
    "NUM_FRAMES_MIN",
    "SCENE_OUTPUT_TOKENS_ANALYSIS",
    "SCENE_OUTPUT_TOKENS_ENTITY_APPEARANCE",
    "SCENE_OUTPUT_TOKENS_IMAGE",
    "SCENE_OUTPUT_TOKENS_SUMMARY",
    "get_generation_limits",
    "resolve_image_output_tokens",
    "resolve_max_output_tokens",
    "resolve_num_frames",
]
