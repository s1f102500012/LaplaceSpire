"""事件逐项走查：用调试入口把全部事件的每个选项各走一遍，找会抛错、卡住、或把坏状态留给后面的选项。只找问题，不改外壳。

做法（详见 docs/host/event-sweep.md）：
- 每个事件一个新外壳进程、一局新跑局（角色按事件在目录里的次序轮换 6 个，种子 `EVS-<事件ID>`，进阶 10），
  照常走完第一个房间，`debug_grant_gold`（缺省 300）与场景要求的 `debug_grant_relic`，在地图上取快照 base。
- 对每条路径：恢复 base → `debug_enter_event` → 选首层选项（第二页还是同一事件的多个选项时，每个第二页选项各分一条路径，
  上限 --branch2）→ 事件阶段：事件界面取第一个合法动作，其它界面用简单策略，战斗用 solve_combat（上限 --event-steps 步）
  → 回到地图后「之后」阶段：`debug_enter_room Monster` 强制打一场普通战，再按简单策略自然走进下一个房间并走回地图（上限 --post-steps 步）。
- 结果分类：ok / error_immediate / error_delayed / stuck / event_combat_mismatch / after_anomaly / uncovered。
- 一条路径不正常（抛错、卡住、之后异常）后：在同一进程里 reset 一局固定的探针局（走完第一格 + 强制普通战 + 自然走一格），
  与干净进程里同一探针局的结果比较，判断坏状态是否跨 reset 泄漏；然后换新进程继续。
- 另有几个带前置条件的场景（SCENARIOS，给遗物后再进事件），覆盖已知问题与延迟报错。

python3 -m laplace.checks.event_sweep --out ../target/event-sweep/run1 [--events A,B] [--scenarios-only] [--no-scenarios]
       [--no-leak-check] [--gold 300] [--event-steps 40] [--post-steps 80] [--branch2 6]
       [--replay MACRO.jsonl --until N]   # 照局外轨迹重走到第 N 步（自然路径复现用），再按第一个合法动作走几步

输出：<out>/event-sweep.json（summary + rows + leak_checks + guard），<out>/rows.jsonl（边跑边写）。
"""
import argparse
import json
import os
import re
import time

from ..host_client.client import Shell, ShellError
from ..host_client import guard
from ..policies.simple import SimplePolicy
from .common import done

CHARS = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"]
ASC = 10

# 带前置条件的场景：(名字, 事件, 角色, 种子, 前置调试命令, 只走含这些子串的首层选项（None = 全部）)
SCENARIOS = [
    ("DENSE_VEGETATION+TINY_MAILBOX（休息钩子弹奖励，验延迟报错）", "DENSE_VEGETATION", "IRONCLAD", "EVS-SC-DV",
     [("debug_grant_relic", {"relic": "TINY_MAILBOX"})], ["REST"]),
    ("BATTLEWORN_DUMMY+CHOICES_PARADOX（开战弹选牌）", "BATTLEWORN_DUMMY", "REGENT", "EVS-SC-BD",
     [("debug_grant_relic", {"relic": "CHOICES_PARADOX"})], None),
    ("BATTLEWORN_DUMMY+CHOICES_PARADOX（铁甲战士）", "BATTLEWORN_DUMMY", "IRONCLAD", "EVS-SC-BD2",
     [("debug_grant_relic", {"relic": "CHOICES_PARADOX"})], ["SETTING_1"]),
]

# peek 场景：地图上 peek nodes（试走进每个可走点），再实走一格，最后同进程 reset 跑泄漏探针局。
# 开战时弹选牌（CHOICES_PARADOX 在第 1 回合开始时 FromSimpleGrid）的试走会把战斗回合循环挂在外壳的选牌上丢下不管。
PEEK_SCENARIOS = [
    ("peek nodes 对照（无遗物）", "REGENT", "EVS-PK1", []),
    ("peek nodes + CHOICES_PARADOX（开战弹选牌）", "REGENT", "EVS-PK1", [("debug_grant_relic", {"relic": "CHOICES_PARADOX"})]),
]

PROBE_RUN = ("IRONCLAD", "EVS-LEAK-PROBE")

# 有前置条件的选项（读码：选项在条件不满足时换成 *_LOCKED 或事件直接结束）：走查时先用调试命令满足。
# ("want_card", {...}) 是本脚本的伪命令：反复 debug_offer_rewards 一个卡牌奖励，挑符合条件的牌（按静态目录的类型 / 关键字），最多 tries 次。
POTION = ("debug_offer_rewards", {"rewards": [{"kind": "potion"}]})
PREREQ = {
    "THE_FUTURE_OF_POTIONS": [POTION, POTION],  # IsAllowed：药水 ≥ 2（否则进去就结束）
    "RANWID_THE_ELDER": [POTION, ("debug_grant_relic", {"relic": "ANCHOR"})],  # 药水 ≥ 1、可交易遗物 ≥ 1
    "STONE_OF_ALL_TIME": [POTION],  # LIFT 要药水
    "SELF_HELP_BOOK": [("want_card", {"type": "Power", "tries": 20})],  # READ_ENTIRE_BOOK 要能力牌
    "GRAVE_OF_THE_FORGOTTEN": [("want_card", {"keyword": "Exhaust", "tries": 20})],  # CONFRONT 要带消耗的牌
}
CATALOG = {}


def keys_of(resp):
    return [a["key"] for a in resp.get("legal_actions", [])]


def first_line(msg):
    """异常消息：取异常类型、首行与第一帧。"""
    if not msg:
        return None
    m = re.search(r"([A-Za-z_.]+(?:Exception|Error))(?::\s*([^\n]*))?", msg)
    frame = re.search(r"\n\s*at ([^\n(]+)", msg)
    return {"type": m.group(1) if m else None, "message": (m.group(2) if m and m.group(2) else msg.split("\n")[0])[:300],
            "frame": frame.group(1).strip() if frame else None}


def combat_brief(resp):
    cl = resp.get("combat_log") or {}
    return {"encounter": cl.get("encounter"), "room_type": cl.get("room_type"), "parent_room": cl.get("parent_room"),
            "live_outcome": cl.get("live_outcome"), "kernel_outcome": cl.get("kernel_outcome"),
            "terminal_summary_ok": cl.get("terminal_summary_ok"), "mismatch": cl.get("mismatch"),
            "terminal_diffs": (cl.get("terminal_diffs") or [])[:5], "abort": cl.get("abort"), "divergence": cl.get("divergence"),
            "solver_errors": cl.get("solver_errors")}


class Walker:
    """走一条路径，记下每步，出错时记位置与消息。"""

    def __init__(self, sh):
        self.sh = sh
        self.steps = []
        self.combats = []
        self.error = None
        self.pol = SimplePolicy()

    def call(self, phase, cmd, label, **kw):
        try:
            r = self.sh.call(cmd, **kw)
        except ShellError as e:
            self.error = {"phase": phase, "step": len(self.steps), "action": label, "code": e.code, **(first_line(e.message) or {}),
                          "raw": (e.message or "")[:1200]}
            self.steps.append({"phase": phase, "action": label, "error": e.code})
            return None
        rec = {"phase": phase, "action": label, "screen": r.get("screen"), "n_legal": len(r.get("legal_actions", []))}
        if cmd == "solve_combat":
            cb = combat_brief(r)
            cb["phase"] = phase
            self.combats.append(cb)
            rec["combat"] = cb["encounter"]
        if r.get("aborted"):
            self.error = {"phase": phase, "step": len(self.steps), "action": label, "code": "aborted", **(first_line(str(r["aborted"])) or {}),
                          "raw": str(r["aborted"])[:1200]}
            rec["aborted"] = True
        self.steps.append(rec)
        return r

    def act(self, phase, resp, chooser):
        if resp["screen"] == "combat":
            return self.call(phase, "solve_combat", "combat:solve", preset="auto")
        k = chooser(resp)
        return self.call(phase, "step", k, action=k)


def stuck(resp):
    return resp is not None and not done(resp) and resp["screen"] != "combat" and not resp.get("legal_actions")


def event_chooser(pol):
    def ch(resp):
        if resp["screen"] == "event":
            return keys_of(resp)[0]
        return pol.act(resp)
    return ch


def drive_until_map(w, resp, phase, chooser, max_steps):
    """走到地图（或结束 / 出错 / 卡住 / 超限）。返回 (resp, 状态)。"""
    n = 0
    while True:
        if resp is None:
            return None, "error"
        if done(resp):
            return resp, "game_over" if resp["screen"] == "game_over" else "aborted"
        if resp["screen"] == "map":
            return resp, "map"
        if stuck(resp):
            return resp, "stuck"
        if n >= max_steps:
            return resp, "step_limit"
        resp = w.act(phase, resp, chooser)
        n += 1


def after_phase(w, resp, a):
    """事件结束回到地图后：强制打一场普通战，再自然走一个房间。返回 (resp, 状态, 异常说明列表)。"""
    notes = []
    if not keys_of(resp):
        notes.append("回到地图但没有合法动作")
        return resp, "stuck", notes
    n_combat0 = len(w.combats)
    r = w.call("after", "debug_enter_room", "debug_enter_room:Monster", room_type="Monster")
    if r is None:
        return None, "error", notes
    r, st = drive_until_map(w, r, "after", w.pol.act, a.post_steps)
    if st != "map":
        return r, st, notes
    if len(w.combats) == n_combat0:  # 开战选牌（如 CHOICES_PARADOX）会先出 card_select，所以按「是否解过一场」判断
        notes.append("调试进普通战房没有出现战斗")
    # 自然走一格
    if not keys_of(r):
        notes.append("强制战斗后地图没有合法动作")
        return r, "stuck", notes
    act = next((x for x in r["legal_actions"] if x["key"] == w.pol.act(r)), None)
    pt = act.get("pointType") if act else None
    n_combat1 = len(w.combats)
    r = w.call("after", "step", act["key"], action=act["key"])
    if r is None:
        return None, "error", notes
    r, st = drive_until_map(w, r, "after", w.pol.act, a.post_steps)
    if st == "map" and pt in ("Monster", "Elite", "Boss") and len(w.combats) == n_combat1:
        notes.append(f"自然走进 {pt} 房没有出现战斗")
    return r, st, notes


def classify(row):
    e = row.get("error")
    if e:
        return "error_delayed" if e.get("delayed") else "error_immediate"
    if row.get("status") in ("stuck", "step_limit"):
        return "stuck"
    if any(c.get("phase") == "event" and c.get("terminal_summary_ok") is False for c in row.get("combats", [])):
        return "event_combat_mismatch"
    if row.get("after_notes") or row.get("status") not in ("map", "game_over"):
        return "after_anomaly"
    return "ok"


def setup_run(sh, ch, seed, out, prereq):
    r = sh.call("reset", character=ch, seed=seed, ascension=ASC, include_save=False, log_dir=os.path.join(out, "logs"))
    pol = SimplePolicy()
    n = 0
    while not done(r) and not (r["screen"] == "map" and r["observation"]["map"].get("visited")):
        r = sh.call("solve_combat", preset="auto") if r["screen"] == "combat" else sh.call("step", action=pol.act(r))
        n += 1
        if n > 200:
            raise RuntimeError("第一格走不完")
    for c, kw in prereq:
        if c == "want_card":
            r = want_card(sh, r, pol, kw)
            continue
        r = sh.call(c, **kw)
        # 前置命令可能弹出决策点（遗物的 AfterObtained）：用简单策略走回地图
        while not done(r) and r["screen"] != "map":
            r = sh.call("solve_combat", preset="auto") if r["screen"] == "combat" else sh.call("step", action=pol.act(r))
    return r


def want_card(sh, r, pol, kw):
    def ok(cid):
        c = CATALOG.get(cid) or {}
        return (kw.get("type") is None or c.get("type") == kw["type"]) and (kw.get("keyword") is None or kw["keyword"] in (c.get("keywords") or []))
    for _ in range(kw.get("tries", 10)):
        r = sh.call("debug_offer_rewards", rewards=[{"kind": "card"}])
        got, opened, n = False, False, 0
        while not done(r) and r["screen"] != "map" and n < 20:
            n += 1
            ks = keys_of(r)
            if r["screen"] == "card_reward":
                pick = next((k for k in ks if k.startswith("card_reward:pick:") and ok(k.split(":")[3])), None)
                got = pick is not None
                k = pick or next((k for k in ks if k == "card_reward:alt:Skip"), ks[0])
            elif r["screen"] == "rewards":
                # 卡牌奖励只打开一次：「打开后跳过」会保留奖励按钮，再领会死循环
                k = "reward:proceed" if opened or "reward:proceed" in ks and not any(x.startswith("reward:take:") for x in ks) else \
                    next((x for x in ks if x.startswith("reward:take:")), "reward:proceed")
                opened = opened or k.startswith("reward:take:")
            else:
                k = pol.act(r)
            r = sh.call("step", action=k)
        if got:
            return r
    return r


def probe_run(sh, out):
    """泄漏探针局：reset 固定局 → 走完第一格 → 强制普通战 → 自然走一格。返回 (结果摘要)。"""
    w = Walker(sh)
    t0 = time.time()
    try:
        ch, seed = PROBE_RUN
        r = setup_run(sh, ch, seed, out, [])
        r, st, notes = after_phase(w, r, argparse.Namespace(post_steps=80))
    except (ShellError, RuntimeError) as e:
        return {"status": "error", "error": str(e)[:400], "steps": w.steps}
    res = {"status": st, "notes": notes, "n_combats": len(w.combats), "error": w.error,
           "combat_screens": [c["encounter"] for c in w.combats], "secs": round(time.time() - t0, 1)}
    res["state"] = obs_state(r)
    return res


def obs_state(r):
    """跨进程可比的局面摘要（整份存档指纹里有进程相关的内容，不同进程同一局也不同，不能拿来比）。"""
    if r is None or done(r):
        return None
    o = r["observation"]
    p = o.get("player", {})
    rid = lambda x: x if isinstance(x, str) else x.get("id")
    return {"screen": r["screen"], "floor": o.get("run", {}).get("floor"), "hp": p.get("hp"), "maxHp": p.get("maxHp"), "gold": p.get("gold"),
            "deck": [f"{c.get('id')}+{c.get('upgrades', 0)}" for c in p.get("deck", [])], "relics": [rid(x) for x in p.get("relics", [])],
            "potions": [rid(x) if x else None for x in p.get("potions", [])], "rng": o.get("rng"), "visited": o.get("map", {}).get("visited")}


class Pool:
    def __init__(self, out, shell_kw=None):
        self.out = out
        self.sh = None
        self.n = 0
        self.kw = shell_kw or {}

    def fresh(self):
        self.close()
        self.n += 1
        self.sh = Shell(os.path.join(self.out, "shell.stderr.log"), logs_dir=os.path.join(self.out, "gamelogs"), **self.kw)
        return self.sh

    def close(self):
        if self.sh is not None:
            try:
                self.sh.close()
            except Exception:
                pass
            self.sh = None


def run_path(sh, ev, prefix, a):
    """恢复 base → 进事件 → 照 prefix 选（首层、第二页）→ 走完。返回 (row, 第二页选项键或 None)。"""
    w = Walker(sh)
    row = {"event": ev, "path": prefix}
    r = w.call("setup", "restore", "restore:base", slot="base")
    if r is not None:
        r = w.call("setup", "debug_enter_event", f"debug_enter_event:{ev}", event=ev)
    page2 = None
    chosen_at = None
    if r is not None:
        for depth, k in enumerate(prefix):
            if r["screen"] != "event" or k not in keys_of(r):
                row["prefix_missing"] = {"depth": depth, "key": k, "screen": r["screen"], "legal": keys_of(r)}
                break
            r = w.call("event", "step", k, action=k)
            chosen_at = len(w.steps) - 1
            if r is None:
                break
            if depth == 0 and r["screen"] == "event" and r["observation"]["screen"].get("event") == ev:
                opts = [x for x in r["legal_actions"] if x["kind"] == "event"]
                if len(opts) > 1 and not all(x.get("proceed") for x in opts):
                    page2 = [x["key"] for x in opts]
                    row["page2"] = page2
                    row["page2_locked"] = [o["textKey"] for o in r["observation"]["screen"].get("options", []) if o.get("locked")]
    status = None
    if r is not None and "prefix_missing" not in row:
        r, status = drive_until_map(w, r, "event", event_chooser(w.pol), a.event_steps)
        if status == "map" and w.error is None:
            r, status, notes = after_phase(w, r, a)
            row["after_notes"] = notes
    row["status"] = status or ("error" if w.error else "prefix_missing")
    row["steps"] = w.steps
    row["combats"] = w.combats
    if w.error:
        e = dict(w.error)
        if chosen_at is not None:
            e["steps_after_choice"] = e["step"] - chosen_at
            e["delayed"] = e["step"] > chosen_at
        row["error"] = e
    if r is not None and not done(r):
        p = r["observation"].get("player", {})
        row["end"] = {"screen": r["screen"], "hp": p.get("hp"), "maxHp": p.get("maxHp"), "gold": p.get("gold"),
                      "floor": r["observation"].get("run", {}).get("floor")}
    try:
        row["game_error_lines"] = sh.call("stats").get("gameErrorLines")
    except Exception:
        pass
    row["result"] = classify(row) if "prefix_missing" not in row else "uncovered"
    return row, page2


def sweep_event(pool, ev, ch, seed, prereq, only, a, out, emit, leak_checks, baseline, scenario=None):
    """一个事件（或场景）：新进程、开局、取 base，逐路径走。"""
    sh = pool.fresh()
    meta = {"event": ev, "character": ch, "seed": seed, "prereq": prereq, "scenario": scenario}
    try:
        r = setup_run(sh, ch, seed, out, [("debug_grant_gold", {"amount": a.gold})] + prereq)
        sh.call("snapshot", slot="base")
        r = sh.call("debug_enter_event", event=ev)
    except (ShellError, RuntimeError) as e:
        row = {**meta, "path": [], "result": "error_immediate", "status": "error",
               "error": {"phase": "entry", "code": getattr(e, "code", "runtime"), **(first_line(getattr(e, "message", str(e))) or {}),
                         "raw": str(e)[:1200]}}
        emit(row)
        return
    entry = {"screen": r["screen"], "legal": keys_of(r), "options": r["observation"]["screen"].get("options")}
    if r.get("aborted"):
        emit({**meta, "path": [], "result": "error_immediate", "status": "aborted", "entry": entry,
              "error": {"phase": "entry", "code": "aborted", **(first_line(str(r["aborted"])) or {}), "raw": str(r["aborted"])[:1200]}})
        return
    if r["screen"] == "event":
        top = [x["key"] for x in r["legal_actions"] if x["kind"] == "event"]
        legal_tk = {k.split(":", 2)[2] for k in top}
        for o in entry["options"] or []:
            if o["textKey"] not in legal_tk:
                emit({**meta, "path": [o["textKey"]], "result": "uncovered",
                      "uncovered_reason": "locked" if o.get("locked") else "unsupported_by_shell", "entry": entry})
    else:
        top = [None]  # 进去就不是事件界面（假商人、Crystal Sphere 等）：走一条「按第一个合法动作」的路径
    if only:
        top = [k for k in top if k and any(s in k for s in only)]
    queue = [[k] if k else [] for k in top]
    seen2 = 0
    while queue:
        prefix = queue.pop(0)
        row, page2 = run_path(sh, ev, prefix, a)
        row.update(meta)
        row["entry_screen"] = entry["screen"]
        if page2 and len(prefix) == 1:
            # 第一条路径已经按第一个合法动作走了第二页；其余第二页选项各分一条
            row["path"] = prefix + ["(first)"]
            for k2 in page2[1:]:
                if seen2 < a.branch2 * max(1, len(top)):
                    queue.append(prefix + [k2])
                    seen2 += 1
                else:
                    row.setdefault("page2_skipped", []).append(k2)
        emit(row)
        if row["result"] in ("error_immediate", "error_delayed", "stuck", "after_anomaly"):
            if leak_checks is not None:
                lc = probe_run(sh, out)
                lc["after"] = {"event": ev, "path": row["path"], "result": row["result"], "scenario": scenario}
                lc["leaked"] = leak_verdict(lc, baseline)
                leak_checks.append(lc)
                print(json.dumps({"leak_check": lc["after"], "leaked": lc["leaked"], "status": lc["status"], "notes": lc.get("notes")},
                                 ensure_ascii=False), flush=True)
            if queue:
                sh = pool.fresh()
                setup_run(sh, ch, seed, out, [("debug_grant_gold", {"amount": a.gold})] + prereq)
                sh.call("snapshot", slot="base")


def peek_scenario(pool, name, ch, seed, prereq, out, emit, leak_checks, baseline):
    sh = pool.fresh()
    row = {"event": "(peek nodes)", "scenario": name, "character": ch, "seed": seed, "prereq": prereq, "path": ["peek:nodes"]}
    w = Walker(sh)
    notes = []
    try:
        r = setup_run(sh, ch, seed, out, prereq)
        travel = {f"{a['col']},{a['row']}": a.get("pointType") for a in r["legal_actions"]}
        pk = sh.call("peek", queries=[{"kind": "nodes"}])
        nodes = pk["results"][0]["nodes"]
        row["peek_nodes"] = [{k: n.get(k) for k in ("coord", "screen", "room", "roomType", "encounter")} for n in nodes]
        row["peek_restored_identical"] = pk.get("restoredIdentical")
        for n in nodes:
            pt = travel.get(n.get("coord"))
            if pt in ("Monster", "Elite") and n.get("room") != "CombatRoom":
                notes.append(f"peek 试走 {n.get('coord')}（{pt}）得到 {n.get('room')}，没有进战斗房")
        k = w.pol.act(r)
        pt = travel.get(k.split(":", 1)[1])
        n0 = len(w.combats)
        r = w.call("after", "step", k, action=k)
        r, st = drive_until_map(w, r, "after", w.pol.act, 80) if r is not None else (None, "error")
        if st == "map" and pt in ("Monster", "Elite", "Boss") and len(w.combats) == n0:
            notes.append(f"peek 之后实走进 {pt} 房没有出现战斗")
        row["status"] = st
    except (ShellError, RuntimeError) as e:
        row["status"] = "error"
        row["error"] = {"phase": "setup", "code": getattr(e, "code", "runtime"), **(first_line(getattr(e, "message", str(e))) or {}), "raw": str(e)[:1200]}
    row["steps"], row["combats"], row["after_notes"] = w.steps, w.combats, notes
    if w.error:
        row["error"] = w.error
    row["result"] = classify(row)
    emit(row)
    if leak_checks is not None and row["result"] != "ok":
        lc = probe_run(sh, out)
        lc["after"] = {"event": row["event"], "path": row["path"], "result": row["result"], "scenario": name}
        lc["leaked"] = leak_verdict(lc, baseline)
        leak_checks.append(lc)
        print(json.dumps({"leak_check": lc["after"], "leaked": lc["leaked"], "status": lc["status"], "notes": lc.get("notes")},
                         ensure_ascii=False), flush=True)


def leak_verdict(lc, baseline):
    if baseline is None:
        return None
    if lc["status"] != baseline["status"] or lc.get("notes") != baseline.get("notes") or lc.get("error"):
        return True
    if lc.get("combat_screens") != baseline.get("combat_screens"):
        return True
    ref = (baseline.get("reuse") or baseline).get("state")
    if lc.get("state") != ref:
        lc["state_diff"] = {k: [ref.get(k) if ref else None, (lc.get("state") or {}).get(k)] for k in set(ref or {}) | set(lc.get("state") or {})
                            if (ref or {}).get(k) != (lc.get("state") or {}).get(k)}
        return True
    return False


def replay(pool, a, out):
    """照局外轨迹重走到第 N 步（自然路径复现），之后按第一个合法动作再走几步，逐步打印。"""
    sh = pool.fresh()
    lines = [json.loads(x) for x in open(a.replay)]
    start = lines[0]
    rq = start["reset"]
    r = sh.call("reset", character=rq["character"], seed=rq["seed"], ascension=rq.get("ascension", ASC),
                game_mode=rq.get("game_mode", "Standard"), include_save=False, log_dir=os.path.join(out, "logs"))
    steps = [x for x in lines if x.get("kind") == "step"]
    combats = {}
    cpath = a.replay.replace(".macro.jsonl", ".combat.jsonl")
    if os.path.exists(cpath):
        for x in map(json.loads, open(cpath)):
            combats[x["combat_id"]] = x
    rows = []
    w = Walker(sh)
    for s in steps[:a.until + 1]:
        if s["action"] == "combat:solve":
            cl = combats.get(s.get("combat_log_id"), {})
            kw = {"preset": cl.get("preset", "auto")}
            r = w.call("replay", "solve_combat", "combat:solve", **kw)
        else:
            if s["action"] not in keys_of(r):
                rows.append({"step": s["step"], "diverged": s["action"], "legal": keys_of(r)})
                break
            r = w.call("replay", "step", s["action"], action=s["action"])
        rows.append({"step": s["step"], "action": s["action"], "screen": r and r["screen"], "aborted": r and r.get("aborted") and True})
        if r is None or done(r):
            break
    peek = None
    if r is not None and r["screen"] == "event" and a.peek:
        try:
            peek = sh.call("peek", queries=[{"kind": "event_options"}])["results"]
        except ShellError as e:
            peek = f"{e.code}: {e.message}"
    for i in range(a.extra):
        if r is None or done(r) or stuck(r):
            break
        r = w.act("extra", r, event_chooser(w.pol))
        rows.append({"extra": i, "action": w.steps[-1]["action"], "screen": r and r["screen"], "aborted": r and r.get("aborted") and True})
    res = {"replay": os.path.basename(a.replay), "until": a.until, "rows": rows, "error": w.error, "combats": w.combats, "peek": peek}
    json.dump(res, open(os.path.join(out, "replay.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps({k: res[k] for k in ("error",)}, ensure_ascii=False)[:2000])
    print(json.dumps(rows[-6:], ensure_ascii=False))
    if peek is not None:
        print("peek:", json.dumps(peek, ensure_ascii=False)[:3000])


def load_events(pool, out, path):
    if path:
        return load_catalog_file(path)
    sh = pool.fresh()
    p = os.path.join(out, "catalog.json")
    sh.call("catalog", out=p)
    return load_catalog_file(p)


def load_catalog_file(p):
    c = json.load(open(p))
    CATALOG.update({x["id"]: x for x in c["cards"]})
    return [e["id"] for e in c["events"]]


def summarize(rows, leak_checks):
    by = {}
    for r in rows:
        by[r["result"]] = by.get(r["result"], 0) + 1
    sweep = [r for r in rows if not r.get("scenario")]
    return {"events": len({r["event"] for r in sweep}), "paths": len(sweep),
            "top_options": len({(r["event"], (r.get("path") or [None])[0]) for r in sweep}),
            "results": by,
            "results_sweep": {k: sum(1 for r in sweep if r["result"] == k) for k in sorted({r["result"] for r in sweep})},
            "problems": [{"event": r["event"], "path": r.get("path"), "scenario": r.get("scenario"), "result": r["result"],
                          "error": {k: (r.get("error") or {}).get(k) for k in ("phase", "code", "type", "message", "frame", "steps_after_choice")}
                          if r.get("error") else None, "notes": r.get("after_notes"), "status": r.get("status")}
                         for r in rows if r["result"] not in ("ok", "uncovered")],
            "leak_checks": [{"after": x["after"], "leaked": x["leaked"], "status": x["status"]} for x in leak_checks]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--events", default=None, help="逗号分隔，只走这些事件")
    ap.add_argument("--catalog", default=None, help="现成的静态目录 JSON（缺省用 catalog 命令导出）")
    ap.add_argument("--gold", type=int, default=300)
    ap.add_argument("--event-steps", type=int, default=40)
    ap.add_argument("--post-steps", type=int, default=80)
    ap.add_argument("--branch2", type=int, default=6, help="每个首层选项平均最多分几条第二页路径")
    ap.add_argument("--no-scenarios", action="store_true")
    ap.add_argument("--scenarios-only", action="store_true")
    ap.add_argument("--no-leak-check", action="store_true")
    ap.add_argument("--replay", default=None)
    ap.add_argument("--until", type=int, default=0)
    ap.add_argument("--extra", type=int, default=4)
    ap.add_argument("--dll", default=None, help="换一个外壳构建（A/B 用：如旧提交的 OfflineSearchHarness.dll）")
    ap.add_argument("--repo", default=None, help="与 --dll 配套的仓库根（外壳读 tools/policy-lab/policies）")
    ap.add_argument("--peek", action="store_true", help="--replay 停在事件界面时先做一次 peek event_options")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    if os.path.exists(os.path.join(out, "event-sweep.json")) or os.path.exists(os.path.join(out, "replay.json")):
        raise SystemExit(f"{out} 已有结果，换一个目录（不覆盖已有结果）")
    os.makedirs(out, exist_ok=True)
    kw = {k: v for k, v in (("dll", a.dll), ("repo", a.repo)) if v}
    pool = Pool(out, kw)
    rows, leak_checks = [], ([] if not a.no_leak_check else None)
    jl = open(os.path.join(out, "rows.jsonl"), "a")

    def emit(row):
        rows.append(row)
        jl.write(json.dumps(row, ensure_ascii=False) + "\n")
        jl.flush()
        e = row.get("error") or {}
        print(json.dumps({"event": row["event"], "path": row.get("path"), "result": row["result"], "status": row.get("status"),
                          "err": (e.get("type"), e.get("message"), e.get("steps_after_choice")) if e else None,
                          "notes": row.get("after_notes"), "why": row.get("uncovered_reason")}, ensure_ascii=False), flush=True)

    t0 = time.time()
    with guard.Guard("event_sweep") as g:
        try:
            if a.replay:
                replay(pool, a, out)
                return 0
            baseline = None
            if leak_checks is not None:
                bsh = pool.fresh()
                baseline = probe_run(bsh, out)
                # 同一干净进程里再跑一次：探针局在「进程里已经跑过一局」之后的样子（泄漏判断与它比，排除进程级计数的影响）
                baseline["reuse"] = probe_run(bsh, out)
                print(json.dumps({"baseline_probe": {k: baseline.get(k) for k in ("status", "notes", "n_combats", "combat_screens")},
                                  "reuse_same_state": baseline["reuse"].get("state") == baseline.get("state")},
                                 ensure_ascii=False), flush=True)
            events = load_events(pool, out, a.catalog)
            order = list(events)
            if a.events:
                want = a.events.split(",")
                order = [e for e in events if e in want]
            if not a.scenarios_only:
                for e in order:
                    i = events.index(e)
                    sweep_event(pool, e, CHARS[i % len(CHARS)], f"EVS-{e}", PREREQ.get(e, []), None, a, out, emit, leak_checks, baseline)
            if not a.no_scenarios:
                for name, e, ch, seed, prereq, only in SCENARIOS:
                    if a.events and e not in a.events.split(","):
                        continue
                    sweep_event(pool, e, ch, seed, prereq, only, a, out, emit, leak_checks, baseline, scenario=name)
                if not a.events:
                    for name, ch, seed, prereq in PEEK_SCENARIOS:
                        peek_scenario(pool, name, ch, seed, prereq, out, emit, leak_checks, baseline)
        finally:
            pool.close()
            jl.close()
    summ = summarize(rows, leak_checks or [])
    summ.update({"guard_ok": g.ok, "processes": pool.n, "secs": round(time.time() - t0),
                 "params": {"gold": a.gold, "event_steps": a.event_steps, "post_steps": a.post_steps, "branch2": a.branch2, "ascension": ASC}})
    json.dump({"summary": summ, "rows": rows, "leak_checks": leak_checks, "baseline_probe": baseline if leak_checks is not None else None,
               "guard": g.report}, open(os.path.join(out, "event-sweep.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps({k: summ[k] for k in ("events", "paths", "top_options", "results", "guard_ok", "processes", "secs")}, ensure_ascii=False))
    return 0 if g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
