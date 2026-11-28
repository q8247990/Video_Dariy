> **English version**: [ARCHITECTURE.en.md](ARCHITECTURE.en.md)

# 架构文档

## 1. 文档目标

本文档基于当前代码实现，梳理项目的系统架构、模块职责、核心业务流程、关键数据模型与部署方式，便于后续维护、交付和二次开发。

## 2. 系统定位

这是一个家庭监控视频离线分析系统。

输入是 NAS 或本地目录中的监控录像文件，输出是结构化事件、可播放会话、家庭日报，以及面向前端、Bot、Agent 的查询能力。

项目不是实时流处理系统，而是以“目录扫描 + 异步分析”为核心的离线流水线系统。

## 3. 总体架构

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

视频目录 / NAS -> 扫描任务 -> VideoFile -> VideoSession -> EventRecord -> DailySummary
```

## 4. 分层与模块职责

### 4.1 `src/main.py`

- 创建 FastAPI 应用
- 注册 API Router 与 MCP Router
- 启动时执行 `init_db()`，自动跑 Alembic 迁移并初始化默认管理员
- 暴露 `/health`、`/livez`、`/readyz`、`/metrics` 与 `/health/bootstrap`

### 4.2 `src/api/`

职责：对外 HTTP 接口层。

核心文件：

- `src/api/v1/api.py`
- `src/api/v1/endpoints/auth.py`
- `src/api/v1/endpoints/video_sources.py`
- `src/api/v1/endpoints/tasks.py`
- `src/api/v1/endpoints/events.py`
- `src/api/v1/endpoints/sessions.py`
- `src/api/v1/endpoints/daily_summaries.py`
- `src/api/v1/endpoints/dashboard.py`
- `src/api/v1/endpoints/chat.py`
- `src/api/v1/endpoints/llm_providers.py`
- `src/api/v1/endpoints/media.py`
- `src/api/v1/endpoints/home_profile.py`
- `src/api/v1/endpoints/system_config.py`
- `src/api/v1/endpoints/onboarding.py`

接口特点：

- 统一通过 JWT 鉴权，依赖定义在 `src/api/deps.py`
- 提供分页列表、详情、创建、更新、触发任务等接口
- `media.py` 提供原始文件流、Session 合并流和 HLS 播放清单

### 4.3 `src/orchestration/`

职责：应用编排层。

子模块：

- `orchestration/pipeline/`
  - Celery 任务编排的归属地（`analyzer` / `session_build` / `summarizer` / `maintenance`）
  - `src/tasks/*` 只做参数解析与薄调度，实际编排在这些模块里
- `orchestration/tasks/`
  - 任务控制 HTTP 用例（analyze 触发、stop / retry、删除运行记录）
- `orchestration/qa/`
  - 问答用例、agentic loop、检索策略、输出 DTO
- `orchestration/query/`
  - 共享查询服务 `HomeQueryService` 与 MCP/QA 共用的工具核心 `tool_service.py`
    （唯一执行分发 `dispatch_tool` 与唯一 schema 表 `build_tool_specs`）
- `orchestration/daily_summary/`、`orchestration/summary_attempt/`、`orchestration/summary_publication/`
  - 日报生成的尝试记录与原子发布
- `orchestration/auth/`、`orchestration/home_profile/`、`orchestration/llm_providers/`、`orchestration/system_config/`
  - 各业务域的编排用例
- 跨层命令契约在 `src/contracts/`，出站端口 Protocol 在 `src/ports/`；
  Prompt 组装在 `src/services/prompt_builder/`

特点：

- 这里承载了“业务编排逻辑”，但不是完整 DDD；部分核心业务仍落在 `services` 中
- `src/orchestration/bootstrap.py` 是组合根：`Container` + `bootstrap_production()` /
  `bootstrap_for_tests()` 将 `infrastructure` 适配器绑定到 `src/ports` 的 Protocol，
  `api`（含 `api/mcp`）/ `tasks` 经它注入调度器、LLM 网关与 Celery 控制面

### 4.4 `src/services/`

职责：核心领域服务。

关键服务：

- `session_build/`：按 discovery、dedupe、reducer、persistence、seal_policy 与 runner 拆分目录扫描、去重入库、Session 合并和封口
- `analysis/`：按 claim、chunk plan、sub-chunk、checkpoint、聚合与 finalize 拆分 Session 分析
- `summarizer/`：按调度、证据、生成、解析与 finalize 拆分日报生成
- `dispatch/` 与 `maintenance/`：任务 claim/lease/dedupe/cancel，以及热调度、超时恢复、文件/日志清理
- `session_analysis_video.py`：文件级 sub-chunk 构建（一文件一 sub-chunk，不切不并）与 `raw_mp4` payload
- `daily_summary/*`：日报预处理与输出解析
- `home_profile.py`：家庭画像上下文构建
- `dashboard/`：仪表盘统计（`queries` / `presenter` 分离）
- `provider_runtime.py`：Provider 选择 / 解密 / build 的唯一入口（`ProviderPurpose` 按用途声明
  lookup、能力校验与 quota 语义；全仓不再有第二处手工 build）
- `prompt_builder/`：业务 Prompt 组装唯一入口（QA / 日报 / 视觉识别 / 实体外观 / 探针模板）
- `observability/`：`/metrics` 指标快照
- `provider_selector.py`：视觉模型 / QA 模型选择
- `video_source_validator.py`：视频目录校验

这是当前项目中最重要的一层，承载了大量真实业务规则。

### 4.5 `src/tasks/`

职责：Celery 异步执行入口（薄 wrapper，每个任务模块 <80 行：只做参数解析、任务注册、
DB 事务与投递 wiring；实际编排在 `src/orchestration/pipeline/` 的 `analyzer` /
`session_build` / `summarizer` / `maintenance` 中）。

关键任务：

- `session_build.py`
  - 热扫描、全量扫描
- `analyzer.py`
  - Session 视觉分析
- `summarizer.py`
  - 家庭日报生成与定时派发
- `task_maintenance.py`
  - 心跳、超时恢复、日志清理

调度策略：

- `heartbeat`：每 60 秒运行一次
- `dispatch_scheduled_daily_summary_task`：每 60 秒运行一次
- 分析任务按优先级进入 `analysis_hot` / `analysis_full` 队列

### 4.6 `src/models/`

职责：数据库模型层。

核心实体：

- `AdminUser`：管理员账号
- `VideoSource`：视频源配置
- `VideoFile`：扫描得到的录像文件
- `VideoSession`：多个连续录像文件合并成的逻辑会话
- `VideoSessionFileRel`：Session 与文件片段顺序关系
- `EventRecord`：AI 识别出的结构化事件
- `DailySummary`：日报
- `LLMProvider`：模型服务配置与能力标记
- `TaskRun`：异步任务运行记录与状态
- `HomeProfile` / `HomeEntityProfile`：家庭画像
- `SystemConfig`：系统级配置
- `AppRuntimeState`：运行时保护状态，如日报派发 guard
- `ChatQuery`：问答记录
- `LLMUsage`：LLM Token 用量记录
- `TagDefinition`：标签定义
- `EventTagRel`：事件与标签多对多关联

### 4.7 `src/db/`

职责：数据库基础设施。

- `session.py`：Engine / SessionLocal / get_db
- `init_db.py`：Alembic 升级、默认管理员初始化、数据库可用性重试、迁移咨询锁
- `readiness.py`：`/livez` / `/readyz` 的健康检查实现
- `metrics.py`：`/metrics` 指标快照的旧位置；归属地是 `src/services/observability/metrics.py`
  （归位迁移收尾中，以 observability 包为目标）

> `Base` 声明与模型注册是单源：定义在 `src/models/base.py`，由 `src/models/__init__.py`
> 统一导出/注册；原 `src/db/base.py` / `src/db/base_class.py` 已删除。

迁移约定：

- `20260320_0001` 是当前项目的 PostgreSQL 基线快照
- 后续结构调整通过增量 Alembic revision 演进，不再依赖运行时 `create_all()` 充当迁移逻辑

### 4.8 `src/providers/` 与 `src/infrastructure/`

职责：外部系统适配。

- `providers/openai_client.py`：OpenAI 兼容接口客户端
- `infrastructure/llm/openai_gateway.py`：LLM Gateway 工厂与适配
- `infrastructure/tasks/celery_dispatcher.py`：任务派发器实现

### 4.9 `src/api/mcp/`

职责：MCP Server 与工具能力。

关键能力：

- 协议版本协商
- Token 鉴权
- Session 管理
- 工具列表与调用
- MCP 调用审计写结构化 JSON 文件日志（`LOG_DIR` 下的进程日志），不再入库

已实现工具包括：

- `get_data_availability`
- `search_events`
- `get_sessions`
- `get_daily_summary`
- `ask_home_monitor`

### 4.10 `frontend/`

职责：前端管理后台。

技术栈：React 19、TypeScript、Vite、React Query、Zustand、hls.js。

主要页面：

- 登录
- 仪表盘
- 视频源管理
- Session 列表
- 事件列表与详情
- 日报列表
- 任务中心
- LLM Provider 配置
- 家庭画像
- 系统配置
- Chat 问答
- Onboarding 引导流程

Nginx 会将 `/api/`、`/mcp`、`/health` 转发到后端。

## 5. 核心业务流程

### 5.1 视频源扫描与 Session 构建

核心代码：

- `src/tasks/session_build.py`（薄 wrapper）→ `src/orchestration/pipeline/session_build.py`
- `src/services/session_build/runner.py`
- `src/adapters/xiaomi_parser.py`

流程：

1. `task_maintenance.heartbeat` 每 60 秒遍历所有启用且未暂停的视频源
2. 若当前视频源没有同类活跃扫描任务，则派发热扫描任务
3. `session_build.runner.run()` 经 discovery 阶段调用 `XiaomiDirectoryParser.scan_directory()` 扫描目录
4. 使用 `VideoFile.file_path_hash` 去重，避免重复入库和重复分析
5. 新文件按时间顺序追加到当前 open Session，仅当相邻片段间隔大于 `MERGE_GAP_SECONDS`（=1 秒）时才创建新 Session
6. 热扫描模式下保留最近 open Session，历史 open Session 被 seal
7. 若 open Session 在 600 秒内没有新片段，也会被 seal
8. seal 后自动派发分析任务

关键规则：

- 合并阈值：`MERGE_GAP_SECONDS = 1`
- 封口缓冲：`SEAL_BUFFER_SECONDS = 600`
- 扫描模式：`hot` / `full`
- 热扫描回溯：系统配置 `scan_hot_window_hours`（默认 24h，同时作为 FULL 扫描上界）
- 每源扫描间隔：系统配置 `scan_interval_seconds`（默认 300s，心跳据此跳过刚扫过的源）
- 可调度 gate：`is_source_schedulable`（启用 / 未暂停 / 已校验 / 支持的源类型）

### 5.2 Session 分析与事件生成

核心代码：

- `src/tasks/analyzer.py`（薄 wrapper）→ `src/orchestration/pipeline/analyzer.py`
- `src/services/session_analysis_video.py`
- `src/services/video_analysis/output_parser.py`
- `src/services/video_analysis/mapper.py`
- `src/services/frame_sampling/`（图像输入模式：模式判定、策略解析、帧预算推导、帧集合指纹）
- `sampler/`（进程外抽帧服务，FastAPI，独立容器）

流程：

1. 任务只允许从 `SEALED` 状态抢占为 `ANALYZING`
2. 按文件切分：session 内每个视频文件恰好对应一个 sub-chunk，一次 LLM 调用；不合并、不切割（历史的两级切块 600s→60s 已删除）
3. 按 provider 输入模式构造 LLM 载荷：视频 provider 固定 `raw_mp4`（单文件 mp4 base64 + `media_io_kwargs.video.num_frames`，默认 120，可由模型服务 `extra_config_json.num_frames` 配置，范围 1–600，服务端均匀采样）；图像 provider 走帧抽帧路径（见下「视觉输入模式」）。客户端不再保留关键帧解码、MAD/pHash 或 JPEG 预处理路径，也不再做跨文件 concat。
4. 为每个 sub-chunk 构造 LLM Prompt（保留 sub-chunk 偏移，`base_offset_seconds = sub_chunk.start_offset_seconds`；图像模式额外注入帧时间戳清单）
5. 调用兼容 OpenAI 的视觉模型（视频模式经 `chat_completion(..., extra_body={...})` 注入 `media_io_kwargs`；图像模式为图文交错 payload，`extra_body` 为空）
6. 解析返回 JSON，转换为多个 `EventRecord`（`offset` 相对 session 起始时间，非负）
7. 覆盖替换该 Session 历史事件
8. 汇总片段摘要并回写到 `VideoSession`
9. 更新分析状态为 `SUCCESS`

分析与断点续跑：

- 任务通过 `_claim_session_for_analysis` 抢占：一个原子的条件状态更新
  （`transition_session` 的 `UPDATE ... WHERE id AND status IN ('sealed','partial')`）加上
  commit，随后的 SELECT 仅用于取回该行。这是原子的 compare-and-set，不是
  selection-then-update，因此不存在并发抢占竞态。
- 每个 sub-chunk 的处理进度写入持久化 `SessionAnalysisCheckpoint`（按
  session + analysis_run + sub_chunk 的唯一工作键，记录输入指纹、状态、事件载荷、Token
  用量与错误）。中途失败时 Session 进入 `PARTIAL` 状态；重跑会从第一个非 success 断点
  继续，绝不重复计费成功分片。Token 用量按 session + checkpoint 归属到 `LLMUsage`。
- 最终化阶段将已完成断点合并为 Session 可见事件集；日报、问答与 MCP 只消费
  `analysis_status == 'success'` 的 Session。

附加机制：

- 任务运行记录绑定与状态落库；detail_json 记录 sub-chunk 计划和执行结果
- token quota 检查与 token usage 记录
- 死锁重试与分析状态回滚
- 失败时保留原始模型返回摘要片段，方便排查

视觉输入模式（raw_mp4 / 图像抽帧，见 ADR `docs/adr/0014-image-input-and-frame-sampling.md`）：

- **模式判定**：`resolve_input_mode` 读 `LLMProvider.extra_config_json.frame_sampling`；存在该键且 `enabled`
  缺省或为 `true` 走图像模式，缺失或畸形配置一律回落视频模式（不抛错）
- **图像数据流**：每模型抽帧策略（`extra_config_json.frame_sampling`，`mode` 取
  `uniform` / `dedupe` / `event` / `keyframe`，各自的数值只是默认值包；旧 `preset` 值仍被接受并映射到对应
  `mode`，见 `src/services/frame_sampling/policy.py`）→ 帧预算推导（`compute_frame_plan`：
  上下文 × `target_context_ratio` 扣除
  prompt 与输出预算后除以单图 token，四道闸门夹紧，时间戳全段等间隔）→ 进程外采样器
  `POST /sample`（ffmpeg 按 `probe_fps` 解码、在预算内选帧、在 `max_edge` 盒内不缩放——默认
  `2560×1440` 盒、超盒源默认拒绝，唯一 opt-in 降采样是显式调低 `max_edge`；JPEG 编码）→
  图文交错 payload（`text("帧 i/N — t=X.Xs")` 与 `data:image/jpeg;base64` 交替，共 `2N+1` 个 part，
  单图 token 按 1440p 16:9 盒上限计费：`max_edge` 默认 2560 → 3600 tok/帧，见 ADR 0014）→
  输出解析为与视频模式同构的 `EventRecord`（offset 对齐到帧时刻，绝对时间公式不变）
- **文件粒度不变**：一文件 = 一 sub-chunk = 一次 LLM 调用；不合并、不裁剪、不切片
- **无降级链**：图像模式对采样器是硬依赖，没有本地 ffmpeg 兜底、均匀兜底或 `degraded` 标记；
  采样器失败 ⇒ 该文件调用失败 ⇒ Session 落 `PARTIAL` / `FAILED`。不对采样器故障做自动重试
  （现有自动重试只覆盖 PG 死锁与 lease 超时），由人工 `POST /api/v1/tasks/analyze/{session_id}` 重触发
- **backend 进程内禁止第二份抽帧实现**：不 ffmpeg 解码、不引入 cv2 / numpy；
  解码与 JPEG 编码全部在采样器容器内完成
- **如实边界**：`/sample` 的候选窗口来自 ffmpeg 场景检测；ONNX 人检测器已移除
  （无消费方，如需再引入），因此当前 `/sample` 不是 person-aware 的

### 5.3 家庭日报生成

核心代码：

- `src/tasks/summarizer.py`（薄 wrapper）→ `src/orchestration/pipeline/summarizer.py`
- `src/services/summarizer/`
- `src/services/prompt_builder/compiler.py`

流程：

1. Beat 每 60 秒检查是否到达日报生成时间
2. 默认针对“昨天”的数据生成日报
3. 从 `EventRecord` 查询当天事件
4. 结合家庭画像提取已知对象、主题映射和关注事项候选
5. 如果 prompt 规模较小，走 `single_pass`
6. 如果 prompt 规模过大，走 `split_serial`：先按对象生成摘要，再生成总述
7. 将结果裁剪到更适合展示的长度区间
8. 以 `summary_date` 为唯一键发布日报，并以 `DailySummaryGenerationAttempt` 保留每次尝试

保护机制：

- `AppRuntimeState` 中的 dispatch guard，避免同一分钟重复派发
- 已有 summary 或运行中任务时不会重复生成

### 5.4 自然语言问答

核心代码：

- `src/api/v1/endpoints/chat.py`
- `src/orchestration/qa/service.py`
- `src/orchestration/qa/agent.py`
- `src/orchestration/qa/tools.py`

流程：

1. 接收问题文本
2. 选择 QA Provider（必须支持 tool calling）
3. 构建家庭上下文与数据范围的 system prompt
4. Agentic loop：模型自主发起 tool call（`get_data_availability` / `search_events` / `get_sessions` / `get_daily_summary`），最多 2 轮
5. 基于工具结果生成最终回答
6. 记录 `ChatQuery`（含引用的事件与会话）

特点：

- 基于 tool_calling 的 agentic 问答；旧的“意图解析 + 分层检索 + 证据压缩”路径已移除
- 可返回引用的事件与 Session
- QA Provider 在创建/编辑时校验必须支持 tool calling

### 5.5 MCP 能力

核心代码：

- `src/api/mcp/server.py`
- `src/api/mcp/tools.py`
- `src/orchestration/query/tool_service.py`

特点：

- 使用 JSON-RPC 风格接口
- 支持初始化、协议协商、会话、工具列表、工具调用
- 适合作为 Agent / Bot 的稳定工具接口层

## 6. 关键数据模型关系

主链路：

```text
VideoSource 1 --- n VideoFile
VideoSource 1 --- n VideoSession
VideoSession 1 --- n VideoSessionFileRel --- n VideoFile
VideoSession 1 --- n EventRecord
DailySummary 1 --- 1 summary_date
```

模型说明：

- `VideoSource`
  - 描述一个录像来源
  - 包含名称、位置、类型、配置、启用状态、校验结果
- `VideoFile`
  - 单个录像文件
  - 通过路径哈希去重
- `VideoSession`
  - 连续录像片段形成的逻辑会话
  - 持有分析状态、摘要、活跃度、主体等字段
- `EventRecord`
  - 结构化事件，记录时间、动作、对象、关注标记（attention）、偏移量等
- `DailySummary`
  - 按天汇总的结构化结果
- `TaskRun`
  - 记录任务状态、目标、消息、重试、队列任务 ID（业务运行生命周期）
- `TaskDelivery`（派发意图台账，与 `TaskRun` 1:1；由心跳对账重发）
  - 记录发布意图：Celery 任务名、队列、payload、状态（pending/publishing/published/failed）、重试与租约
  - 台账 `event_id` 即预置的 broker `task_id`；提交后立即投递，失败由心跳对账重发（ADR 0013）
- `DailySummaryGenerationAttempt`
  - 按 `summary_date` append-only 记录每次日报生成尝试（含失败/超时原因）
- `SessionAnalysisCheckpoint`
  - 分析断点续跑与进度；`/metrics` 的 checkpoint 进度来源
- `AppRuntimeState`
  - 运行时保护状态，另存 heartbeat 指标快照（`heartbeat_last_counters`）
- `LLMUsage`
  - LLM Token 用量归账

> 状态机 trace：`VideoSession` / `TaskRun` 每次合法迁移把**最近一次** trace
> （`from` / `to` / `reason` / `source`）内联写入 `TaskRun.detail_json["transition"]`，
> 与 CAS 同事务落库，随 `TaskRun` 7 天清理窗口保留；不再有单独的状态机审计表。

## 7. 部署架构

### 7.1 Docker Compose 服务

`docker-compose.yml` 定义了以下服务（5 容器拓扑，`sampler` 走 compose profile `sampler`）：

- `postgres`
  - PostgreSQL 17
- `redis`
  - Redis，作为 Celery broker 与 backend
- `backend`
  - 通过 supervisord（见 `supervisord.conf`）托管 5 个进程：
    - `api`：FastAPI + Uvicorn
    - `worker`：消费 `celery` 队列（扫描、日报、维护），concurrency=2
    - `vision-worker`：以 `concurrency=1` 消费 `analysis_hot` / `analysis_full` 队列
    - `beat`：定时派发心跳与日报任务（单实例）
- `frontend`
  - Nginx 托管前端静态资源并代理后端接口
- `sampler`（compose profile `sampler`，图像输入模式启用）
  - 进程外抽帧服务：独立 FastAPI 容器，只用 ffmpeg 解码并编码 JPEG；不含 ONNX / cv2 / numpy 推理
  - `GET /healthz` 返回 `{status, version}`（恒 200）；`POST /sample` 走白名单视频抽帧，
    响应只含 base64 JPEG 帧（`frames`）与 `elapsed_ms`
  - 只读挂载视频根目录，`SAMPLER_ALLOWED_ROOTS` 白名单限制可读路径；不接 Postgres / Redis
  - 候选窗口由 ffmpeg 场景检测产生，仅驱动内部 `event` 选帧模式，不进入 HTTP 响应；
    ONNX 人检测 / 跟踪器已删除（无消费方）
  - 该服务已写入 `docker-compose.yml`，用 `docker compose --profile sampler up -d` 启用；
    宿主视频目录经 `VIDEO_HOST_PATH` 挂载到容器内 `/data/videos`，并设 `SAMPLER_ALLOWED_ROOTS=/data/videos`

### 7.2 容器启动要点

- 后端镜像基于 `python:3.10-slim`
- 镜像中安装 `ffmpeg` 与 `supervisor`
- 前端镜像为两阶段构建：Node 构建，Nginx 运行
- `backend` 依赖 `postgres` 和 `redis` 健康检查；`frontend` 依赖 `backend` 健康检查
- `backend` 容器内任一进程崩溃由 supervisord 自动拉起；进程级健康可用
  `/metrics`（投递台账延迟、任务恢复计数）与 `docker top hm_backend` 观察
- 重启 / 重建 `backend` 会中断进行中的任务：`acks_late` 使消息回队重投，
  分析断点续跑保证不丢数据、不重复计费

### 7.3 挂载约定

- `./xiaomi_video:/data/videos`
- `./data:/data`
- `./logs:/data/logs`
- `./postgres_data:/var/lib/postgresql/data`
- `./redis_data:/data`

其中：

- `/data/videos`：原始监控录像
- `/data/hls`：播放缓存根（`PLAYBACK_CACHE_ROOT`；HLS 清单、抽帧帧集、合并回放缓存三个命名空间）
- `/data/logs`：四进程 JSON 文件日志目录（`LOG_DIR`；release 使用 `log_data` 命名卷）

> 现状（wave-6 已落地）：Session 合并回放缓存统一生成在
> `PLAYBACK_CACHE_ROOT/session_merged`（本地盘），TTL 24 小时（`MERGED_CACHE_TTL_SECONDS`）、
> 总量上限 20GB（`MERGED_CACHE_MAX_BYTES`，超限按 LRU 清理）、在用保护窗口 1800 秒
> （`MERGED_CACHE_GRACE_SECONDS`）；旧版本遗留在 `VIDEO_ROOT_PATH/session_merged` 的 NAS
> 缓存由一次性受控清理命令 `python3 -m scripts.cleanup_legacy_merged_cache` 处理（默认
> dry-run，`--yes` 才删除）。`PLAYBACK_CACHE_ROOT` 落在 `VIDEO_ROOT_PATH` 内时启动打印 WARNING。

### 7.4 环境变量

关键环境变量如下：

- `APP_ENV`（`production` 强制 `SECRET_KEY` / `MEDIA_SIGNING_KEY` 互不相同并校验
  `PROVIDER_KEY_ENCRYPTION_KEY` 格式）
- `DATABASE_URL`
- `REDIS_URL`
- `SECRET_KEY`
- `MEDIA_SIGNING_KEY`（媒体签名密钥，必须不同于 `SECRET_KEY`）
- `PROVIDER_KEY_ENCRYPTION_KEY`（`v1:<Fernet key>` 格式的 Provider API-key 静态加密密钥）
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
- `LOG_DIR`（默认 `/data/logs`；api / worker / vision-worker / beat 四进程 JSON 文件日志目录，
  同时仍双写 stdout，compose 需挂载同一路径）
- `METRICS_TOKEN`（默认为空；非空时 `/metrics` 要求携带该 token）
> Session 分析已无切片相关环境变量：`ANALYZER_SEGMENT_SECONDS` /
> `ANALYZER_LLM_CHUNK_SECONDS` / `ANALYZER_VIDEO_KEYFRAME_*` 均已删除。
> 分析单位为视频文件（一文件一次 LLM 调用），文件真实时长在入库时由
> `ffprobe` 探测（失败回退 60s）。
>
> 媒体清单/分片/实体头像有效期来自系统配置键 `media_manifest_ttl_seconds` /
> `media_segment_ttl_seconds` / `media_entity_image_ttl_seconds`（默认均 1800 秒），
> 由媒体播放接口、HLS 清单与实体头像签名读取，不是环境变量。

说明：当前根目录 `.env.example` 已按 PostgreSQL、Redis、MCP 与播放缓存目录的实际配置同步更新，推荐以 `src/core/config.py` 和 `docker-compose.yml` 为最终运行准则。

开发与部署工具链约定：

- Python 版本统一为 3.10
- Alembic 迁移已验证可在空 PostgreSQL 数据库上从基线升级到 `head`

## 8. 前端页面与后端能力映射

- 仪表盘 -> `dashboard/overview`
- 视频源管理 -> `video-sources`
- 会话管理 -> `sessions`
- 事件管理 -> `events`
- 日报管理 -> `daily-summaries`
- 任务中心 -> `tasks/runs`
- LLM Provider -> `providers`
- 家庭画像 -> `home-profile`
- 系统配置 -> `system-config`
- 问答 -> `chat/ask`
- 引导流程 -> `onboarding/status`

## 9. 运行时关键机制

### 9.1 幂等与去重

- 视频文件通过 `file_path_hash` 去重
- 任务通过 `TaskRun + dedupe_key + singleton guard` 防止重复派发
- 日报通过 `summary_date` 唯一约束 upsert

### 9.2 状态机

Session 分析状态（`analysis_status`）主要包括：

- `open`
- `sealed`
- `analyzing`
- `partial`（部分分析：存在已成功断点但未全部完成，可续跑）
- `success`
- `failed`

`pipeline_state.py` 集中定义并执行 `VideoSession` 与 `TaskRun` 的合法状态迁移；最近一次迁移的 trace（`from` / `to` / `reason` / `source`）与 CAS 同事务内联写入 `TaskRun.detail_json["transition"]`，随 `TaskRun` 7 天清理窗口保留，不再有单独的审计表。扫描构建与任务运行记录有各自的运行状态集合。

`analysis_status` 的初始态是 `open`（不是 `pending`；`pending` 只是历史上残留的列默认值，迁移 `20260928_0027` 已将其归并为 `open`）。同一迁移为 `video_session.analysis_status` 与 `task_run.status` 增加了数据库 CHECK 约束，非法状态无法写入。

### 9.3 媒体生命周期与源删除（外键策略）

媒体模型遵循以下外键删除策略（迁移 `20260826_0017`）：

- `video_file.source_id` -> `video_source`：`CASCADE`
- `video_session.source_id` -> `video_source`：`RESTRICT`
- `event_record.source_id` -> `video_source`：`RESTRICT`（保留事件历史；删除视频源在存在
  残留历史时以业务码 4004 拒绝）
- `event_record.session_id` -> `video_session`：`CASCADE`
- `video_session_file_rel`（session_id / video_file_id）-> `video_session` / `video_file`：`CASCADE`
- `event_tag_rel.event_id` -> `event_record`：`CASCADE`
- `session_analysis_checkpoint.session_id` -> `video_session`：`CASCADE`

迁移 `20260826_0017` 在改写外键前通过 `_assert_no_existing_orphans()` 预检，存在悬空引用
时中止迁移。源删除由 `delete_video_source` 按此策略实施，并阻塞在保留的历史事件上。

### 9.4 派发与源扫描串行化 + 租约恢复

- 同一视频源同时只允许一类活跃扫描任务（`TaskRun + dedupe_key + singleton guard`），
  从派发层面避免并发扫描同一目录。
- 分析任务按优先级进入 `analysis_hot` / `analysis_full` 队列；`vision-worker`
  进程（backend 容器内由 supervisord 托管）以 concurrency=1 串行消费，从执行层面
  避免同一队列内的并行分析。
- 心跳任务会回收孤儿 pending 任务并做超时恢复（租约恢复）：进程崩溃后遗留的运行态可被
  心跳重新认领，配合原子抢占与分析断点实现断点续跑。

### 9.5 家庭时区

`home_timezone` 系统配置项使用 IANA 时区（默认 `Asia/Shanghai`，经 ZoneInfo 校验；写入
非法时区会被拒绝）。所有时间戳均以带时区的 UTC 存储；日报等"按天"边界通过
`home_timezone` 计算本地一天的范围。迁移 `20260825_0014` 将历史 naive 的
`Asia/Shanghai` 墙钟时间按 `AT TIME ZONE 'Asia/Shanghai'` 重新解释为 UTC 时刻。

### 9.6 错误状态中间件

`ResponseStatusMiddleware` 将携带业务码的 JSON 响应映射为 HTTP 状态（见
`src/api/error_status.py` 的 `_STATUS_BY_CODE`）：4000→400、4001→409、4002→404、
4004→409、4011→401、4290→429、4291→429、5000→500、5001→502、5002→503。前端通过
`authRecovery.ts` 幂等锁处理 HTTP 401 与业务码 4011，清理登录态并跳转登录页。

### 9.7 故障恢复

- DB 初始化支持重试
- Celery 任务支持超时恢复
- 分析死锁支持重试
- 孤儿 pending 任务可被心跳任务回收

### 9.8 可观测性与运维

- **结构化 JSON 日志与脱敏**：`src/core/logging_config.py` 提供
  `configure_logging()`（单行 JSON 根 handler）、`RedactingJsonFormatter` 与
  `redact()`（擦除密钥、连接串、敏感 JSON 值、`VIDEO_ROOT_PATH` 路径）。
- **关联 ID**：预置 `task_id` 经 FastAPI `CorrelationMiddleware`、
  调度日志、投递日志、Celery `task_prerun` 信号串联，单 id 可检索
  API → broker → worker 全链路。
- **健康探针与指标**：`/livez`、`/readyz`（DB + Redis + alembic head）、
  `GET /metrics`（投递台账延迟/失败、任务恢复计数、checkpoint 进度）。
- **备份/恢复**：`scripts/backup_restore_db.py` 提供 checksum 化的
  backup / verify / restore，用于不可逆迁移前的已验证备份。
- **迁移串行化**：`init_db` 通过 PostgreSQL 咨询锁（`pg_advisory_lock`）
  串行化容器启动时的 Alembic 迁移。
- **至多一次 vs 至少一次**：投递为 **至少一次（at-least-once）**，消费侧
  幂等短路兜底；文中任何描述均不主张 exactly-once。

### 9.9 国际化（locale 传递与资源加载）

- **请求 locale 解析**：`LocaleMiddleware`（`src/main.py`）按
  `X-Locale` > `Accept-Language`（首个语言标签）> 系统默认解析，写入
  `request.state.locale`，响应回写 `Content-Language`。
- **系统默认语言**：`SystemConfigLocaleProvider`（`src/orchestration/system_config/locale_provider.py`）
  读 `system_config.default_locale`（60s TTL 缓存），回退环境变量 `DEFAULT_LOCALE`，
  再回退内置 `zh-CN`；由组合根在启动时绑定到 `src.core.i18n`。
- **资源加载**：后端 `src/core/i18n/locales/{zh_CN,en_US}.json` 经 `t(key, locale)` 惰性加载；
  前端 `frontend/src/locales/{zh-CN,en-US}.json` 经 i18next 加载，axios 透传 `Accept-Language`。
- **AI 输出语言**：`locale_directive` 统一向 QA / 日报 / MCP / 重试 prompt 注入语言与语气指令；
  仅影响新生成内容，历史数据不回填翻译。

## 10. 测试与质量保障

后端测试位于 `tests/unit/` 与 `tests/integration/`。

常用命令：

```bash
python3 -m pytest tests/unit -q         # 单元测试（数据库用例统一依赖真实 PostgreSQL）
python3 -m pytest -m postgres           # 集成测试，同样需真实 PostgreSQL（DATABASE_URL）
python3 -m alembic upgrade head
python3 -m alembic heads                # 期望 20261127_0035
ruff check .
ruff format --check src tests
```

现有测试覆盖了：

- QA Prompt 与检索逻辑
- MCP 工具与 MCP HTTP 接口
- Onboarding HTTP
- Daily Summary 任务与输出解析
- 视频源校验、任务派发绑定等

## 11. 当前架构特点与建议

### 当前特点

- 架构偏实用主义，主干清晰，便于快速迭代
- 固定四层单向依赖：`transport（api / mcp / tasks）-> orchestration -> services -> models/db`；
  `core` / `domain` / `ports` / `contracts` 是共享抽象层，不依赖任何上层
- MCP 归入 `src/api/mcp`（对外 HTTP 传输面）；任务编排在 `src/orchestration/pipeline/`
- Provider 选择 / 解密 / build 只有 `services/provider_runtime.py` 一个入口
- 前后端、任务系统、媒体回放和 Agent 接口已经形成完整闭环

### 建议关注点

- `.env.example`、`docker-compose.yml` 与 `src/core/config.py` 需保持三者一致
- `orchestration/bootstrap.py` 已是统一依赖注入入口，新增适配器继续在此绑定
- 媒体流接口目前注释中也提到，后续可补更细粒度鉴权
- 如果后续支持更多厂商目录格式，可继续扩展 `adapters/`

## 12. 一句话总结

这个项目的本质，是一个以“目录扫描 + 异步 AI 分析 + 结构化结果服务化”为核心的家庭视频智能分析平台。
