"""运行真游戏离线宿主前后的保护（与 tools/laplace-host/run.sh 同一做法）。

- 拉起前查游戏本体进程（真实进程名是带空格的 "Slay the Spire 2"），在跑就拒绝。
- 一批运行的前后各记一次清单（存档目录、游戏 mods 目录、模组 / Sentry 用户目录；每项 mtime 大小 路径），逐项比对并打印。
  只打印相对路径与大小，不读文件内容。
- 目录按平台选：macOS 上与原来逐字相同，且不受任何环境变量影响；其它平台（Linux）缺省是 Steam/Godot 的 Linux 默认位置，
  可用 LAPLACE_GUARD_SAVE_DIR（存档目录）、LAPLACE_GUARD_GAME_DIR（游戏安装目录）覆盖。
  本机没有存档目录时（如租用的 Linux 机器）明确报告「本机没有游戏存档目录，跳过比对」；该目录照样记进清单，
  运行中若被创建出来仍按差异报出（保护不因目录缺失而变弱）。
"""
import os
import subprocess
import sys

HOME = os.path.expanduser("~")


def _default_dirs(platform=None):
    """返回 (存档目录, 游戏目录, mods 目录列表)。"""
    p = platform or sys.platform
    if p == "darwin":
        save = os.path.join(HOME, "Library/Application Support/SlayTheSpire2")
        game = os.path.join(HOME, "Library/Application Support/Steam/steamapps/common/Slay the Spire 2")
        mods = [os.path.join(game, "mods"), os.path.join(game, "SlayTheSpire2.app/Contents/MacOS/mods"),
                os.path.join(game, "SlayTheSpire2.app/Contents/Resources/mods")]
    else:
        data = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local/share")
        save = os.path.join(data, "SlayTheSpire2")
        game = os.path.join(data, "Steam/steamapps/common/Slay the Spire 2")
        mods = [os.path.join(game, "mods")]
        save = os.environ.get("LAPLACE_GUARD_SAVE_DIR") or save
        if os.environ.get("LAPLACE_GUARD_GAME_DIR"):
            game = os.environ["LAPLACE_GUARD_GAME_DIR"]
            mods = [os.path.join(game, "mods")]
    return save, game, mods


SAVE, GAME, MODS = _default_dirs()
USERDIRS = [os.path.join(HOME, p) for p in ("Library/Application Support/CombatSolver", ".local/share/CombatSolver",
                                            "Library/Application Support/Sentry", ".local/share/Sentry", ".cache/sentry")]
GAME_NAMES = ("Slay the Spire 2", "SlayTheSpire2")


def _proc_game_running():
    """没有 pgrep 的 Linux：扫 /proc/*/comm（内核把进程名截到 15 字节，按前缀比）。"""
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return False
    for d in pids:
        try:
            with open(f"/proc/{d}/comm") as f:
                comm = f.read().strip()
        except OSError:
            continue
        if any(comm == n[:15] or comm.startswith(n[:15]) for n in GAME_NAMES):
            return True
    return False


def game_running():
    if sys.platform != "darwin":
        if _proc_game_running():
            return True
    for name in GAME_NAMES:
        try:
            if subprocess.run(["pgrep", "-x", name], stdout=subprocess.DEVNULL).returncode == 0:
                return True
        except FileNotFoundError:
            if sys.platform == "darwin":
                raise
            return False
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
    snap = {"save": _walk(SAVE), "mods": {}, "cs": {}, "save_missing_note": missing_save_note()}
    for m in MODS:
        snap["mods"].update(_walk(m))
    for u in USERDIRS:
        snap["cs"].update(_walk(u))
    return snap


def missing_save_note(save=None):
    """本机没有游戏存档目录时返回一行说明，否则 None。"""
    save = save or SAVE
    if os.path.exists(save):
        return None
    return f"  snapshot save: 本机没有游戏存档目录（{save.replace(HOME, '~')}），跳过比对（运行后若出现该目录仍会报差异）"


def compare(pre, post, label=""):
    """返回 (是否无差异, 报告行列表)。"""
    ok = True
    lines = []
    note = pre.get("save_missing_note")
    for k in ("save", "mods", "cs"):
        a, b = pre[k], post[k]
        if k == "save" and note and a == b:
            lines.append(note)
            continue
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
