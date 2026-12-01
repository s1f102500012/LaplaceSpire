//! 诊断：「参照保送」（只在 [`install`] 之后生效；关着时每个钩子只读一次原子数）。
//!
//! 给定一条参照路线各前缀的状态哈希（与 `ref_trace` 同一认点办法：精确 = `hash_canonical_key`，
//! 等价 = 顺序无关哈希低 64 位），搜索在每次束截断（回合内、回合边界短名单、回合边界最终截断、
//! 开局待选项）之后，若输入里有参照局面而保留里没有，就把它塞回保留集合：保留已满时挤掉保留里
//! 主分数最低的一个（不挤别的参照局面），参照局面放在最前。相当于一个把参照局面永远排第一、
//! 其余候选次序不变的排序器。不改评分、不改其它候选的相对次序。
//!
//! 精确认点优先；同一前缀长度 k 只有等价（顺序无关）认出的才退而保送等价局面。
//! 只为实验用（`docs/SPEED-CEILING-EXPERIMENTS-2026-12-01.md` 实验 A），记录挂在调用 [`install`] 的
//! 线程上（并行度 1）。

use crate::hash::StateHash;
use serde::Serialize;
use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};

static INSTALLED: AtomicUsize = AtomicUsize::new(0);

thread_local! {
    static STATE: RefCell<Option<EscortState>> = const { RefCell::new(None) };
}

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct EscortStats {
    /// 参照路线的动作数（终局前缀长度）。
    pub ref_len: u32,
    /// 截断时输入里出现参照局面的次数（按截断计）。
    pub truncations_with_ref: u64,
    /// 其中参照不在保留里、被塞回的次数。
    pub forced: u64,
    /// 其中只按等价（顺序无关哈希）认出的塞回次数。
    pub forced_equiv: u64,
    /// 截断后保留集合里（精确或等价）出现过的最大前缀长度 k。
    pub max_k_kept: u32,
    /// 只按精确哈希算的最大 k。
    pub max_k_kept_exact: u32,
    /// 每次截断里参照代表的情况：[截断类别（1 回合内 / 2 回合边界）, k, 按主分数（降序）的名次（1 起）,
    /// 输入个数, 截断前是否已被保留（1/0）]。名次 = 1 + 输入里主分数严格更高的个数。
    pub events: Vec<[u32; 5]>,
}

/// 保送生效的截断：回合内。
pub const STAGE_MID: u8 = 1;
/// 保送生效的截断：回合边界（短名单、最终截断、开局待选项）。
pub const STAGE_BOUNDARY: u8 = 2;

struct EscortState {
    stages: u8,
    exact: HashMap<StateHash, u32>,
    order_free: HashMap<u64, u32>,
    stats: EscortStats,
}

/// 打开保送（全部截断都保送）。`exact` / `order_free` 是参照各前缀的（哈希，k）；同一哈希保留 k 最大的。
pub fn install(exact: &[(StateHash, u32)], order_free: &[(u64, u32)], ref_len: u32) {
    install_stages(exact, order_free, ref_len, STAGE_MID | STAGE_BOUNDARY);
}

/// 同 [`install`]，只在 `stages`（[`STAGE_MID`] / [`STAGE_BOUNDARY`] 的组合）指定的截断保送。
pub fn install_stages(exact: &[(StateHash, u32)], order_free: &[(u64, u32)], ref_len: u32, stages: u8) {
    let mut e = HashMap::with_capacity(exact.len());
    for &(h, k) in exact {
        let cur = e.entry(h).or_insert(k);
        *cur = (*cur).max(k);
    }
    let mut o = HashMap::with_capacity(order_free.len());
    for &(h, k) in order_free {
        if h == 0 {
            continue;
        }
        let cur = o.entry(h).or_insert(k);
        *cur = (*cur).max(k);
    }
    let fresh = EscortState {
        stages,
        exact: e,
        order_free: o,
        stats: EscortStats { ref_len, ..Default::default() },
    };
    let was = STATE.with(|c| c.borrow_mut().replace(fresh));
    if was.is_none() {
        INSTALLED.fetch_add(1, Ordering::AcqRel);
    }
}

/// 关掉保送并取出统计。
pub fn take() -> Option<EscortStats> {
    let s = STATE.with(|c| c.borrow_mut().take());
    if s.is_some() {
        INSTALLED.fetch_sub(1, Ordering::AcqRel);
    }
    s.map(|s| s.stats)
}

#[inline(always)]
pub fn enabled() -> bool {
    INSTALLED.load(Ordering::Relaxed) != 0 && STATE.with(|c| c.borrow().is_some())
}

/// （k，是否精确）。
fn lookup(s: &EscortState, hash: StateHash, order_free: u64) -> Option<(u32, bool)> {
    if let Some(&k) = s.exact.get(&hash) {
        return Some((k, true));
    }
    if order_free != 0 {
        if let Some(&k) = s.order_free.get(&order_free) {
            return Some((k, false));
        }
    }
    None
}

/// 截断之后调用：把输入里不在保留中的参照局面塞回 `kept`。
/// `hash_of` / `of_of` 给出精确哈希与顺序无关签名，`score_of` 给出截断用的主分数（挤掉最低者）。
pub(crate) fn fix_kept<I: Copy + PartialEq>(
    stage: u8,
    inputs: &[I],
    kept: &mut Vec<I>,
    width: usize,
    hash_of: impl Fn(I) -> StateHash,
    of_of: impl Fn(I) -> u64,
    score_of: impl Fn(I) -> f64,
) {
    if !enabled() || inputs.is_empty() {
        return;
    }
    STATE.with(|c| {
        let mut b = c.borrow_mut();
        let Some(s) = b.as_mut() else { return };
        if s.stages & stage == 0 {
            return;
        }
        // 每个 k 取一个代表：精确优先，其次第一个等价的。
        let mut reps: Vec<(u32, I, bool)> = Vec::new();
        for &id in inputs {
            if let Some((k, exact)) = lookup(s, hash_of(id), of_of(id)) {
                match reps.iter_mut().find(|r| r.0 == k) {
                    Some(r) => {
                        if exact && !r.2 {
                            *r = (k, id, true);
                        }
                    }
                    None => reps.push((k, id, exact)),
                }
            }
        }
        if reps.is_empty() {
            return;
        }
        s.stats.truncations_with_ref += 1;
        let mut escorted: Vec<I> = Vec::new();
        for &(k, id, exact) in &reps {
            let my = score_of(id);
            let rank = 1 + inputs.iter().filter(|&&o| score_of(o) > my).count() as u32;
            let present = if exact {
                let h = hash_of(id);
                kept.iter().any(|&n| n == id || hash_of(n) == h)
            } else {
                let o = of_of(id);
                kept.iter().any(|&n| n == id || (o != 0 && of_of(n) == o))
            };
            if s.stats.events.len() < 100_000 {
                s.stats.events.push([u32::from(stage), k, rank, inputs.len() as u32, u32::from(present)]);
            }
            if !present {
                if kept.len() >= width.max(1) {
                    // 挤掉主分数最低、且不是本次已保送的那一个
                    let mut worst: Option<(usize, f64)> = None;
                    for (i, &n) in kept.iter().enumerate() {
                        if escorted.contains(&n) || lookup(s, hash_of(n), of_of(n)).is_some() {
                            continue;
                        }
                        let sc = score_of(n);
                        if worst.is_none_or(|(_, w)| sc < w) {
                            worst = Some((i, sc));
                        }
                    }
                    if let Some((i, _)) = worst {
                        kept.remove(i);
                    }
                }
                kept.insert(0, id);
                escorted.push(id);
                s.stats.forced += 1;
                if !exact {
                    s.stats.forced_equiv += 1;
                }
            }
            s.stats.max_k_kept = s.stats.max_k_kept.max(k);
            if exact {
                s.stats.max_k_kept_exact = s.stats.max_k_kept_exact.max(k);
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escort_inserts_ref_and_evicts_lowest() {
        assert!(!enabled());
        let mut kept = vec![1u32, 2, 3];
        // 关着时不动
        fix_kept(STAGE_MID, &[1, 2, 3, 4], &mut kept, 3, |i| StateHash(i as u128), |_| 0, |i| i as f64);
        assert_eq!(kept, vec![1, 2, 3]);
        install(&[(StateHash(4), 5)], &[], 9);
        fix_kept(STAGE_MID, &[1, 2, 3, 4], &mut kept, 3, |i| StateHash(i as u128), |_| 0, |i| i as f64);
        // 4 被塞回最前，主分数最低的 1 被挤掉
        assert_eq!(kept, vec![4, 2, 3]);
        // 已在保留里时不动
        fix_kept(STAGE_MID, &[2, 3, 4], &mut kept, 3, |i| StateHash(i as u128), |_| 0, |i| i as f64);
        assert_eq!(kept, vec![4, 2, 3]);
        let st = take().unwrap();
        assert_eq!((st.forced, st.truncations_with_ref, st.max_k_kept, st.ref_len), (1, 2, 5, 9));
        assert!(!enabled());
    }
}
