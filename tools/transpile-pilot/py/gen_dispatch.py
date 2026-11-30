"""从 sts2-kernel 的 ContentDispatcher 特质机械生成包装分发器 harness/src/dispatch.rs。

除 card_on_play / card_on_play_resume_after_select 外，所有方法都原样委托给 self.inner（Sts2Content）。
用法：python3 gen_dispatch.py <仓库根> <输出 dispatch.rs>
"""
import os
import re
import sys


def split_params(p):
    parts, d, cur = [], 0, ""
    for ch in p:
        if ch in "<([":
            d += 1
        if ch in ">)]":
            d -= 1
        if ch == "," and d == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return [x.strip() for x in parts]


def main():
    root, out = sys.argv[1], sys.argv[2]
    src = open(os.path.join(root, "sts2-kernel/src/content_dispatch.rs"), encoding="utf-8").read()
    start = src.index("pub trait ContentDispatcher")
    src = src[start:]
    sigs = []
    i = 0
    while True:
        m = re.search(r"\n    fn (\w+)(<[^>]*>)?\(", src[i:])
        if not m:
            break
        s0 = i + m.start() + 1
        j = i + m.end()
        depth = 1
        while depth:
            depth += {"(": 1, ")": -1}.get(src[j], 0)
            j += 1
        params = src[i + m.end(): j - 1]
        k, d = j, 0
        while not (d == 0 and src[k] in "{;"):
            if src[k:k + 2] == "->":
                k += 2
                continue
            d += {"<": 1, "(": 1, "[": 1, ">": -1, ")": -1, "]": -1}.get(src[k], 0)
            k += 1
        sigs.append((m.group(1), src[s0:k].strip(), params))
        i = k
    lines = []
    for n, sig, params in sigs:
        names = [x.split(":")[0].strip() for x in split_params(params)[1:]]
        names = [x[4:] if x.startswith("mut ") else x for x in names]
        names = [x[1:] if x.startswith("_") else x for x in names]
        sig = re.sub(r"\b_(\w+):", r"\1:", sig).replace("crate::", "sts2_kernel::")
        if n == "card_on_play":
            body = "self.on_play_routed(state, ctx, choice_queue, resume_step)"
        elif n == "card_on_play_resume_after_select":
            body = "self.resume_routed(state, ctx, selected, resume_step)"
        elif n == "potion_on_use":
            body = "self.potion_routed(state, potion_id, target, choice_queue, resume_step)"
        elif n == "card_on_turn_end_in_hand":
            body = "self.turn_end_routed(state, card)"
        else:
            body = f"self.inner.{n}({', '.join(names)})"
        lines.append(f"    {sig} {{\n        {body}\n    }}")
    hdr = """//! 包装分发器：除出牌（OnPlay 与选牌后的续接）和 OnTurnEndInHand 外，全部原样委托给内核自带的 `Sts2Content`。
//! 由 `py/gen_dispatch.py` 从 `ContentDispatcher` 特质的签名机械生成，内核改了特质时重生成。
#![allow(clippy::all, unused_variables)]
use smallvec::SmallVec;
use sts2_kernel::content_dispatch::*;
use sts2_kernel::continuation::ChoiceRequest;
use sts2_kernel::state::PowerInst;
use sts2_kernel::{BattleState, CardHandle, CreatureHandle, KernelError};
use sts2_types::*;

use crate::Routed;

impl ContentDispatcher for Routed {
"""
    open(out, "w", encoding="utf-8").write(hdr + "\n".join(lines) + "\n}\n")
    print(f"{len(sigs)} methods -> {out}")


if __name__ == "__main__":
    main()
