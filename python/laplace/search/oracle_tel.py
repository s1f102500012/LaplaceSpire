"""战斗遥测的单一定义（纯标准库，束搜索缺省路径也可以 import）。

训练（`data/macro_dataset.py` 的 read_combats / telemetry）与束搜索在线累计（`search/oracle.py`）都走这里，
保证口径逐项一致：
- combat_record(log)：一条战斗日志（外壳 solve_combat 返回的 combat_log，或 *.combat.jsonl 的一行）→
  {step, act, floor, room, loss, won, potions}。loss = (开战血 − 战后血) / 开战最大生命，裁到 [−0.5, 1.0]，战败记 1.2；
  potions = potions_used 里 true 的个数（该字段按药水槽位存 true / false / null）。
- telemetry_list(past, act)：已发生的战斗（按时间顺序）→ 8 维：本幕到目前场均掉血、本幕已有战斗的掩码位、最近一场首领战掉血
  （无则 0）与掩码位、累计精英场数 / 10、累计用药数 / 10、零掉血战斗比例、累计已打战斗场数 / 20。
"""

DEATH_LOSS = 1.2
F_TEL = 8
TEL_NAMES = ["act_mean_loss", "has_act_combat", "last_boss_loss", "has_boss", "elites_cum", "potions_cum", "zero_loss_frac",
             "combats_cum"]


def combat_record(r):
    st = r.get("start") or {}
    mhp = max(1, st.get("maxHp") or 1)
    end = r.get("kernel_terminal") or r.get("at_combat_end") or r.get("afterPostCombat") or {}
    won = r.get("live_won")
    if won is None:
        won = (end.get("hp") or 0) > 0
    if not won:
        loss = DEATH_LOSS
    else:
        loss = float(min(1.0, max(-0.5, ((st.get("hp") or 0) - (end.get("hp") or 0)) / mhp)))
    return {"step": r.get("macro_step"), "act": r.get("act"), "floor": r.get("floor"), "room": r.get("room_type"),
            "loss": loss, "won": bool(won), "potions": sum(1 for x in (r.get("potions_used") or []) if x)}


def telemetry_list(past, act):
    out = [0.0] * F_TEL
    if not past:
        return out
    cur = [c["loss"] for c in past if c["act"] == act]
    if cur:
        out[0] = sum(cur) / len(cur)
        out[1] = 1.0
    boss = [c for c in past if c["room"] == "Boss"]
    if boss:
        out[2] = boss[-1]["loss"]
        out[3] = 1.0
    out[4] = sum(1 for c in past if c["room"] == "Elite") / 10.0
    out[5] = sum(c.get("potions", 0) for c in past) / 10.0
    out[6] = sum(1 for c in past if c["loss"] <= 0) / len(past)
    out[7] = len(past) / 20.0
    return out
