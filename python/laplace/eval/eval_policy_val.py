"""策略头在某份策略样本的验证折上逐界面对比（top-1 / 平均对数概率 / 胜对负成对正确率，口径同 train_macro_policy.evaluate）。

    python -m laplace.eval.eval_policy_val --catalog <catalog-v2.json> --policy-dir <策略样本目录> [--policy-dir …] \\
        --model 名字=<训练输出目录>[:检查点文件名] [--model …] --out <输出 json>

每个模型用自己的词表（policy_vocab.json）与自己的牌值口径（目录里有 card_value.json 就用，没有就是原始目录）编码，分折与训练同一个
group_bucket（--val-fold / --folds）。只读验证折的轨迹。别的数据集上的种子对该模型都是样本外，--all-seeds 时不分折全读。
"""
from __future__ import annotations

import argparse
import json
import os
import warnings


def main(argv=None):
    import numpy as np
    import torch

    from ..data import holdout
    from ..data.catalog import Catalog
    from ..data.splits import group_bucket
    from ..data.vocab import Vocab
    from ..models.macro_features import CardTable, encode_state, omni_slot_ids
    from ..models.macro_policy import load_policy
    from ..models.policy_features import action_features, fields_to_action
    from ..search.scoring import Cat, apply_valuation_dict, node_scores
    from ..train.policy_data import load_policy_dir
    from ..train.train_macro_policy import MAIN_SCREENS, evaluate, val_score

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--policy-dir", action="append", required=True)
    ap.add_argument("--model", action="append", required=True)
    ap.add_argument("--val-fold", type=int, default=0)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--all-seeds", action="store_true")
    ap.add_argument("--es-pair-weight", type=float, default=0.25)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    warnings.simplefilter("ignore")
    cat = Catalog.load(a.catalog)
    with open(a.catalog) as f:
        raw = json.load(f)
    scat = Cat(raw)
    keep = None if a.all_seeds else (lambda t: group_bucket("Standard", t["seed"]) % a.folds == a.val_fold)
    from ..train import train_macro_policy as tmp

    tmp.ES_PAIR_WEIGHT[0] = a.es_pair_weight
    out = {}
    for spec in a.model:
        name, rest = spec.split("=", 1)
        mdir, _, ck = rest.partition(":")
        model, extra = load_policy(os.path.join(mdir, ck or "policy.pt"))
        vocab = Vocab.load(os.path.join(mdir, "policy_vocab.json"))
        cvp = os.path.join(mdir, "card_value.json")
        acat = apply_valuation_dict(Cat(raw), json.load(open(cvp))) if os.path.exists(cvp) else Cat(raw)
        table = CardTable()

        def enc(obs, fields, tel):
            st = encode_state(obs, cat, vocab, table, source="beam", v0=node_scores(obs, scat))
            st["x_tel"] = np.asarray(tel if tel is not None else np.zeros(8), np.float32)
            return st, [action_features(fields_to_action(f), obs, cat, vocab, table, acat) for f in fields]

        for d in a.policy_dir:
            steps, pairs, _ = load_policy_dir(d, enc, scat=acat, traj_filter=keep, log=lambda *x: None)
            seeds = {s["seed"] for s in steps}
            holdout.check(seeds, "评测 eval_policy_val")
            ev = evaluate(model, steps, pairs, table.arrays(cat, vocab), omni_slot_ids(vocab, "boss"), torch.device("cpu"))
            key = f"{name}@{os.path.basename(os.path.normpath(d))}"
            out[key] = {"val_score": val_score(ev), "n_seeds": len(seeds), **{k: ev[k] for k in ("_all", *MAIN_SCREENS, "shop", "card_select",
                                                                                                    "act1", "act2", "act3") if k in ev}}
            print(key, json.dumps(out[key]["_all"]), round(out[key]["val_score"], 4), flush=True)
    with open(a.out, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
