"""推理查询 `CombatQuery` 与「尚未发生的战斗」的缺失字段补全（规格 7）。

补全的结果是与训练端 `combat_dataset.normalize_record` 同形的「开战局面」字典，再走同一个 `encode`。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

from ..data.catalog import BOSS_FLOOR, Catalog


@dataclass
class CombatQuery:
    obs: dict                          # 局外观测（docs/host/protocol.md 第 4.1 节）
    encounter: str                     # 目标遭遇 ID
    target_act: int | None = None      # 缺省 obs["run"]["act"]
    target_floor: int | None = None    # 缺省按规则推算
    room_type: str | None = None       # 缺省查目录 encounters[encounter].roomType
    override_hp: int | None = None
    override_deck: list | None = None
    override_relics: list | None = None
    override_potions: list | None = None
    target_act_floor: int | None = None
    next_room_types: list | None = None  # 已知时可填（如地图上紧邻格的 children 房型）；缺省全 0


def _relics_from_player(pl: dict) -> list[dict]:
    """观测里的遗物（含层数）；官方存档整份玩家在时顺手取计数（第一个整数私有字段）。"""
    rel = pl.get("relics") or []
    counters = {}
    saved = pl.get("saved") or {}
    for i, x in enumerate(saved.get("relics") or []):
        ints = ((x.get("props") or {}).get("ints")) or []
        if ints:
            counters[i] = (str(x.get("id", "")).split(".", 1)[-1], ints[0]["value"])
    out = []
    for i, x in enumerate(rel):
        d = {"id": x, "stack": 1, "counter": 0} if isinstance(x, str) else {
            "id": x.get("id"), "stack": x.get("stack", 1) or 1, "counter": x.get("counter", 0) or 0}
        c = counters.get(i)
        if c and c[0] == d["id"] and "counter" not in (x if isinstance(x, dict) else {}):
            d["counter"] = c[1]
        out.append(d)
    return out


def _norm_relics(rel: list) -> list[dict]:
    return [{"id": x, "stack": 1, "counter": 0} if isinstance(x, str)
            else {"id": x.get("id"), "stack": x.get("stack", 1) or 1, "counter": x.get("counter", 0) or 0} for x in rel]


def complete_query(q: CombatQuery, cat: Catalog) -> dict:
    run = q.obs.get("run") or {}
    pl = q.obs.get("player") or {}
    omni = q.obs.get("omniscient") or {}
    cur_act = int(run.get("act") or 1)
    act = int(q.target_act or cur_act)
    room_type = q.room_type or cat.encounter_room_type(q.encounter) or "Monster"
    enc_class = cat.encounter_class(q.encounter, room_type)
    game_mode = run.get("gameMode")

    # 领域：非恐惧模式或首领战为空；否则取该幕领域
    dominion = None
    if game_mode == "Dread" and room_type != "Boss":
        doms = omni.get("dominions") or []
        if len(doms) >= act:
            dominion = doms[act - 1]
        elif act == cur_act:
            dominion = run.get("dominion")

    # 层：首领战用各幕实测首领层；同幕非首领战 = 当前 + 1；后面幕的非首领战按该幕第 1 层
    if room_type == "Boss":
        floor, act_floor = BOSS_FLOOR.get(act, (act * 17, 17))
    elif act == cur_act:
        floor, act_floor = int(run.get("floor") or 0) + 1, int(run.get("actFloor") or 0) + 1
    else:
        prev = BOSS_FLOOR.get(act - 1, ((act - 1) * 17, 17))[0]
        floor, act_floor = prev + 1, 1
    if q.target_floor is not None:
        floor = q.target_floor
    if q.target_act_floor is not None:
        act_floor = q.target_act_floor

    deck = copy.deepcopy(q.override_deck if q.override_deck is not None else pl.get("deck") or [])
    # 恐惧模式跨幕：每多一幕追加一张进阶之灾
    if game_mode == "Dread" and act > cur_act:
        meta = cat.cards.get("ASCENDERS_BANE") or {}
        for _ in range(act - cur_act):
            deck.append({"id": "ASCENDERS_BANE", "upgrades": 0, "type": meta.get("type", "Curse"),
                         "rarity": meta.get("rarity", "Curse"), "enchantment": None, "affliction": None})
    relics = _norm_relics(q.override_relics) if q.override_relics is not None else _relics_from_player(pl)
    pots = list(q.override_potions if q.override_potions is not None else pl.get("potionSlots") or [])
    max_hp = int(pl.get("maxHp") or 1)
    hp = int(q.override_hp if q.override_hp is not None else pl.get("hp") or 0)
    return {
        "character": run.get("character"),
        "game_mode": game_mode,
        "dominion": dominion,
        "encounter": q.encounter,
        "room_type": room_type,
        "encounter_class": enc_class,
        "act": act,
        "floor": floor,
        "act_floor": act_floor,
        "ascension": run.get("ascension"),
        "hp": hp,
        "maxHp": max_hp,
        "gold": int(pl.get("gold") or 0),
        "deck": deck,
        "relics": relics,
        "potion_slots": pots,
        "parent_room": None,
        "next_room_types": list(q.next_room_types or []),
    }
