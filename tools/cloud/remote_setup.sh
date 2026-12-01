#!/usr/bin/env bash
# 在远端（或容器里）构建 Rust 库与整局外壳，写好环境文件。不碰任何游戏安装目录（远端本来也没有）。
#
# 用法: tools/cloud/remote_setup.sh <源码目录> <私有目录> [--install-toolchains]
#   源码目录   运行包的 src/ 拷出来的工作目录（或 git clone 公开仓库 + upstream/CombatSolver 放到同一位置）
#   私有目录   运行包的 private/（游戏与模组程序集；可以只读）
#   --install-toolchains   缺工具链时装到当前用户目录：rustup（钉 1.96.0）与 dotnet-install.sh（.NET 9 SDK）。
#                          只在租用机上用；Docker 镜像里已带好，不需要。
# 环境变量：CARGO_JOBS（缺省 3）、SKIP_RUST=1（镜像里已构建）、NUGET_SOURCE（缺省用源码目录里的 .nuget-local/）
#
# 产物：<源码目录>/target/release/libsts2_combat_rs.so 与 sts2、target/laplace-host/build/…/OfflineSearchHarness.dll、
#       tools/laplace-host/local.props（被忽略）、target/cloud/env.sh（之后的脚本 source 它）。
set -euo pipefail
[ $# -ge 2 ] || { sed -n '2,13p' "$0"; exit 1; }
REPO=$(cd "$1" && pwd)
PRIV=$(cd "$2" && pwd)
INSTALL=${3:-}
RUST_VERSION=1.96.0
cd "$REPO"

if [ "$INSTALL" = --install-toolchains ]; then
  if ! command -v cargo >/dev/null; then
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain "$RUST_VERSION"
    . "$HOME/.cargo/env"
  fi
  if ! command -v dotnet >/dev/null || ! dotnet --list-sdks | grep -q '^9\.'; then
    curl -sSL https://dot.net/v1/dotnet-install.sh -o /tmp/dotnet-install.sh
    bash /tmp/dotnet-install.sh --channel 9.0 --install-dir "$HOME/.dotnet"
    export DOTNET_ROOT=$HOME/.dotnet PATH=$HOME/.dotnet:$PATH
  fi
fi

die() { echo "[setup] $*" >&2; exit 1; }
command -v dotnet >/dev/null || die "没有 dotnet（要 .NET 9 SDK）；可加 --install-toolchains"
dotnet --list-sdks | grep -q '^9\.' || die "dotnet 没有 9.x SDK"
command -v python3 >/dev/null || die "没有 python3"
if [ "${SKIP_RUST:-0}" != 1 ]; then
  command -v cargo >/dev/null || die "没有 cargo；可加 --install-toolchains"
  RV=$(rustc --version | awk '{print $2}')
  [ "$RV" = "$RUST_VERSION" ] || echo "[setup] 警告：rustc $RV 与 macOS 参考机的 $RUST_VERSION 不同（排序打平次序可能随 std 版本变，自检会查出来）"
fi
case "${RUSTFLAGS:-}" in *target-cpu*|*target-feature*) die "RUSTFLAGS 里有 target-cpu / target-feature（会让 ahash 换实现、哈希值跨机器不同），去掉再构建";; esac

echo "[setup] 校验私有程序集"
if command -v sha256sum >/dev/null; then (cd "$PRIV" && sha256sum -c --quiet SHA256SUMS) || die "私有目录校验失败"
else (cd "$PRIV" && shasum -a 256 -c --quiet SHA256SUMS) || die "私有目录校验失败"; fi
RT=$(ls "$PRIV/ritsulib/compat")
[ "$(echo "$RT" | wc -l | tr -d ' ')" = 1 ] || die "private/ritsulib/compat 下应只有一个版本目录"

cat > tools/laplace-host/local.props <<EOF
<Project>
  <!-- tools/cloud/remote_setup.sh 生成（被 .gitignore 忽略）：游戏与模组程序集取自运行包的私有目录 -->
  <PropertyGroup>
    <Sts2DataDir>$PRIV/game</Sts2DataDir>
    <RitsuWorkshopRoot>$PRIV/ritsulib</RitsuWorkshopRoot>
    <RitsuLibDir>$PRIV/ritsulib/compat/$RT</RitsuLibDir>
    <RitsuLibReferenceTarget>$RT</RitsuLibReferenceTarget>
    <CombatSolverDll>$PRIV/combatsolver/CombatSolver.dll</CombatSolverDll>
  </PropertyGroup>
</Project>
EOF

if [ "${SKIP_RUST:-0}" != 1 ]; then
  echo "[setup] cargo build --release -j ${CARGO_JOBS:-3}"
  OFF=()
  if [ -d .cargo-offline ] && [ "${CARGO_ONLINE:-0}" != 1 ]; then  # 运行包带的离线依赖；CARGO_ONLINE=1 改为连 crates.io
    mkdir -p "${CARGO_HOME:-$HOME/.cargo}"; cp -a .cargo-offline/registry "${CARGO_HOME:-$HOME/.cargo}/"; OFF=(--offline)
  fi
  cargo build --release --locked ${OFF[@]+"${OFF[@]}"} -j "${CARGO_JOBS:-3}" -p sts2-ffi -p sts2-cli
fi
case "$(uname)" in Darwin) LIB=libsts2_combat_rs.dylib;; *) LIB=libsts2_combat_rs.so;; esac
[ -f "target/release/$LIB" ] || die "没有 target/release/$LIB"

echo "[setup] dotnet build 外壳"
export DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=1
SRC=${NUGET_SOURCE:-}
[ -z "$SRC" ] && [ -d .nuget-local ] && SRC=$REPO/.nuget-local
if [ -f target/laplace-host/build/obj/project.assets.json ]; then
  dotnet build tools/laplace-host/LaplaceHost.csproj -c Release --no-restore -nologo -v q
elif [ -n "$SRC" ]; then
  dotnet build tools/laplace-host/LaplaceHost.csproj -c Release --source "$SRC" -nologo -v q
else
  dotnet build tools/laplace-host/LaplaceHost.csproj -c Release -nologo -v q
fi
DLL=$REPO/target/laplace-host/build/bin/Release/net9.0/OfflineSearchHarness.dll
[ -f "$DLL" ] || die "外壳没有构建出来"

mkdir -p target/cloud
cat > target/cloud/env.sh <<EOF
# tools/cloud/remote_setup.sh 生成；之后的脚本 source 它
export LAPLACE_REPO=$REPO
export LAPLACE_HOST_DLL=$DLL
export LAPLACE_RUST_LIB=$REPO/target/release/$LIB
export OFFLINE_HARNESS_STS2_DATA_DIR=$PRIV/game
export OFFLINE_HARNESS_RITSU_LIB_DIR=$PRIV/ritsulib/compat/$RT
export OFFLINE_HARNESS_RITSU_COMPAT_DIR=$PRIV/ritsulib/compat/$RT
export OFFLINE_HARNESS_RITSU_SHARED_DIR=$PRIV/ritsulib/shared
export OFFLINE_HARNESS_COMBATSOLVER_DLL=$PRIV/combatsolver/CombatSolver.dll
export DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1
EOF
echo "[setup] 完成：rustc $(rustc --version 2>/dev/null | awk '{print $2}')，dotnet $(dotnet --version)，$(uname -sm)"
echo "[setup] 下一步：python3 tools/cloud/selfcheck.py --out target/cloud/selfcheck-\$(date +%Y%m%d-%H%M%S)"
