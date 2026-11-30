//! 参照路线诊断（只在 [`install`] 之后生效；关着时每个钩子只读一次原子布尔）。
//!
//! 给定一条参照路线从根逐步执行后的状态哈希（`hash_canonical_key`，与搜索节点的 `state_hash`
//! 同一函数），搜索在下面几处碰到这些状态时记一条事件：
//!
//! - `gen`：作为候选生成（`prepare_staged_candidate` 算出哈希之后）；
//! - `incumbentPruned`：被现任解剪枝剪掉（生成时，算哈希之前的那道检查）；
//! - `localChoiceDup`：同一父节点的选择树内重复；
//! - `ttDominated`：生成时被置换表里的支配标签剪掉；
//! - `ttReject`：提交时置换表不收（同哈希已有不劣的标签）；
//! - `pruneMid` / `pruneShortlist` / `pruneTurn` / `pruneSetup`：束截断（回合内、回合边界推演前的短名单、
//!   回合边界最终截断、开局待选项），记是否保留、按截断用的主分数排第几、入围线；
//! - `expand`：作为父节点被展开；
//! - `terminal`：参照的终局状态作为终局候选出现。
//!
//! 每条事件带当前的「趟」（[`begin_pass`] 设的标签，如 `stage1/A`）、回合层与动作深度。
//! 只为诊断用：记录挂在调用 [`install`] 的线程上（并行度 1 时搜索全在这个线程里跑；
//! 并行度大于 1 时工作线程上的事件不记），别的线程上同时跑的求解不受影响。

use crate::hash::StateHash;
use serde::Serialize;
use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};

/// 当前装着诊断的线程数（关着时钩子只读这一个原子数）。
static INSTALLED: AtomicUsize = AtomicUsize::new(0);

thread_local! {
    static STATE: RefCell<Option<TraceState>> = const { RefCell::new(None) };
}

/// 参照路线上的一个状态：前缀长度 k（执行了前 k 个动作），所在回合（0 起，已结束的回合数），
/// 是否回合边界（k = 0 或第 k 个动作是结束回合）。
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct RefPoint {
    pub k: u32,
    pub turn: u16,
    pub boundary: bool,
}

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RefEvent {
    pub pass: u32,
    pub turn_layer: i32,
    pub depth: i32,
    pub stage: &'static str,
    pub k: u32,
    pub ref_turn: u16,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kept: Option<bool>,
    /// 截断时按主分数（降序）的名次，1 起。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rank: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub width: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kept_count: Option<u32>,
    /// 截断用的主分数（回合边界有推演分时为 0.35 × 束排名分 + 0.65 × 推演分）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub score: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub beam_rank_score: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rollout_score: Option<f64>,
    /// 保留下来的节点里最低的主分数（入围线）与最高的主分数。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cutoff: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub best: Option<f64>,
    /// 回合边界截断时：排第一的保留节点、入围线上的保留节点的动作序列（相对本趟起点），供命令行回放拆分数。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub best_actions: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cutoff_actions: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub potion_count: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RefTraceReport {
    pub passes: Vec<String>,
    pub events: Vec<RefEvent>,
    pub dropped_events: u64,
}

struct TraceState {
    points: HashMap<StateHash, RefPoint>,
    prefix: String,
    passes: Vec<String>,
    turn_layer: i32,
    depth: i32,
    events: Vec<RefEvent>,
    max_events: usize,
    dropped: u64,
}

/// 打开诊断。`points` 里同一哈希出现多次时保留 k 最大的（循环回到同一局面时按更靠后的算）。
pub fn install(points: &[(StateHash, RefPoint)]) {
    let mut map = HashMap::with_capacity(points.len());
    for &(h, p) in points {
        map.entry(h)
            .and_modify(|cur: &mut RefPoint| {
                if p.k > cur.k {
                    *cur = p;
                }
            })
            .or_insert(p);
    }
    let fresh = TraceState {
        points: map,
        prefix: String::new(),
        passes: vec!["(未标注)".to_owned()],
        turn_layer: -1,
        depth: -1,
        events: Vec::new(),
        max_events: 2_000_000,
        dropped: 0,
    };
    let was = STATE.with(|c| c.borrow_mut().replace(fresh));
    if was.is_none() {
        INSTALLED.fetch_add(1, Ordering::AcqRel);
    }
}

/// 关掉诊断并取出记录。
pub fn take() -> Option<RefTraceReport> {
    let s = STATE.with(|c| c.borrow_mut().take());
    if s.is_some() {
        INSTALLED.fetch_sub(1, Ordering::AcqRel);
    }
    s.map(|s| RefTraceReport {
        passes: s.passes,
        events: s.events,
        dropped_events: s.dropped,
    })
}

/// 本线程是否装着诊断（别的线程都没装时只读一个原子数）。
#[inline(always)]
pub fn enabled() -> bool {
    INSTALLED.load(Ordering::Relaxed) != 0 && STATE.with(|c| c.borrow().is_some())
}

fn with_state<R>(f: impl FnOnce(&mut TraceState) -> R) -> Option<R> {
    STATE.with(|c| c.borrow_mut().as_mut().map(f))
}

/// 之后各趟标签的前缀（命令行用，如精修的第几步）。
pub fn set_prefix(prefix: &str) {
    if !enabled() {
        return;
    }
    with_state(|s| s.prefix = prefix.to_owned());
}

/// 开始新的一趟搜索（自适应各级、A / B 两段、侦察等）。
pub fn begin_pass(label: &str) {
    if !enabled() {
        return;
    }
    with_state(|s| {
        let full = if s.prefix.is_empty() { label.to_owned() } else { format!("{}{label}", s.prefix) };
        s.passes.push(full);
        s.turn_layer = -1;
        s.depth = -1;
    });
}

pub fn set_layer(turn_layer: i32, depth: i32) {
    if !enabled() {
        return;
    }
    with_state(|s| {
        s.turn_layer = turn_layer;
        s.depth = depth;
    });
}

/// 这个哈希是不是参照路线上的状态。
pub fn lookup(hash: StateHash) -> Option<RefPoint> {
    if !enabled() {
        return None;
    }
    with_state(|s| s.points.get(&hash).copied()).flatten()
}

/// 记一条事件（`pass`、回合层、深度、k 由这里填）。
pub fn record(point: RefPoint, mut ev: RefEvent) {
    if !enabled() {
        return;
    }
    with_state(|s| {
        if s.events.len() >= s.max_events {
            s.dropped += 1;
            return;
        }
        ev.pass = (s.passes.len() - 1) as u32;
        ev.turn_layer = s.turn_layer;
        ev.depth = s.depth;
        ev.k = point.k;
        ev.ref_turn = point.turn;
        s.events.push(ev);
    });
}

/// 便捷：只有阶段名的事件。
pub fn record_stage(hash: StateHash, stage: &'static str) {
    if !enabled() {
        return;
    }
    if let Some(p) = lookup(hash) {
        record(
            p,
            RefEvent {
                stage,
                ..Default::default()
            },
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn install_record_take_roundtrip() {
        assert!(!enabled());
        assert_eq!(lookup(StateHash(1)), None);
        install(&[
            (StateHash(1), RefPoint { k: 0, turn: 0, boundary: true }),
            (StateHash(2), RefPoint { k: 3, turn: 0, boundary: false }),
            (StateHash(1), RefPoint { k: 7, turn: 1, boundary: true }),
        ]);
        assert!(enabled());
        assert_eq!(lookup(StateHash(1)).map(|p| p.k), Some(7));
        begin_pass("stage1/A");
        set_layer(2, 5);
        record_stage(StateHash(2), "gen");
        record_stage(StateHash(9), "gen");
        let r = take().expect("report");
        assert!(!enabled());
        assert_eq!(r.passes, vec!["(未标注)".to_owned(), "stage1/A".to_owned()]);
        assert_eq!(r.events.len(), 1);
        let e = &r.events[0];
        assert_eq!((e.pass, e.turn_layer, e.depth, e.k, e.stage), (1, 2, 5, 3, "gen"));
        assert!(take().is_none());
        // 记录挂在线程上：别的线程装着时，本线程看不到
        let h = std::thread::spawn(|| {
            install(&[(StateHash(5), RefPoint { k: 1, turn: 0, boundary: false })]);
            std::thread::sleep(std::time::Duration::from_millis(50));
            take().map(|r| r.events.len())
        });
        std::thread::sleep(std::time::Duration::from_millis(10));
        assert!(!enabled());
        assert_eq!(lookup(StateHash(5)), None);
        assert_eq!(h.join().unwrap(), Some(0));
    }
}
