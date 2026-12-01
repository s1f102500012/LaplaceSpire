#!/usr/bin/env bash
# Docker 容器入口：构建外壳（Rust 库已在镜像里构建）→ 上机自检 → （给了参数就）跑分片。
#   私有程序集只读挂载到 /private，结果目录挂载到 /out。
#   docker run --rm -v <运行包>/private:/private:ro -v <结果>:/out laplace-collect                 # 只自检
#   docker run --rm … laplace-collect /out/plan --machine 0 --machines 4 --procs 30                 # 自检通过后跑分片
#   结果写到 /out/results/，自检报告写到 /out/selfcheck-<时间>/。
set -euo pipefail
REPO=/work/repo
SKIP_RUST=1 "$REPO/tools/cloud/remote_setup.sh" "$REPO" /private
. "$REPO/target/cloud/env.sh"
cd "$REPO"
python3 tools/cloud/selfcheck.py --out "/out/selfcheck-$(date +%Y%m%d-%H%M%S)" --jobs "${SELFCHECK_JOBS:-3}" --procs "${SELFCHECK_PROCS:-2}"
if [ $# -ge 1 ]; then
  PLAN=$1; shift
  exec "$REPO/tools/cloud/run_shard.sh" "$PLAN" /out/results "$@"
fi
