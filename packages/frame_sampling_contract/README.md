# frame_sampling_contract

Shared `POST /sample` wire contract (pure Pydantic + stdlib) between:

- the **sampler service** (`sampler/app/main.py`), and
- the **backend client** (`src/infrastructure/frame_sampler/client.py`).

Both sides must import these models instead of hand-rolling payload
structures; when the wire changes, this package changes first and both
deployables migrate together (same release).

## Import wiring (no install required)

| Where | Mechanism |
|---|---|
| backend dev/tests | root `pyproject.toml` → `[tool.pytest.ini_options] pythonpath = [".", "packages"]` |
| backend type check | `mypy.ini` → `mypy_path = packages` |
| backend image | `Dockerfile` → `COPY packages` + `PYTHONPATH=/app:/app/packages` |
| sampler image | `sampler/Dockerfile` → `COPY packages` + `ENV PYTHONPATH=/app/packages` |

Quick check from the repo root:

```bash
PYTHONPATH=packages python3 -c "import frame_sampling_contract as c; print(c.SAMPLING_MODES)"
```

The directory is BOTH the project root and the importable package (see the
comment in `pyproject.toml` for the `package-dir` mapping that keeps it
wheel-buildable via `pip wheel packages/frame_sampling_contract`).

## Contents

| Model | Role |
|---|---|
| `SampleRequest` | request body; field order pinned to the legacy client's `_build_request_body` key order |
| `FrameOut` | one frame in the response (`t_seconds` ≥ 0 finite, `jpeg_base64` valid base64) |
| `SampleResponse` | 200 body (`frames` non-decreasing by time, `elapsed_ms` strict JSON int) |
| `SamplerError` | non-200 envelope `{"detail": str | list[...]}` |
| `SamplingMode` / `SAMPLING_MODES` | `uniform` / `dedupe` / `event` / `keyframe` |
