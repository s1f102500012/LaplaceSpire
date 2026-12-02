"""战斗代理模型的分层评测报表（规格 6）：总表（raw / cluster_weighted）+ 按遭遇类别、模式、角色、幕四张分层表，
校准曲线明细、达标 / 止损线判定与「数据量判据」（中途判据，按训练样本量分档），输出 `eval_report.json` + `eval_report.md`。

单独运行（读训练目录里的 samples.pkl、vocab.json、member_*.pt、baseline.pt）：

    python -m laplace.eval.eval_combat_oracle --run ../target/oracle/<名字> --split val --catalog <catalog.json>
"""
from __future__ import annotations

import argparse
import json
import os
import pickle

import numpy as np

from . import calibration as C

GROUPINGS = [("encounter_class", ["weak", "normal", "elite", "boss"]),
             ("game_mode", ["Standard", "Dread"]),
             ("character", ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"]),
             ("act", [1, 2, 3]),
             ("source", ["greedy", "beam_final", "beam_other"])]
# 旧的 samples.pkl 里没有 source 字段（当时只有贪心启发式数据）：按 greedy 计
GROUP_DEFAULTS = {"source": "greedy"}

# 数据量判据（设计方给的中途判据，`docs/plan/route-followup-2.md`；门槛只在这里写一处）。
# 指标：验证集 cluster_weighted 口径下胜场掉血 MAE 相对 GlobalOnly 基线的改善百分比（mae_gain%）。
# 每档：[lo, hi) 是训练样本量（去重后）；checks 按顺序取第一条 mae_gain% ≥ 门槛的结论，都不满足取 below。
DATA_VOLUME_TIERS = (
    {"lo": 0, "hi": 10_000, "label": "< 1 万", "checks": (), "below": "只验管线，不下结论"},
    {"lo": 10_000, "hi": 30_000, "label": "1 万 ~ 3 万", "checks": ((7.0, "正常"),), "below": "排查特征接线，不停采"},
    {"lo": 30_000, "hi": 100_000, "label": "3 万 ~ 10 万", "checks": ((9.0, "正常"),), "below": "暂停扩采，先诊断"},
    {"lo": 100_000, "hi": None, "label": "≥ 10 万", "checks": ((15.0, "达标"), (10.0, "未达标，继续排查")), "below": "触发止损"},
)


def _tier_rule(t: dict) -> str:
    if not t["checks"]:
        return t["below"]
    parts = [f"≥ {g:g}% {v}" for g, v in t["checks"]]
    return "；".join(parts) + f"；< {t['checks'][-1][0]:g}% {t['below']}"


def data_volume_verdict(n_train: int | None, gain: float | None, split: str = "val") -> dict | None:
    """按训练样本量（去重后）与 mae_gain% 给一行结论。n_train 为 None 时不出判据。"""
    if n_train is None:
        return None
    tier = next(t for t in DATA_VOLUME_TIERS if n_train >= t["lo"] and (t["hi"] is None or n_train < t["hi"]))
    if not tier["checks"]:
        verdict = tier["below"]
    elif gain is None or (isinstance(gain, float) and np.isnan(gain)):
        verdict = "无法判定（缺基线或没有胜场）"
    else:
        verdict = next((v for g, v in tier["checks"] if gain >= g), tier["below"])
    g_txt = "N/A" if gain is None else f"{gain:+.1f}%"
    line = f"训练 {n_train} 场（{tier['label']}），{split} 集 cluster_weighted mae_gain% {g_txt} → {verdict}"
    if split != "val":
        line += "（判据以验证集为准，此处仅供参考）"
    return {"n_train": int(n_train), "tier": tier["label"], "split": split, "mae_gain%": gain, "verdict": verdict,
            "rule": _tier_rule(tier), "line": line}


COLUMNS = ["分组", "n_samples", "n_clusters", "win_rate", "auroc_win", "brier_win", "ece_win", "hp_mae", "hp_p90_err",
           "pot_auroc", "pot_ece", "baseline_hp_mae", "mae_gain%"]


# ---------------------------------------------------------------- 预测


def predict_arrays(members, encoded: list[dict], device, batch_size: int = 512) -> dict:
    """members: [(model, T)]。返回成员平均后的 numpy 预测（float64）与逐成员胜率 logit。"""
    import torch

    from ..data.combat_dataset import collate
    from ..models.combat_oracle import HP_CENTERS

    centers = HP_CENTERS.astype(np.float64)
    per = []
    for m, t in members:
        m.eval()
        acc = {k: [] for k in ["logit", "p_win", "hp_mean", "p_pot", "maxhp", "gold"]}
        with torch.no_grad():
            for i in range(0, len(encoded), batch_size):
                b = collate(encoded[i: i + batch_size], device)
                o = m(b)
                lg = o["win_logit"].float().cpu().numpy().astype(np.float64)
                acc["logit"].append(lg)
                acc["p_win"].append(1.0 / (1.0 + np.exp(-lg / t)))
                hp = torch.softmax(o["hp_logits"].float(), -1).cpu().numpy().astype(np.float64)
                acc["hp_mean"].append(hp @ centers)
                acc["p_pot"].append(torch.sigmoid(o["pot_logits"].float()).cpu().numpy().astype(np.float64))
                acc["maxhp"].append(o["maxhp"].float().cpu().numpy().astype(np.float64) * 5.0)
                acc["gold"].append(o["gold"].float().cpu().numpy().astype(np.float64) * 50.0)
        per.append({k: np.concatenate(v, 0) if v else np.zeros(0) for k, v in acc.items()})
    out = {k: np.mean([p[k] for p in per], 0) for k in ["p_win", "hp_mean", "p_pot", "maxhp", "gold"]}
    out["logits"] = np.stack([p["logit"] for p in per], 0)
    out["p_win_members"] = np.stack([p["p_win"] for p in per], 0)
    return out


def labels_of(samples: list[dict]) -> dict:
    return {
        "y_win": np.array([s["y_win"] for s in samples], dtype=np.float64),
        "y_hp": np.array([s["y_hp"] for s in samples], dtype=np.float64),
        "y_pot": np.array([s["y_pot"] for s in samples], dtype=np.float64).reshape(-1, 5),
        "m_pot": np.array([s["m_pot"] for s in samples], dtype=np.float64).reshape(-1, 5),
        "max_hp": np.array([s["maxHp"] for s in samples], dtype=np.float64),
        "w_cw": np.array([s.get("w_cw", 1.0) for s in samples], dtype=np.float64),
        "cluster": [s.get("cluster") for s in samples],
    }


# ---------------------------------------------------------------- 指标


def row_metrics(idx: np.ndarray, lab: dict, pred: dict, base: dict | None, weighted: bool) -> dict:
    n = len(idx)
    r = {"n_samples": int(n), "n_clusters": len({lab["cluster"][i] for i in idx})}
    if n == 0:
        return r | {k: None for k in COLUMNS[3:]}
    w = lab["w_cw"][idx] if weighted else np.ones(n)
    y = lab["y_win"][idx]
    p = pred["p_win"][idx]
    r["win_rate"] = C.weighted_mean(y, w)
    r["auroc_win"] = C.weighted_auroc(p, y, w)
    r["brier_win"] = C.brier(p, y, w)
    r["ece_win"] = C.ece(p, y, w)
    won = y >= 0.5
    if won.any():
        ii = idx[won]
        ww = w[won]
        err = np.abs(pred["hp_mean"][ii] - lab["y_hp"][ii]) * lab["max_hp"][ii]
        r["hp_mae"] = C.weighted_mean(err, ww)
        r["hp_p90_err"] = C.weighted_quantile(err, 0.9, ww)
        mp = lab["m_pot"][ii] > 0.5
        if mp.any():
            pw = np.repeat(ww[:, None], 5, 1)[mp]
            pp, py = pred["p_pot"][ii][mp], lab["y_pot"][ii][mp]
            r["pot_auroc"] = C.weighted_auroc(pp, py, pw)
            r["pot_ece"] = C.ece(pp, py, pw)
            r["pot_n_slots"] = int(mp.sum())
            r["pot_use_rate"] = C.weighted_mean(py, pw)
        else:
            r["pot_auroc"] = r["pot_ece"] = None
        if base is not None:
            berr = np.abs(base["hp_mean"][ii] - lab["y_hp"][ii]) * lab["max_hp"][ii]
            r["baseline_hp_mae"] = C.weighted_mean(berr, ww)
            r["mae_gain%"] = (100.0 * (r["baseline_hp_mae"] - r["hp_mae"]) / r["baseline_hp_mae"]
                              if r["baseline_hp_mae"] else None)
            r["baseline_auroc_win"] = C.weighted_auroc(base["p_win"][idx], y, w)
            r["baseline_brier_win"] = C.brier(base["p_win"][idx], y, w)
        else:
            r["baseline_hp_mae"] = r["mae_gain%"] = None
    else:
        for k in ["hp_mae", "hp_p90_err", "pot_auroc", "pot_ece", "baseline_hp_mae", "mae_gain%"]:
            r[k] = None
    return r


def judge(overall: dict, strata: dict) -> list[dict]:
    """规格 6.3 的达标 / 止损线（只在正式规模数据上有意义）。"""
    out = []

    def chk(name, val, ok, kind):
        out.append({"line": name, "kind": kind, "value": val, "pass": (None if val is None else bool(ok(val)))})

    chk("全量 auroc_win ≥ 0.93", overall.get("auroc_win"), lambda v: v >= 0.93, "达标")
    chk("全量 ece_win ≤ 0.03", overall.get("ece_win"), lambda v: v <= 0.03, "达标")
    chk("总体 mae_gain% ≥ +15%", overall.get("mae_gain%"), lambda v: v >= 15, "达标")
    chk("pot_auroc ≥ 0.88", overall.get("pot_auroc"), lambda v: v >= 0.88, "达标")
    chk("pot_ece ≤ 0.04", overall.get("pot_ece"), lambda v: v <= 0.04, "达标")
    ec = strata.get("encounter_class", {})
    for k in ["weak", "normal"]:
        chk(f"{k} hp_mae ≤ 3.5", ec.get(k, {}).get("hp_mae"), lambda v: v <= 3.5, "达标")
    for k in ["elite", "boss"]:
        chk(f"{k} hp_mae ≤ 6.5", ec.get(k, {}).get("hp_mae"), lambda v: v <= 6.5, "达标")
        chk(f"{k} auroc_win ≥ 0.85（低于即止损）", ec.get(k, {}).get("auroc_win"), lambda v: v >= 0.85, "止损")
        chk(f"{k} hp_mae ≤ 10.0（高于即止损）", ec.get(k, {}).get("hp_mae"), lambda v: v <= 10.0, "止损")
    chk("总体 mae_gain% ≥ +10%（低于即止损）", overall.get("mae_gain%"), lambda v: v >= 10, "止损")
    return out


def build_report(samples: list[dict], pred: dict, base: dict | None, title: str = "", notes: list[str] | None = None,
                 n_train: int | None = None, split: str = "val") -> dict:
    """n_train：训练样本量（去重、每簇上限之后），给了才出「数据量判据」。"""
    lab = labels_of(samples)
    n = len(samples)
    all_idx = np.arange(n)
    overall = {"raw": row_metrics(all_idx, lab, pred, base, False),
               "cluster_weighted": row_metrics(all_idx, lab, pred, base, True)}
    strata = {}
    for key, order in GROUPINGS:
        vals = [s.get(key, GROUP_DEFAULTS.get(key)) for s in samples]
        keys = list(order) + sorted({v for v in vals if v not in order}, key=str)
        strata[key] = {}
        for k in keys:
            idx = np.array([i for i, v in enumerate(vals) if v == k], dtype=np.int64)
            if len(idx) == 0:
                continue
            strata[key][str(k)] = row_metrics(idx, lab, pred, base, True)
    e, bins = C.reliability(pred["p_win"], lab["y_win"], lab["w_cw"])
    rep = {
        "title": title,
        "n_samples": n,
        "overall": overall,
        "strata": strata,
        "calibration_win": {"ece": e, "bins": bins, "weight": "cluster_weighted"},
        "judgement": judge(overall["cluster_weighted"], strata),
        "data_volume": data_volume_verdict(n_train, overall["cluster_weighted"].get("mae_gain%"), split),
        "notes": notes or [],
    }
    won = lab["y_win"] >= 0.5
    mp = (lab["m_pot"] > 0.5) & won[:, None]
    if mp.any():
        pw = np.repeat(lab["w_cw"][:, None], 5, 1)[mp]
        pe, pb = C.reliability(pred["p_pot"][mp], lab["y_pot"][mp], pw)
        rep["calibration_pot"] = {"ece": pe, "bins": pb, "weight": "cluster_weighted"}
    if won.any():
        ii = np.where(won)[0]
        rep["aux"] = {
            "maxhp_mae_points": C.weighted_mean(np.abs(pred["maxhp"][ii] - 5.0 * np.array([samples[i]["y_maxhp"] for i in ii])), lab["w_cw"][ii]),
            "gold_mae_points": C.weighted_mean(np.abs(pred["gold"][ii] - 50.0 * np.array([samples[i]["y_gold"] for i in ii])), lab["w_cw"][ii]),
        }
        if base is not None:
            rep["aux"]["baseline_maxhp_mae_points"] = C.weighted_mean(np.abs(base["maxhp"][ii] - 5.0 * np.array([samples[i]["y_maxhp"] for i in ii])), lab["w_cw"][ii])
            rep["aux"]["baseline_gold_mae_points"] = C.weighted_mean(np.abs(base["gold"][ii] - 50.0 * np.array([samples[i]["y_gold"] for i in ii])), lab["w_cw"][ii])
    return rep


def _fmt(v):
    if v is None:
        return "N/A"
    if isinstance(v, float):
        if np.isnan(v):
            return "N/A"
        return f"{v:.3f}" if abs(v) < 100 else f"{v:.1f}"
    return str(v)


def to_markdown(rep: dict) -> str:
    L = [f"# 战斗代理模型评测：{rep.get('title', '')}", ""]
    for n in rep.get("notes", []):
        L.append(f"- {n}")
    L += ["", "hp_mae / hp_p90_err / baseline_hp_mae 单位是血量点数（|预测掉血比例 − 实际| × 开战最大生命，只算胜场）。", ""]

    def table(rows):
        out = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
        for name, r in rows:
            out.append("| " + " | ".join([name] + [_fmt(r.get(c)) for c in COLUMNS[1:]]) + " |")
        return out

    L += ["## 总表", ""] + table([("raw", rep["overall"]["raw"]), ("cluster_weighted", rep["overall"]["cluster_weighted"])]) + [""]
    names = {"encounter_class": "按遭遇类别", "game_mode": "按模式", "character": "按角色", "act": "按幕",
             "source": "按样本来源（贪心启发式 / 束搜索最终分支 / 束搜索其它分支）"}
    for key, rows in rep["strata"].items():
        L += [f"## {names.get(key, key)}（cluster_weighted）", ""] + table(list(rows.items())) + [""]
    cal = rep["calibration_win"]
    L += ["## 胜率可靠性曲线（cluster_weighted）", "", f"ECE = {_fmt(cal['ece'])}", "",
          "| 桶 | n | 权重 | 平均预测 | 实际胜率 |", "|---|---|---|---|---|"]
    for b in cal["bins"]:
        L.append(f"| [{b['lo']:.2f}, {b['hi']:.2f}]{' 细' if b['kind'] == 'fine' else ''} | {b['n']} | {_fmt(b['weight'])} | {_fmt(b['p_mean'])} | {_fmt(b['y_mean'])} |")
    if "aux" in rep:
        L += ["", "## 最大生命 / 金币（胜场，点数 MAE）", ""] + [f"- {k}: {_fmt(v)}" for k, v in rep["aux"].items()]
    dv = rep.get("data_volume")
    if dv:
        L += ["", "## 数据量判据", "", f"- {dv['line']}", f"- 本档（{dv['tier']}）规则：{dv['rule']}", "",
              "| 训练样本量（去重后） | 判据（验证集 cluster_weighted mae_gain%） |", "|---|---|"]
        L += [f"| {t['label']} | {_tier_rule(t)} |" for t in DATA_VOLUME_TIERS]
    L += ["", "## 达标线 / 止损线（规格 6.3）", "", "| 线 | 类 | 值 | 通过 |", "|---|---|---|---|"]
    for j in rep["judgement"]:
        L.append(f"| {j['line']} | {j['kind']} | {_fmt(j['value'])} | {'N/A' if j['pass'] is None else ('是' if j['pass'] else '否')} |")
    return "\n".join(L) + "\n"


def write_report(rep: dict, out_dir: str, stem: str = "eval_report"):
    with open(os.path.join(out_dir, stem + ".json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1, default=float)
    with open(os.path.join(out_dir, stem + ".md"), "w") as f:
        f.write(to_markdown(rep))


def main(argv=None):
    import torch

    from ..data.catalog import Catalog
    from ..data.combat_dataset import encode
    from ..data.vocab import Vocab
    from ..models.combat_oracle import load_member

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run", required=True)
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--split", default="val", choices=["val", "test", "train"])
    ap.add_argument("--device", default="cpu")
    a = ap.parse_args(argv)
    cat = Catalog.load(a.catalog)
    vocab = Vocab.load(os.path.join(a.run, "vocab.json"))
    vocab.warn_oov = False
    with open(os.path.join(a.run, "samples.pkl"), "rb") as f:
        splits = pickle.load(f)
    samples = splits[a.split]
    enc = [encode(s, cat, vocab) for s in samples]
    dev = torch.device(a.device)
    members = [load_member(os.path.join(a.run, f), dev)[:2] for f in sorted(os.listdir(a.run)) if f.startswith("member_") and f.endswith(".pt")]
    pred = predict_arrays(members, enc, dev)
    base = None
    if os.path.exists(os.path.join(a.run, "baseline.pt")):
        base = predict_arrays([load_member(os.path.join(a.run, "baseline.pt"), dev)[:2]], enc, dev)
    rep = build_report(samples, pred, base, title=f"{os.path.basename(os.path.normpath(a.run))} / {a.split}",
                       n_train=len(splits.get("train", [])), split=a.split)
    rep["oov"] = vocab.oov_report()
    write_report(rep, a.run, f"eval_report_{a.split}")
    print(to_markdown(rep))


if __name__ == "__main__":
    main()
