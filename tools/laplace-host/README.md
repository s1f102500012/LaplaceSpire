# tools/laplace-host —— 整局外壳（LaplaceSpire Step 1）

长驻 C# 进程，离线加载《杀戮尖塔 2》v0.114.0 的 `sts2.dll`（不启动游戏本体），由真游戏代码执行局外流程；战斗交给进程内的 Rust 常驻句柄求解并放回真游戏回放；对外是逐行 JSON 协议。协议、观测、动作、快照、peek、日志的完整说明见 `docs/host/protocol.md`。

## 构建

```bash
set -o pipefail
cargo build --release -j 3 -p sts2-ffi -p sts2-cli          # 产出 target/release/libsts2_combat_rs.dylib
dotnet build tools/laplace-host/LaplaceHost.csproj -c Release  # 产出 target/laplace-host/build/bin/Release/net9.0/OfflineSearchHarness.dll
```

依赖与对拍器相同：本机的游戏程序集（`sts2.dll`、`GodotSharp.dll`、`0Harmony.dll`）、RitsuLib、按 `docs/reference/upstream-host-on-mac.md` 构建好的上游 `CombatSolver.dll`。路径不同就在本目录放一个被忽略的 `local.props`。

## 运行（一律经保护层）

Python 驱动（只用标准库，在仓库根的 `python/` 目录下运行）拉起外壳前查游戏本体进程（`pgrep -x "Slay the Spire 2"`），一批运行前后比对存档目录、游戏 mods 目录、模组 / Sentry 用户目录并打印结果：

```bash
cd python
# 用简单策略跑若干局（多进程）
python3 -m laplace.host_client.runner --out ../target/laplace-host/demo --runs IRONCLAD:S1,SILENT:S2 --procs 2
# 自检
python3 -m laplace.checks.protocol_robustness --out ../target/laplace-host/chk-proto
python3 -m laplace.checks.snapshot_consistency --out ../target/laplace-host/chk-snap --boundaries 20
python3 -m laplace.checks.peek_consistency --out ../target/laplace-host/chk-peek
# 小样没走到的界面（用只供测试的 debug_* 命令造出来，见 protocol.md 第 8.1 节）
python3 -m laplace.checks.debug_paths --out ../target/laplace-host/chk-debug
# 「进了战斗房却没开战」/「旧回合循环没结束」时明确中止（用 debug_stall_turn_loop 模拟，见 protocol.md 第 6.1 节）
python3 -m laplace.checks.combat_not_started --out ../target/laplace-host/chk-cns
```

协议客户端：`python/laplace/host_client/client.py`（`Shell` 类）；存档保护：`guard.py`；简单策略：`python/laplace/policies/simple.py`。

不经 Python 时用 `tools/laplace-host/run.sh <标签> serve --lib … --repo …`（同样的比对与进程检查；标准输入输出接管道）。静态目录：`run.sh catalog catalog --out <路径> --repo <仓库>`（产物不入库）。
