"""采数据驱动器的公共部分：文件读写、局的状态判定、构建指纹、机器信息、代码版本。

清单里不写本机绝对路径：程序集只记文件名与 sha256，主机名只记散列前 12 位。
"""
import datetime
import hashlib
import json
import os
import platform
import subprocess
import sys

from ..host_client import platform_paths

REPO = platform_paths.REPO
SEED_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
CHARACTERS = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")
# 游戏与模组程序集：外壳构建时写进 runtimeconfig.json 的键 → 运行时覆盖用的环境变量（upstream AssemblyBootstrap.cs）
ASSEMBLY_KEYS = {"Sts2DataDir": "OFFLINE_HARNESS_STS2_DATA_DIR", "CombatSolverDll": "OFFLINE_HARNESS_COMBATSOLVER_DLL"}
FINGERPRINT_GAME_FILES = ("sts2.dll", "GodotSharp.dll", "0Harmony.dll")


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, obj):
    """先写临时文件再改名（中途被杀不会留下半份清单）。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def read_jsonl(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                pass  # 进程被杀时最后一行可能只写了一半
    return out


def sha256_file(path, n=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    d = h.hexdigest()
    return d[:n] if n else d


def run_status(r):
    """一局的状态：ok（正常结束）/ aborted（外壳判中止，结果照样是数据）/ failed（崩溃、协议错误、策略异常，可重试）。"""
    if r.get("crash") or r.get("error"):
        return "failed"
    if r.get("aborted"):
        return "aborted"
    return "ok"


DONE = ("ok", "aborted")


def seed_of_log(name):
    """日志文件名 <角色>-<种子>-<模式>-A<进阶>-<策略>.combat.jsonl → 种子（种子只含大写字母与数字，不含 '-'）。"""
    parts = os.path.basename(name).split("-")
    return parts[1] if len(parts) >= 3 else None


def code_version():
    """仓库的提交哈希：有 .git 就问 git，否则读运行包里的 BUNDLE_INFO.json（make_bundle.sh 写的）。"""
    info = {"commit": None, "dirty": None, "source": None}
    if os.path.isdir(os.path.join(REPO, ".git")) or os.path.isfile(os.path.join(REPO, ".git")):
        try:
            info["commit"] = subprocess.run(["git", "-C", REPO, "rev-parse", "HEAD"], capture_output=True, text=True,
                                            check=True).stdout.strip()
            st = subprocess.run(["git", "-C", REPO, "status", "--porcelain", "--untracked-files=no"], capture_output=True,
                                text=True).stdout
            info["dirty"] = bool(st.strip())
            info["source"] = "git"
            return info
        except (OSError, subprocess.CalledProcessError):
            pass
    b = read_json(os.path.join(REPO, "BUNDLE_INFO.json"))
    if b:
        info.update(commit=b.get("commit"), dirty=b.get("dirty"), source="bundle", upstream_commit=b.get("upstream_commit"))
    return info


def _runtime_paths(dll):
    rc = read_json(os.path.splitext(dll)[0] + ".runtimeconfig.json", {}) or {}
    props = rc.get("runtimeOptions", {}).get("configProperties", {})
    out = {}
    for key, env in ASSEMBLY_KEYS.items():
        out[key] = os.environ.get(env) or props.get(key) or ""
    return out


def build_fingerprint(dll=None, lib=None):
    """外壳构建指纹：外壳程序集、Rust 库、游戏 / 模组程序集各自的 sha256（只记文件名），合成一个总指纹。"""
    dll = dll or platform_paths.DLL
    lib = lib or platform_paths.LIB
    files = {}
    for label, p in (("host:" + os.path.basename(dll), dll), ("rust:" + os.path.basename(lib), lib)):
        files[label] = sha256_file(p) if os.path.exists(p) else None
    rp = _runtime_paths(dll)
    for name in FINGERPRINT_GAME_FILES:
        p = os.path.join(rp["Sts2DataDir"], name) if rp["Sts2DataDir"] else ""
        files["game:" + name] = sha256_file(p) if p and os.path.exists(p) else None
    cs = rp["CombatSolverDll"]
    files["mod:CombatSolver.dll"] = sha256_file(cs) if cs and os.path.exists(cs) else None
    h = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return {"fingerprint": h[:16], "files": files, "missing": sorted(k for k, v in files.items() if v is None)}


def machine_info():
    mem_gb = None
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        mem_gb = round(int(line.split()[1]) / 2**20, 1)
                        break
        elif sys.platform == "darwin":
            mem_gb = round(int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout) / 2**30, 1)
    except (OSError, ValueError):
        pass
    cpus = os.cpu_count()
    try:
        cpus_avail = len(os.sched_getaffinity(0))  # 容器 / cgroup 限核时比 cpu_count 准
    except AttributeError:
        cpus_avail = cpus
    return {"platform": sys.platform, "machine": platform.machine(), "system": platform.platform(terse=True),
            "python": platform.python_version(), "cpu_count": cpus, "cpus_available": cpus_avail, "mem_gb": mem_gb,
            "node": hashlib.sha256(platform.node().encode()).hexdigest()[:12], "in_container": os.path.exists("/.dockerenv")}


def catalog_info(path):
    if not path or not os.path.exists(path):
        return None
    c = read_json(path, {}) or {}
    return {"sha256": sha256_file(path, 16), "formatVersion": c.get("formatVersion"), "gameVersion": c.get("gameVersion")}
