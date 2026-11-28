#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUT_ROOT="${ROOT_DIR}/output"

usage() {
  cat <<'EOF'
用法:
  scripts/package_release.sh [--tag <release_tag>]

说明:
  在项目根目录 output/<release_tag>/ 下生成交付包，包含:
  - images/*.tar(.gz)
  - docker-compose.yml
  - README.md

可选参数:
  --tag  指定发布标签，不传默认使用时间戳 (YYYYMMDD_HHMMSS)
EOF
}

RELEASE_TAG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)
      if [[ $# -lt 2 ]]; then
        echo "错误: --tag 缺少参数" >&2
        exit 1
      fi
      RELEASE_TAG="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "错误: 不支持的参数 $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ -z "${RELEASE_TAG}" ]]; then
  RELEASE_TAG="$(date +%Y%m%d_%H%M%S)"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "错误: 未找到 docker 命令" >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "错误: 当前环境不可用 docker compose" >&2
  exit 1
fi

if [[ ! -f "${ROOT_DIR}/docker-compose.release.yml" ]]; then
  echo "错误: 未找到 ${ROOT_DIR}/docker-compose.release.yml" >&2
  exit 1
fi

PACKAGE_DIR="${OUTPUT_ROOT}/${RELEASE_TAG}"
IMAGES_DIR="${PACKAGE_DIR}/images"

if [[ -e "${PACKAGE_DIR}" ]]; then
  echo "错误: 输出目录已存在: ${PACKAGE_DIR}" >&2
  exit 1
fi

mkdir -p "${IMAGES_DIR}"

BACKEND_IMAGE="video_dairy_backend:${RELEASE_TAG}"
FRONTEND_IMAGE="video_dairy_frontend:${RELEASE_TAG}"
SAMPLER_IMAGE="video_dairy_sampler:${RELEASE_TAG}"
POSTGRES_IMAGE="postgres:17-alpine"
REDIS_IMAGE="redis:alpine"

echo "[1/8] 构建 backend 镜像: ${BACKEND_IMAGE}"
docker build -t "${BACKEND_IMAGE}" "${ROOT_DIR}"

echo "[2/8] 构建 frontend 镜像: ${FRONTEND_IMAGE}"
docker build -t "${FRONTEND_IMAGE}" "${ROOT_DIR}/frontend"

echo "[3/8] 构建 sampler 镜像: ${SAMPLER_IMAGE}"
# Repo-root context (todo 61): sampler/Dockerfile COPYs the shared
# packages/frame_sampling_contract tree with repo-root relative paths,
# so `docker build ./sampler` no longer works.
docker build -t "${SAMPLER_IMAGE}" -f "${ROOT_DIR}/sampler/Dockerfile" "${ROOT_DIR}"

echo "[4/8] 生成纯镜像部署文件"
sed \
  -e "s|^# 生产部署用，使用预构建的 ghcr.io 镜像，无需本地 build。|# 离线交付包：镜像来自本目录 images/ 下 docker load 导入的本地镜像，无需 build，也不能联网拉取。|" \
  -e "s|^    image: ghcr.io/q8247990/video_dariy/backend:.*$|    image: ${BACKEND_IMAGE}|" \
  -e "s|^    image: ghcr.io/q8247990/video_dariy/frontend:.*$|    image: ${FRONTEND_IMAGE}|" \
  -e "s|^    image: ghcr.io/q8247990/video_dariy/sampler:.*$|    image: ${SAMPLER_IMAGE}|" \
  "${ROOT_DIR}/docker-compose.release.yml" > "${PACKAGE_DIR}/docker-compose.yml"

echo "[5/8] 导出镜像 tar.gz"
docker save "${BACKEND_IMAGE}" | gzip > "${IMAGES_DIR}/backend_${RELEASE_TAG}.tar.gz"
docker save "${FRONTEND_IMAGE}" | gzip > "${IMAGES_DIR}/frontend_${RELEASE_TAG}.tar.gz"
docker save "${SAMPLER_IMAGE}" | gzip > "${IMAGES_DIR}/sampler_${RELEASE_TAG}.tar.gz"
docker save "${POSTGRES_IMAGE}" | gzip > "${IMAGES_DIR}/postgres_17-alpine.tar.gz"
docker save "${REDIS_IMAGE}" | gzip > "${IMAGES_DIR}/redis_alpine.tar.gz"

echo "[6/8] 生成镜像清单"
cat > "${IMAGES_DIR}/images.txt" <<EOF
${BACKEND_IMAGE}
${FRONTEND_IMAGE}
${SAMPLER_IMAGE}
${POSTGRES_IMAGE}
${REDIS_IMAGE}
EOF

(
  cd "${IMAGES_DIR}"
  sha256sum ./*.tar.gz > sha256sum.txt
)

echo "[7/8] 生成客户部署 README"
cat > "${PACKAGE_DIR}/README.md" <<EOF
# 交付部署说明

## 1. 交付内容

- images/backend_${RELEASE_TAG}.tar.gz
- images/frontend_${RELEASE_TAG}.tar.gz
- images/sampler_${RELEASE_TAG}.tar.gz
- images/postgres_17-alpine.tar.gz
- images/redis_alpine.tar.gz
- images/images.txt
- images/sha256sum.txt
- docker-compose.yml

## 2. NAS 前置要求

- 已安装 Docker 与 Docker Compose
- 具备管理员权限，可执行 docker 命令
- 预留端口: 8226、18080

## 3. 部署步骤

1) 进入交付目录并校验文件 (可选):

\`\`\`bash
cd <交付目录>
sha256sum -c images/sha256sum.txt
\`\`\`

2) 导入全部镜像:

\`\`\`bash
docker load -i images/backend_${RELEASE_TAG}.tar.gz
docker load -i images/frontend_${RELEASE_TAG}.tar.gz
docker load -i images/sampler_${RELEASE_TAG}.tar.gz
docker load -i images/postgres_17-alpine.tar.gz
docker load -i images/redis_alpine.tar.gz
\`\`\`

3) 创建 \`.env\`，填写生产密钥和视频目录:

\`\`\`dotenv
POSTGRES_PASSWORD=<数据库密码>
SECRET_KEY=<JWT 签名密钥>
MEDIA_SIGNING_KEY=<媒体签名密钥，须不同于 SECRET_KEY>
PROVIDER_KEY_ENCRYPTION_KEY=v1:<Fernet key>
DEFAULT_ADMIN_PASSWORD=<默认管理员密码>
VIDEO_HOST_PATH=./videos
\`\`\`

准备默认视频目录 (如不存在):

\`\`\`bash
mkdir -p videos
\`\`\`

backend 与 sampler 会将 \`VIDEO_HOST_PATH\` 挂载到同一个 \`/data/videos\`；sampler 使用只读挂载，
且 \`SAMPLER_ALLOWED_ROOTS=/data/videos\`，修改视频目录时只需调整 \`VIDEO_HOST_PATH\`。

4) 启动全部服务 (包括 sampler，无需 profile):

\`\`\`bash
docker compose up -d
\`\`\`

## 4. 访问地址

- 前端: http://<NAS_IP>:8226
- 系统健康检查(经前端反向代理): http://<NAS_IP>:8226/health
- sampler 健康检查: http://<NAS_IP>:18080/healthz

## 5. 运维命令

\`\`\`bash
docker compose ps
docker compose logs -f backend
docker compose logs -f frontend
docker compose logs -f sampler
docker compose down
\`\`\`
EOF

echo "[8/8] 校验交付包"
(
  cd "${IMAGES_DIR}"
  sha256sum -c sha256sum.txt
)

if [[ ! -f "${PACKAGE_DIR}/docker-compose.yml" ]]; then
  echo "错误: 交付包缺少 docker-compose.yml" >&2
  exit 1
fi

# 离线交付包必须纯 image 启动（目标机无源码可 build），且 sampler 不带
# profile 门（默认启动）。源头 docker-compose.release.yml 若被改回
# build:/profiles: 会在这里拦下，而不是静默交付一个跑不起来的包。
if grep -Eq '^[[:space:]]*(build|profiles):' "${PACKAGE_DIR}/docker-compose.yml"; then
  echo "错误: 交付包 docker-compose.yml 含 build: 或 profiles:（应纯 image 且 sampler 默认启动）" >&2
  exit 1
fi

if ! grep -q '^  sampler:' "${PACKAGE_DIR}/docker-compose.yml"; then
  echo "错误: 交付包 docker-compose.yml 缺少默认启动的 sampler 服务" >&2
  exit 1
fi

echo "打包完成: ${PACKAGE_DIR}"
