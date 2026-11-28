> **中文版**: [ARCHITECTURE.md](ARCHITECTURE.md)

# Architecture Document

## 1. Purpose

This document describes the system architecture, module responsibilities, core business workflows, key data models, and deployment topology based on the current codebase. It serves as a reference for maintenance, delivery, and further development.

## 2. System Overview

This is an offline analysis system for home surveillance video.

Input consists of surveillance recording files from a NAS or local directory. Output includes structured events, playable sessions, daily family digests, and query capabilities for the frontend, bots, and agents.

The project is not a real-time stream processing system. It is an offline pipeline built around "directory scanning + asynchronous analysis".

## 3. High-Level Architecture

```text
                +----------------------+
                |   React + Nginx UI   |
                +----------+-----------+
                           |
                           v
                +----------------------+
                |   FastAPI Backend     |
                |  REST API / Media /   |
                |       MCP Server      |
                +----+-------------+----+
                     |             |
                     |             v
                     |     +---------------+
                     |     | OpenAI Compat  |
                     |     | LLM Providers  |
                     |     +---------------+
                     |
                     v
             +-------------------+
             | PostgreSQL        |
             | business facts    |
             +-------------------+
                     ^
                     |
             +-------------------+
             | Celery Worker     |
              | build/analyze/    |
              | summary           |
             +-------------------+
                     ^
                     |
             +-------------------+
             | Redis             |
             | broker/backend    |
             +-------------------+

Video Directory / NAS -> Scan Task -> VideoFile -> VideoSession -> EventRecord -> DailySummary
```

## 4. Layers and Module Responsibilities

### 4.1 `src/main.py`

- Creates the FastAPI application
- Registers the API Router and MCP Router
- Runs `init_db()` at startup, which executes Alembic migrations and initializes the default admin user
- Exposes `/health`, `/livez`, `/readyz`, `/metrics`, and `/health/bootstrap`

### 4.2 `src/api/`

Responsibility: External HTTP interface layer.

Key files:

- `src/api/v1/api.py`
- `src/api/v1/endpoints/auth.py`
- `src/api/v1/endpoints/video_sources.py`
- `src/api/v1/endpoints/tasks.py`
- `src/api/v1/endpoints/events.py`
- `src/api/v1/endpoints/sessions.py`
- `src/api/v1/endpoints/daily_summaries.py`
- `src/api/v1/endpoints/chat.py`
- `src/api/v1/endpoints/llm_providers.py`
- `src/api/v1/endpoints/media.py`
- `src/api/v1/endpoints/home_profile.py`
- `src/api/v1/endpoints/system_config.py`
- `src/api/v1/endpoints/onboarding.py`

Interface characteristics:

- Unified JWT authentication; dependencies defined in `src/api/deps.py`
- Provides paginated lists, detail views, create/update operations, and task triggers
- `media.py` serves raw file streams, session merged streams, and HLS playback manifests

### 4.3 `src/orchestration/`

Responsibility: Application orchestration layer.

Sub-modules:

- `orchestration/pipeline/`
  - Home of Celery task orchestration (`analyzer` / `session_build` / `summarizer` / `maintenance`)
  - `src/tasks/*` only parse parameters and dispatch; the real orchestration lives here
- `orchestration/tasks/`
  - HTTP use cases for task control (analyze trigger, stop / retry, run-record deletion)
- `orchestration/qa/`
  - Q&A use cases, agentic loop, retrieval strategies, output DTOs
- `orchestration/query/`
  - Shared `HomeQueryService` plus the MCP/QA shared tool core `tool_service.py`
    (single dispatch `dispatch_tool`, single schema table `build_tool_specs`)
- `orchestration/daily_summary/`, `orchestration/summary_attempt/`, `orchestration/summary_publication/`
  - Daily-summary attempt recording and atomic publication
- `orchestration/auth/`, `orchestration/home_profile/`, `orchestration/llm_providers/`, `orchestration/system_config/`
  - Orchestration use cases for the remaining business domains
- Cross-layer command contracts live in `src/contracts/`, outbound port Protocols in `src/ports/`;
  prompt assembly lives in `src/services/prompt_builder/`

Characteristics:

- This layer hosts "business orchestration logic" but is not a full DDD implementation; some core business rules still reside in `services`
- `src/orchestration/bootstrap.py` is the composition root: `Container` + `bootstrap_production()` / `bootstrap_for_tests()` bind `infrastructure` adapters to the Protocols in `src/ports`; `api` (including `api/mcp`) and `tasks` obtain the dispatcher, LLM gateway, and Celery control surface through it

### 4.4 `src/services/`

Responsibility: Core domain services.

Key services:

- `session_build/`: Directory scanning, deduplication, session merging, and sealing split into discovery, dedupe, reducer, persistence, seal policy, and runner stages
- `analysis/`: Session analysis split into claim, chunk planning, sub-chunk execution, checkpoints, aggregation, and finalization
- `summarizer/`: Daily-summary scheduling, evidence, generation, parsing, and finalization stages
- `dispatch/` and `maintenance/`: Task claim/lease/dedupe/cancel plus hot scheduling, recovery, and retention policies
- `session_analysis_video.py`: file-level sub-chunk construction (one file per sub-chunk, no slicing or merging) and `raw_mp4` payload
- `daily_summary/*`: Daily report preprocessing and output parsing
- `home_profile.py`: Family profile context building
- `dashboard/`: Dashboard statistics (`queries` / `presenter` split)
- `provider_runtime.py`: single entry for provider selection / key decryption / gateway build
  (`ProviderPurpose` declares lookup, capability checks and quota semantics per purpose;
  there is no second hand-rolled build site in the repository)
- `prompt_builder/`: single entry for business prompt assembly (QA / daily summary / vision
  recognition / entity appearance / probe templates)
- `observability/`: `/metrics` snapshot builders
- `provider_selector.py`: Vision model / QA model selection
- `video_source_validator.py`: Video directory validation

This is the most important layer in the current project, housing the majority of real business rules.

### 4.5 `src/tasks/`

Responsibility: Celery async execution entry (thin wrappers, each task module under 80 lines:
parameter parsing, task registration, DB transaction and delivery wiring only; the real
orchestration lives in `src/orchestration/pipeline/` under `analyzer` / `session_build` /
`summarizer` / `maintenance`).

Key tasks:

- `session_build.py`
  - Hot scan, full scan
- `analyzer.py`
  - Session visual analysis
- `summarizer.py`
  - Daily family report generation and scheduled dispatch
- `task_maintenance.py`
  - Heartbeat, timeout recovery, log cleanup

Scheduling strategy:

- `heartbeat`: Runs every 60 seconds
- `dispatch_scheduled_daily_summary_task`: Runs every 60 seconds
- Analysis tasks enter `analysis_hot` / `analysis_full` queues by priority

### 4.6 `src/models/`

Responsibility: Database model layer.

Core entities:

- `AdminUser`: Admin account
- `VideoSource`: Video source configuration
- `VideoFile`: Scanned recording file
- `VideoSession`: Logical session formed by merging consecutive recording clips
- `VideoSessionFileRel`: Ordered relationship between sessions and file segments
- `EventRecord`: Structured event identified by AI
- `DailySummary`: Daily report
- `LLMProvider`: Model service configuration and capability flags
- `TaskRun`: Async task run and status
- `HomeProfile` / `HomeEntityProfile`: Family profile
- `SystemConfig`: System-level configuration
- `AppRuntimeState`: Runtime protection state, e.g., daily report dispatch guard
- `ChatQuery`: Q&A query record
- `LLMUsage`: LLM token usage accounting

### 4.7 `src/db/`

Responsibility: Database infrastructure.

- `session.py`: Engine / SessionLocal / get_db
- `init_db.py`: Alembic upgrade, default admin initialization, database availability retry,
  migration advisory lock
- `readiness.py`: health-check implementation for `/livez` / `/readyz`
- `metrics.py`: legacy location of the `/metrics` snapshot builders (delivery-ledger lag /
  failures, task recovery, checkpoint progress); the owning location is
  `src/services/observability/metrics.py` (relocation finishing up; the observability package
  is the target)

> `Base` declaration and model registration are single-source: defined in
> `src/models/base.py` and re-exported / registered by `src/models/__init__.py`; the former
> `src/db/base.py` / `src/db/base_class.py` have been deleted.

Migration conventions:

- `20260320_0001` is the current PostgreSQL baseline snapshot
- Subsequent schema changes evolve through incremental Alembic revisions; runtime `create_all()` is no longer used as a migration mechanism

### 4.8 `src/providers/` and `src/infrastructure/`

Responsibility: External system adapters.

- `providers/openai_client.py`: OpenAI-compatible API client
- `infrastructure/llm/openai_gateway.py`: LLM Gateway factory and adapter
- `infrastructure/tasks/celery_dispatcher.py`: Task dispatcher implementation

### 4.9 `src/api/mcp/`

Responsibility: MCP Server and tool capabilities.

Key capabilities:

- Protocol version negotiation
- Token authentication
- Session management
- Tool listing and invocation
- MCP call auditing writes to the structured JSON file logs under `LOG_DIR`; nothing is stored in the database

Implemented tools:

- `get_data_availability`
- `search_events`
- `get_sessions`
- `get_daily_summary`
- `ask_home_monitor`

### 4.10 `frontend/`

Responsibility: Frontend admin console.

Tech stack: React 19, TypeScript, Vite, React Query, Zustand, hls.js.

Main pages:

- Login
- Dashboard
- Video source management
- Session list
- Event list and detail
- Daily report list
- Task center
- LLM Provider configuration
- Family profile
- System configuration
- Chat Q&A
- Onboarding wizard

Nginx forwards `/api/`, `/mcp`, and `/health` to the backend.

## 5. Core Business Workflows

### 5.1 Video Source Scanning and Session Building

Core code:

- `src/tasks/session_build.py` (thin wrapper) → `src/orchestration/pipeline/session_build.py`
- `src/services/session_build/runner.py`
- `src/adapters/xiaomi_parser.py`

Workflow:

1. `task_maintenance.heartbeat` iterates over all enabled, non-paused video sources every 60 seconds
2. If no active scan task of the same type exists for a video source, a hot scan task is dispatched
3. `session_build.runner.run()` invokes `XiaomiDirectoryParser.scan_directory()` through the discovery stage
4. `VideoFile.file_path_hash` is used for deduplication, preventing duplicate ingestion and analysis
5. New files are appended to the current open session in chronological order; a new session is created only when the gap between adjacent clips exceeds `MERGE_GAP_SECONDS` (= 1 second)
6. In hot scan mode, only the most recent open session is kept; older open sessions are sealed
7. If an open session receives no new clips within 600 seconds, it is also sealed
8. After sealing, an analysis task is automatically dispatched

Key rules:

- Merge threshold: `MERGE_GAP_SECONDS = 1`
- Seal buffer: `SEAL_BUFFER_SECONDS = 600`
- Scan modes: `hot` / `full`

### 5.2 Session Analysis and Event Generation

Core code:

- `src/tasks/analyzer.py` (thin wrapper) → `src/orchestration/pipeline/analyzer.py`
- `src/services/session_analysis_video.py`
- `src/services/video_analysis/output_parser.py`
- `src/services/video_analysis/mapper.py`
- `src/services/frame_sampling/` (image-input mode: input-mode decision, policy parsing, frame budget, fingerprint)
- `sampler/` (process-external frame-sampling service, FastAPI, standalone container)

Workflow:

1. Tasks can only claim a session from `SEALED` state, transitioning it to `ANALYZING`
2. Split by file: every video file in the session maps to exactly one sub-chunk / one LLM call — no merging, no splitting (the historical two-level 600s→60s chunking was removed)
3. The LLM payload follows the provider's input mode: vision providers use `raw_mp4` (each single-file sub-chunk sent as base64 with `media_io_kwargs.video.num_frames` for server-side uniform sampling; default 120, configurable via `extra_config_json.num_frames`, range 1–600); image-only providers use the frame-sampling path (see "Visual input modes" below). The client no longer retains keyframe decoding, MAD/pHash, JPEG preprocessing, or cross-file concat.
4. Build LLM prompt per sub-chunk (preserve sub-chunk offset; `base_offset_seconds = sub_chunk.start_offset_seconds`)
5. Call OpenAI-compatible vision model (payload injected via `chat_completion(..., extra_body={...})`)
6. The returned JSON is parsed and converted into multiple `EventRecord` entries (offsets are absolute session-time, non-negative)
7. Previous events for the session are replaced (overwrite strategy)
8. Segment summaries are aggregated and written back to `VideoSession`
9. Analysis status is updated to `SUCCESS`

Analysis and checkpoint/resume semantics:

- Tasks claim a session via `_claim_session_for_analysis`: an atomic conditional status
  update (`transition_session`'s `UPDATE ... WHERE id AND status IN ('sealed','partial')`)
  followed by a commit; the subsequent SELECT only fetches the row back. This is an atomic
  compare-and-set, not a select-then-update, so there is no concurrent-claim race.
- Progress for each sub-chunk is persisted to a durable `SessionAnalysisCheckpoint` (unique
  work key per session + analysis_run + sub_chunk, storing input fingerprint, state, event
  payload, token usage, and error). On mid-run failure the session enters `PARTIAL`; a rerun
  resumes from the first non-success checkpoint and never re-charges successful chunks. Token
  usage is attributed per session + checkpoint in `LLMUsage`.
- The finalize step merges completed checkpoints into the session-visible event set; daily
  summaries, Q&A, and MCP consume only sessions with `analysis_status == 'success'`.

Additional mechanisms:

- Task run binding and status persistence; detail_json records sub-chunk planning and execution results
- Token quota checking and token usage recording
- Deadlock retry and analysis status rollback
- On failure, the raw model response summary fragments are preserved for debugging

Visual input modes (`raw_mp4` / image frame sampling; decision recorded in ADR 0014, see the
Chinese README "Image input & frame sampling" for the full parameter table):

- **Mode decision**: `resolve_input_mode` reads `LLMProvider.extra_config_json.frame_sampling`;
  the key present with `enabled` absent or `true` selects image mode, missing or malformed
  config always falls back to video mode (never raises)
- **Image data flow**: per-model sampling policy (`mode` of `uniform` / `dedupe` / `event` /
  `keyframe`) → frame budget plan (`compute_frame_plan`) → out-of-process sampler
  `POST /sample` → text/image interleaved payload (timestamp labels per frame) → output parsed
  into the same `EventRecord` shape with offsets aligned to frame timestamps
- **Same file granularity on both paths**: one file = one sub-chunk = one LLM call
- **No fallback chain**: image mode hard-depends on the sampler; sampler failure makes the
  per-file call fail and the session land in `PARTIAL` / `FAILED`, re-triggered manually via
  `POST /api/v1/tasks/analyze/{session_id}`
- **No second frame-extraction implementation in the backend process**: no ffmpeg decoding,
  no cv2 / numpy in-process; decoding and JPEG encoding happen only inside the sampler

### 5.3 Daily Family Report Generation

Core code:

- `src/tasks/summarizer.py` (thin wrapper) → `src/orchestration/pipeline/summarizer.py`
- `src/services/summarizer/`
- `src/services/prompt_builder/compiler.py`

Workflow:

1. Beat checks every 60 seconds whether it is time to generate the daily report
2. By default, the report covers "yesterday's" data
3. Events for the target day are queried from `EventRecord`
4. Family profile data is combined to extract known subjects, topic mappings, and attention item candidates
5. If the prompt size is small, `single_pass` mode is used
6. If the prompt size is large, `split_serial` mode is used: summaries are first generated per subject, then an overall summary is produced
7. Results are trimmed to a display-friendly length range
8. The report is published by `summary_date`, while `DailySummaryGenerationAttempt` retains every attempt

Protection mechanisms:

- Dispatch guard in `AppRuntimeState` prevents duplicate dispatch within the same minute
- No regeneration occurs if a summary already exists or a task is already running

### 5.4 Natural Language Q&A

Core code:

- `src/api/v1/endpoints/chat.py`
- `src/orchestration/qa/service.py`
- `src/orchestration/qa/agent.py`
- `src/orchestration/qa/tools.py`

Workflow:

1. Receives a question text
2. Selects a QA Provider (must support tool calling)
3. Builds the family-context / data-availability system prompt
4. Agentic loop: the model issues tool calls (`get_data_availability` / `search_events` / `get_sessions` / `get_daily_summary`), up to 2 rounds
5. Generates the final answer from the tool results
6. Records a `ChatQuery` (with referenced events and sessions)

Characteristics:

- Tool-calling agentic Q&A; the old "intent parse + layered retrieval + evidence compression" path has been removed
- Can return referenced events and sessions
- QA Providers are validated to support tool calling on create/edit

### 5.5 MCP Capabilities

Core code:

- `src/api/mcp/server.py`
- `src/api/mcp/tools.py`
- `src/orchestration/query/tool_service.py`

Characteristics:

- Uses a JSON-RPC style interface
- Supports initialization, protocol negotiation, sessions, tool listing, and tool invocation
- Suitable as a stable tool interface layer for agents and bots

## 6. Key Data Model Relationships

Main pipeline:

```text
VideoSource 1 --- n VideoFile
VideoSource 1 --- n VideoSession
VideoSession 1 --- n VideoSessionFileRel --- n VideoFile
VideoSession 1 --- n EventRecord
DailySummary 1 --- 1 summary_date
```

Model descriptions:

- `VideoSource`
  - Describes a recording source
  - Contains name, location, type, configuration, enabled status, validation result
- `VideoFile`
  - A single recording file
  - Deduplicated by path hash
- `VideoSession`
  - A logical session formed from consecutive recording clips
  - Holds analysis status, summary, activity level, subjects, and other fields
- `EventRecord`
  - A structured event recording time, action, subject, attention flag, offset, etc.
- `DailySummary`
  - Structured daily summary result
- `TaskRun`
  - Records task status, target, message, retries, and queue task ID (business run lifecycle)
- `TaskDelivery` (delivery-intent ledger, 1:1 with `TaskRun`; heartbeat reconciliation republishes)
  - Records the publish intent: Celery task name, queue, payload, status
    (pending/publishing/published/failed), retries and lease
  - The ledger's `event_id` is the pre-seeded broker `task_id`; publishing happens right
    after commit and failures are retried by the heartbeat (ADR 0013)
- `DailySummaryGenerationAttempt`
  - Append-only record of each daily-summary generation attempt per `summary_date`
    (including failure/timeout reasons)
- `SessionAnalysisCheckpoint`
  - Analysis checkpoint-resume and progress; source of the `/metrics` checkpoint progress
- `AppRuntimeState`
  - Runtime protection state; also stores heartbeat metric snapshots
    (`heartbeat_last_counters`)
- `LLMUsage`
  - LLM token usage accounting

> State-machine trace: each legal `VideoSession` / `TaskRun` transition writes the latest
> trace (`from` / `to` / `reason` / `source`) inline into `TaskRun.detail_json["transition"]`,
> in the same transaction as the CAS, retained through the 7-day `TaskRun` cleanup window.
> There is no dedicated state-machine audit table.

## 7. Deployment Architecture

### 7.1 Docker Compose Services

`docker-compose.yml` defines the following services (5-container topology; `sampler` lives under
compose profile `sampler`):

- `postgres`
  - PostgreSQL 17
- `redis`
  - Redis, serving as Celery broker and result backend
- `backend`
  - Hosts four processes via supervisord (see `supervisord.conf`):
    - `api`: FastAPI + Uvicorn
    - `worker`: consumes the `celery` queue (scan, daily report, maintenance), concurrency=2
    - `vision-worker`: consumes `analysis_hot` / `analysis_full` with `concurrency=1`
    - `beat`: scheduled dispatch of heartbeat and daily report tasks (single instance)
- `frontend`
  - Nginx hosting frontend static assets and proxying backend APIs
- `sampler` (compose profile `sampler`, enabled for image-input mode)
  - Process-external frame-sampling service: standalone FastAPI container that only decodes
    with ffmpeg and encodes JPEG; no ONNX / cv2 / numpy inference
  - `GET /healthz` returns `{status, version}` (always 200); `POST /sample` samples frames from
    whitelisted videos and the response carries only base64 JPEG frames (`frames`) plus `elapsed_ms`
  - The video root is mounted read-only and `SAMPLER_ALLOWED_ROOTS` restricts readable paths;
    no Postgres / Redis connections
  - Candidate windows come from ffmpeg scene detection and only drive the internal `event`
    selection mode; they never enter the HTTP response. The ONNX person detector has been
    removed (no consumers)
  - Shipped in `docker-compose.yml`; enable with `docker compose --profile sampler up -d`

### 7.2 Container Startup Notes

- Backend image is based on `python:3.10-slim`
- `ffmpeg` and `supervisor` are installed in the image
- Frontend image uses a two-stage build: Node for building, Nginx for serving
- `backend` depends on `postgres` and `redis` health checks; `frontend` depends on the
  `backend` health check
- Any process inside the `backend` container is auto-restarted by supervisord;
  process-level health can be observed via `/metrics` (delivery-ledger lag, task recovery
  counters) and `docker top hm_backend`
- Restarting / recreating `backend` interrupts in-flight tasks: `acks_late` returns
  messages to the queue, and analysis checkpoint-resume guarantees no data loss and
  no double billing

### 7.3 Volume Mounts

- `./xiaomi_video:/data/videos`
- `./data:/data`
- `./logs:/data/logs`
- `./postgres_data:/var/lib/postgresql/data`
- `./redis_data:/data`

Where:

- `/data/videos`: Raw surveillance recordings
- `/data/hls`: Playback cache root (`PLAYBACK_CACHE_ROOT`; three namespaces: HLS manifests, sampled frame sets, merged playback cache)
- `/data/logs`: Per-process JSON file log directory (`LOG_DIR`; release uses the `log_data` named volume)

> Current state (wave-6 shipped): session merged playback files are generated under
> `PLAYBACK_CACHE_ROOT/session_merged` (local disk) with a 24-hour idle TTL
> (`MERGED_CACHE_TTL_SECONDS`), a 20GB total cap (`MERGED_CACHE_MAX_BYTES`, LRU eviction
> beyond it), and a 1800-second in-use guard window (`MERGED_CACHE_GRACE_SECONDS`); legacy
> caches left under `VIDEO_ROOT_PATH/session_merged` by older releases are handled by the
> one-shot controlled cleanup command `python3 -m scripts.cleanup_legacy_merged_cache`
> (dry-run by default; `--yes` to delete). Startup logs a WARNING when `PLAYBACK_CACHE_ROOT`
> sits inside `VIDEO_ROOT_PATH`.

### 7.4 Environment Variables

Key environment variables:

- `APP_ENV` (`production` enforces that `SECRET_KEY` / `MEDIA_SIGNING_KEY` differ and
  validates the `PROVIDER_KEY_ENCRYPTION_KEY` format)
- `DATABASE_URL`
- `REDIS_URL`
- `SECRET_KEY`
- `MEDIA_SIGNING_KEY` (media signing key, must differ from `SECRET_KEY`)
- `PROVIDER_KEY_ENCRYPTION_KEY` (`v1:<Fernet key>` format, at-rest encryption for provider API keys)
- `MCP_TOKEN`
- `VIDEO_ROOT_PATH`
- `PLAYBACK_CACHE_ROOT`
- `DEFAULT_ADMIN_USERNAME`
- `DEFAULT_ADMIN_PASSWORD`
- `DB_INIT_MAX_RETRIES`
- `DB_INIT_RETRY_INTERVAL_SECONDS`
- `DEFAULT_LOCALE`
- `ACCESS_TOKEN_EXPIRE_MINUTES`
- `ENTITY_IMAGE_ROOT`
- `SESSION_PLAYBACK_MODE`
- `LOG_DIR` (default `/data/logs`; per-process JSON file logs for api / worker /
  vision-worker / beat, stdout double-write; compose must mount the same path)
- `METRICS_TOKEN` (empty by default; when set, `/metrics` requires the token)

> Session analysis has no chunk/slice env vars anymore: `ANALYZER_SEGMENT_SECONDS` /
> `ANALYZER_LLM_CHUNK_SECONDS` / `ANALYZER_VIDEO_KEYFRAME_*` were removed. The unit is the
> video file (one file = one LLM call); the real per-file duration is probed with `ffprobe`
> at ingest (falling back to 60s).
>
> Media manifest/segment/entity-avatar TTLs come from the system-config keys
> `media_manifest_ttl_seconds` / `media_segment_ttl_seconds` / `media_entity_image_ttl_seconds`
> (default 1800 seconds each), read by the media playback endpoint, the HLS manifest, and the
> entity-avatar signing; they are **not env vars**.

Note: The root `.env.example` has been updated to reflect the actual PostgreSQL, Redis, MCP, and playback cache directory configuration. Refer to `src/core/config.py` and `docker-compose.yml` as the authoritative runtime references.

Development and deployment toolchain conventions:

- Python version is standardized at 3.10
- Alembic migrations have been verified to upgrade from baseline to `head` on an empty PostgreSQL database

## 8. Frontend Pages to Backend Capability Mapping

- Dashboard → `dashboard/overview`
- Video source management → `video-sources`
- Session management → `sessions`
- Event management → `events`
- Daily report management → `daily-summaries`
- Task center → `tasks/runs`
- LLM Provider → `providers`
- Family profile → `home-profile`
- System configuration → `system-config`
- Q&A → `chat/ask`
- Onboarding wizard → `onboarding/status`

## 9. Runtime Key Mechanisms

### 9.1 Idempotency and Deduplication

- Video files are deduplicated by `file_path_hash`
- Tasks are protected from duplicate dispatch via `TaskRun + dedupe_key + singleton guard`
- Daily reports use `summary_date` unique constraint for upsert

### 9.2 State Machine

Session analysis states (`analysis_status`) include:

- `open`
- `sealed`
- `analyzing`
- `partial` (partial analysis: some checkpoints succeeded but not all; resumable)
- `success`
- `failed`

`pipeline_state.py` centralizes legal `VideoSession` and `TaskRun` transitions; the latest
transition trace (`from` / `to` / `reason` / `source`) is written inline into
`TaskRun.detail_json["transition"]` in the same transaction as the CAS and follows the
7-day `TaskRun` retention window. There is no dedicated audit table. Scan builds and task
runs retain their own state sets.

The initial `analysis_status` is `open` (not `pending`; `pending` was only a stale column default,
normalised to `open` by migration `20260928_0027`). The same migration adds DB CHECK constraints on
`video_session.analysis_status` and `task_run.status`, so an illegal state cannot be written.

### 9.3 Media Lifecycle and Source Deletion (FK Policy)

The media models follow these FK deletion rules (migration `20260826_0017`):

- `video_file.source_id` -> `video_source`: `CASCADE`
- `video_session.source_id` -> `video_source`: `RESTRICT`
- `event_record.source_id` -> `video_source`: `RESTRICT` (event history is retained; deleting
  a video source while retained history exists is rejected with business code 4004)
- `event_record.session_id` -> `video_session`: `CASCADE`
- `video_session_file_rel` (session_id / video_file_id) -> `video_session` / `video_file`: `CASCADE`
- `event_tag_rel.event_id` -> `event_record`: `CASCADE`
- `session_analysis_checkpoint.session_id` -> `video_session`: `CASCADE`

Before rewriting the FKs, migration `20260826_0017` runs `_assert_no_existing_orphans()` and
aborts on dangling references. Source deletion is performed by `delete_video_source` per this
policy and is blocked on retained event history.

### 9.4 Dispatch and Source-Scan Serialization + Lease Recovery

- Only one active scan task of a given type is allowed per video source
  (`TaskRun + dedupe_key + singleton guard`), preventing concurrent scans of the same
  directory at the dispatch level.
- Analysis tasks enter the `analysis_hot` / `analysis_full` queues by priority;
  the `vision-worker` process (supervised inside the backend container) consumes them
  serially with concurrency=1, preventing parallel analysis within the same queue at
  the execution level.
- The heartbeat task reclaims orphaned pending tasks and performs timeout recovery (lease
  recovery): runtime states left behind by a crashed process can be re-claimed by the
  heartbeat, which, combined with the atomic claim and analysis checkpoints, enables
  checkpoint resume.

### 9.5 Home Timezone

The `home_timezone` system-config key uses an IANA timezone (default `Asia/Shanghai`,
validated via ZoneInfo; invalid timezone writes are rejected). All timestamps are stored as
timezone-aware UTC; "daily"-boundary logic (e.g. reports) computes the local day range via
`home_timezone`. Migration `20260825_0014` reinterprets legacy naive `Asia/Shanghai`
wall-clock timestamps as UTC instants via `AT TIME ZONE 'Asia/Shanghai'`.

### 9.6 Error Status Middleware

`ResponseStatusMiddleware` maps JSON responses carrying a business code to HTTP statuses
(per `_STATUS_BY_CODE` in `src/api/error_status.py`): 4000→400, 4001→409, 4002→404,
4004→409, 4011→401, 4290→429, 4291→429, 5000→500, 5001→502, 5002→503. The frontend reacts to
HTTP 401 or business code 4011 through the idempotent lock in `authRecovery.ts`, clearing
auth state and redirecting to the login page.

### 9.7 Failure Recovery

- DB initialization supports retry
- Celery tasks support timeout recovery
- Analysis deadlocks support retry
- Orphaned pending tasks can be reclaimed by the heartbeat task

### 9.8 Observability and Operations

- **Structured JSON logging and redaction**: `src/core/logging_config.py` provides
  `configure_logging()` (one-line JSON root handler), `RedactingJsonFormatter`, and
  `redact()` (scrubs secrets, connection strings, sensitive JSON values, and
  `VIDEO_ROOT_PATH` paths).
- **Correlation**: the pre-seeded Celery `task_id` (equal to the delivery ledger's
  `event_id`) threads through the FastAPI `CorrelationMiddleware`, scheduling logs, delivery
  logs, and the Celery `task_prerun` signal, so a single id retrieves the full
  API → broker → worker chain.
- **Health probes and metrics**: `/livez`, `/readyz` (DB + Redis + alembic head), and
  `GET /metrics` (delivery-ledger lag/failures, task-recovery counters, checkpoint progress).
- **Backup/restore**: `scripts/backup_restore_db.py` provides checksummed
  backup / verify / restore for a verified backup before irreversible migrations.
- **Migration serialization**: `init_db` serializes Alembic migration at container bootstrap
  with a PostgreSQL advisory lock (`pg_advisory_lock`).
- **At-most-once vs at-least-once**: delivery is **at-least-once**, defended by consumer-side
  idempotency; nothing here claims exactly-once.

## 10. Testing and Quality Assurance

Backend tests are located in `tests/unit/` and `tests/integration/`.

Common commands:

```bash
python3 -m pytest tests/unit -q         # unit tests (DB cases use real PostgreSQL)
python3 -m pytest -m postgres           # integration tests; also require real PostgreSQL (DATABASE_URL)
python3 -m alembic upgrade head
python3 -m alembic heads                # expect 20261127_0035
ruff check .
ruff format --check src tests
```

Existing test coverage includes:

- QA prompt and retrieval logic
- MCP tools and MCP HTTP interface
- Onboarding HTTP
- Daily summary tasks and output parsing
- Video source validation, task dispatch binding, etc.

## 11. Current Architecture Characteristics and Recommendations

### Current Characteristics

- The architecture is pragmatic, with a clear main trunk that facilitates rapid iteration
- Fixed four-layer one-way dependency: `transport (api / mcp / tasks) -> orchestration ->
  services -> models/db`; `core` / `domain` / `ports` / `contracts` are shared abstraction
  layers that depend on no upper layer
- MCP lives in `src/api/mcp` (the outbound HTTP transport surface); task orchestration
  lives in `src/orchestration/pipeline/`
- Provider selection / decryption / gateway build has exactly one entry:
  `services/provider_runtime.py`
- Frontend, backend, task system, media playback, and agent interfaces form a complete closed loop

### Recommendations

- `.env.example`, `docker-compose.yml`, and `src/core/config.py` should stay consistent with each other
- `orchestration/bootstrap.py` is already the unified dependency-injection entry point; bind new adapters there
- Media streaming endpoints may benefit from finer-grained authentication in the future (as noted in code comments)
- If more vendor directory formats need to be supported in the future, `adapters/` can be extended accordingly

## 12. One-Line Summary

At its core, this project is a home video intelligent analysis platform built around "directory scanning + asynchronous AI analysis + structured result service delivery".
