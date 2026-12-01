#!/usr/bin/env bash
# 跑采数据分片（远端或本机通用）。自检没过、或构建在自检之后变了，就拒绝开始。
#
# 用法: tools/cloud/run_shard.sh <计划目录> <结果根目录> <分片参数…>
#   分片参数原样传给 python3 -m laplace.collect.shard，例如：
#     --shard s0003 --procs 8
#     --machine 0 --machines 4 --procs 30 --retry-failed
# 先跑过 tools/cloud/remote_setup.sh（写 target/cloud/env.sh）与 tools/cloud/selfcheck.py（写通过标记）。
set -euo pipefail
[ $# -ge 3 ] || { sed -n '2,9p' "$0"; exit 1; }
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PLAN=$(cd "$1" && pwd); mkdir -p "$2"; OUT=$(cd "$2" && pwd); shift 2
[ -f "$ROOT/target/cloud/env.sh" ] && . "$ROOT/target/cloud/env.sh"
python3 - "$ROOT" <<'PY' || exit 3
import json, os, sys
root = sys.argv[1]
sys.path.insert(0, os.path.join(root, "python"))
from laplace.collect import common as C
m = C.read_json(os.path.join(root, "target/cloud/SELFCHECK_OK.json"))
fp = C.build_fingerprint()
if not m:
    sys.exit("[run_shard] 没有自检通过标记：先跑 python3 tools/cloud/selfcheck.py --out target/cloud/selfcheck-<时间>")
if m.get("fingerprint") != fp["fingerprint"]:
    sys.exit(f"[run_shard] 构建指纹 {fp['fingerprint']} 与自检通过时的 {m.get('fingerprint')} 不同：重跑自检")
print(f"[run_shard] 自检通过（{m.get('time')}），构建指纹 {fp['fingerprint']}")
PY
cd "$ROOT/python"
exec python3 -m laplace.collect.shard --plan-dir "$PLAN" --out "$OUT" "$@"
