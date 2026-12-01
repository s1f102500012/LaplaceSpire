//! 诊断：收集一次求解中见过的**已获胜终局**（只在 [`install`] 之后生效；关着时每个钩子只读一次原子数）。
//!
//! 终选（`FinalPlanTracker`）只留当前定价下最好的那条；这里另把每个胜利终局按「资源向量」
//! （终局生命、最大生命、各栏药水是否用掉——用掉的栏位掩码）去重后留下，供命令行按别的定价重排
//! （`docs/SPEED-CEILING-EXPERIMENTS-2026-12-01.md` 实验 P）。金币不在搜索节点里，命令行回放后再取。
//! 只读：不改任何搜索状态，不推节点，打开与否搜索走向逐位相同。
//!
//! 同一资源向量保留动作数最少的一条（再按先到）。收集不设上限（同一向量只留一条，规模由
//! 生命 × 最大生命 × 药水掩码决定）；非支配筛选与条数上限在命令行做。
//! 记录挂在调用 [`install`] 的线程上（并行度 1）。

use crate::PlannedAction;
use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};

static INSTALLED: AtomicUsize = AtomicUsize::new(0);

thread_local! {
    static STATE: RefCell<Option<PoolState>> = const { RefCell::new(None) };
}

#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct ResourceKey {
    pub player_hp: i16,
    pub player_max_hp: i16,
    pub used_potion_slot_mask: u16,
    pub death_save_use_count: u8,
}

#[derive(Clone, Debug)]
pub struct PoolEntry {
    pub key: ResourceKey,
    pub actions: Vec<PlannedAction>,
    /// 第几趟搜索（按调用 `begin_pass` 的次数，0 起）里首次见到。
    pub pass: u32,
}

struct PoolState {
    map: HashMap<ResourceKey, PoolEntry>,
    pass: u32,
    /// 当前这趟的固定前缀（重解 / 侦察从前缀继续时）。
    prefix: Vec<PlannedAction>,
    seen: u64,
}

pub fn install() {
    let fresh = PoolState { map: HashMap::new(), pass: 0, prefix: Vec::new(), seen: 0 };
    let was = STATE.with(|c| c.borrow_mut().replace(fresh));
    if was.is_none() {
        INSTALLED.fetch_add(1, Ordering::AcqRel);
    }
}

/// 关掉并取出（按资源向量排序）与见到的胜利终局总数（含重复向量）。
pub fn take() -> Option<(Vec<PoolEntry>, u64)> {
    let s = STATE.with(|c| c.borrow_mut().take());
    if s.is_some() {
        INSTALLED.fetch_sub(1, Ordering::AcqRel);
    }
    s.map(|s| {
        let mut v: Vec<PoolEntry> = s.map.into_values().collect();
        v.sort_by(|a, b| a.key.cmp(&b.key));
        (v, s.seen)
    })
}

#[inline(always)]
pub fn enabled() -> bool {
    INSTALLED.load(Ordering::Relaxed) != 0 && STATE.with(|c| c.borrow().is_some())
}

/// 一趟搜索开始（记下它的固定前缀）。
pub fn begin_pass(prefix: Option<&[PlannedAction]>) {
    if !enabled() {
        return;
    }
    STATE.with(|c| {
        if let Some(s) = c.borrow_mut().as_mut() {
            s.pass += 1;
            s.prefix = prefix.map_or_else(Vec::new, |p| p.to_vec());
        }
    });
}

/// 只在向量是新的、或动作更少时才需要构造动作序列：先问一下。
pub fn wants(key: &ResourceKey, action_count: usize) -> bool {
    if !enabled() {
        return false;
    }
    STATE.with(|c| {
        let mut b = c.borrow_mut();
        let Some(s) = b.as_mut() else { return false };
        s.seen += 1;
        match s.map.get(key) {
            None => true,
            Some(e) => action_count + s.prefix.len() < e.actions.len(),
        }
    })
}

/// 记一条（`actions` 相对本趟起点，前面自动接上本趟固定前缀）。
pub fn record(key: ResourceKey, actions: Vec<PlannedAction>) {
    if !enabled() {
        return;
    }
    STATE.with(|c| {
        let mut b = c.borrow_mut();
        let Some(s) = b.as_mut() else { return };
        let mut full = s.prefix.clone();
        full.extend(actions);
        let pass = s.pass;
        match s.map.get_mut(&key) {
            Some(e) if e.actions.len() <= full.len() => {}
            Some(e) => {
                e.actions = full;
            }
            None => {
                s.map.insert(key.clone(), PoolEntry { key, actions: full, pass });
            }
        }
    });
}
