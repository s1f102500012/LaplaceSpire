"""假外壳（runner 健壮性单元测试用）：逐行读 JSON 命令、回逐行 JSON。
reset 的种子决定行为：DIE → 往标准错误写一行后以退出码 3 退出；KILL → 用 SIGKILL 杀死自己；
DIESOLVE → reset 正常回战斗界面，solve_combat 时退出码 5；HANG → reset 回战斗界面，solve_combat 永远不返回（空转）；
BUDGET → reset 回战斗界面，solve_combat 把收到的 combat_budget_ms 原样放进战斗日志后回 game_over；其它种子 → 直接回 game_over（通关）。"""
import json
import os
import signal
import sys
import time


def out(o):
    sys.stdout.write(json.dumps(o) + "\n")
    sys.stdout.flush()


mode = None
out({"event": "ready", "bootMs": 1})
for line in sys.stdin:
    req = json.loads(line)
    rid, cmd = req.get("id"), req.get("cmd")
    if cmd == "quit":
        out({"id": rid, "ok": True})
        sys.exit(0)
    if cmd == "stats":
        out({"id": rid, "ok": True, "rssMB": 42})
        continue
    if cmd == "reset":
        seed = req.get("seed")
        if seed == "DIE":
            sys.stderr.write("[write-guard] 拦截 SaveManager.SaveProgressFile\n[fake] boom\n")
            sys.stderr.flush()
            os._exit(3)
        if seed == "KILL":
            os.kill(os.getpid(), signal.SIGKILL)
        if seed in ("DIESOLVE", "HANG", "BUDGET"):
            mode = seed
            out({"id": rid, "ok": True, "screen": "combat", "observation": {"run": {"act": 3, "floor": 48}}})
            continue
        out({"id": rid, "ok": True, "screen": "game_over",
             "observation": {"run": {"act": 3, "floor": 49}, "end": {"victory": True}}})
        continue
    if cmd == "solve_combat":
        if mode == "HANG":
            while True:
                time.sleep(1)
        if mode == "BUDGET":
            out({"id": rid, "ok": True, "screen": "game_over", "combat_log": {"encounter": "X", "budget": req.get("combat_budget_ms"),
                                                                       **({"over_budget": {"at_seg": 1}} if req.get("combat_budget_ms") else {})},
                 "observation": {"run": {"act": 3, "floor": 48}, "end": {"victory": False}}})
            continue
        os._exit(5)
    out({"id": rid, "ok": False, "error": {"code": "unknown_cmd", "message": cmd}})
