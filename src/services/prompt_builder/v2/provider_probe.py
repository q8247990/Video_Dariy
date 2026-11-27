"""Provider connectivity and capability-probe prompt builders.

Message order is stable and mirrors the legacy probes exactly:

1. connectivity: system instruction, then the ``pong`` user request
2. tool calling: system tool-use instruction, then the current-time question
3. vision: one user message whose content is text first, image URL second

The vision fixture is the same 1x1 white PNG used by the legacy client. These
builders own all probe prose so both the tester and the backwards-compatible
no-argument client path share one source of truth.
"""

from typing import Any

_TINY_WHITE_PNG_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
    "nGP4z8BQDwAEgAF/pooBPQAAAABJRU5ErkJggg=="
)


def build_connectivity_probe_messages() -> list[dict[str, Any]]:
    """Build the basic provider-connectivity request messages."""
    return [
        {"role": "system", "content": "You are a connectivity test assistant."},
        {"role": "user", "content": "Reply with 'pong'."},
    ]


def build_tool_calling_probe_messages() -> list[dict[str, Any]]:
    """Build the minimal tool-calling capability probe messages."""
    return [
        {"role": "system", "content": "You are a helpful assistant. Use tools when needed."},
        {"role": "user", "content": "What time is it now?"},
    ]


def build_vision_probe_messages() -> list[dict[str, Any]]:
    """Build the minimal vision capability probe messages."""
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe this image in one word."},
                {"type": "image_url", "image_url": {"url": _TINY_WHITE_PNG_DATA_URL}},
            ],
        },
    ]
