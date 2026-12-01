"""外壳与 Rust 动态库的默认路径：按平台自动选择，环境变量可覆盖（macOS 上缺省值与原来逐字相同）。

- LAPLACE_HOST_DLL：外壳程序集（缺省 target/laplace-host/build/bin/Release/net9.0/OfflineSearchHarness.dll）
- LAPLACE_RUST_LIB：Rust 战斗内核动态库（缺省 target/release/libsts2_combat_rs.dylib；Linux 上 .so）

游戏与模组程序集的位置不在这里：外壳构建时写进 runtimeconfig.json，运行时可用 OFFLINE_HARNESS_* 环境变量覆盖
（见 upstream 的 AssemblyBootstrap.cs 与 docs/host/cloud-collect.md）。
"""
import os
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))


def rust_lib_name(platform=None):
    p = platform or sys.platform
    if p == "darwin":
        return "libsts2_combat_rs.dylib"
    if p.startswith("win"):
        return "sts2_combat_rs.dll"
    return "libsts2_combat_rs.so"


DLL = os.environ.get("LAPLACE_HOST_DLL") or os.path.join(REPO, "target/laplace-host/build/bin/Release/net9.0/OfflineSearchHarness.dll")
LIB = os.environ.get("LAPLACE_RUST_LIB") or os.path.join(REPO, "target/release", rust_lib_name())
