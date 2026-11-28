> **English version**: [README.en.md](README.en.md)

# Video Diary — 家庭监控视频 AI 分析系统

> 家里装了摄像头，NAS 里攒了一堆录像，但从来没人看？
>
> Video Diary 帮你自动看完每一段录像，告诉你今天家里发生了什么。

![仪表盘](image.png)

![事件与回放](image-1.png)

---

<!-- breaking-changes:start -->
## ⚠️ Breaking Changes 与升级指南（2026-11 架构重构）

本次架构重构（wave-0..6）包含以下**破坏性变更**，**未保留任何旧路由 / 旧字段 alias**：

- **路由改名**：`GET /api/v1/tasks/logs` → `GET /api/v1/tasks/runs`（配套
  `DELETE /runs/{id}`、`POST /runs/{id}/stop`、`POST /runs/{id}/retry`）。旧路径直接 404。
- **删除 set-default 专用端点**：`POST /api/v1/providers/{id}/set-default-vision` 与
  `POST /api/v1/providers/{id}/set-default-qa` 已删除；改用
  `PUT /api/v1/providers/{id}` 并在 payload 中携带 `is_default_vision` / `is_default_qa`
  （支持单字段 PUT，例如 `{"is_default_vision": true}`）。
- **业务实体改名**（类 / 表 / 列 / schema / 前端类型同步）：
  - `TaskLog` → `TaskRun`（表 `task_log` → `task_run`，迁移 `20261127_0031`）
  - `ChatQueryLog` → `ChatQuery`（表 `chat_query_log` → `chat_query`，迁移 `20261127_0032`）
  - `LLMUsageLog` → `LLMUsage`（表 `llm_usage_log` → `llm_usage`，迁移 `20261127_0033`）
- **删除两张纯审计表**（用户明确豁免、**不做备份**）：
  - `mcp_call_log`（迁移 `20261127_0034`）：MCP 调用审计改写入结构化 JSON 文件日志
  - `pipeline_transition_log`（迁移 `20261127_0035`）：状态机 trace 仅保留
    `TaskRun.detail_json["transition"]`，随 `TaskRun` 的 7 天清理窗口
- **不变**：`/mcp` 入口路径与鉴权（`X-MCP-Token` / HMAC）不变；`/api/v1` 其余路径、
  响应信封与业务码不变；任务 / Session 状态枚举与状态机语义不变。

**升级 runbook**：

1. 先做**已验证的数据库备份**：`python3 -m scripts.backup_restore_db backup --database-url "$DATABASE_URL" --output /tmp/hm.dump`
   并 `verify`（两张被删审计表不单独备份；如需保留历史 MCP / 状态机审计，请在升级前自行导出这两张表）。
2. 停止旧版本服务，部署新版本代码与镜像（前后端需**同一发布**一起升级）。
3. 执行迁移：`python3 -m alembic upgrade head`（当前 head：`20261127_0035`）。
4. 重启全部服务，确认 `GET /readyz` 通过、`GET /metrics` 正常输出。
5. 外部调用方迁移：把对 `/api/v1/tasks/logs` 与 `set-default-*` 的调用分别改为
   `/api/v1/tasks/runs` 与 `PUT /providers/{id}`（携带 `is_default_*`）。
<!-- breaking-changes:end -->

## 它能做什么

- **自动扫描录像** — 指向你的 NAS 视频目录，系统自动发现新录像、去重入库、按时间合并为完整事件
- **AI 识别关键事件** — 调用本地或云端多模态大模型，识别"猫跳上桌子"、"快递员来访"、"孩子放学回家"等场景
- **每日家庭日报** — 每天自动生成一份日报，汇总当天所有事件，提炼重点对象和关注事项
- **自然语言问答** — 直接问"昨天晚上门口有没有人停留超过 5 分钟？"，系统检索事件并回答
- **MCP 对外能力** — 接入 Claude Desktop 等外部系统，提供结构化查询与问答
- **Web 管理后台** — 视频源、事件回放、日报、家庭画像、模型配置，全部可视化管理

## 快速开始

**前置条件**：Docker + Docker Compose

```bash
# 1. 克隆项目
git clone <repo-url> && cd video_dairy

# 2. 修改视频目录挂载（docker-compose.yml 顶部）
#    将 ./xiaomi_video 替换为你的摄像头录像目录

# 3. 创建 .env 并填写必填项（docker-compose 会校验非空）
#    POSTGRES_PASSWORD / SECRET_KEY / MEDIA_SIGNING_KEY /
#    PROVIDER_KEY_ENCRYPTION_KEY / DEFAULT_ADMIN_PASSWORD
cp .env.example .env && ${EDITOR:-vi} .env

# 4. 启动
docker compose up --build -d

# 5. 打开浏览器
#    http://localhost:8226
```

默认管理员账号通过环境变量配置（见下方"配置参考"）。启动后进入引导流程，配置视频源和模型连接即可开始使用。

## 本地部署 LLM

系统兼容所有 OpenAI API 格式的模型服务。推荐使用 vLLM 在本地部署多模态大模型，完全离线运行，数据不出局域网。

### 硬件要求

| 显卡 | 显存 | 推荐模型 |
|------|------|----------|
| RTX 3090 / 3090 Ti | 24GB | MiniCPM-V 4.5 int4、MiniCPM-o 4.5 AWQ |
| RTX 4090 | 24GB | 同上，或 Qwen3.5-9B |
| 双卡 / 更高显存 | 48GB+ | 可尝试更大参数模型 |

### 推荐模型

| 模型 | 用途 | 链接 |
|------|------|------|
| MiniCPM-V 4.5 int4 | 视频理解（主力推荐） | [ModelScope](https://modelscope.cn/models/OpenBMB/MiniCPM-V-4_5-int4) |
| MiniCPM-o 4.5 AWQ | 视频理解（备选） | [ModelScope](https://modelscope.cn/models/OpenBMB/MiniCPM-o-4_5-awq) |
| Qwen3.5-9B | 文本摘要 / 日报生成 | [ModelScope](https://modelscope.cn/models/Qwen/Qwen3.5-9B) |

### vLLM 启动示例

```bash
# 安装 vLLM
pip install vllm

# 启动视觉模型（以 MiniCPM-V 4.5 int4 为例）
vllm serve OpenBMB/MiniCPM-V-4_5-int4 \
  --trust-remote-code \
  --port 8000 \
  --max-model-len 4096
```

启动后，在系统"设置 → 模型连接"中填入：

- API 地址：`http://<你的IP>:8000/v1`
- 模型名称：与 vLLM 启动时一致

### 已知限制

- **Ollama**：不支持 video 参数，无法用于视频分析
- **百炼平台**：上传超过 1 分钟的视频需要公网可访问 URL，当前不支持

### 深入阅读

- [本地多模态 LLM 部署最佳实践（双 3090 × Qwen3.8-27B）](llm-best-practices-zh.md) — 完整记录从
  双 3090 PCIe P2P 驱动补丁、ReBAR VBIOS 刷写到 vLLM 部署参数、分析粒度（一文件一 sub-chunk +
  `num_frames=120`）的实测经验与坑清单，适合在自建本地推理环境时参考。

## 部署方式

### Docker Compose 全栈部署（推荐）

`docker-compose.yml` 包含以下服务（5 容器拓扑，其中 `sampler` 属 compose profile `sampler`，
需用 `docker compose --profile sampler up -d` 显式启用）：

| 服务 | 说明 |
|------|------|
| postgres | 业务数据库 |
| redis | Celery 消息队列 |
| backend | FastAPI 后端，supervisord 托管 uvicorn、两个 celery worker 与 beat（见 `supervisord.conf`） |
| frontend | React 前端 + Nginx 反代 |
| sampler | 进程外抽帧服务（profile `sampler`，图像输入模式启用，见下方"图像输入与抽帧"） |

```bash
docker compose up --build -d    # 启动
docker compose ps               # 查看状态
docker compose logs -f backend   # 查看后端日志
docker compose down              # 停止
```

### 离线交付打包

适合 NAS / 内网环境，构建镜像并导出交付包：

```bash
bash scripts/package_release.sh --tag v1.0.0
```

输出位于 `output/<tag>/`，包含镜像包和精简版 `docker-compose.yml`，用户只需修改一处视频目录挂载即可运行。

### 图像输入与抽帧（frame sampling）

视觉分析支持两种输入模式，按模型（provider）配置决定，互不混用（决策见 ADR 0014
`docs/adr/0014-image-input-and-frame-sampling.md`）：

- **视频模式（raw_mp4，默认）**：未配置抽帧的 provider 保持现状，整段 mp4 交给视频能力模型。
- **图像模式（frame sampling）**：面向只支持图像输入的后端（如 Strata）。在 provider 的
  `extra_config_json.frame_sampling` 中配置抽帧策略：`mode` 键选择采样模式
  （`uniform` / `dedupe` / `event` / `keyframe`，各自的数值只是默认值包；旧 `preset` 键
  `baseline` / `dedupe` / `event` 仍被接受并映射到对应模式），键可单独覆盖：
  `target_context_ratio` / `max_edge` / `probe_fps` /
  `min_frames` / `max_frames` / `jpeg_quality` / `dedupe_phash_distance` /
  `window_pre_seconds` / `window_post_seconds` / `max_event_windows` /
  `mad_threshold` / `periodic_anchor_seconds` / `max_output_tokens` /
  `activity_gate` / `static_change_ratio` / `static_max_frames` / `enabled`）。帧数不是固定档位，而是由上下文预算推导：
  （上下文 × 比例 − prompt − 输出预算）÷ 单图 token，四道闸门夹紧（预算、`min_frames`、
  `max_frames`、时长上限），时间戳全段等间隔；预算装不下 `min_frames` 时保存 / 测试即
  拒绝（fail fast，不静默降质）。

图像模式由进程外采样器服务完成抽帧：ffmpeg 解码 → 在帧预算内选帧（`uniform` / `dedupe` /
`event` / `keyframe` 四种策略）→ 返回带时间戳的 JPEG 帧；后端把图文交错（每帧一个 `t=X.Xs` 时间戳标签）
发给图像 LLM，输出仍解析为与视频模式同构的 `EventRecord`（offset 对齐到帧时刻，绝对时间
公式与日报 / 问答 / MCP 契约不变）。`keyframe` 模式复刻已删除的关键帧选择算法：按 `probe_fps`
采样、160×90 灰度 MAD 或 pHash 距离识别变化点、每 `periodic_anchor_seconds`（默认 8s）补周期
锚点，再按变化量 top-N 并约束最小时间间隔，把有限的帧预算花在“变化”而不是重复的静止帧上。
文件粒度两条路径一致：一文件 = 一 sub-chunk =
一次 LLM 调用。注意：`/sample` 的候选窗口来自 ffmpeg 场景检测；ONNX 人检测器已移除
（无消费方，如需再引入）。

静止片段自适应帧预算（ADR 0016）：采样器在解码时顺带计算逐帧 `MAD + pHash` 变化占比，
若 `change_ratio <= static_change_ratio`（默认 0.05）且无 scene 触发，则视为静止片段，
只返回「峰值对帧」（变化最剧烈的一帧 + 其邻居，默认 `static_max_frames=2`）；否则维持原有
选择逻辑与预算。一文件仍然只调用一次 LLM，活跃文件的选择结果逐字节不变。

模块布局：抽帧是**一条链路按职责拆成的四个位置，不是两套实现**，全系统唯一的解码点在
`sampler` 容器（完整决策见 ADR 0018 §9 `docs/adr/0018-target-architecture.md`）：

| 角色 | 位置 | 职责 |
|------|------|------|
| server | `sampler/` | 独立容器，唯一抽帧解码实现（ffmpeg 解码 + 选帧 + JPEG 输出），不 import `src.*` |
| client | `src/infrastructure/frame_sampler/` | backend 侧 HTTP 客户端与取帧唯一入口 `acquire_frame_set`（调用 `/sample`、重试、契约校验、帧缓存），不解码 |
| policy | `src/services/frame_sampling/` | 输入模式判定、每模型策略解析与帧预算推导（`compute_frame_plan`），纯业务规则，不解码 |
| contract | `packages/frame_sampling_contract/` | 双端共享的 `POST /sample` wire 契约（纯 Pydantic），wire 变更先改包、随同一发布两侧升级 |

backend 进程内没有任何第二份抽帧实现（不 ffmpeg 解码、不 cv2 / numpy、不进程内 ONNX）。

配置分两层（零迁移）：

- 每模型抽帧策略：`LLMProvider.extra_config_json.frame_sampling`（设置页 → 模型连接）
- 采样器运行时：系统配置 `frame_sampler_enabled` / `frame_sampler_url` /
  `frame_sampler_timeout_seconds`（默认 120）/
  `frame_sampling_session_frame_limit`（默认 0 = 不限制）（设置页 → 系统配置）

采样器地址（`frame_sampler_url`）的真实来源是**系统配置（SystemConfig）**，在设置页配置，
**不是环境变量**——后端不读取任何同名大写的环境变量；compose 也不再注入它。

采样器服务环境变量：

| 变量 | 默认 | 说明 |
|------|------|------|
| `SAMPLER_ALLOWED_ROOTS` | 空 | 冒号分隔的绝对路径白名单，服务只可读这些根目录内的文件；空 = 拒绝一切请求 |
| `SAMPLER_PORT` | 18080 | 监听端口（另有 `SAMPLER_HOST`，默认 `0.0.0.0`） |

构建与运行（compose 接线以 profile `sampler` 交付：`docker compose --profile sampler up -d`
启用；独立运行时）：

```bash
docker build -f sampler/Dockerfile -t video-dairy-sampler .
docker run --rm -d --name fs-sampler \
  -p 18080:18080 \
  -v /path/to/videos:/videos:ro \
  -e SAMPLER_ALLOWED_ROOTS=/videos \
  video-dairy-sampler
curl -s localhost:18080/healthz
```

视频根目录必须只读挂载；采样器不写盘、不接 Postgres / Redis，后端进程也不引入
ffmpeg 解码 / cv2 / numpy / onnxruntime。

失败语义（无降级链）：图像模式对采样器是硬依赖。没有本地 ffmpeg 兜底、没有均匀兜底、
没有 `degraded` 标记；采样器不可用 ⇒ 该文件调用失败 ⇒ Session 落 `PARTIAL` / `FAILED`。
系统不会自动重试采样器故障（自动重试只覆盖 PG 死锁与 lease 超时），需人工
`POST /api/v1/tasks/analyze/{session_id}` 重触发。

### 配置参考

### 生产密钥生命周期

生产部署使用 `APP_ENV=production`。启动时必须从环境注入彼此不同的
`SECRET_KEY`、`MEDIA_SIGNING_KEY` 和版本化的 `PROVIDER_KEY_ENCRYPTION_KEY`；缺失或已知
默认值会阻止启动，且不会输出密钥内容。`APP_ENV=production` 会强制
`SECRET_KEY` 与 `MEDIA_SIGNING_KEY` 彼此不同，并校验
`PROVIDER_KEY_ENCRYPTION_KEY` 必须是 `v1:<Fernet key>` 格式。为每个值独立生成随机材料：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
python3 -c "from cryptography.fernet import Fernet; print('v1:' + Fernet.generate_key().decode())"
```

将生成值保存在部署平台的 secrets 管理器或未纳入版本控制的 `.env` 中。轮换应用签名密钥
需要按对应业务的发布计划执行；轮换 Provider 加密材料时，先执行已验证的数据库备份，再以新
`PROVIDER_KEY_ENCRYPTION_KEY` 运行
`OLD_PROVIDER_KEY_ENCRYPTION_KEY='<old v1 key>' python3 scripts/rotate_provider_key_encryption.py`。
该操作仅接受已加密记录并在事务中重加密；迁移或轮换失败的唯一恢复路径是还原该备份。Provider API key
仅保存密文，响应只返回掩码；无 API key 的本地 vLLM Provider 保持支持。

| 变量 | 说明 | 是否必改 |
|------|------|----------|
| `POSTGRES_PASSWORD` | PostgreSQL 容器密码（仅 docker-compose 使用，非应用配置项） | Docker 部署必填 |
| `VIDEO_ROOT_PATH` | 视频录像目录（容器内路径） | 通过 docker-compose 挂载 |
| `SECRET_KEY` | JWT 签名密钥 | 生产环境必改 |
| `MEDIA_SIGNING_KEY` | 媒体 URL 签名密钥，必须不同于 `SECRET_KEY` | 生产环境必填 |
| `PROVIDER_KEY_ENCRYPTION_KEY` | `v1:<Fernet key>` 格式的 Provider API-key 静态加密密钥 | 生产环境必填 |
| `DEFAULT_ADMIN_USERNAME` | 默认管理员用户名 | 建议修改 |
| `DEFAULT_ADMIN_PASSWORD` | 默认管理员密码 | 建议修改 |
| `DATABASE_URL` | PostgreSQL 连接串 | Docker 部署保持默认即可 |
| `REDIS_URL` | Redis 连接串 | Docker 部署保持默认即可 |
| `PLAYBACK_CACHE_ROOT` | 播放缓存根（HLS 清单、抽帧帧集、合并回放缓存 `session_merged/` 三个命名空间） | Docker 部署保持默认即可 |
| `LOG_DIR` | 四进程 JSON 文件日志目录，同时仍写 stdout | 默认 `/data/logs`，需与日志卷挂载一致 |

> 启动时若 `PLAYBACK_CACHE_ROOT` 落在 `VIDEO_ROOT_PATH` 内，后端会打印 WARNING（非致命）——
> 合并回放缓存会写满 NAS 视频盘。请将 `PLAYBACK_CACHE_ROOT` 配置在视频根目录之外。
>
> **回放缓存现状（wave-6 已落地）**：Session 合并回放缓存统一生成在
> `PLAYBACK_CACHE_ROOT/session_merged`（本地盘），由三个环境变量控制：
> `MERGED_CACHE_TTL_SECONDS`（默认 86400 = 24 小时空闲 TTL，回放流会刷新 mtime 防回收）、
> `MERGED_CACHE_MAX_BYTES`（默认 21474836480 = 20GB 总量上限，超限按 LRU 清理）、
> `MERGED_CACHE_GRACE_SECONDS`（默认 1800 秒在用保护窗口）。旧版本遗留在
> `VIDEO_ROOT_PATH/session_merged` 的 NAS 缓存提供一次性受控清理命令：
> `python3 -m scripts.cleanup_legacy_merged_cache`（默认 dry-run，加 `--yes` 才删除）。
| `MCP_TOKEN` | MCP 接口鉴权 Token | 需要 MCP 时配置 |
| `DEFAULT_LOCALE` | 界面语言（zh-CN / en-US） | 默认 zh-CN |
| `SESSION_PLAYBACK_MODE` | 回放模式（`merged_stream` / `direct_file` / `hls_index_only`） | 默认 merged_stream |
| `DB_INIT_MAX_RETRIES` | 数据库初始化重试次数 | 默认 120 |
| `DB_INIT_RETRY_INTERVAL_SECONDS` | 数据库初始化重试间隔（秒） | 默认 2 |

### 国际化（多语言）

系统支持 `zh-CN`（默认）与 `en-US` 两种语言。语言切换只影响**面向用户的文案与新生成内容**，
不改动内部业务字段、状态枚举、协议字段与历史数据。

- **默认语言**：系统配置 `default_locale`（设置页可改）> 环境变量 `DEFAULT_LOCALE` > 内置默认 `zh-CN`。
- **请求 locale 优先级**：`X-Locale` 头 > `Accept-Language` 头（取首个语言标签）> 系统默认；响应回写 `Content-Language`。
- **前端语言资源**：`frontend/src/locales/{zh-CN,en-US}.json`，经 `i18next` +
  `i18next-browser-languagedetector` 加载，支持浏览器语言检测与本地缓存，可在设置页切换；
  API 客户端统一透传 `Accept-Language`。
- **后端 locale 资源**：`src/core/i18n/locales/{zh_CN,en_US}.json`，通过 `t(key, locale)` 取文案；
  locale provider（`SystemConfigLocaleProvider`）读取系统配置并做 60s 缓存，`LocaleMiddleware` 解析请求 locale。
- **AI 输出语言**：`src/core/i18n/locale_directive.py` 向 QA、日报、MCP 及重试 prompt 注入语言与语气指令；
  新生成的问答与日报按请求 locale 输出，日报 fallback 文案与 MCP 工具描述同样按 locale 切换。
- **历史数据不翻译**：已生成的日报与 AI 内容不做回填翻译，仅新请求/新生成内容按语言输出。

### 媒体签名 URL 与过期

媒体播放地址（原始文件流、Session 合并流、HLS 清单与分片、实体图片）均通过 HMAC-SHA256
签发带能力限定（资源类型、资源 ID、请求方法、过期时间、所属 Session）的签名 URL，响应带
`Cache-Control: no-store`。清单、分片与实体头像的有效期分别由系统配置项
`media_manifest_ttl_seconds` / `media_segment_ttl_seconds` / `media_entity_image_ttl_seconds`
控制（默认均 1800 秒），到期后 URL 失效，必须重新获取签名地址。跨 Session 的资源会被作用域守卫拒绝。

### 家庭时区与迁移备份

`home_timezone` 系统配置项使用 IANA 时区（默认 `Asia/Shanghai`，经 ZoneInfo 校验）。所有
时间戳均以带时区的 UTC 时间存储。迁移 `20260825_0014` 会将历史 naive 的
`Asia/Shanghai` 墙钟时间按 `AT TIME ZONE 'Asia/Shanghai'` 重新解释为 UTC 时刻。

**迁移前必须先做已验证的数据库备份**：

- **不可逆（downgrade 抛错）**：`20260825_0012`（Provider key 加密）、`20260825_0014`
  （时间戳转 UTC）、`20260902_0018`（删除 Provider keyframe 列）、`20260902_0019`
  （outbox_event）、`20260902_0020`（daily_summary_generation_attempt）、`20260902_0021`
  （pipeline_transition_log）、`20260904_0022`（删除 webhook event_types_json）。
- **可 downgrade 但属破坏性变更（同样先备份）**：`20260826_0017`（外键删除策略改写，遇孤儿
  引用会中止迁移）、`20260923_0025`（删除 importance_level）、`20260928_0026`（状态 CHECK 约束 +
  pending→open 归并）、`20260928_0027`（删除未使用的 video_source_runtime_state 表）、
  `20261125_0030`（下线 Webhook：downgrade 仅重建空表，数据无法恢复）、`20261127_0034` 与
  `20261127_0035`（drop 两张纯审计表：downgrade 仅重建空表；用户明确豁免不做备份，如需保留
  历史审计请升级前自行导出）。
- **全量改名迁移（保留全部数据与 sequence，downgrade 为精确逆操作）**：`20261127_0031` /
  `20261127_0032` / `20261127_0033` 分别把 `task_log` / `chat_query_log` / `llm_usage_log`
  重命名为 `task_run` / `chat_query` / `llm_usage`（表、列、索引、约束、sequence 一并改名；
  详见文首 Breaking Changes）。新版代码只认新名，前后端须同一发布一起升级。当前 head：
  `20261127_0035`。

这些迁移或任何轮换操作失败后，唯一恢复路径是还原该备份。

备份/校验/恢复一步到位（pg_dump/pg_restore 需与服务器主版本匹配）：

```bash
python3 -m scripts.backup_restore_db backup --database-url "$DATABASE_URL" --output /tmp/hm.dump
python3 -m scripts.backup_restore_db verify --output /tmp/hm.dump
python3 -m scripts.backup_restore_db restore --database-url "<临时库url>" --dump /tmp/hm.dump
```

### 可观测性与运维（结构化日志、指标、备份恢复）

- **结构化 JSON 日志**：进程入口 `configure_logging()` 安装单行 JSON 根
  handler（`timestamp/level/logger/correlation_id/message`），并在日志边界
  统一执行脱敏。`redact()` 会擦除密钥、`DATABASE_URL`/`REDIS_URL` 连接串、
  `api_key`/`token`/`password` 类值与 `VIDEO_ROOT_PATH` 下的文件路径。
- **进程文件与轮转**：supervisord 为 `api` / `worker` / `vision-worker` / `beat`
  分别注入 `LOGGING_PROCESS`；每个进程把 JSON 同时写到 stdout 和
  `${LOG_DIR}/<process>.log`（默认 `/data/logs`，开发 Compose 挂载 `./logs`，release 使用
  `log_data` 命名卷）。uvicorn access/error 同样继承根 JSON handler。
  `deploy/logrotate/video-dairy.conf` 提供保留 30 天、`maxsize 100M` 的 `create`
  轮转示例；`WatchedFileHandler` 会在文件替换后自动重开，因此不使用有丢失窗口的
  `copytruncate`。安装到 `/etc/logrotate.d/video-dairy` 前先把首行改为宿主机实际日志目录，
  并建议每小时执行 logrotate 让尺寸阈值及时生效；release 卷路径可用
  `docker volume inspect <project>_log_data` 查询。
- **关联 ID 贯穿**：预置 `task_id` 即关联键。FastAPI 中间件分配
  `X-Request-ID`；调度日志、投递日志与 Celery worker 日志（
  `task_id == event_id`）共用同一 `correlation_id`，可用单个 id 串起
  API → broker → worker 全链路。
- **投递语义**：**至少一次（at-least-once）**，不是 exactly-once；允许
  重复发布，消费侧 `bind_or_create_running_task_run` 幂等短路兜底。
- **健康与指标**：`/livez`（存活性）、`/readyz`（DB + Redis + alembic
  head）、`GET /metrics`（JSON：投递台账延迟/失败数、任务恢复计数、
  运行中分析的 checkpoint 进度）。
- **派发意图台账与任务生命周期**：`TaskRun` 承担业务运行生命周期，
  `TaskDelivery` 承担 broker 投递意图（1:1，与业务写入同事务落库，提交后立即投递，
  失败由心跳对账重发；见 ADR 0013）。`DailySummaryGenerationAttempt` 按日记录日报生成尝试（
  append-only）；管道状态机 trace 内联在 `TaskRun.detail_json["transition"]`
  （`from` / `to` / `reason` / `source` 四字段，与 CAS 同事务写入，随 `TaskRun` 的 7 天清理窗口保留）。

### 部分分析与断点续跑

Session 分析过程会将每个 sub-chunk 的分析进度写入持久化的
`SessionAnalysisCheckpoint`（按 session + analysis_run + sub_chunk 的唯一工作键，记录
输入指纹、状态、事件载荷、Token 用量与错误）。中途失败时 Session 进入 `PARTIAL` 状态，
重跑会从第一个非 success 的断点继续，绝不重复计费已成功的分片。Token 用量按
session + checkpoint 归属到 `LLMUsage`。日报、问答与 MCP 只消费
`analysis_status == 'success'` 的 Session。

### 源文件生命周期与删除策略

扫描到缺失的原始文件会标记为 `file_missing` / `missing_at`（路径限定在
`VIDEO_ROOT_PATH` 内，拒绝 `..` 与非绝对路径），文件与关联关系保留以维持溯源；回放接口
按文件返回 `available` / `unavailable_reason` / `missing_at` 及 Session 级
`availability`（available / partial / unavailable），HLS 清单只包含可用分片，合并视频会跳过缺失分片。

删除视频源时，历史保留策略如下（迁移 `20260826_0017` 的外键规则）：`video_file` 级联删除、`video_session` 与
`event_record.source_id` 为 `RESTRICT`（保留事件历史，存在残留历史时删除被阻塞并以业务码 4004 拒绝）；`event_record.session_id`、
`video_session_file_rel`、`event_tag_rel.event_id`、`session_analysis_checkpoint.session_id`
级联删除。

### HTTP 业务错误码映射

统一响应中间件将业务码映射为 HTTP 状态：4000→400、4001→409、4002→404、4004→409、
4011→401、4290→429、4291→429、5000→500、5001→502、5002→503。前端收到 HTTP 401 或
业务码 4011 时通过幂等锁清理登录态并跳转登录页。

### 默认访问地址

- 前端：`http://localhost:8226`
- 健康检查：`http://localhost:8226/health`
- MCP 入口：`http://localhost:8226/mcp`

---

<details>
<summary><strong>开发者参考</strong></summary>

### 技术栈

**后端**：FastAPI / Celery / SQLAlchemy + Alembic / PostgreSQL / Redis / httpx / ffmpeg

**前端**：React 19 + TypeScript + Vite / React Router / @tanstack/react-query / Zustand / hls.js / Nginx

### 核心链路

```text
视频目录 → VideoSource → VideoFile → VideoSession → EventRecord → DailySummary
                                                  → Chat / MCP
```

1. `heartbeat` 每 60 秒为启用中的视频源派发热扫描
2. 扫描目录、解析时间、按文件哈希去重写入 `video_file`
3. 连续片段按时间间隔合并为 `video_session`
4. 封口后的 Session 派发 AI 分析，生成 `event_record`
5. 定时或手动生成 `daily_summary`
6. 前端、问答、MCP 基于结构化结果提供能力

### 目录结构

```text
.
├── src/
│   ├── adapters/             # 厂商目录解析适配（如 xiaomi_parser）
│   ├── api/                  # FastAPI 路由、分页、鉴权依赖
│   │   └── mcp/              # MCP 服务与工具实现（/mcp 入口）
│   ├── orchestration/        # 应用编排：pipeline 任务编排、QA、日报、组合根
│   ├── contracts/            # 跨层命令契约（Pydantic）
│   ├── ports/                # 出站端口 Protocol（单一定义处）
│   ├── domain/               # 领域枚举 / 错误 / 常量（零依赖叶层）
│   ├── core/                 # 配置、安全、日志、Celery
│   ├── db/                   # 数据库 Session 与初始化
│   ├── infrastructure/       # 任务派发、LLM 网关、采样器客户端适配
│   ├── models/               # SQLAlchemy 模型（Base 与注册单源）
│   ├── providers/            # OpenAI 兼容客户端
│   ├── schemas/              # Pydantic 请求 / 响应模型
│   ├── services/             # 核心业务规则（含 provider_runtime 单入口与 observability）
│   └── tasks/                # Celery 任务薄 wrapper（编排在 orchestration/pipeline）
├── frontend/                 # 前端工程
├── sampler/                  # 进程外抽帧服务（独立容器）
├── alembic/                  # 数据库迁移
├── tests/                    # 单元测试 / 集成测试
├── docker-compose.yml
└── Dockerfile
```

更完整的架构说明见 [ARCHITECTURE.md](ARCHITECTURE.md)。

### 本地开发

```bash
# 后端（需自备 PostgreSQL + Redis）
pip install -r requirements.txt
python -m src.main

# 前端
cd frontend
npm ci
npm run dev
```

Python 版本：3.10

### 关键接口

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/v1/auth/login` | 登录 |
| GET | `/api/v1/dashboard/overview` | 仪表盘统计 |
| GET | `/api/v1/video-sources` | 视频源列表 |
| POST | `/api/v1/video-sources` | 创建视频源 |
| GET | `/api/v1/sessions` | Session 列表 |
| GET | `/api/v1/events/{id}` | 事件详情 |
| GET | `/api/v1/daily-summaries` | 日报列表 |
| GET | `/api/v1/daily-summaries/{date}` | 指定日期日报 |
| POST | `/api/v1/chat/ask` | 自然语言问答 |
| GET | `/api/v1/chat/history` | 问答历史 |
| GET | `/api/v1/providers` | LLM 提供商列表 |
| POST | `/api/v1/providers` | 添加 LLM 提供商 |
| POST | `/api/v1/tasks/{id}/build/full` | 全量扫描任务 |
| POST | `/api/v1/tasks/analyze/{session_id}` | 手动分析 Session |
| POST | `/api/v1/tasks/summarize` | 手动生成日报 |
| GET | `/api/v1/tasks/runs` | 任务运行记录列表 |
| GET | `/api/v1/home-profile` | 家庭画像 |
| GET | `/api/v1/system-config` | 系统配置 |
| GET | `/api/v1/onboarding/status` | 引导流程状态 |
| GET | `/api/v1/media/sessions/{session_id}/playback` | Session 视频回放 (HLS) |
| POST | `/mcp` | MCP JSON-RPC 入口 |

### 常用命令

```bash
# 重置扫描/Session/事件/任务数据
docker compose exec backend python -m src.reset_pipeline_data

# 后端测试（统一依赖真实 PostgreSQL，需设置 DATABASE_URL；不再使用 SQLite）
python3 -m pytest tests/unit -q
python3 -m pytest -m postgres

# 迁移检查
python3 -m alembic upgrade head
python3 -m alembic heads   # 期望 20261127_0035

# 代码检查
ruff check .
ruff format --check src tests
```

</details>

---

<details>
<summary><strong>更多截图</strong></summary>

![宠物档案](image-2.png)

![问答页面](image-3.png)

![家庭画像](image-4.png)

</details>
