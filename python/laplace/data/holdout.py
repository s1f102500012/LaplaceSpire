"""永久留出集护栏：`LHO-DEFECT-001..200`（策略头 / 估值头阶段 A 的 200 颗故障机器人留出种子）。

规则：任何采集、数据抽取、训练入口遇到留出种子一律报错（HoldoutError），不静默丢弃；评测入口要显式给 `--allow-holdout`
（`check(..., allow=True)`）才放行。判定按前缀 `LHO-`（整个 LHO 系列都保留给留出评测，比只拦 001..200 更保守）；
种子名先去掉首尾空白、转大写再比。
"""

HOLDOUT_PREFIXES = ("LHO-",)
HOLDOUT_SET = tuple(f"LHO-DEFECT-{i:03d}" for i in range(1, 201))


class HoldoutError(RuntimeError):
    pass


def is_holdout(seed) -> bool:
    if seed is None:
        return False
    s = str(seed).strip().upper()
    return any(s.startswith(p) for p in HOLDOUT_PREFIXES)


def check(seeds, where: str, allow: bool = False) -> list:
    """seeds 里有留出种子时报错（allow=True 时只返回命中的列表，不报错）。返回命中的种子（排序去重）。"""
    hit = sorted({str(s) for s in seeds if is_holdout(s)})
    if hit and not allow:
        raise HoldoutError(f"{where}：碰到了留出种子 {len(hit)} 颗（如 {hit[:3]}）。留出集 {HOLDOUT_PREFIXES} 只许评测入口带 "
                           f"--allow-holdout 使用。")
    return hit


def mentions_holdout(text) -> bool:
    """文件名 / run_id 这类拼接字符串里是否含留出前缀（如 DEFECT-LHO-DEFECT-001-Standard-A10-beam4-best）。"""
    t = str(text or "").upper()
    return any(p in t for p in HOLDOUT_PREFIXES)


def check_one(seed, where: str, allow: bool = False):
    check([seed], where, allow)


# ---------------------------------------------------------------- 开发集（LDV-、LDW-）：只做评测，不进任何训练折
# LDV- 是第一阶段评测（LDV-DEFECT-001..100），LDW- 是第二阶段评测（LDW-DEFECT-001..200），DRV- 是 PPO 试点（恐惧模式）的开发评测。

DEV_PREFIXES = ("LDV-", "LDW-", "DRV-")


def is_dev(seed) -> bool:
    if seed is None:
        return False
    s = str(seed).strip().upper()
    return any(s.startswith(p) for p in DEV_PREFIXES)


def mentions_dev(text) -> bool:
    t = str(text or "").upper()
    return any(p in t for p in DEV_PREFIXES)


def check_dev(seeds, where: str) -> None:
    """训练入口：样本里出现开发集种子（LDV- / LDW-）就报错。抽取入口先显式排除（计数），训练入口再兜一道。"""
    hit = sorted({str(s) for s in seeds if is_dev(s)})
    if hit:
        raise HoldoutError(f"{where}：训练数据里有开发集种子 {len(hit)} 颗（如 {hit[:3]}）。开发集 {DEV_PREFIXES} 只做评测。")
