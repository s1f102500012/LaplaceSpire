#!/usr/bin/env bash
# 用法: tools/laplace-host/run.sh <标签> <宿主参数...>
# 与 tools/laplace-host-spike/run.sh 同一保护方式：在 target/laplace-host/<标签>/ 下运行整局外壳；运行前后各记一次存档目录、
# 游戏 mods 目录、CombatSolver/Sentry 用户目录的清单（mtime 大小 路径；存档目录另记子目录），逐项比对。
# 另加：运行前查游戏进程（真实进程名是带空格的 "Slay the Spire 2"，两种名字都查），游戏本体在跑就不运行（退出码 98）。
# 目录按平台选（macOS 与原来相同；Linux 用 Steam/Godot 的 Linux 默认位置，可用 LAPLACE_GUARD_SAVE_DIR / LAPLACE_GUARD_GAME_DIR 覆盖），
# Rust 库用 --lib 显式给出（macOS .dylib、Linux .so）。
set -u
tag=$1; shift
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$ROOT/target/laplace-host/$tag
SNAP=$ROOT/target/laplace-host/snap
DLL=$ROOT/target/laplace-host/build/bin/Release/net9.0/OfflineSearchHarness.dll
if pgrep -x "Slay the Spire 2" >/dev/null 2>&1 || pgrep -x SlayTheSpire2 >/dev/null 2>&1 || pgrep -f "SlayTheSpire2\.(x86_64|arm64)" >/dev/null 2>&1; then
  echo "游戏本体 Slay the Spire 2 正在运行，不启动宿主"; exit 98
fi
mkdir -p "$OUT" "$SNAP"
if [ "$(uname)" = Darwin ]; then
  G="$HOME/Library/Application Support/Steam/steamapps/common/Slay the Spire 2"
  S="$HOME/Library/Application Support/SlayTheSpire2"
  MODDIRS=("$G/mods" "$G/SlayTheSpire2.app/Contents/MacOS/mods" "$G/SlayTheSpire2.app/Contents/Resources/mods")
  STAT=(stat -f '%m %z %N')
else
  D=${XDG_DATA_HOME:-$HOME/.local/share}
  G=${LAPLACE_GUARD_GAME_DIR:-$D/Steam/steamapps/common/Slay the Spire 2}
  S=${LAPLACE_GUARD_SAVE_DIR:-$D/SlayTheSpire2}
  MODDIRS=("$G/mods")
  STAT=(stat -c '%Y %s %n')
fi
[ -e "$S" ] || echo "  snapshot save: 本机没有游戏存档目录（${S/#"$HOME"/"~"}），跳过比对（运行后若出现该目录仍会报差异）"
snap() {
  local p=$SNAP/$1
  { find "$S" -exec "${STAT[@]}" {} + ; true; } 2>/dev/null | sort -k3 > "$p.save.txt"
  { find "${MODDIRS[@]}" -exec "${STAT[@]}" {} + 2>/dev/null; true; } | sort -k3 > "$p.mods.txt"
  { for d in "$HOME/Library/Application Support/CombatSolver" "$HOME/.local/share/CombatSolver" "$HOME/Library/Application Support/Sentry" "$HOME/.local/share/Sentry" "$HOME/.cache/sentry"; do [ -d "$d" ] && find "$d" -exec "${STAT[@]}" {} + ; done; true; } | sort -k3 > "$p.cs.txt"
}
snap "$tag-pre"
s=$(python3 -c 'import time;print(time.time())')
( cd "$OUT" && dotnet "$DLL" "$@" ) > "$OUT/host.log" 2>&1
rc=$?
e=$(python3 -c "import time;print(round(time.time()-$s,2))")
snap "$tag-post"
echo "exit=$rc elapsed=${e}s log=$OUT/host.log"
if pgrep -x "Slay the Spire 2" >/dev/null 2>&1 || pgrep -x SlayTheSpire2 >/dev/null 2>&1 || pgrep -f "SlayTheSpire2\.(x86_64|arm64)" >/dev/null 2>&1; then
  echo "  注意：运行结束时游戏本体在跑（下面的差异可能来自游戏本体）"
fi
bad=0
for k in save mods cs; do
  if diff -q "$SNAP/$tag-pre.$k.txt" "$SNAP/$tag-post.$k.txt" >/dev/null; then
    echo "  snapshot $k: 无差异 ($(wc -l < "$SNAP/$tag-pre.$k.txt" | tr -d ' ') 项)"
  else
    echo "  snapshot $k: 有差异!"; diff "$SNAP/$tag-pre.$k.txt" "$SNAP/$tag-post.$k.txt" | sed "s|$HOME|~|g" | head; bad=1
  fi
done
exit $(( rc != 0 ? rc : bad * 99 ))
