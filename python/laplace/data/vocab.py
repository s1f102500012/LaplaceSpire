"""确定性词表（规格 3.2）：小枚举各自一张表、实体共享一张表，0 = <PAD>，1 = <UNK>。

同时把「关键词表」与「动态变量分组」写进 vocab.json，特征维数由它决定，推理端按存档的这份重建，
不会因为代码里的默认值改了而错位。
"""
from __future__ import annotations

import collections
import json
import warnings

from .catalog import Catalog

PAD, UNK = 0, 1
SPECIALS = ["<PAD>", "<UNK>"]

ENUM_TABLES = ["character", "game_mode", "dominion", "room_type", "encounter_class", "card_type", "rarity"]

KNOWN_CHARACTERS = ["DEFECT", "FOOL", "IRONCLAD", "NECROBINDER", "REGENT", "SILENT"]
KNOWN_GAME_MODES = ["Dread", "Standard"]
KNOWN_ENCOUNTER_CLASSES = ["boss", "elite", "normal", "weak"]

N_KEYWORDS = 10

# 动态变量分组：(名字, 变量类型列表（"PowerVar:" 结尾表示前缀匹配）, 除数)。
# 前 12 组是规格 3.3 (C) 的原表；后 6 组是按全量目录统计补的高频类型（见实现文档第 8 节核对）。
DEFAULT_VAR_GROUPS = [
    ["damage", ["DamageVar", "CalculatedDamageVar"], 20.0],
    ["block", ["BlockVar", "CalculatedBlockVar"], 20.0],
    ["cards", ["CardsVar"], 5.0],
    ["energy", ["EnergyVar"], 3.0],
    ["repeat", ["RepeatVar"], 5.0],
    ["heal", ["HealVar"], 20.0],
    ["max_hp", ["MaxHpVar"], 10.0],
    ["gold", ["GoldVar"], 50.0],
    ["summon", ["SummonVar"], 10.0],
    ["stars", ["StarsVar"], 5.0],
    ["forge", ["ForgeVar"], 10.0],
    ["power", ["PowerVar:"], 10.0],
    # 补充
    ["hit_count", ["HitCountVar", "CalculatedHitCountVar"], 5.0],
    ["extra_damage", ["ExtraDamageVar", "CalculationExtraVar"], 10.0],
    ["hp_loss", ["HpLossVar"], 10.0],
    ["osty_damage", ["OstyDamageVar"], 20.0],
    ["generic", ["DynamicVar", "IntVar"], 10.0],
    ["calc_base", ["CalculationBaseVar", "CalculatedVar"], 10.0],
]
VAR_CLIP = (-5.0, 10.0)


def _sorted_unique(xs):
    return sorted({x for x in xs if x is not None and x != ""})


class Vocab:
    def __init__(self, tables: dict[str, list[str]], keywords: list[str | None], var_groups: list, meta: dict | None = None):
        self.tables = tables
        self.index = {name: {tok: i for i, tok in enumerate(toks)} for name, toks in tables.items()}
        self.keywords = list(keywords)
        self.var_groups = var_groups
        self.meta = meta or {}
        self.oov: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self.warn_oov = True

    # ---- 查表 ----
    def size(self, table: str) -> int:
        return len(self.tables[table])

    def lookup(self, table: str, key) -> int:
        if key is None:
            return PAD
        i = self.index[table].get(key)
        if i is None:
            if self.warn_oov and key not in self.oov[table]:
                warnings.warn(f"词表 {table} 里没有 {key!r}，按 <UNK> 处理", stacklevel=2)
            self.oov[table][key] += 1
            return UNK
        return i

    def dominion(self, key) -> int:
        """dominion 为空映射到 0（规格 3.2）。"""
        return PAD if key is None else self.lookup("dominion", key)

    def entity(self, prefix: str, key) -> int:
        if key is None:
            return PAD
        return self.lookup("entity", f"{prefix}:{key}")

    @property
    def n_card_feats(self) -> int:
        return 5 + N_KEYWORDS + len(self.var_groups) + 4

    def oov_report(self) -> dict:
        return {t: dict(c.most_common()) for t, c in self.oov.items() if c}

    # ---- 存取 ----
    def to_json(self) -> dict:
        return {"version": 1, "tables": self.tables, "keywords": self.keywords, "var_groups": self.var_groups, "meta": self.meta}

    def save(self, path: str):
        with open(path, "w") as f:
            json.dump(self.to_json(), f, ensure_ascii=False, indent=1)

    @classmethod
    def from_json(cls, d: dict) -> "Vocab":
        return cls(d["tables"], d["keywords"], d["var_groups"], d.get("meta"))

    @classmethod
    def load(cls, path: str) -> "Vocab":
        with open(path) as f:
            return cls.from_json(json.load(f))


def keyword_stats(cat: Catalog) -> collections.Counter:
    kw = collections.Counter()
    for c in cat.cards.values():
        for k in (c.get("keywords") or "").split(","):
            if k:
                kw[k] += 1
    return kw


def var_type_stats(cat: Catalog) -> collections.Counter:
    vt = collections.Counter()
    for c in cat.cards.values():
        for v in (c.get("vars") or {}).values():
            if isinstance(v, dict) and v.get("t"):
                vt[v["t"]] += 1
    return vt


def build_vocab(cat: Catalog, records: list[dict] | None = None, var_groups=None, verbose: bool = False) -> Vocab:
    """records：训练集里已归一化的样本（`combat_dataset.normalize_record` 的输出），用来收附魔 / 苦难与目录外的小枚举值。"""
    records = records or []
    chars = _sorted_unique(KNOWN_CHARACTERS + [r["character"] for r in records])
    modes = _sorted_unique(KNOWN_GAME_MODES + [r["game_mode"] for r in records])
    doms = _sorted_unique([r.get("dominion") for r in records])
    room_types = _sorted_unique([e.get("roomType") for e in cat.encounters.values()] + [r.get("room_type") for r in records])
    enc_classes = _sorted_unique(KNOWN_ENCOUNTER_CLASSES + [r.get("encounter_class") for r in records])
    card_types = _sorted_unique([c.get("type") for c in cat.cards.values()] + [c.get("type") for r in records for c in r["deck"]])
    rarities = _sorted_unique(
        [c.get("rarity") for c in cat.cards.values()]
        + [x.get("rarity") for x in cat.relics.values()]
        + [x.get("rarity") for x in cat.potions.values()]
    )
    ench = _sorted_unique([(c.get("enchantment") or {}).get("id") for r in records for c in r["deck"]])
    affl = _sorted_unique([_affliction_id(c.get("affliction")) for r in records for c in r["deck"]])
    entity = (
        [f"CARD:{k}" for k in sorted(cat.cards)]
        + [f"RELIC:{k}" for k in sorted(cat.relics)]
        + [f"POT:{k}" for k in sorted(cat.potions)]
        + [f"ENC:{k}" for k in sorted(cat.encounters)]
        + [f"ENCH:{k}" for k in ench]
        + [f"AFFL:{k}" for k in affl]
    )
    tables = {
        "character": SPECIALS + chars,
        "game_mode": SPECIALS + modes,
        "dominion": SPECIALS + doms,
        "room_type": SPECIALS + room_types,
        "encounter_class": SPECIALS + enc_classes,
        "card_type": SPECIALS + card_types,
        "rarity": SPECIALS + rarities,
        "entity": SPECIALS + entity,
    }
    kwc = keyword_stats(cat)
    top = [k for k, _ in sorted(kwc.items(), key=lambda kv: (-kv[1], kv[0]))[:N_KEYWORDS]]
    keywords = top + [None] * (N_KEYWORDS - len(top))
    vtc = var_type_stats(cat)
    meta = {
        "catalog_format": cat.format_version,
        "catalog_has_vars": cat.has_vars,
        "keyword_counts": dict(kwc.most_common()),
        "var_type_counts_top": dict(vtc.most_common(30)),
    }
    if verbose:
        print("关键词分布（Top-15）：", kwc.most_common(15))
        print("变量类型分布（Top-20）：", vtc.most_common(20))
        covered = set()
        for _, types, _ in (var_groups or DEFAULT_VAR_GROUPS):
            covered.update(types)
        miss = [(t, n) for t, n in vtc.most_common() if t not in covered and not any(p.endswith(":") and t.startswith(p) for p in covered)]
        print("没归入任何分组的变量类型：", miss)
    return Vocab(tables, keywords, var_groups or [list(g) for g in DEFAULT_VAR_GROUPS], meta)


def _affliction_id(a):
    if a is None:
        return None
    if isinstance(a, dict):
        return a.get("id")
    return str(a)
