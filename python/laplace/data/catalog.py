"""读外壳 `catalog` 命令导出的静态目录（docs/host/protocol.md 第 9 节）。

formatVersion 2 带 `vars`（变量名 → {v, t}）与逐级 `upgrades`；formatVersion 1 没有数值，
这时数值特征全部按缺失（0.0）处理，只用 ID / 类型 / 稀有度 / 费用 / 关键字。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

# 各幕首领格的（总层, 本幕层），从现有战斗日志的首领战统计（实测，标准与恐惧模式一致）：
# 第一幕 17/17、第二幕 33/16、第三幕第一只首领 48/15、第二只首领 49/16。
BOSS_FLOOR = {1: (17, 17), 2: (33, 16), 3: (48, 15)}
SECOND_BOSS_FLOOR = {3: (49, 16)}


@dataclass
class CardView:
    """一张牌按升级次数查出来的静态部分。"""

    cost: str | None
    star_cost: str | None
    keywords: list[str]
    vars: dict = field(default_factory=dict)


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def first_numeric_var(vars_: dict | None) -> float | None:
    """`vars` 里第一个数值（目录里按变量名排序后的第一个；没有返回 None）。"""
    if not vars_:
        return None
    for _, v in vars_.items():
        x = _num(v.get("v")) if isinstance(v, dict) else _num(v)
        if x is not None:
            return x
    return None


class Catalog:
    def __init__(self, data: dict):
        self.data = data
        self.format_version = int(data.get("formatVersion", 0))
        self.cards = {c["id"]: c for c in data.get("cards", [])}
        self.relics = {r["id"]: r for r in data.get("relics", [])}
        self.potions = {p["id"]: p for p in data.get("potions", [])}
        self.encounters = {e["id"]: e for e in data.get("encounters", [])}
        # v1 目录没有 vars 字段（或全空），数值特征按缺失处理
        self.has_vars = any(c.get("vars") for c in data.get("cards", []))

    @classmethod
    def load(cls, path: str) -> "Catalog":
        with open(path) as f:
            return cls(json.load(f))

    def card_view(self, card: dict) -> CardView | None:
        """规格 3.3 (C) 的查表规则：升级次数 > 0 且目录有逐级升级时取对应级（超出取最后一级）。"""
        meta = self.cards.get(card.get("id"))
        if meta is None:
            return None
        ups = meta.get("upgrades") or []
        ups = [u for u in ups if isinstance(u, dict) and "level" in u]
        n = int(card.get("upgrades") or 0)
        src = meta
        if n > 0 and ups:
            src = ups[min(n, len(ups)) - 1]
        kw = src.get("keywords", meta.get("keywords", "")) or ""
        keywords = [k for k in kw.split(",") if k] if isinstance(kw, str) else list(kw)
        return CardView(
            cost=None if src.get("cost") is None else str(src.get("cost")),
            star_cost=None if src.get("starCost") is None else str(src.get("starCost")),
            keywords=keywords,
            vars=src.get("vars") or {},
        )

    def encounter_room_type(self, enc: str) -> str | None:
        e = self.encounters.get(enc)
        return e.get("roomType") if e else None

    def encounter_class(self, enc: str, room_type: str | None = None) -> str:
        """规格 7.2：Boss → boss、Elite → elite，否则按 isWeak 取 weak / normal。"""
        e = self.encounters.get(enc) or {}
        rt = room_type or e.get("roomType")
        if rt == "Boss":
            return "boss"
        if rt == "Elite":
            return "elite"
        return "weak" if e.get("isWeak") else "normal"
