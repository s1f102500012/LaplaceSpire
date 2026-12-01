"""整局外壳的协议客户端：起外壳进程（serve），发逐行 JSON 命令、收逐行 JSON 响应。

外壳进程的标准错误写到 stderr_path（不读进内存）。必须在 guard.Guard 的保护范围里使用（拉起前查游戏进程、前后比对存档目录）。
"""
import json
import os
import subprocess

from . import guard

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
DLL = os.path.join(REPO, "target/laplace-host/build/bin/Release/net9.0/OfflineSearchHarness.dll")
LIB = os.path.join(REPO, "target/release/libsts2_combat_rs.dylib")


class ShellError(Exception):
    def __init__(self, code, message, resp=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.resp = resp


class Shell:
    def __init__(self, stderr_path, logs_dir=None, dll=DLL, lib=LIB, repo=REPO):
        if guard.game_running():
            raise RuntimeError("游戏本体 Slay the Spire 2 正在运行，不启动宿主")
        os.makedirs(os.path.dirname(os.path.abspath(stderr_path)), exist_ok=True)
        self._err = open(stderr_path, "ab")
        args = ["dotnet", dll, "serve", "--lib", lib, "--repo", repo]
        if logs_dir:
            args += ["--logs", logs_dir]
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err,
                                     cwd=os.path.dirname(os.path.abspath(stderr_path)))
        self._id = 0
        # 调试用：环境变量 LAPLACE_SHELL_TRACE 给了目录时，把发出的每条请求原样记到 <目录>/<进程号>.trace.jsonl（复现外壳问题用）
        tdir = os.environ.get("LAPLACE_SHELL_TRACE")
        self._trace = open(os.path.join(tdir, f"{self.proc.pid}.trace.jsonl"), "w") if tdir else None
        self.last_req_bytes = 0     # 最近一次请求 / 响应的字节数（量往返数据量用）
        self.last_resp_bytes = 0
        ready = self._read()
        if ready.get("event") != "ready":
            raise RuntimeError(f"外壳没有就绪：{ready}")
        self.boot_ms = ready.get("bootMs")

    def _read(self):
        line = self.proc.stdout.readline()
        self.last_resp_bytes = len(line)
        if not line:
            raise RuntimeError(f"外壳进程退出了（rc={self.proc.poll()}）")
        return json.loads(line)

    def raw(self, line):
        """发一行原样文本（协议健壮性自检用）。"""
        self.proc.stdin.write(line.encode() + b"\n")
        self.proc.stdin.flush()
        return self._read()

    def call(self, cmd, check=True, **kw):
        self._id += 1
        req = {"id": self._id, "cmd": cmd, **kw}
        data = (json.dumps(req, ensure_ascii=False) + "\n").encode()
        self.last_req_bytes = len(data)
        if self._trace:
            self._trace.write(data.decode())
            self._trace.flush()
        self.proc.stdin.write(data)
        self.proc.stdin.flush()
        resp = self._read()
        if resp.get("id") != self._id:
            raise RuntimeError(f"响应编号不对：{resp.get('id')} != {self._id}")
        if check and not resp.get("ok"):
            e = resp.get("error", {})
            raise ShellError(e.get("code"), e.get("message"), resp)
        return resp

    def close(self):
        try:
            if self.proc.poll() is None:
                self.call("quit", check=False)
                self.proc.wait(timeout=30)
        except Exception:
            self.proc.kill()
        self._err.close()
        return self.proc.returncode

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
