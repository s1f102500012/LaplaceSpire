"""协议健壮性自检：非法命令、坏 JSON、缺字段、非法动作、不在合法时点的快照、没有的槽位、预留命令等都返回结构化错误，进程不崩。

python3 -m laplace.checks.protocol_robustness --out DIR
"""
import argparse
import json
import os

from ..host_client.client import Shell
from ..host_client import guard


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    rows = []

    def expect(name, resp, code):
        ok = (resp.get("ok") is False and resp.get("error", {}).get("code") == code) if code else resp.get("ok") is True
        rows.append({"case": name, "ok": ok, "expect": code, "got": resp.get("error", {}).get("code") if not resp.get("ok") else "ok"})
        print(json.dumps(rows[-1], ensure_ascii=False), flush=True)

    with guard.Guard("protocol_robustness") as g:
        with Shell(os.path.join(out, "shell.stderr.log")) as sh:
            expect("坏 JSON", sh.raw("{not json"), "bad_json")
            expect("不是对象", sh.raw("[1,2]"), "bad_request")
            expect("缺 cmd", sh.raw('{"id":1}'), "bad_request")
            expect("不认识的命令", sh.call("fly", check=False), "unknown_command")
            expect("reset 前 step", sh.call("step", action="map:0,0", check=False), "no_run")
            expect("reset 前 observe", sh.call("observe", check=False), "no_run")
            expect("reset 缺 seed", sh.call("reset", character="IRONCLAD", check=False), "bad_request")
            expect("没有的角色", sh.call("reset", character="NOBODY", seed="X", check=False), "bad_request")
            expect("恐惧模式非 10 级", sh.call("reset", character="IRONCLAD", seed="X", game_mode="Dread", ascension=5, check=False), "bad_request")
            expect("不支持的模式", sh.call("reset", character="IRONCLAD", seed="X", game_mode="Blitz", check=False), "bad_request")
            r = sh.call("reset", character="IRONCLAD", seed="PROTO1", ascension=10, include_save=False, check=False)
            expect("正常 reset", r, None)
            screen = r.get("screen")
            expect(f"在 {screen} 取快照", sh.call("snapshot", slot="x", check=False), "illegal_snapshot_point" if screen != "map" else None)
            expect("非法动作", sh.call("step", action="map:99,99", check=False), "illegal_action")
            expect("step 缺 action", sh.call("step", check=False), "bad_request")
            expect("没有的槽位", sh.call("restore", slot="nope", check=False), "no_such_slot")
            expect("drop 没有的槽位", sh.call("drop", slot="nope", check=False), "no_such_slot")
            expect("预留命令", sh.call("resolve_combat_skip", check=False), "not_implemented")
            expect("非战斗界面 solve_combat", sh.call("solve_combat", check=False), "wrong_screen")
            expect("peek 不认识的种类", sh.call("peek", queries=[{"kind": "nope"}], check=False), "peek_unsupported" if screen not in ("map", "event") else "bad_request")
            expect("peek 缺 queries", sh.call("peek", check=False), "bad_request")
            # 走到地图，快照合法；再走进一个房间，快照不合法
            for _ in range(50):
                r = sh.call("legal_actions")
                if r["screen"] == "map":
                    break
                sh.call("step", action=r["legal_actions"][-1]["key"])
            expect("地图界面快照", sh.call("snapshot", slot="m", check=False), None)
            k = sh.call("legal_actions")["legal_actions"][0]["key"]
            r = sh.call("step", action=k)
            expect(f"进房后（{r['screen']}）快照", sh.call("snapshot", slot="y", check=False), "illegal_snapshot_point")
            if r["screen"] == "combat":
                expect("战斗界面 step", sh.call("step", action="x", check=False), "pending_combat")
            expect("恢复地图快照", sh.call("restore", slot="m", check=False), None)
            expect("坏快照数据", sh.call("restore", data={"formatVersion": 9}, check=False), "bad_request")
            expect("仍然活着", sh.call("stats", check=False), None)
            rc_alive = sh.proc.poll() is None
    ok = all(r["ok"] for r in rows) and rc_alive
    summ = {"cases": len(rows), "passed": sum(r["ok"] for r in rows), "process_alive": rc_alive, "guard_ok": g.ok}
    json.dump({"summary": summ, "rows": rows, "guard": g.report}, open(os.path.join(out, "protocol-robustness.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False))
    return 0 if ok and g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
