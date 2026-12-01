//! 第 1 回合末备选局面的只读导出（多开局候选用；只在 [`capture`] 里生效，关着时钩子只读一次原子数）。
//!
//! 每一趟束搜索（不带固定前缀的）在第 1 回合结束、回合边界最终截断之后，把保留下来的束（进入第 2 回合的
//! 前沿）逐个记一条：从根到这个节点的动作序列与回合边界分（`effective_turn_boundary_score`）。
//! 不改搜索的任何状态与决策：只读节点、重建动作序列。
//!
//! 记录挂在调用 [`capture`] 的线程上：并行度 1 时搜索全在这个线程里跑；束宽组合按顺序调度时各趟也在这个线程上。
//! 别的线程上同时跑的求解不受影响。去重（按与出牌次序无关的局面）与排序由调用方做。

use crate::PlannedAction;
use std::cell::RefCell;
use std::sync::atomic::{AtomicUsize, Ordering};

static ACTIVE: AtomicUsize = AtomicUsize::new(0);

thread_local! {
    static SINK: RefCell<Option<Vec<OpeningCandidate>>> = const { RefCell::new(None) };
}

/// 一个第 1 回合末的备选局面。
#[derive(Clone, Debug, PartialEq)]
pub struct OpeningCandidate {
    /// 从根到第 1 回合末（含结束回合）的动作序列。
    pub actions: Vec<PlannedAction>,
    /// 回合边界分（越大越好）。
    pub score: f64,
    /// 第几趟（这次求解里第几次记录束，0 起）。
    pub pass: u32,
    /// 在那一趟保留下来的束里的次序（0 起）。
    pub rank: u32,
}

/// 在 `f` 运行期间收集本线程上的记录。
pub fn capture<R>(f: impl FnOnce() -> R) -> (R, Vec<OpeningCandidate>) {
    SINK.with(|s| *s.borrow_mut() = Some(Vec::new()));
    ACTIVE.fetch_add(1, Ordering::SeqCst);
    struct Guard;
    impl Drop for Guard {
        fn drop(&mut self) {
            ACTIVE.fetch_sub(1, Ordering::SeqCst);
        }
    }
    let r = {
        let _g = Guard;
        f()
    };
    let got = SINK.with(|s| s.borrow_mut().take()).unwrap_or_default();
    (r, got)
}

#[inline]
pub(crate) fn enabled() -> bool {
    ACTIVE.load(Ordering::Relaxed) > 0 && SINK.with(|s| s.borrow().is_some())
}

/// 记一趟的束；`items` 为（动作序列，分数），按束里的次序。
pub(crate) fn record_pass(items: impl Iterator<Item = (Vec<PlannedAction>, f64)>) {
    SINK.with(|s| {
        if let Some(v) = s.borrow_mut().as_mut() {
            let pass = v.last().map_or(0, |c| c.pass + 1);
            for (rank, (actions, score)) in items.enumerate() {
                v.push(OpeningCandidate { actions, score, pass, rank: rank as u32 });
            }
        }
    });
}
