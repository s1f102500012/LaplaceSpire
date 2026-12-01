"""运行真游戏离线宿主前后的保护（与 tools/laplace-host/run.sh 同一做法）。

- 拉起前查游戏本体进程（真实进程名是带空格的 "Slay the Spire 2"），在跑就拒绝。
- 一批运行的前后各记一次清单（存档目录、游戏 mods 目录、模组 / Sentry 用户目录；每项 mtime 大小 路径），逐项比对并打印。
  只打印相对路径与大小，不读文件内容。
"""
import os
import subprocess

HOME = os.path.expanduser("~")
SAVE = os.path.join(HOME, "Library/Application Support/SlayTheSpire2")
GAME = os.path.join(HOME, "Library/Application Support/Steam/steamapps/common/Slay the Spire 2")
MODS = [os.path.join(GAME, "mods"), os.path.join(GAME, "SlayTheSpire2.app/Contents/MacOS/mods"),
        os.path.join(GAME, "SlayTheSpire2.app/Contents/Resources/mods")]
USERDIRS = [os.path.join(HOME, p) for p in ("Library/Application Support/CombatSolver", ".local/share/CombatSolver",
                                            "Library/Application Support/Sentry", ".local/share/Sentry", ".cache/sentry")]


def game_running():
    for name in ("Slay the Spire 2", "SlayTheSpire2"):
        if subprocess.run(["pgrep", "-x", name], stdout=subprocess.DEVNULL).returncode == 0:
            return True
    return False


def _walk(root):
    out = {}
    if not os.path.exists(root):
        return out
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            out[p] = (int(st.st_mtime), st.st_size)
    try:
        st = os.lstat(root)
        out[root] = (int(st.st_mtime), st.st_size)
    except OSError:
        pass
    return out


def snapshot():
    snap = {"save": _walk(SAVE), "mods": {}, "cs": {}}
    for m in MODS:
        snap["mods"].update(_walk(m))
    for u in USERDIRS:
        snap["cs"].update(_walk(u))
    return snap


def compare(pre, post, label=""):
    """返回 (是否无差异, 报告行列表)。"""
    ok = True
    lines = []
    for k in ("save", "mods", "cs"):
        a, b = pre[k], post[k]
        if a == b:
            lines.append(f"  snapshot {k}: 无差异 ({len(a)} 项)")
            continue
        ok = False
        lines.append(f"  snapshot {k}: 有差异!")
        for p in sorted(set(a) | set(b)):
            if a.get(p) != b.get(p):
                rel = p.replace(HOME, "~")
                lines.append(f"    {rel}: {a.get(p)} -> {b.get(p)}")
    if game_running():
        lines.append("  注意：比对结束时游戏本体在跑（差异可能来自游戏本体）")
    return ok, [f"[guard] {label}"] + lines


class Guard:
    """with Guard("标签"): ...  —— 进入时查游戏进程、记清单；退出时再记一次并打印比对结果。"""

    def __init__(self, label=""):
        self.label = label
        self.ok = None
        self.report = []

    def __enter__(self):
        if game_running():
            raise RuntimeError("游戏本体 Slay the Spire 2 正在运行，不启动宿主")
        self.pre = snapshot()
        return self

    def __exit__(self, *exc):
        self.ok, self.report = compare(self.pre, snapshot(), self.label)
        print("\n".join(self.report), flush=True)
        return False
