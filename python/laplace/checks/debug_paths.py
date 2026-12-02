"""小样没走到的路径各走一次（用外壳的调试命令 debug_* 把局面直接送进这些界面）：

- AMALGAMATOR 事件（合成两张打击：逐张多选 2 张）
- 假商人 FAKE_MERCHANT（先给金币，买一件再离开）
- 三选一卡包（给遗物 SCROLL_BOXES）
- 关联奖励组（自定义奖励组里放一个 LinkedRewardSet，领其中一项后其余关闭）
- 卡牌奖励重抽（给遗物 DRIFTWOOD，再发一个卡牌奖励：REROLL）
- 逐张多选的选牌界面（给遗物 EMPTY_CAGE：删 2 张；ASTROLABE：变 3 张）

每个场景：在地图界面取快照 S0 与指纹 F0 → 发调试命令、按脚本走到回到地图（每步记界面、全部合法动作键、所选键）
→ 指纹 F1、快照 S1 → 恢复 S0（指纹应等于 F0）→ 重发同样的调试命令、照记下的键重走（指纹应等于 F1）→ 恢复 S1（应等于 F1）。
另按场景检查合法动作枚举（如多选在选够之前没有 confirm、重抽之后 REROLL 消失、关联组领一项后其余子项消失）。

python3 -m laplace.checks.debug_paths --out DIR [--run IRONCLAD:DBG1]
"""
import argparse
import json
import os

from ..host_client.client import Shell, ShellError
from ..host_client import guard
from ..policies.simple import SimplePolicy
from .common import fp, done


def keys_of(resp):
    return [a["key"] for a in resp.get("legal_actions", [])]


def first(keys, *prefixes):
    for p in prefixes:
        for k in keys:
            if k.startswith(p):
                return k
    return None


class Script:
    """按场景挑动作；没有特别规则的界面交给简单策略。"""

    def __init__(self, rules):
        self.rules = rules
        self.pol = SimplePolicy()
        self.state = {}

    def __call__(self, resp):
        ks = keys_of(resp)
        rule = self.rules.get(resp["screen"])
        k = rule(resp, ks, self.state) if rule else None
        return k or self.pol.act(resp)


def drive(sh, resp, chooser, keys=None, max_steps=80):
    """走到回到地图（或整局结束）。返回 (响应, 记录)。keys 给了就照它走。"""
    rec = []
    i = 0
    while not done(resp) and resp["screen"] != "map" and i < max_steps:
        ks = keys_of(resp)
        if resp["screen"] == "combat":
            k = "combat:solve"
            r = sh.call("solve_combat", preset="auto")
        else:
            k = keys[i] if keys else chooser(resp)
            r = sh.call("step", action=k)
        rec.append({"screen": resp["screen"], "legal": ks, "key": k, "info": screen_info(resp)})
        resp = r
        i += 1
    return resp, rec


def screen_info(resp):
    s = resp.get("observation", {}).get("screen") or {}
    return {k: s.get(k) for k in ("min", "max", "selected", "cards", "alternatives", "event", "context") if k in s}


# ---------------- 场景 ----------------

def amalgamator_rules():
    def ev(resp, ks, st):
        if not st.get("combined"):
            st["combined"] = True
            return first(ks, "event:0:AMALGAMATOR")  # 合成打击
        return first([k for k in ks if "proceed" in k.lower() or "LEAVE" in k], "event:") or (ks[0] if ks else None)

    def sel(resp, ks, st):
        return first(ks, "card_select:add:", "card_select:confirm", "card_select:pick:")
    return {"event": ev, "card_select": sel}


def fake_merchant_rules():
    def fm(resp, ks, st):
        if not st.get("bought"):
            st["bought"] = True
            b = first(ks, "fake_merchant:buy:")
            if b:
                return b
        return "fake_merchant:leave"
    return {"fake_merchant": fm}


def bundle_rules():
    return {"choose_bundle": lambda resp, ks, st: first(ks, "bundle:pick:0")}


def linked_rules():
    def rw(resp, ks, st):
        if not st.get("took"):
            st["took"] = True
            return next((k for k in ks if k.startswith("reward:take:") and "." in k.split(":")[2]), None)
        return first(ks, "reward:take:", "reward:proceed")
    return {"rewards": rw}


def reroll_rules():
    def rw(resp, ks, st):
        return first(ks, "reward:take:", "reward:proceed")

    def cr(resp, ks, st):
        if not st.get("rerolled") and "card_reward:alt:REROLL" in ks:
            st["rerolled"] = True
            return "card_reward:alt:REROLL"
        return first(ks, "card_reward:pick:0")
    return {"rewards": rw, "card_reward": cr}


def multi_rules():
    return {"card_select": lambda resp, ks, st: first(ks, "card_select:add:", "card_select:confirm", "card_select:pick:")}


SCENARIOS = [
    ("AMALGAMATOR", [("debug_enter_event", {"event": "AMALGAMATOR"})], amalgamator_rules),
    ("FAKE_MERCHANT", [("debug_grant_gold", {"amount": 400}), ("debug_enter_event", {"event": "FAKE_MERCHANT"})], fake_merchant_rules),
    ("三选一卡包 SCROLL_BOXES", [("debug_grant_relic", {"relic": "SCROLL_BOXES"})], bundle_rules),
    ("关联奖励组", [("debug_offer_rewards", {"rewards": [{"kind": "linked", "of": [{"kind": "gold", "amount": 15}, {"kind": "relic"}]},
                                                       {"kind": "gold", "amount": 5}]})], linked_rules),
    ("卡牌奖励重抽 DRIFTWOOD", [("debug_grant_relic", {"relic": "DRIFTWOOD"}), ("debug_offer_rewards", {"rewards": [{"kind": "card"}]})], reroll_rules),
    ("逐张多选 EMPTY_CAGE", [("debug_grant_relic", {"relic": "EMPTY_CAGE"})], multi_rules),
    ("逐张多选 ASTROLABE", [("debug_grant_relic", {"relic": "ASTROLABE"})], multi_rules),
    ("强制胜利 debug_win_combat", [("debug_enter_room", {"room_type": "Monster"}), ("debug_win_combat", {})],
     lambda: {"rewards": lambda resp, ks, st: first(ks, "reward:take:", "reward:proceed"),
              "card_reward": lambda resp, ks, st: first(ks, "card_reward:pick:0")}),
    ("加牌 ECHO_FORM+1", [("debug_grant_card", {"card": "ECHO_FORM", "upgrades": 1})], lambda: {}),   # 留在地图；牌组多一张升级过的回响形态
]


def check_enumeration(name, rec):
    """按场景检查合法动作枚举。返回问题列表与看到的界面。"""
    issues = []
    screens = [r["screen"] for r in rec]
    sel = [r for r in rec if r["screen"] == "card_select"]
    if name == "AMALGAMATOR" or name.startswith("逐张多选"):
        if not sel:
            issues.append("没有出现选牌界面")
        adds = [r for r in sel if r["key"].startswith("card_select:add:")]
        if not adds:
            issues.append("多选没有逐张加入（card_select:add）")
        need = {"AMALGAMATOR": 2, "逐张多选 EMPTY_CAGE": 2, "逐张多选 ASTROLABE": 3}.get(name)
        # 选够之前不应出现 confirm（这几个都是 min = max = need）
        for j, r in enumerate(sel):
            n_added = sum(1 for x in sel[:j] if x["key"].startswith("card_select:add:"))
            has_confirm = "card_select:confirm" in r["legal"]
            if need and n_added < need and has_confirm:
                issues.append(f"已选 {n_added} 张就出现 confirm（要 {need} 张）")
            if need and n_added >= need and any(k.startswith("card_select:add:") for k in r["legal"]):
                issues.append(f"已选够 {n_added} 张还能 add")
        if need and len(adds) != need:
            issues.append(f"加入了 {len(adds)} 张，要 {need} 张")
    if name == "FAKE_MERCHANT":
        fm = [r for r in rec if r["screen"] == "fake_merchant"]
        if not fm:
            issues.append("没有出现 fake_merchant 界面")
        elif not any(k.startswith("fake_merchant:buy:") for k in fm[0]["legal"]) or "fake_merchant:leave" not in fm[0]["legal"]:
            issues.append(f"假商人动作不全：{fm[0]['legal']}")
    if name.startswith("三选一卡包"):
        b = [r for r in rec if r["screen"] == "choose_bundle"]
        if not b:
            issues.append("没有出现 choose_bundle 界面")
        elif sum(1 for k in b[0]["legal"] if k.startswith("bundle:pick:")) < 2:
            issues.append(f"卡包选项不足：{b[0]['legal']}")
    if name == "关联奖励组":
        rw = [r for r in rec if r["screen"] == "rewards"]
        if not rw:
            issues.append("没有出现奖励界面")
        else:
            sub = [k for k in rw[0]["legal"] if k.startswith("reward:take:") and "." in k.split(":")[2]]
            if len(sub) < 2:
                issues.append(f"关联组子项不足：{rw[0]['legal']}")
            if len(rw) > 1 and any(k.startswith("reward:take:") and "." in k.split(":")[2] for k in rw[1]["legal"]):
                issues.append(f"领了关联组的一项之后其余子项还在：{rw[1]['legal']}")
    if name.startswith("卡牌奖励重抽"):
        cr = [r for r in rec if r["screen"] == "card_reward"]
        if not cr or "card_reward:alt:REROLL" not in cr[0]["legal"]:
            issues.append(f"第一次卡牌奖励没有 REROLL：{cr[0]['legal'] if cr else None}")
        elif len(cr) < 2:
            issues.append("重抽之后没有再出现卡牌奖励界面")
        else:
            if "card_reward:alt:REROLL" in cr[1]["legal"]:
                issues.append("重抽之后 REROLL 还在")
            c0 = [k for k in cr[0]["legal"] if k.startswith("card_reward:pick:")]
            c1 = [k for k in cr[1]["legal"] if k.startswith("card_reward:pick:")]
            if c0 == c1:
                issues.append("重抽前后牌完全相同（可能没重抽）")
    return issues, screens


def run_scenario(sh, resp, name, cmds, rules):
    sh.call("snapshot", slot="pre")
    f0 = fp(sh)
    row = {"scenario": name, "commands": cmds}

    def go(keys=None):
        r = resp
        for c, kw in cmds:
            r = sh.call(c, **kw)
        return drive(sh, r, Script(rules()), keys=keys)

    try:
        r1, rec = go()
    except ShellError as e:
        row["error"] = f"{e.code}: {e.message}"
        return sh.call("restore", slot="pre"), row
    row["aborted"] = r1.get("aborted")
    row["end_screen"] = r1["screen"]
    row["steps"] = [{"screen": x["screen"], "key": x["key"], "n_legal": len(x["legal"])} for x in rec]
    issues, screens = check_enumeration(name, rec)
    row["enumeration_issues"] = issues
    row["screens"] = screens
    deck = [c["id"] for c in r1["observation"]["player"]["deck"]]
    row["deck_after"] = deck
    if name.startswith("加牌 "):
        # debug_grant_card：牌组正好多一张指定的牌，升级次数照参数
        kw = cmds[0][1]
        before = [c["id"] for c in resp["observation"]["player"]["deck"]]
        got = [c for c in r1["observation"]["player"]["deck"] if c["id"] == kw["card"]]
        if len(deck) != len(before) + 1 or len(got) != before.count(kw["card"]) + 1:
            row.setdefault("enumeration_issues", []).append(f"牌组没有正好多一张 {kw['card']}")
        elif max(c.get("upgrades") or 0 for c in got) != kw.get("upgrades", 0):
            row.setdefault("enumeration_issues", []).append(f"升级次数不对：{[c.get('upgrades') for c in got]}")
    row["relics_after"] = [x if isinstance(x, str) else x.get("id") for x in r1["observation"]["player"]["relics"]]
    if r1["screen"] != "map":
        row["error"] = f"没有回到地图（停在 {r1['screen']}）"
        return sh.call("restore", slot="pre"), row
    f1 = fp(sh)
    sh.call("snapshot", slot="post")
    sh.call("restore", slot="pre")
    row["restore_pre_identical"] = fp(sh) == f0
    try:
        r2, rec2 = go(keys=[x["key"] for x in rec])
        row["replay_identical"] = r2["screen"] == "map" and fp(sh) == f1
        row["replay_legal_identical"] = [x["legal"] for x in rec] == [x["legal"] for x in rec2]
    except ShellError as e:
        row["replay_identical"] = False
        row["replay_error"] = f"{e.code}: {e.message}"
    r3 = sh.call("restore", slot="post")
    row["restore_post_identical"] = fp(sh) == f1
    try:
        sh.call("snapshot", slot="probe")  # 回到地图后是合法快照点
        row["snapshot_after_ok"] = True
    except ShellError as e:
        row["snapshot_after_ok"] = f"{e.code}: {e.message}"
    row["ok"] = (not issues and not row.get("aborted") and row["restore_pre_identical"] and row.get("replay_identical")
                 and row.get("replay_legal_identical") and row["restore_post_identical"] and row["snapshot_after_ok"] is True)
    return r3, row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--run", default="IRONCLAD:DBG1")
    ap.add_argument("--only", default=None, help="只跑名字里含这个子串的场景")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    ch, seed = a.run.split(":", 1)
    rows = []
    with guard.Guard("debug_paths") as g:
        with Shell(os.path.join(out, "shell.stderr.log"), logs_dir=os.path.join(out, "gamelogs")) as sh:
            resp = sh.call("reset", character=ch, seed=seed, ascension=10, include_save=False, log_dir=os.path.join(out, "logs"))
            pol = SimplePolicy()
            # 先照常走完第一个房间（调试命令要求已离开房间、至少走过一格）
            while not done(resp) and not (resp["screen"] == "map" and resp["observation"]["map"].get("visited")):
                if resp["screen"] == "combat":
                    resp = sh.call("solve_combat", preset="auto")
                else:
                    resp = sh.call("step", action=pol.act(resp))
            for name, cmds, rules in SCENARIOS:
                if a.only and a.only not in name:
                    continue
                resp, row = run_scenario(sh, resp, name, cmds, rules)
                rows.append(row)
                print(json.dumps({k: row.get(k) for k in ("scenario", "ok", "error", "enumeration_issues", "screens", "restore_pre_identical",
                                                          "replay_identical", "replay_legal_identical", "restore_post_identical", "aborted")},
                                 ensure_ascii=False), flush=True)
            st = sh.call("stats")
    summ = {"scenarios": len(rows), "ok": sum(1 for r in rows if r.get("ok")), "guard_ok": g.ok,
            "game_error_lines": st.get("gameErrorLines"), "write_guard_hits": st.get("writeGuardHits")}
    json.dump({"summary": summ, "rows": rows, "guard": g.report}, open(os.path.join(out, "debug-paths.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summ, ensure_ascii=False))
    return 0 if summ["ok"] == len(rows) and g.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
