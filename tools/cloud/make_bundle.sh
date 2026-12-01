#!/usr/bin/env bash
# 在本机生成一个可以拷到租用 Linux 机器上的运行包目录（只读本机文件，不改仓库、不碰游戏目录）。
#
# 用法: tools/cloud/make_bundle.sh [输出目录]        缺省 target/cloud/bundle-<提交短哈希>（已存在就拒绝，不覆盖）
#
# 产物：
#   <输出>/src/        仓库源码（git archive HEAD，只含已提交内容）+ upstream/CombatSolver（git archive 固定提交，MIT 公开仓库）
#                      + .cargo-offline/（本机 cargo 缓存里 Cargo.lock 用到的包，远端 cargo build --offline 用，不连 crates.io）
#                      + .nuget-local/（Krafs.Publicizer 的 nupkg，远端 dotnet restore 不连 nuget.org）
#                      + BUNDLE_INFO.json（提交哈希、工具链版本；不含任何本机路径）
#   <输出>/private/    游戏与模组的托管程序集（私有！）：game/ ritsulib/ combatsolver/ 与 SHA256SUMS
#
# !!! private/ 里是《杀戮尖塔 2》与创意工坊模组的文件：绝不入库、不进公开镜像、不上传任何公开位置；
#     只用 scp/rsync 拷到自己租用的机器上，用完删除。Docker 构建上下文只用 src/，private/ 运行时只读挂载。
#
# 路径可用环境变量覆盖（缺省是 macOS Steam 的位置）：
#   STS2_DATA_DIR      游戏托管程序集目录（…/SlayTheSpire2.app/Contents/Resources/data_sts2_macos_arm64）
#   RITSU_ROOT         RitsuLib 创意工坊目录（…/workshop/content/2868840/3747602295）
#   RITSU_TARGET       RitsuLib 兼容版本（缺省 0.114.0）
#   COMBATSOLVER_DLL   上游模组产物（缺省 upstream/CombatSolver/.godot/mono/temp/bin/Release/CombatSolver.dll）
#   NO_VENDOR=1        不带离线 cargo 依赖（远端能连 crates.io 时可省几 MB）
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
SHA=$(git rev-parse --short=10 HEAD)
OUT=${1:-$ROOT/target/cloud/bundle-$SHA}
if [ -e "$OUT" ]; then echo "输出目录已存在，不覆盖：$OUT" >&2; exit 2; fi

STEAM="$HOME/Library/Application Support/Steam"
STS2_DATA_DIR=${STS2_DATA_DIR:-$STEAM/steamapps/common/Slay the Spire 2/SlayTheSpire2.app/Contents/Resources/data_sts2_macos_arm64}
RITSU_ROOT=${RITSU_ROOT:-$STEAM/steamapps/workshop/content/2868840/3747602295}
RITSU_TARGET=${RITSU_TARGET:-0.114.0}
UP=$ROOT/upstream/CombatSolver
COMBATSOLVER_DLL=${COMBATSOLVER_DLL:-$UP/.godot/mono/temp/bin/Release/CombatSolver.dll}
NUPKG="$HOME/.nuget/packages/krafs.publicizer/2.3.0/krafs.publicizer.2.3.0.nupkg"

# 外壳运行时实际加载的游戏程序集（lsof 实测 + 引用闭包，见 docs/host/cloud-collect.md 第 2 节）
GAME_FILES=(sts2.dll GodotSharp.dll 0Harmony.dll Sentry.dll Sentry.Godot.dll Steamworks.NET.dll SmartFormat.dll SmartFormat.ZString.dll System.IO.Hashing.dll)
RITSU_COMPAT=(STS2-RitsuLib.dll STS2-RitsuLib.Runtime.dll)
RITSU_SHARED=(STS2-RitsuLib.Shared.dll STS2-RitsuLib.Ui.dll STS2-RitsuLib.Settings.dll)

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "警告：工作副本有未提交的改动；运行包只含已提交的 HEAD（$SHA）" >&2
fi
for f in "${GAME_FILES[@]}"; do [ -f "$STS2_DATA_DIR/$f" ] || { echo "缺游戏文件 $f（STS2_DATA_DIR）" >&2; exit 3; }; done
for f in "${RITSU_COMPAT[@]}"; do [ -f "$RITSU_ROOT/compat/$RITSU_TARGET/$f" ] || { echo "缺 RitsuLib 文件 compat/$RITSU_TARGET/$f" >&2; exit 3; }; done
for f in "${RITSU_SHARED[@]}"; do [ -f "$RITSU_ROOT/shared/$f" ] || { echo "缺 RitsuLib 文件 shared/$f" >&2; exit 3; }; done
[ -f "$RITSU_ROOT/RitsuLib.References.props" ] || { echo "缺 RitsuLib.References.props" >&2; exit 3; }
[ -f "$COMBATSOLVER_DLL" ] || { echo "缺 CombatSolver.dll（先按 docs/reference/upstream-host-on-mac.md 构建上游模组）" >&2; exit 3; }
[ -d "$UP/.git" ] || [ -f "$UP/.git" ] || { echo "upstream/CombatSolver 不是 git 仓库" >&2; exit 3; }

mkdir -p "$OUT/src" "$OUT/private/game" "$OUT/private/ritsulib/compat/$RITSU_TARGET" "$OUT/private/ritsulib/shared" "$OUT/private/combatsolver"
chmod 700 "$OUT/private"

echo "[bundle] 源码 git archive $SHA"
git archive --format=tar HEAD | tar -x -C "$OUT/src"
UPC=$(git -C "$UP" rev-parse HEAD)
echo "[bundle] 上游 git archive ${UPC:0:10}"
mkdir -p "$OUT/src/upstream/CombatSolver"
git -C "$UP" archive --format=tar HEAD | tar -x -C "$OUT/src/upstream/CombatSolver"

if [ "${NO_VENDOR:-0}" != 1 ]; then
  # 不用 cargo vendor：它要把所有平台的依赖（wasi、windows-*）都下载下来，本机缓存里没有。
  # 改为把本机 ~/.cargo/registry 里 Cargo.lock 用到的索引条目与 .crate 拷一份，远端 cargo build --offline 用它。
  echo "[bundle] 离线 cargo 依赖（从本机 registry 缓存筛 Cargo.lock 里的包）"
  python3 - "${CARGO_HOME:-$HOME/.cargo}/registry" "$OUT/src/.cargo-offline/registry" Cargo.lock <<'PY'
import os, re, shutil, sys
reg, dst, lock = sys.argv[1:]
pk = re.findall(r'\[\[package\]\]\nname = "([^"]+)"\nversion = "([^"]+)"\nsource = "registry', open(lock).read())
names = {n for n, _ in pk}
missing = []
for idx in os.listdir(os.path.join(reg, "index")):
    src_i = os.path.join(reg, "index", idx)
    os.makedirs(os.path.join(dst, "index", idx), exist_ok=True)
    if os.path.exists(os.path.join(src_i, "config.json")):
        shutil.copy2(os.path.join(src_i, "config.json"), os.path.join(dst, "index", idx))
    for dp, _, fns in os.walk(os.path.join(src_i, ".cache")):
        for f in fns:
            if f in names:
                rel = os.path.relpath(os.path.join(dp, f), src_i)
                os.makedirs(os.path.dirname(os.path.join(dst, "index", idx, rel)), exist_ok=True)
                shutil.copy2(os.path.join(dp, f), os.path.join(dst, "index", idx, rel))
    cdir = os.path.join(reg, "cache", idx)
    if not os.path.isdir(cdir):
        continue
    os.makedirs(os.path.join(dst, "cache", idx), exist_ok=True)
    for n, v in pk:
        f = f"{n}-{v}.crate"
        if os.path.exists(os.path.join(cdir, f)):
            shutil.copy2(os.path.join(cdir, f), os.path.join(dst, "cache", idx, f))
        else:
            missing.append(f)
print(f"[bundle]   {len(pk) - len(missing)}/{len(pk)} 个包；本机缓存没有的：{', '.join(missing) or '无'}"
      "（只在别的平台才用到时不影响离线构建；缺了构建会报错，远端改为连网构建即可）")
PY
fi
if [ -f "$NUPKG" ]; then
  mkdir -p "$OUT/src/.nuget-local"
  cp "$NUPKG" "$OUT/src/.nuget-local/"
fi

echo "[bundle] 私有程序集 → private/"
for f in "${GAME_FILES[@]}"; do cp "$STS2_DATA_DIR/$f" "$OUT/private/game/"; done
for f in "${RITSU_COMPAT[@]}"; do cp "$RITSU_ROOT/compat/$RITSU_TARGET/$f" "$OUT/private/ritsulib/compat/$RITSU_TARGET/"; done
for f in "${RITSU_SHARED[@]}"; do cp "$RITSU_ROOT/shared/$f" "$OUT/private/ritsulib/shared/"; done
cp "$RITSU_ROOT/RitsuLib.References.props" "$OUT/private/ritsulib/"
cp "$COMBATSOLVER_DLL" "$OUT/private/combatsolver/"
cat > "$OUT/private/README-PRIVATE.txt" <<'EOF'
本目录是《杀戮尖塔 2》游戏与创意工坊模组的托管程序集，只供在自己租用的机器上离线运行外壳用。
不得入库、不得放进公开镜像或任何公开位置；用完删除。
EOF
(cd "$OUT/private" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 shasum -a 256 > SHA256SUMS)

python3 - "$OUT" "$(git rev-parse HEAD)" "$UPC" "$RITSU_TARGET" "$(rustc --version)" "$(dotnet --version)" \
  "$([ -n "$(git status --porcelain --untracked-files=no)" ] && echo 1 || echo 0)" <<'EOF'
import datetime, hashlib, json, os, sys
out, commit, upc, ritsu, rustc, dotnet, dirty = sys.argv[1:]
priv = os.path.join(out, "private")
files = {}
for dp, _, fns in os.walk(priv):
    for f in sorted(fns):
        if f.endswith(".dll"):
            p = os.path.join(dp, f)
            files[os.path.relpath(p, priv)] = hashlib.sha256(open(p, "rb").read()).hexdigest()
info = {"commit": commit, "dirty": dirty == "1", "upstream_commit": upc, "ritsulib_target": ritsu,
        "made_with": {"rustc": rustc, "dotnet_sdk": dotnet},
        "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "private_files_sha256": files}
json.dump(info, open(os.path.join(out, "src", "BUNDLE_INFO.json"), "w"), indent=1)
EOF

# 运行包里不能有本机用户目录路径 / 用户名（私有目录是二进制程序集，单独另查文本文件）
LEAK=$(grep -rIl --exclude-dir=.cargo-offline -e "$HOME" -e "/Users/$(id -un)" "$OUT/src" "$OUT/private" 2>/dev/null || true)
if [ -n "$LEAK" ]; then echo "运行包里出现了本机用户目录路径，停止：" >&2; echo "$LEAK" | sed "s|$HOME|~|g" >&2; exit 5; fi

du -sh "$OUT/src" "$OUT/private" | sed "s|$HOME|~|g"
echo "[bundle] 完成：${OUT/#$HOME/~}"
echo "  拷到远端：rsync -a ${OUT/#$HOME/~}/ <机器>:laplace-bundle/   （private/ 只拷给自己的机器）"
