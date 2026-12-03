"""用已有的估值头折成员（如 v12b 的 member_fold{k}_boss.pt）在另一份缓存上出「折外」预测，供 eval_macro_oracle 新旧并排。

    python -m laplace.eval.predict_members --cache <新缓存> --catalog <catalog-v2.json> --members <旧训练目录> --out <输出目录>

按种子哈希分折（与训练同一个 splits.group_bucket），第 k 折的样本用 member_fold{k}_boss.pt 预测，写 oof_fold{k}_boss.npz（与训练脚本同格式）。
旧成员没见过的新种子（如 LKQ）落在哪一折都是样本外；旧缓存里原有的种子按原折，仍是折外。词表取旧训练目录的 macro_vocab.json。
"""
from __future__ import annotations

import argparse
import os

import numpy as np


def main(argv=None):
    import torch

    from ..data.catalog import Catalog
    from ..data.macro_dataset import assign, fold_split, load_cache
    from ..data.vocab import Vocab
    from ..models.macro_features import CardTable, omni_slot_ids
    from ..models.macro_oracle import load_member
    from ..train.train_macro_oracle import Opts, _save_preds, pick_device, predict

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cache", required=True)
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--members", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--omni", default="boss")
    ap.add_argument("--device", default=None)
    a = ap.parse_args(argv)
    dev = pick_device(a.device)
    cache = load_cache(a.cache)
    cat = Catalog.load(a.catalog)
    vocab = Vocab.load(os.path.join(a.members, "macro_vocab.json"))
    table = CardTable()
    table.keys = list(cache["card_keys"])
    ctab = table.arrays(cat, vocab)
    assign(cache, a.folds)
    samples = cache["samples"]
    for i, s in enumerate(samples):
        s["_i"] = i
    os.makedirs(a.out, exist_ok=True)
    with torch.no_grad():
        for k in range(a.folds):
            model, t_win, extra = load_member(os.path.join(a.members, f"member_fold{k}_{a.omni}.pt"), dev)
            opts = Opts(omni_slot_ids(vocab, a.omni), 0.0, extra.get("use_source", True), use_tel=True)
            test = fold_split(samples, k, a.folds)["test"]
            _save_preds(os.path.join(a.out, f"oof_fold{k}_{a.omni}.npz"), [s["_i"] for s in test], predict(model, test, ctab, opts, dev), t_win)
            print(f"fold{k}: {len(test)} 条", flush=True)


if __name__ == "__main__":
    main()
