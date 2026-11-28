"""Shared frame-sampling wire contract (backend ⇄ out-of-process sampler).

Single Pydantic definition of the ``POST /sample`` request/response/error
payloads, imported by BOTH deployables (todo 62 onward):

- backend client: ``src/infrastructure/frame_sampler/``
- sampler service: ``sampler/app/``

Pure pydantic + stdlib. The backend resolves this package via pytest
``pythonpath`` (root ``pyproject.toml``), ``mypy_path`` (``mypy.ini``) and
image ``PYTHONPATH`` (``Dockerfile`` / ``sampler/Dockerfile`` COPY the repo's
``packages/`` tree); the sampler image does the same via its ``ENV PYTHONPATH``.

Importing ``src.*`` or ``app.*`` from inside this package is forbidden — it is
the cross-process leaf every side depends on, never the other way around.
"""

from .models import (
    SAMPLING_MODES,
    FrameOut,
    SampleRequest,
    SamplerError,
    SampleResponse,
    SamplingMode,
)

__all__ = [
    "SAMPLING_MODES",
    "FrameOut",
    "SamplerError",
    "SampleRequest",
    "SampleResponse",
    "SamplingMode",
]
