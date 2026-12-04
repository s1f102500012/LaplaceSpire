"""整局外壳的协议客户端：起外壳进程（serve），发逐行 JSON 命令、收逐行 JSON 响应。

外壳进程的标准错误写到 stderr_path（不读进内存）。必须在 guard.Guard 的保护范围里使用（拉起前查游戏进程、前后比对存档目录）。
"""
import json
import os
import subprocess
import threading

from . import guard

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
from .platform_paths import DLL, LIB  # 按平台选 .dylib / .so，环境变量 LAPLACE_HOST_DLL / LAPLACE_RUST_LIB 可覆盖


class ShellError(Exception):
    def __init__(self, code, message, resp=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.resp = resp


class ShellDied(RuntimeError):
    """外壳进程没了（读到 EOF、写入时管道断开、进程已退出）。rc 是退出码（被信号杀掉时为负的信号号），
    stderr_tail 是外壳标准错误日志末尾几行（去掉刷屏的 [write-guard] 行）。是 RuntimeError 的子类，旧的捕获写法照样接得住。"""

    def __init__(self, rc, stderr_tail, where=""):
        super().__init__(f"外壳进程退出了（rc={rc}{'，' + where if where else ''}）")
        self.rc = rc
        self.stderr_tail = stderr_tail


def stderr_tail(path, n=12, skip=("[write-guard]",), width=300):
    """读标准错误日志末尾 n 行（只读最后 64KB），跳过刷屏的行，每行截到 width 字。读不到返回空列表。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    keep = [x for x in lines if x.strip() and not any(x.startswith(k) for k in skip)]
    return [x if len(x) <= width else x[:width] + "…" for x in keep[-n:]]


class Shell:
    def __init__(self, stderr_path, logs_dir=None, dll=DLL, lib=LIB, repo=REPO, cmd=None):
        """cmd：测试用，给了就用它代替 dotnet 外壳命令（如一个假外壳脚本）。"""
        if guard.game_running():
            raise RuntimeError("游戏本体 Slay the Spire 2 正在运行，不启动宿主")
        os.makedirs(os.path.dirname(os.path.abspath(stderr_path)), exist_ok=True)
        self.stderr_path = stderr_path
        self._err = open(stderr_path, "ab")
        args = list(cmd) if cmd else ["dotnet", dll, "serve", "--lib", lib, "--repo", repo]
        if logs_dir and not cmd:
            args += ["--logs", logs_dir]
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err,
                                     cwd=os.path.dirname(os.path.abspath(stderr_path)))
        self._id = 0
        # 单次请求的墙钟上限（秒）：给了就在每次 call 期间挂一个计时器，超时直接杀掉外壳进程（读响应随即 EOF，报 ShellDied）。
        # 防外壳在一次请求里空转不返回、客户端永远阻塞在 readline（PPO 试点第 22 轮一局卡约 48 分钟）。None = 不限。
        self.call_timeout_s = None
        self._timed_out = None
        # 调试用：环境变量 LAPLACE_SHELL_TRACE 给了目录时，把发出的每条请求原样记到 <目录>/<进程号>.trace.jsonl（复现外壳问题用）
        tdir = os.environ.get("LAPLACE_SHELL_TRACE")
        self._trace = open(os.path.join(tdir, f"{self.proc.pid}.trace.jsonl"), "w") if tdir else None
        self.last_req_bytes = 0     # 最近一次请求 / 响应的字节数（量往返数据量用）
        self.last_resp_bytes = 0
        ready = self._read()
        if ready.get("event") != "ready":
            raise RuntimeError(f"外壳没有就绪：{ready}")
        self.boot_ms = ready.get("bootMs")

    def alive(self):
        return self.proc.poll() is None

    def _died(self, where):
        if self._timed_out:
            where = f"{self._timed_out}；{where}"
        try:
            rc = self.proc.wait(timeout=10)  # EOF 之后进程可能还没被回收，等一下拿到真实退出码
        except subprocess.TimeoutExpired:
            rc = None
        try:
            self._err.flush()
        except (OSError, ValueError):
            pass
        return ShellDied(rc, stderr_tail(self.stderr_path), where)

    def _read(self):
        line = self.proc.stdout.readline()
        self.last_resp_bytes = len(line)
        if not line:
            raise self._died("读响应时 EOF")
        return json.loads(line)

    def _write(self, data):
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (BrokenPipeError, ConnectionResetError, ValueError) as e:
            raise self._died(f"写请求时 {type(e).__name__}") from e

    def raw(self, line):
        """发一行原样文本（协议健壮性自检用）。"""
        self._write(line.encode() + b"\n")
        return self._read()

    def call(self, cmd, check=True, **kw):
        self._id += 1
        req = {"id": self._id, "cmd": cmd, **kw}
        data = (json.dumps(req, ensure_ascii=False) + "\n").encode()
        self.last_req_bytes = len(data)
        if self._trace:
            self._trace.write(data.decode())
            self._trace.flush()
        timer = None
        if self.call_timeout_s:
            timer = threading.Timer(self.call_timeout_s, self._kill_on_timeout, args=(cmd, self.call_timeout_s))
            timer.daemon = True
            timer.start()
        try:
            self._write(data)
            resp = self._read()
        finally:
            if timer is not None:
                timer.cancel()
        if resp.get("id") != self._id:
            raise RuntimeError(f"响应编号不对：{resp.get('id')} != {self._id}")
        if check and not resp.get("ok"):
            e = resp.get("error", {})
            raise ShellError(e.get("code"), e.get("message"), resp)
        return resp

    def _kill_on_timeout(self, cmd, limit):
        if self.proc.poll() is None:
            self._timed_out = f"请求 {cmd} 超过 {limit:g}s 没有返回，已杀掉外壳"
            try:
                self.proc.kill()
            except OSError:
                pass

    def close(self):
        try:
            if self.proc.poll() is None:
                self.call("quit", check=False)
                self.proc.wait(timeout=30)
        except Exception:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except Exception:
                pass
        for f in (self.proc.stdin, self.proc.stdout, self._err, self._trace):
            try:
                if f:
                    f.close()
            except Exception:
                pass
        return self.proc.returncode

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
