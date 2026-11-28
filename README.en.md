> **中文版**: [README.md](README.md)

# Video Diary — AI-Powered Home Surveillance Video Analysis

> Got security cameras at home and a NAS full of recordings nobody ever watches?
>
> Video Diary watches every clip for you and tells you what happened at home today.

![Dashboard](image.png)

![Events & Playback](image-1.png)

---

<!-- breaking-changes:start -->
## ⚠️ Breaking Changes & Upgrade Guide (2026-11 architecture refactor)

The architecture refactor (wave-0..6) includes the following **breaking changes**.
**No aliases were kept** for any old route or old field name:

- **Route rename**: `GET /api/v1/tasks/logs` → `GET /api/v1/tasks/runs` (with
  `DELETE /runs/{id}`, `POST /runs/{id}/stop`, `POST /runs/{id}/retry`). The old path now 404s.
- **Removed set-default endpoints**: `POST /api/v1/providers/{id}/set-default-vision` and
  `POST /api/v1/providers/{id}/set-default-qa` are gone. Use `PUT /api/v1/providers/{id}` with
  `is_default_vision` / `is_default_qa` in the payload (single-field PUTs such as
  `{"is_default_vision": true}` are supported).
- **Business entity renames** (class / table / column / schema / frontend types all renamed):
  - `TaskLog` → `TaskRun` (table `task_log` → `task_run`, migration `20261127_0031`)
  - `ChatQueryLog` → `ChatQuery` (table `chat_query_log` → `chat_query`, migration `20261127_0032`)
  - `LLMUsageLog` → `LLMUsage` (table `llm_usage_log` → `llm_usage`, migration `20261127_0033`)
- **Two audit-only tables dropped** (explicitly exempted from backup by the project owner):
  - `mcp_call_log` (migration `20261127_0034`): MCP call auditing now goes to the structured
    JSON file logs
  - `pipeline_transition_log` (migration `20261127_0035`): the state-machine trace now lives
    inline in `TaskRun.detail_json["transition"]`, sharing the 7-day `TaskRun` retention window
- **Unchanged**: the `/mcp` endpoint path and its auth (`X-MCP-Token` / HMAC); every other
  `/api/v1` path, response envelope and business code; task / session status enums and the
  state-machine semantics.

**Upgrade runbook**:

1. Take a **verified database backup** first:
   `python3 -m scripts.backup_restore_db backup --database-url "$DATABASE_URL" --output /tmp/hm.dump`
   then run `verify`. The two dropped audit tables are not backed up separately; if you need
   their history, export them yourself before upgrading.
2. Stop the old release and deploy the new code and images. Frontend and backend must ship in
   the **same release** (there are no compatibility aliases).
3. Run migrations: `python3 -m alembic upgrade head` (current head: `20261127_0035`).
4. Restart all services and confirm `GET /readyz` passes and `GET /metrics` returns normally.
5. Migrate external callers: point `/api/v1/tasks/logs` calls to `/api/v1/tasks/runs`, and
   replace `set-default-*` calls with `PUT /providers/{id}` carrying `is_default_*` flags.
<!-- breaking-changes:end -->

## What It Does

- **Automatic video scanning** — Point it at your NAS video directory. The system discovers new recordings, deduplicates, and merges them into complete events by timeline.
- **AI-powered event recognition** — Leverages local or cloud multimodal LLMs to identify scenes like "cat jumped on the table", "delivery person arrived", or "kid came home from school".
- **Daily family digest** — Automatically generates a daily report summarizing all events, highlighting key subjects and items of concern.
- **Natural language Q&A** — Ask questions like "Did anyone linger at the front door for more than 5 minutes last night?" and get answers backed by event data.
- **MCP integration** — Connect to Claude Desktop and other external systems with structured querying and Q&A.
- **Web admin console** — Manage video sources, event playback, daily reports, family profiles, and model configuration — all through a visual interface.

## Quick Start

**Prerequisites**: Docker + Docker Compose

```bash
# 1. Clone the project
git clone <repo-url> && cd video_dairy

# 2. Update the video directory mount (top of docker-compose.yml)
#    Replace ./xiaomi_video with your camera recording directory

# 3. Create .env and fill the required values (docker-compose validates them):
#    POSTGRES_PASSWORD / SECRET_KEY / MEDIA_SIGNING_KEY /
#    PROVIDER_KEY_ENCRYPTION_KEY / DEFAULT_ADMIN_PASSWORD
cp .env.example .env && ${EDITOR:-vi} .env

# 4. Start
docker compose up --build -d

# 5. Open your browser
#    http://localhost:8226
```

The default admin account is configured via environment variables (see "Configuration Reference" below). After startup, follow the onboarding wizard to set up video sources and model connections.

## Local LLM Deployment

The system is compatible with any model service that exposes an OpenAI-compatible API. We recommend using vLLM to deploy multimodal models locally for fully offline operation — your data never leaves the LAN.

### Hardware Requirements

| GPU | VRAM | Recommended Models |
|-----|------|--------------------|
| RTX 3090 / 3090 Ti | 24GB | MiniCPM-V 4.5 int4, MiniCPM-o 4.5 AWQ |
| RTX 4090 | 24GB | Same as above, or Qwen3.5-9B |
| Dual GPU / Higher VRAM | 48GB+ | Larger parameter models possible |

### Recommended Models

| Model | Purpose | Link |
|-------|---------|------|
| MiniCPM-V 4.5 int4 | Video understanding (primary) | [ModelScope](https://modelscope.cn/models/OpenBMB/MiniCPM-V-4_5-int4) |
| MiniCPM-o 4.5 AWQ | Video understanding (alternative) | [ModelScope](https://modelscope.cn/models/OpenBMB/MiniCPM-o-4_5-awq) |
| Qwen3.5-9B | Text summarization / daily report generation | [ModelScope](https://modelscope.cn/models/Qwen/Qwen3.5-9B) |

### vLLM Startup Example

```bash
# Install vLLM
pip install vllm

# Start the vision model (using MiniCPM-V 4.5 int4 as an example)
vllm serve OpenBMB/MiniCPM-V-4_5-int4 \
  --trust-remote-code \
  --port 8000 \
  --max-model-len 4096
```

After startup, go to "Settings → Model Connection" in the admin console and enter:

- API URL: `http://<your-IP>:8000/v1`
- Model name: must match the name used when starting vLLM

### Known Limitations

- **Ollama**: Does not support the `video` parameter; cannot be used for video analysis.
- **Bailian Platform**: Uploading videos longer than 1 minute requires a publicly accessible URL, which is not currently supported.

### Further Reading

- [Best Practices for Local Multimodal LLM Deployment (Dual 3090 × Qwen3.8-27B)](llm-best-practices-en.md) — A
  full record of the measured experience and pitfall list, from dual-3090 PCIe P2P driver patches and
  ReBAR VBIOS flashing, through vLLM deployment parameters, to the analysis granularity (one
  video file per sub-chunk + `num_frames=120`). Useful when setting up a local inference
  environment.

## Deployment

### Docker Compose Full-Stack Deployment (Recommended)

`docker-compose.yml` includes the following services (5-container topology; `sampler` belongs
to compose profile `sampler` and must be explicitly enabled with
`docker compose --profile sampler up -d`):

| Service | Description |
|---------|-------------|
| postgres | Application database |
| redis | Celery message broker |
| backend | FastAPI backend; supervisord runs uvicorn, two celery workers and beat (see `supervisord.conf`) |
| frontend | React frontend + Nginx reverse proxy |
| sampler | Process-external frame-sampling service (profile `sampler`; enabled for image-input mode, see `README.md` "Image input & frame sampling") |

```bash
docker compose up --build -d    # Start
docker compose ps               # Check status
docker compose logs -f backend   # View backend logs
docker compose down              # Stop
```

### Offline Delivery Packaging

Suitable for NAS / intranet environments. Build images and export a delivery package:

```bash
bash scripts/package_release.sh --tag v1.0.0
```

Output is located at `output/<tag>/`, containing image archives and a streamlined `docker-compose.yml`. Users only need to change one video directory mount to get running.

### Frame Sampling Module Layout

Frame sampling is one pipeline split by responsibility into four locations,
not duplicate implementations. The only decoder in the system lives in the
sampler container; the backend process never decodes video (full decision:
ADR 0018 §9, mirrored in `README.md` "Image input & frame sampling"):

| Role | Location | Responsibility |
|------|----------|----------------|
| server | `sampler/` | Standalone container; the only frame-extraction decoder (ffmpeg decode + frame selection + JPEG output); never imports `src.*` |
| client | `src/infrastructure/frame_sampler/` | Backend-side HTTP client and single acquisition entry `acquire_frame_set` (calls `/sample`, retries, contract validation, frame caching); no decoding |
| policy | `src/services/frame_sampling/` | Input-mode resolution, per-model policy parsing, frame-budget derivation (`compute_frame_plan`); pure business rules, no decoding |
| contract | `packages/frame_sampling_contract/` | Shared pure-Pydantic `POST /sample` wire contract; wire changes land in this package first and both deployables ship in the same release |

### Configuration Reference

### Production Key Lifecycle

Production deployments use `APP_ENV=production`. On startup you must inject three mutually
distinct values from the environment: `SECRET_KEY`, `MEDIA_SIGNING_KEY`, and a versioned
`PROVIDER_KEY_ENCRYPTION_KEY`. Missing or known-default values block startup, and no key
content is ever logged. `APP_ENV=production` also enforces that `SECRET_KEY` and
`MEDIA_SIGNING_KEY` differ, and that `PROVIDER_KEY_ENCRYPTION_KEY` is in `v1:<Fernet key>`
format. Generate each value independently:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
python3 -c "from cryptography.fernet import Fernet; print('v1:' + Fernet.generate_key().decode())"
```

Store the generated values in a secrets manager or a `.env` file excluded from version
control. Rotating app signing keys follows the corresponding business release plan. To
rotate Provider crypto material, take a verified DB backup first, then run with the new
`PROVIDER_KEY_ENCRYPTION_KEY`:

```bash
OLD_PROVIDER_KEY_ENCRYPTION_KEY='<old v1 key>' python3 scripts/rotate_provider_key_encryption.py
```

That script only accepts encrypted records and re-encrypts them in a transaction; the only
recovery path for a failed migration or rotation is restoring that backup. Provider API keys
are stored as ciphertext only; responses return a mask. Keyless local vLLM providers (empty
`api_key`) remain fully supported.

| Variable | Description | Must Change? |
|----------|-------------|--------------|
| `VIDEO_ROOT_PATH` | Video recording directory (container path) | Mounted via docker-compose |
| `SECRET_KEY` | JWT signing key | Required for production |
| `MEDIA_SIGNING_KEY` | Media URL signing key, must differ from `SECRET_KEY` | Required for production |
| `PROVIDER_KEY_ENCRYPTION_KEY` | Provider API-key at-rest encryption key, `v1:<Fernet key>` format | Required for production |
| `DEFAULT_ADMIN_USERNAME` | Default admin username | Recommended |
| `DEFAULT_ADMIN_PASSWORD` | Default admin password | Recommended |
| `POSTGRES_PASSWORD` | PostgreSQL container password (docker-compose only; not an app setting) | Required for Docker |
| `DATABASE_URL` | PostgreSQL connection string | Keep default for Docker |
| `REDIS_URL` | Redis connection string | Keep default for Docker |
| `PLAYBACK_CACHE_ROOT` | Playback cache root (three namespaces: HLS manifests, sampled frame sets, merged playback `session_merged/`) | Keep default for Docker |
| `LOG_DIR` | Per-process JSON file log directory; stdout remains enabled | Default `/data/logs`; keep aligned with the log volume mount |
| `MCP_TOKEN` | MCP API authentication token | Configure when using MCP |

> If `PLAYBACK_CACHE_ROOT` sits inside `VIDEO_ROOT_PATH`, the backend logs a non-fatal WARNING
> at startup: merged playback caches would inflate the NAS video share. Keep
> `PLAYBACK_CACHE_ROOT` on a local disk outside the video root.
>
> **Playback-cache behaviour (wave-6, now shipped)**: session merged playback files live under
> `PLAYBACK_CACHE_ROOT/session_merged` (local disk), controlled by three environment variables:
> `MERGED_CACHE_TTL_SECONDS` (default 86400, a 24-hour idle TTL; streaming refreshes the entry's
> mtime), `MERGED_CACHE_MAX_BYTES` (default 21474836480, a 20GB total cap with LRU eviction
> beyond it), and `MERGED_CACHE_GRACE_SECONDS` (default 1800, an in-use guard window). A one-shot
> controlled cleanup command is provided for legacy caches left under
> `VIDEO_ROOT_PATH/session_merged` by older releases:
> `python3 -m scripts.cleanup_legacy_merged_cache` (dry-run by default; pass `--yes` to delete).

### Media Signed URLs and Expiry

Media playback addresses (raw file streams, session merged streams, HLS manifests and
segments, entity images) are signed URLs carrying a scoped capability (resource kind,
resource id, request method, expiry, parent session) verified via HMAC-SHA256. Responses set
`Cache-Control: no-store`. Manifest, segment, and entity-avatar URL lifetimes are controlled
by the system config keys `media_manifest_ttl_seconds` / `media_segment_ttl_seconds` /
`media_entity_image_ttl_seconds` (default 1800 seconds each); after expiry the URL is invalid
and must be re-acquired. Cross-session access is rejected by the scope guard.

### Home Timezone and Migration Backup

The `home_timezone` system-config key uses an IANA timezone (default `Asia/Shanghai`,
validated via ZoneInfo). All timestamps are stored as timezone-aware UTC. Migration
`20260825_0014` reinterprets legacy naive `Asia/Shanghai` wall-clock timestamps as UTC
instants via `AT TIME ZONE 'Asia/Shanghai'`.

**Take a verified DB backup before migrating**:

- **Irreversible (downgrade raises)**: `20260825_0012` (provider-key encryption),
  `20260825_0014` (timestamps to UTC), `20260902_0018` (drop provider keyframe columns),
  `20260902_0019` (outbox_event), `20260902_0020` (daily_summary_generation_attempt),
  `20260902_0021` (pipeline_transition_log), `20260904_0022` (drop webhook event_types_json).
- **Downgradable but destructive (back up anyway)**: `20260826_0017` (FK deletion-policy
  rewrite; aborts if orphaned references exist), `20260923_0025` (drop importance_level),
  `20260928_0026` (status CHECK constraints + pending→open normalization), `20260928_0027`
  (drop the unused `video_source_runtime_state` table), `20261125_0030` (webhook feature
  retirement; downgrade only rebuilds empty tables, data is unrecoverable), `20261127_0034` and
  `20261127_0035` (drop the two audit-only tables; downgrade only rebuilds empty tables, and
  they were explicitly exempted from backup; export them yourself if you need the history).
- **Full-rename migrations (keep every row and sequence value; downgrade is the exact inverse)**:
  `20261127_0031` / `20261127_0032` / `20261127_0033` rename `task_log` / `chat_query_log` /
  `llm_usage_log` to `task_run` / `chat_query` / `llm_usage` (tables, columns, indexes,
  constraints and sequences; see the Breaking Changes section at the top). New code only knows
  the new names, so frontend and backend must upgrade together. Current head: `20261127_0035`.

After any failed migration or rotation, restoring that backup is the only recovery path.

Backup / verify / restore in one pass (`pg_dump` / `pg_restore` must match the server major
version):

```bash
python3 -m scripts.backup_restore_db backup --database-url "$DATABASE_URL" --output /tmp/hm.dump
python3 -m scripts.backup_restore_db verify --output /tmp/hm.dump
python3 -m scripts.backup_restore_db restore --database-url "<temp-db-url>" --dump /tmp/hm.dump
```

### Observability and Operations (structured logs, metrics, backup/restore)

- **Structured JSON logs**: `configure_logging()` at process entry installs a root handler
  emitting one-line JSON per record (`timestamp/level/logger/correlation_id/message`) and
  redacts at the log boundary. `redact()` scrubs known secret values, `DATABASE_URL` /
  `REDIS_URL` connection strings, `api_key` / `token` / `password` JSON values, and file
  paths rooted at `VIDEO_ROOT_PATH` / `PLAYBACK_CACHE_ROOT`.
- **Per-process files and rotation**: supervisord assigns `LOGGING_PROCESS` to `api`,
  `worker`, `vision-worker`, and `beat`. Each process writes JSON to both stdout and
  `${LOG_DIR}/<process>.log` (default `/data/logs`; the dev compose bind-mounts `./logs`,
  while release uses the `log_data` named volume). Uvicorn access/error logs inherit the
  same root JSON handlers. `deploy/logrotate/video-dairy.conf` is a 30-day,
  `maxsize 100M` sample using `create`: `WatchedFileHandler` reopens a replaced file,
  so `copytruncate` and its loss window are unnecessary. Replace the first line with the
  actual host log directory before installing it as `/etc/logrotate.d/video-dairy`; run
  logrotate hourly for timely size-based rotation. For a release volume, locate the host
  path with `docker volume inspect <project>_log_data`.
- **Correlation**: the pre-seeded Celery `task_id` is the correlation key. The FastAPI
  middleware assigns an `X-Request-ID`; scheduling logs, delivery-ledger logs, and the Celery
  worker log (`task_id == delivery event_id`) carry the same `correlation_id`, so a single id
  retrieves the whole API → broker → worker chain.
- **Delivery semantics**: **at-least-once**, never exactly-once. Duplicate publishes are
  possible and the consumer-side `bind_or_create_running_task_run` idempotency short-circuit
  is the defence.
- **Health and metrics**: `/livez` (liveness), `/readyz` (DB + Redis + alembic head), and
  `GET /metrics` (JSON: delivery-ledger lag/failure counts, task-recovery counters, checkpoint
  progress for running analyses).
- **Delivery ledger and task lifecycle**: `TaskRun` owns the business run lifecycle,
  `TaskDelivery` owns the broker publish intent (1:1, committed in the same transaction as the
  business writes, published right after commit, and heartbeat reconciliation republishes
  failures; see ADR 0013). `DailySummaryGenerationAttempt` records daily-summary attempts
  (append-only); the pipeline state-machine trace is stored inline in
  `TaskRun.detail_json["transition"]` (`from` / `to` / `reason` / `source`, written in the same
  transaction as the CAS) and follows the 7-day `TaskRun` retention window.

### Partial Analysis and Checkpoint Resume

During analysis, progress for each sub-chunk is persisted to a durable
`SessionAnalysisCheckpoint` (unique work key per session + analysis_run + sub_chunk, storing
input fingerprint, state, event payload, token usage, and error). On mid-run failure the
session enters `PARTIAL`; a rerun resumes from the first non-success checkpoint and never
re-charges successful chunks. Token usage is attributed per session + checkpoint in
`LLMUsage`. Daily summaries, Q&A, and MCP consume only sessions with
`analysis_status == 'success'`.

### Source File Lifecycle and Deletion Policy

Missing source files are marked `file_missing` / `missing_at` (paths confined to
`VIDEO_ROOT_PATH`, rejecting `..` and non-absolute paths); the row and its relationships are
retained for provenance. Playback reports per-file `available` / `unavailable_reason` /
`missing_at` plus session-level `availability` (available / partial / unavailable); HLS
manifests include only available segments and merged video skips missing segments.

Deleting a video source applies this history-retention policy (FK rules from migration
`20260826_0017`): `video_file` CASCADE, `video_session` RESTRICT, and
`event_record.source_id` RESTRICT (retained event history
blocks deletion with business code 4004); `event_record.session_id`,
`video_session_file_rel`, `event_tag_rel.event_id`, and `session_analysis_checkpoint.session_id`
CASCADE.

### HTTP Business Error Code Mapping

A unified response middleware maps business codes to HTTP statuses: 4000→400, 4001→409,
4002→404, 4004→409, 4011→401, 4290→429, 4291→429, 5000→500, 5001→502, 5002→503. The frontend
reacts to HTTP 401 or business code 4011 by clearing auth state through an idempotent lock and
redirecting to the login page.

### Default Access URLs

- Frontend: `http://localhost:8226`
- Health check: `http://localhost:8226/health`
- MCP endpoint: `http://localhost:8226/mcp`

---

<details>
<summary><strong>Developer Reference</strong></summary>

### Tech Stack

**Backend**: FastAPI / Celery / SQLAlchemy + Alembic / PostgreSQL / Redis / httpx / ffmpeg

**Frontend**: React 19 + TypeScript + Vite / React Router / @tanstack/react-query / Zustand / hls.js / Nginx

### Core Pipeline

```text
Video Directory → VideoSource → VideoFile → VideoSession → EventRecord → DailySummary
                                                         → Chat / MCP
```

1. `heartbeat` dispatches a hot scan for each active video source every 60 seconds
2. Scans directories, parses timestamps, deduplicates by file hash, and writes to `video_file`
3. Consecutive clips are merged into `video_session` based on time gap
4. Sealed sessions are dispatched for AI analysis, producing `event_record`
5. `daily_summary` is generated on schedule or manually
6. Frontend, Q&A, and MCP capabilities are built on top of the structured results

### Directory Structure

```text
.
├── src/
│   ├── adapters/             # Vendor directory parsers (e.g. xiaomi_parser)
│   ├── api/                  # FastAPI routes, pagination, dependencies
│   │   └── mcp/              # MCP server and tool implementations (/mcp entry)
│   ├── orchestration/        # Application orchestration: pipeline task orchestration, QA, daily summary, composition root
│   ├── contracts/            # Cross-layer command contracts (Pydantic)
│   ├── ports/                # Outbound port Protocols (single definition site)
│   ├── domain/               # Domain enums / errors / constants (zero-dependency leaf)
│   ├── core/                 # Configuration, security, logging, Celery
│   ├── db/                   # Database session and initialization
│   ├── infrastructure/       # Task dispatch, LLM gateway, sampler client adapters
│   ├── models/               # SQLAlchemy models (single Base and registration source)
│   ├── providers/            # OpenAI-compatible client
│   ├── schemas/              # Pydantic request / response models
│   ├── services/             # Core business rules (incl. provider_runtime single entry and observability)
│   └── tasks/                # Thin Celery task wrappers (orchestration lives in orchestration/pipeline)
├── frontend/                 # Frontend project
├── sampler/                  # Process-external frame-sampling service (standalone container)
├── alembic/                  # Database migrations
├── tests/                    # Unit / integration tests
├── docker-compose.yml
└── Dockerfile
```

For a more complete architecture overview, see [ARCHITECTURE.en.md](ARCHITECTURE.en.md).

### Local Development

```bash
# Backend (requires PostgreSQL + Redis)
pip install -r requirements.txt
python -m src.main

# Frontend
cd frontend
npm ci
npm run dev
```

Python version: 3.10

### Key API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/auth/login` | Login |
| GET | `/api/v1/dashboard/overview` | Dashboard statistics |
| GET | `/api/v1/video-sources` | Video source list |
| POST | `/api/v1/tasks/{id}/build/full` | Full build |
| POST | `/api/v1/tasks/analyze/{session_id}` | Manual analysis |
| POST | `/api/v1/tasks/summarize` | Manual daily report generation |
| GET | `/api/v1/tasks/runs` | Task run records list (renamed route; see Breaking Changes) |
| POST | `/api/v1/chat/ask` | Natural language Q&A |
| GET | `/api/v1/daily-summaries` | Daily report list |
| POST | `/mcp` | MCP JSON-RPC endpoint |

### Common Commands

```bash
# Reset scan/session/event/task data
docker compose exec backend python -m src.reset_pipeline_data

# Backend tests (all DB tests use real PostgreSQL; set DATABASE_URL; no SQLite)
python3 -m pytest tests/unit -q
python3 -m pytest -m postgres

# Migration checks
python3 -m alembic upgrade head
python3 -m alembic heads   # expect 20261127_0035

# Code checks
ruff check .
ruff format --check src tests
```

</details>

---

<details>
<summary><strong>More Screenshots</strong></summary>

![Pet Profile](image-2.png)

![Q&A Page](image-3.png)

![Family Profile](image-4.png)

</details>
