#!/usr/bin/env bash
# 本机（或远端）用 Docker 一条命令验证：构建镜像（不连网）→ 容器里构建外壳 → 上机自检。
#
# 用法: tools/cloud/docker_selfcheck.sh <运行包目录> [结果目录（缺省 target/cloud/docker-<时间>）]
# 环境变量：DOCKER_MEMORY（缺省 7g）、DOCKER_CPUS（缺省不限）、IMAGE（缺省 laplace-collect:local）
set -euo pipefail
[ $# -ge 1 ] || { sed -n '2,6p' "$0"; exit 1; }
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
B=$(cd "$1" && pwd)
OUT=${2:-$ROOT/target/cloud/docker-$(date +%Y%m%d-%H%M%S)}
[ -e "$OUT" ] && { echo "结果目录已存在，不覆盖：$OUT" >&2; exit 2; }
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
IMAGE=${IMAGE:-laplace-collect:local}
docker build --network none -t "$IMAGE" -f "$B/src/tools/cloud/Dockerfile" "$B/src"
CPUS=(); [ -n "${DOCKER_CPUS:-}" ] && CPUS=(--cpus "$DOCKER_CPUS")
docker run --rm --network none --memory "${DOCKER_MEMORY:-7g}" ${CPUS[@]+"${CPUS[@]}"} \
  -v "$B/private:/private:ro" -v "$OUT:/out" "$IMAGE" 2>&1 | tee "$OUT/container.log"
