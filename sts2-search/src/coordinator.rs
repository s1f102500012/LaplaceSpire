use crate::arena::{
    ChoiceArena, CompactAction, CompactActionKind, LocalStateSlab, MainStateArena, NodeArena,
    NodeId, PackedHandle, SearchNode, NODE_FLAG_HAS_CHOICE_LOOKAHEAD, NODE_FLAG_HAS_EXTRA_END_TURN,
    NODE_FLAG_HAS_FULL_EVAL, NODE_FLAG_HAS_ROLLOUT_SCORE, NODE_FLAG_IS_TERMINAL,
};
use crate::boss_tempo::{
    retain_boss_tempo_prefixes, BossTempoPendingItem, BossTempoPrefix, BossTempoSearchOptions,
    BossTempoTranspositions,
};
use crate::early_turn::{
    interleave_potion_frontiers, select_early_turn_continuation_incumbent,
    select_early_turn_frontier, EARLY_TURN_EXPLORATION_INITIAL_RANK_LIMIT,
    EARLY_TURN_EXPLORATION_MAX_RANK_LIMIT, EARLY_TURN_EXPLORATION_NODE_BUDGET,
};
use crate::eval::{
    allows_brightest_flame, compute_beam_rank_score_with_centi, evaluate_fast, evaluate_full,
    evaluate_full_details_cached, select_final_plan, ActEndingBossPolicy, EvalMode,
    FastEvalSummary, FullEvalDetails, IntentHitsCache, PotionUsePolicy, PotionValuationRegistry,
    PowerCardValuationRegistry, PowerRoutePriority, RareNodeEval, RelicCounterEvaluation,
    RootEvalBaseline, SolverPotionPolicy, SolverTheftPolicy, StoredFastEval, StoredNodeEval,
};
use crate::hash::StateHash;
use crate::novelty::{
    capture_novelty_facts, BfwsBoundedOpen, BfwsEscapeBudget, BfwsFact, BfwsPackedNovelty,
    NoveltyOpenNode, NoveltyPortfolioBudget, NoveltySearchOptions,
};
use crate::packer::{empty_scratch_state, hash_canonical_key, pack_state, unpack_state};
use crate::por::{
    card_equiv_key, classify_card_for_por, dedup_and_filter_potions_with_root,
    dedup_playable_hand_cards, enumerate_canonical_choices_with_scratch,
    has_any_playable_hand_card, has_any_usable_potion_with_root, por_should_skip,
    ChoiceEnumScratch, CombatOrderSensitivity, HandCardEquivKey, PorActionClass,
};
use crate::portfolio::{
    BeamWidthPortfolio, BeamWidthPortfolioBaseline, BeamWidthPortfolioGate,
    BeamWidthPortfolioRun, PortfolioSchedulingMode, PowerCommitmentPortfolioGate,
    SolverSearchProfile,
};
use crate::pruning::{
    BeamRetentionPolicy, ClosureCertificate, FrozenIncumbentBound, PrimaryIncumbentBucket,
    PrimaryIncumbentTable, PrimarySearchIncumbent, PruneKey, PruneScratch, PruneSource, PruneTuning,
};
use crate::rollout::{
    encode_choice_probe_rank_score, evaluate_choice_probe_in_place,
    evaluate_choice_probe_in_place_with_restore, evaluate_choice_probe_packed,
    evaluate_turn_boundary_rollouts_into, ChoiceProbeCache, ChoiceProbeResult,
    ChoiceProbeWorkspace, ProbeCacheAccess, RolloutResult, TurnRolloutCache,
};
use crate::tt::{ShardedParetoTT, TranspositionLabel, TT_SHARD_COUNT};
use crate::{InCombatSolveResponse, PlannedAction, SearchPolicy, SearchProgress, SearchStatistics};
use smallvec::SmallVec;
use std::borrow::Cow;
use std::ops::{Deref, DerefMut};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};
use sts2_kernel::state::{
    ActiveHookCache, BattleState, CardHandle, CreatureHandle, FieldMap, GrowthCounters,
    RelicDirtyMask, RootStaticContext, SemanticHistory, HOOK_DIRTY_ALL,
};
use sts2_kernel::{CombatEngine, ContentDispatcher, KernelError, KernelErrorKind, StepOutcome};
use sts2_types::{PileType, PlayerTurnPhase, PotionId, RoomType, TargetType};

struct SearchAbortSlot {
    tripped: AtomicBool,
    first_error: parking_lot::Mutex<Option<KernelError>>,
}

impl SearchAbortSlot {
    fn new() -> Self {
        Self {
            tripped: AtomicBool::new(false),
            first_error: parking_lot::Mutex::new(None),
        }
    }

    #[inline(always)]
    fn is_tripped(&self) -> bool {
        self.tripped.load(Ordering::Acquire)
    }

    #[cold]
    #[inline(never)]
    fn record_error(&self, err: KernelError) {
        let mut slot = self.first_error.lock();
        if slot.is_none() {
            *slot = Some(err);
        }
        self.tripped.store(true, Ordering::Release);
    }

    #[inline(always)]
    fn clone_error(&self) -> Option<KernelError> {
        if !self.is_tripped() {
            return None;
        }
        self.first_error.lock().clone()
    }
}

/// 一次束搜索 pass 的时限看门狗：到 soft_time_budget_ms 时置 time_up，供波次内的工作线程检查
/// （原来只在回合层与波次之间检查，单个波次可以远超时限）。不限时（0）时不起线程。
struct TimeWatchdog {
    time_up: Arc<AtomicBool>,
    done: Arc<AtomicBool>,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl TimeWatchdog {
    fn start(started: Instant, budget_ms: u64) -> Self {
        let time_up = Arc::new(AtomicBool::new(false));
        let done = Arc::new(AtomicBool::new(false));
        let handle = (budget_ms > 0).then(|| {
            let (time_up, done) = (time_up.clone(), done.clone());
            let deadline = started + Duration::from_millis(budget_ms);
            std::thread::spawn(move || {
                while !done.load(Ordering::Acquire) {
                    let now = Instant::now();
                    if now >= deadline {
                        time_up.store(true, Ordering::Release);
                        return;
                    }
                    std::thread::park_timeout(deadline - now);
                }
            })
        });
        Self { time_up, done, handle }
    }
}

impl Drop for TimeWatchdog {
    fn drop(&mut self) {
        self.done.store(true, Ordering::Release);
        if let Some(h) = self.handle.take() {
            h.thread().unpark();
            let _ = h.join();
        }
    }
}

#[inline(always)]
fn should_abort_search_on_kernel_error(err: &KernelError) -> bool {
    matches!(
        err.kind(),
        KernelErrorKind::Unsupported { .. }
            | KernelErrorKind::InvalidState(_)
            | KernelErrorKind::Dec(_)
            | KernelErrorKind::Rng(_)
            | KernelErrorKind::SnapshotImport { .. }
    )
}

const CHOICE_RESOLVED_CAPACITY: usize = 160;
const CHOICE_TT_SIZE: usize = 512;
const CHOICE_TT_MASK: usize = CHOICE_TT_SIZE - 1;

#[derive(Clone, Copy, Debug)]
enum ActionSpec {
    TurnSetup,
    PlayCard {
        card_handle: CardHandle,
        target_handle: Option<CreatureHandle>,
        por_class: PorActionClass,
    },
    UsePotion {
        potion_slot: usize,
        potion_id: PotionId,
        target_handle: Option<CreatureHandle>,
        is_generated: bool,
        is_forced: bool,
        optional_paid_cost_delta: i32,
        optional_paid_count_delta: u16,
        root_potion_slot_bit: u16,
        forced_bit: Option<u32>,
    },
    EndTurn,
}

#[derive(Clone)]
struct ActionTask {
    parent_rank: u32,
    parent_id: NodeId,
    parent_turn: i32,
    parent_action_count: u16,
    parent_potion_count: u16,
    parent_explicit_potion_count: u16,
    parent_optional_paid_potion_count: u16,
    parent_automatic_potion_count: u16,
    parent_filled_potions: u8,
    parent_used_potion_slot_mask: u16,
    parent_potion_cost: i32,
    parent_optional_paid_potion_cost: i32,
    parent_ambergris_count: u16,
    parent_forced_used_mask: u64,
    parent_forced_ambergris_count: u16,
    parent_has_choice_lookahead: bool,
    parent_choice_lookahead_score: Option<f64>,
    action_ord: u32,
    spec: ActionSpec,
}

#[derive(Clone, Copy, Debug)]
struct PassSearchOptions {
    allow_paid_optional_potions: bool,
    prefer_potion_buckets: bool,
    eval_mode: EvalMode,
    early_turn_scout_depth: i32,
    boss_tempo_scout_turns: i32,
    rollout_horizon_turns: usize,
    /// 回合内（动作深度之间）束截断的宽度倍数，只在本趟还没有任何胜利时生效；1 = 与回合边界同宽。
    /// 只有败局救援用 [`DEFEAT_RESCUE_MID_TURN_WIDTH_MULT`]。
    mid_turn_width_mult: usize,
}

/// 「败局救援」（[`run_defeat_rescue`]）：自适应分级一条胜路都没找到时重搜，各级在找到第一条胜路之前
/// 把回合内束放宽到这个倍数。
///
/// 依据（`docs/search/lost-roots.md`）：C# 能赢、Rust 全输的根上，参照胜路都是在回合内束截断时丢的
/// （回合内只按束排名分截断，没有推演分；回合边界才有推演），丢的时候按主分数排在束宽的 2–5 倍处。
/// 把回合内放宽、回合边界保持原宽，相当于把有损的取舍挪到评估更准的回合边界（有推演分）去做。
const DEFEAT_RESCUE_MID_TURN_WIDTH_MULT: usize = 3;

impl Default for PassSearchOptions {
    fn default() -> Self {
        Self {
            allow_paid_optional_potions: true,
            prefer_potion_buckets: false,
            eval_mode: EvalMode::Balanced,
            early_turn_scout_depth: 0,
            boss_tempo_scout_turns: 0,
            rollout_horizon_turns: 0,
            mid_turn_width_mult: 1,
        }
    }
}

struct WorkerCandidate {
    sort_key: (u32, u32, u32), // (parent_rank, action_ord, choice_ord)
    parent_id: NodeId,
    action: CompactAction,
    por_key: u64,
    has_extra_end_turn: bool,
    choices_offset: u32,
    choices_len: u8,
    state_slab_idx: u32,
    state_off: u32,
    state_len: u32,
    state_hash: StateHash,
    turn: i32,
    turn_completed: bool,
    action_count: u16,
    potion_count: u16,
    explicit_potion_count: u16,
    optional_paid_potion_count: u16,
    automatic_potion_count: u16,
    used_potion_slot_mask: u16,
    potion_strategic_cost: i32,
    optional_paid_potion_cost: i32,
    ambergris_count: u16,
    forced_used_mask: u64,
    forced_ambergris_count: u16,
    is_terminal: bool,
    base_score: f64,
    fast_eval: StoredFastEval,
    full_eval: Option<StoredNodeEval>,
    rare_eval: Option<RareNodeEval>,
    label: TranspositionLabel,
    /// 顺序无关哈希低 64 位 / 战术签名（只在克隆上限或参照诊断要用时算，否则 0）。
    of_hash: u64,
    tac_sig: u64,
}

#[derive(Clone, Copy)]
struct ResolvedChoiceCandidate {
    choices_offset: u32,
    choices_len: u8,
    action: CompactAction,
    por_key: u64,
    has_extra_end_turn: bool,
    state_slab_idx: u32,
    state_off: u32,
    state_len: u32,
    state_hash: StateHash,
    turn: i32,
    turn_completed: bool,
    action_count: u16,
    potion_count: u16,
    explicit_potion_count: u16,
    optional_paid_potion_count: u16,
    automatic_potion_count: u16,
    used_potion_slot_mask: u16,
    potion_strategic_cost: i32,
    optional_paid_potion_cost: i32,
    ambergris_count: u16,
    forced_used_mask: u64,
    forced_ambergris_count: u16,
    is_terminal: bool,
    base_score: f64,
    fast_eval: StoredFastEval,
    full_eval: Option<StoredNodeEval>,
    rare_eval: Option<RareNodeEval>,
    label: TranspositionLabel,
    of_hash: u64,
    tac_sig: u64,
    terminal_probe_score: f64,
    lookahead_score: f64,
    lookahead_hp_lost: i32,
    lookahead_board_investment: i32,
    has_lookahead: bool,
    lookahead_victory: bool,
}

struct WorkerScratch {
    state: BattleState,
    pre_end_turn_state: BattleState,
    choice_paused_states: Vec<BattleState>,
    choice_probe_ws: ChoiceProbeWorkspace,
    eval_intent_cache: IntentHitsCache,
    choice_resolved: Vec<ResolvedChoiceCandidate>,
    choice_enum_bufs: [Vec<SmallVec<[usize; 8]>>; 4],
    choice_enum_scratch: ChoiceEnumScratch,
    choice_slab: LocalStateSlab,
    choice_staging_choices: ChoiceArena,
    staged_choices: ChoiceArena,
    choice_tt_hashes: [StateHash; CHOICE_TT_SIZE],
    choice_tt_epochs: [u32; CHOICE_TT_SIZE],
    choice_tt_epoch: u32,
    marginal_scores: Vec<f64>,
    marginal_order: Vec<usize>,
    probed_sels: Vec<(SmallVec<[usize; 8]>, f64, u64, u64)>,
    pack_buf: Vec<u8>,
    action_buf: Vec<ActionTask>,
    slab: LocalStateSlab,
    candidates: Vec<WorkerCandidate>,
    cand_shards: Vec<u16>,
    cand_fast_meta: Vec<WorkerCandFastMeta>,
    transitions: u64,
    choice_replay_attempts: u64,
    incumbent_pruned: u64,
    tt_probe_pruned: u64,
    por_pruned: u64,
    wave_dirty: bool,
    fatal_error: Option<KernelError>,
}

impl WorkerScratch {
    fn new(static_ctx: Arc<RootStaticContext>) -> Self {
        let choice_paused_states = (0..4)
            .map(|_| empty_scratch_state(static_ctx.clone()))
            .collect();
        Self {
            pre_end_turn_state: empty_scratch_state(static_ctx.clone()),
            choice_paused_states,
            choice_probe_ws: ChoiceProbeWorkspace::new(static_ctx.clone()),
            eval_intent_cache: IntentHitsCache::new(),
            choice_resolved: Vec::with_capacity(CHOICE_RESOLVED_CAPACITY),
            choice_enum_bufs: [
                Vec::with_capacity(64),
                Vec::with_capacity(32),
                Vec::with_capacity(16),
                Vec::with_capacity(16),
            ],
            choice_enum_scratch: ChoiceEnumScratch::default(),
            choice_slab: LocalStateSlab::default(),
            choice_staging_choices: ChoiceArena::default(),
            staged_choices: ChoiceArena::default(),
            choice_tt_hashes: [StateHash::default(); CHOICE_TT_SIZE],
            choice_tt_epochs: [0u32; CHOICE_TT_SIZE],
            choice_tt_epoch: 0,
            marginal_scores: Vec::with_capacity(64),
            marginal_order: Vec::with_capacity(64),
            probed_sels: Vec::with_capacity(64),
            state: empty_scratch_state(static_ctx),
            pack_buf: Vec::with_capacity(4096),
            action_buf: Vec::with_capacity(16),
            slab: LocalStateSlab::default(),
            candidates: Vec::with_capacity(64),
            cand_shards: Vec::with_capacity(64),
            cand_fast_meta: Vec::with_capacity(64),
            transitions: 0,
            choice_replay_attempts: 0,
            incumbent_pruned: 0,
            tt_probe_pruned: 0,
            por_pruned: 0,
            wave_dirty: false,
            fatal_error: None,
        }
    }

    fn reset_for_wave(&mut self) {
        self.slab.clear();
        self.staged_choices.clear();
        self.choice_slab.clear();
        self.choice_staging_choices.clear();
        self.candidates.clear();
        self.cand_shards.clear();
        self.cand_fast_meta.clear();
        self.choice_resolved.clear();
        self.transitions = 0;
        self.choice_replay_attempts = 0;
        self.incumbent_pruned = 0;
        self.tt_probe_pruned = 0;
        self.por_pruned = 0;
        self.wave_dirty = false;
        self.fatal_error = None;
    }

    #[cold]
    #[inline(never)]
    fn record_fatal_error(&mut self, err: KernelError) {
        if self.fatal_error.is_none() {
            self.fatal_error = Some(err);
        }
    }

    #[inline]
    fn begin_choice_tree(&mut self) {
        self.choice_slab.clear();
        self.choice_staging_choices.clear();
        self.choice_resolved.clear();
        self.choice_tt_epoch = self.choice_tt_epoch.wrapping_add(1);
        if self.choice_tt_epoch == 0 {
            self.choice_tt_epochs.fill(0);
            self.choice_tt_epoch = 1;
        }
    }

    #[inline]
    fn try_insert_local_choice_tt(&mut self, hash: StateHash) -> bool {
        let idx = (hash.0 as usize) & CHOICE_TT_MASK;
        if self.choice_tt_epochs[idx] == self.choice_tt_epoch && self.choice_tt_hashes[idx] == hash {
            return false;
        }
        self.choice_tt_epochs[idx] = self.choice_tt_epoch;
        self.choice_tt_hashes[idx] = hash;
        true
    }
}

#[inline(always)]
fn pack_parent_slice(w_idx: usize, start: usize, len: usize) -> u64 {
    debug_assert!(w_idx < 256 && start < (1 << 28) && len < (1 << 28));
    ((w_idx as u64) << 56)
        | (((start as u64) & 0x0FFF_FFFF) << 28)
        | ((len as u64) & 0x0FFF_FFFF)
}

#[inline(always)]
fn unpack_parent_slice(raw: u64) -> (usize, usize, usize) {
    let w_idx = (raw >> 56) as usize;
    let start = ((raw >> 28) & 0x0FFF_FFFF) as usize;
    let len = (raw & 0x0FFF_FFFF) as usize;
    (w_idx, start, len)
}

#[derive(Clone, Copy)]
#[repr(C)]
struct WorkerCandFastMeta {
    flags: u8, // bit 0 = is_terminal, bit 1 = turn_completed
    potion_count: u8,
    explicit_potion_count: u8,
    _pad: [u8; 5],
    beam_score: f64,
}

const _: () = assert!(std::mem::size_of::<WorkerCandFastMeta>() == 16);

#[derive(Clone, Copy)]
#[repr(C)]
struct AcceptedMidTurn {
    w_idx: u16,
    potion_count: u8,
    explicit_potion_count: u8,
    c_idx: u32,
    beam_score: f64,
}

const _: () = assert!(std::mem::size_of::<AcceptedMidTurn>() == 16);

#[derive(Clone, Copy)]
enum ParentStateSource<'a> {
    Main(&'a MainStateArena),
    WorkerSlabs(&'a [LocalStateSlab]),
}

impl<'a> ParentStateSource<'a> {
    #[inline(always)]
    fn get(self, h: PackedHandle) -> &'a [u8] {
        match self {
            Self::Main(arena) => arena.get(h),
            Self::WorkerSlabs(slabs) => {
                let w_idx = (h.slab >> 16) as usize;
                let s_idx = h.slab & 0xFFFF;
                slabs[w_idx].get(s_idx, h.offset, h.len)
            }
        }
    }
}

struct PassResources {
    scratches: Vec<WorkerScratch>,
    parent_states: Vec<BattleState>,
    rollout_workspaces: Vec<crate::rollout::RolloutWorkspace>,
    node_arena: NodeArena,
    prune_scratch: PruneScratch,
    flat_tasks: Vec<(usize, ActionTask)>,
    step_arena: MainStateArena,
    prev_worker_slabs: Vec<LocalStateSlab>,
    turn_staging_arena: MainStateArena,
    tt: ShardedParetoTT,
    choice_probe_cache: ChoiceProbeCache,
    turn_rollout_cache: TurnRolloutCache,
    stand_pat_seen: hashbrown::HashSet<StateHash, ahash::RandomState>,
    sort_list: Vec<(usize, usize, (u32, u32, u32))>,
    parent_slices: Vec<AtomicU64>,
    active_parent_slices: Vec<(u32, u16, u32, u32)>,
    tt_group_accepted: Box<[Vec<u32>; 16]>,
    tt_accepted_epoch: Vec<u8>,
    tt_cur_epoch: u8,
    tt_shard_buckets: Vec<Vec<(usize, StateHash, TranspositionLabel)>>,
    tt_accepted_flags: Vec<AtomicU8>,
    tt_flat_refs: Vec<(usize, usize)>,
    accepted_mid_turn: Vec<AcceptedMidTurn>,
    mid_turn_ords: Vec<NodeId>,
    surviving_ords: Vec<NodeId>,
    surviving_commit_order: Vec<usize>,
    rollout_results: Vec<Option<RolloutResult>>,
}

struct WorkerCandidateSource<'a> {
    scratches: &'a [WorkerScratch],
    accepted: &'a [AcceptedMidTurn],
}

impl PruneSource for WorkerCandidateSource<'_> {
    #[inline]
    fn clone_sig(&self, id: NodeId, tactical: bool) -> u64 {
        let acc = &self.accepted[id.0 as usize];
        let cand = &self.scratches[acc.w_idx as usize].candidates[acc.c_idx as usize];
        if tactical { cand.tac_sig } else { cand.of_hash }
    }

    #[inline(always)]
    fn build_prune_entry(
        &self,
        id: NodeId,
        root: &RootEvalBaseline,
        use_rollout_scores: bool,
    ) -> (PruneKey, i64, i64, i64, i64, f64, StateHash) {
        let acc = &self.accepted[id.0 as usize];
        let cand = &self.scratches[acc.w_idx as usize].candidates[acc.c_idx as usize];
        let f = &cand.fast_eval;
        let potion_cost = cand
            .potion_strategic_cost
            .clamp(i16::MIN as i32, i16::MAX as i32) as i16;
        let explicit_potion_count = acc.explicit_potion_count;
        let (
            has_full_eval,
            beam_rank_score,
            has_rollout_score,
            has_choice_lookahead,
            stored_aux_score,
            effective_defense,
            board_investment,
            setup_score,
            optionality_cards,
        ) = if let Some(ref full) = cand.full_eval {
            let has_ro = full.rollout_score.is_some();
            let aux = if let Some(rs) = full.rollout_score {
                rs
            } else {
                full.choice_lookahead_score.unwrap_or(0.0)
            };
            (
                true,
                full.beam_rank_score,
                has_ro,
                full.has_choice_lookahead,
                aux,
                full.effective_defense.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.board_investment.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.setup_score.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.optionality_cards.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
            )
        } else {
            (false, cand.base_score, false, false, 0.0, 0, 0, 0, 0)
        };
        let (k, s, t, su, o, a) = PruneKey::from_raw_fields(
            id,
            root,
            use_rollout_scores,
            f.enemy_hp,
            f.player_hp,
            f.player_max_hp,
            f.player_block,
            f.projected_player_hp,
            f.cumulative_hp_lost,
            f.recovered_hp,
            f.strategic_hp_credit,
            f.alive_enemy_count,
            f.reviving_enemy_count,
            f.death_save_use_count,
            f.strategy_goal_count,
            f.feed_count,
            f.energy,
            f.stars,
            cand.forced_used_mask,
            cand.used_potion_slot_mask,
            potion_cost,
            explicit_potion_count,
            has_full_eval,
            beam_rank_score,
            has_rollout_score,
            has_choice_lookahead,
            stored_aux_score,
            effective_defense,
            board_investment,
            setup_score,
            optionality_cards,
        );
        (k, s, t, su, o, a, cand.state_hash)
    }

    #[inline(always)]
    fn potion_count(&self, id: NodeId) -> u8 {
        self.accepted[id.0 as usize].potion_count
    }

    #[inline(always)]
    fn explicit_potion_count(&self, id: NodeId) -> u8 {
        self.accepted[id.0 as usize].explicit_potion_count
    }

    #[inline(always)]
    fn beam_score(&self, id: NodeId, use_rollout_scores: bool) -> f64 {
        let acc = &self.accepted[id.0 as usize];
        if !use_rollout_scores {
            return acc.beam_score;
        }
        let cand = &self.scratches[acc.w_idx as usize].candidates[acc.c_idx as usize];
        if let Some(ref full) = cand.full_eval {
            if full.rollout_score.is_some() {
                full.effective_turn_boundary_score()
            } else {
                full.beam_rank_score
            }
        } else {
            cand.base_score
        }
    }

    #[inline(always)]
    fn tie_break_fields(&self, id: NodeId) -> (i16, i32, bool, f64, StateHash) {
        let acc = &self.accepted[id.0 as usize];
        let cand = &self.scratches[acc.w_idx as usize].candidates[acc.c_idx as usize];
        let (hcla, cla) = if let Some(ref full) = cand.full_eval {
            let v = if full.has_choice_lookahead {
                full.rollout_score
                    .or(full.choice_lookahead_score)
                    .unwrap_or(0.0)
            } else {
                f64::NEG_INFINITY
            };
            (full.has_choice_lookahead, v)
        } else {
            (false, f64::NEG_INFINITY)
        };
        (
            cand.fast_eval.cumulative_hp_lost,
            cand.fast_eval.enemy_hp,
            hcla,
            cla,
            cand.state_hash,
        )
    }
}

static SEARCH_THREAD_POOLS: [OnceLock<rayon::ThreadPool>; 17] = [const { OnceLock::new() }; 17];
static PASS_RESOURCE_POOL: parking_lot::Mutex<Vec<PassResources>> =
    parking_lot::Mutex::new(Vec::new());
/// 进程级资源池最多留几套（没有装 [`SolverResources`] 时用）。
const GLOBAL_POOLED_PASS_RESOURCES: usize = 2;

/// 一组可复用的求解资源：搜索用的大块缓冲（竞技场、置换表、探针 / 推演缓存……，即 `PassResources`）
/// 的回收池，加按并行度懒建的 rayon 线程池。给 FFI 的常驻句柄用（`docs/reference/ffi-resident-handle.md`）。
///
/// 用 [`with_solver_resources`] 装到当前线程后，这个线程上发起的求解从这里取、还资源，线程池也用这里的；
/// 没装时照旧用进程级的 `PASS_RESOURCE_POOL` / `SEARCH_THREAD_POOLS`。取到哪套资源不影响结果
/// （每次取出都 `reset_for_new_solve`，见 `docs/search/parallel-refine.md` §2.1）。
pub struct SolverResources {
    pass_pool: parking_lot::Mutex<Vec<PassResources>>,
    max_pooled_sets: AtomicUsize,
    thread_pools: [OnceLock<rayon::ThreadPool>; 17],
}

impl SolverResources {
    /// `max_pooled_sets`：求解结束后最多留几套资源等下次复用（0 = 不留，每次求解都重新分配）。
    pub fn new(max_pooled_sets: usize) -> Self {
        Self {
            pass_pool: parking_lot::Mutex::new(Vec::new()),
            max_pooled_sets: AtomicUsize::new(max_pooled_sets),
            thread_pools: [const { OnceLock::new() }; 17],
        }
    }

    pub fn max_pooled_sets(&self) -> usize {
        self.max_pooled_sets.load(Ordering::Relaxed)
    }

    /// 改上限；已经留着的多出来的几套立即释放。
    pub fn set_max_pooled_sets(&self, n: usize) {
        self.max_pooled_sets.store(n, Ordering::Relaxed);
        let mut pool = self.pass_pool.lock();
        pool.truncate(n);
    }

    /// 释放池里留着的全部资源，回到刚创建时的大小。返回释放了几套。线程池不动（线程数固定，不随求解增长）。
    pub fn trim(&self) -> usize {
        let drained: Vec<PassResources> = std::mem::take(&mut *self.pass_pool.lock());
        let n = drained.len();
        drop(drained);
        n
    }

    /// 池里现在留着几套资源。
    pub fn pooled_sets(&self) -> usize {
        self.pass_pool.lock().len()
    }

    /// 已经建好的 rayon 线程池个数（每个并行度一个，并行度 1 不建）。
    pub fn thread_pools_built(&self) -> usize {
        self.thread_pools.iter().filter(|p| p.get().is_some()).count()
    }

    fn search_pool(&self, dop: usize) -> Option<&rayon::ThreadPool> {
        if dop <= 1 {
            return None;
        }
        let idx = dop.min(16);
        Some(self.thread_pools[idx].get_or_init(|| {
            rayon::ThreadPoolBuilder::new()
                .num_threads(idx)
                .build()
                .expect("failed to build search thread pool")
        }))
    }
}

impl Default for SolverResources {
    fn default() -> Self {
        Self::new(1)
    }
}

thread_local! {
    static ACTIVE_SOLVER_RESOURCES: std::cell::RefCell<Option<Arc<SolverResources>>> =
        const { std::cell::RefCell::new(None) };
}

/// 在当前线程上装好 `res` 再运行 `f`：`f` 里发起的求解用 `res` 的资源池与线程池。返回（含 panic 展开）时
/// 恢复原来装的那一份。束宽组合的并行调度会把它带进自己开的工作线程。
pub fn with_solver_resources<R>(res: &Arc<SolverResources>, f: impl FnOnce() -> R) -> R {
    struct Restore(Option<Arc<SolverResources>>);
    impl Drop for Restore {
        fn drop(&mut self) {
            let prev = self.0.take();
            ACTIVE_SOLVER_RESOURCES.with(|c| *c.borrow_mut() = prev);
        }
    }
    let prev = ACTIVE_SOLVER_RESOURCES.with(|c| c.replace(Some(Arc::clone(res))));
    let _restore = Restore(prev);
    f()
}

/// 当前线程装着的 [`SolverResources`]（没有时 `None`）。
pub fn active_solver_resources() -> Option<Arc<SolverResources>> {
    ACTIVE_SOLVER_RESOURCES.with(|c| c.borrow().clone())
}
static EMPTY_STATIC_CTX: OnceLock<Arc<RootStaticContext>> = OnceLock::new();

fn empty_static_ctx() -> &'static Arc<RootStaticContext> {
    EMPTY_STATIC_CTX.get_or_init(|| Arc::new(RootStaticContext::default()))
}

fn shared_search_pool(dop: usize) -> Option<&'static rayon::ThreadPool> {
    if dop <= 1 {
        return None;
    }
    let idx = dop.min(16);
    Some(SEARCH_THREAD_POOLS[idx].get_or_init(|| {
        rayon::ThreadPoolBuilder::new()
            .num_threads(idx)
            .build()
            .expect("failed to build search thread pool")
    }))
}

#[inline]
fn reset_scratch_battle_state(s: &mut BattleState, static_ctx: &Arc<RootStaticContext>) {
    s.static_ctx = Arc::clone(static_ctx);
    s.hook_cache.clear();
    s.deck_dirty.0 = true;
    s.relic_dirty_mask = RelicDirtyMask(u64::MAX);
    s.handle_layout = Default::default();
    s.card_meta_dirty = sts2_kernel::state::CardMetaDirtyMask::ALL_DIRTY;
    s.extra_clutter_hint = sts2_kernel::state::ExtraClutterHintFlag(true);
    s.eot_card_cleanup_dirty = sts2_kernel::state::EotCleanupDirtyFlag(true);
}

/// 借出的一套资源；第二项是借出它的池（`None` = 进程级池）。
struct PooledPassResources(Option<PassResources>, Option<Arc<SolverResources>>);

impl Deref for PooledPassResources {
    type Target = PassResources;

    #[inline(always)]
    fn deref(&self) -> &Self::Target {
        self.0.as_ref().expect("PassResources already dropped")
    }
}

impl DerefMut for PooledPassResources {
    #[inline(always)]
    fn deref_mut(&mut self) -> &mut Self::Target {
        self.0.as_mut().expect("PassResources already dropped")
    }
}

impl Drop for PooledPassResources {
    fn drop(&mut self) {
        if let Some(mut res) = self.0.take() {
            if std::thread::panicking() {
                // panic 展开中：这套资源可能停在半截状态，直接释放，不放回池里。
                drop(res);
                return;
            }
            res.reset_for_new_solve(empty_static_ctx());
            match &self.1 {
                Some(home) => {
                    let mut pool = home.pass_pool.lock();
                    if pool.len() < home.max_pooled_sets() {
                        pool.push(res);
                    }
                }
                None => {
                    let mut pool = PASS_RESOURCE_POOL.lock();
                    if pool.len() < GLOBAL_POOLED_PASS_RESOURCES {
                        pool.push(res);
                    }
                }
            }
        }
    }
}

impl PassResources {
    fn acquire(
        static_ctx: &Arc<RootStaticContext>,
        worker_count: usize,
        transposition_entry_limit: usize,
    ) -> PooledPassResources {
        let home = active_solver_resources();
        let pooled = match &home {
            Some(h) => h.pass_pool.lock().pop(),
            None => PASS_RESOURCE_POOL.lock().pop(),
        };
        let mut res = match pooled {
            Some(mut r) => {
                while r.scratches.len() < worker_count {
                    r.scratches.push(WorkerScratch::new(static_ctx.clone()));
                }
                while r.prev_worker_slabs.len() < r.scratches.len() {
                    r.prev_worker_slabs.push(LocalStateSlab::default());
                }
                while r.parent_states.len() < worker_count {
                    r.parent_states.push(empty_scratch_state(static_ctx.clone()));
                }
                while r.rollout_workspaces.len() < worker_count {
                    r.rollout_workspaces
                        .push(crate::rollout::RolloutWorkspace::new(static_ctx.clone()));
                }
                r.tt.set_entry_limit(transposition_entry_limit.max(65_536));
                r.choice_probe_cache.clear();
                r.turn_rollout_cache.clear();
                r.reset_for_new_solve(static_ctx);
                r
            }
            None => Self::new(static_ctx, worker_count, transposition_entry_limit),
        };
        let _ = &mut res;
        PooledPassResources(Some(res), home)
    }

    fn reset_for_new_solve(&mut self, static_ctx: &Arc<RootStaticContext>) {
        self.reset_for_pass();
        for s in &mut self.scratches {
            s.reset_for_wave();
            reset_scratch_battle_state(&mut s.state, static_ctx);
            reset_scratch_battle_state(&mut s.pre_end_turn_state, static_ctx);
            for ps in &mut s.choice_paused_states {
                reset_scratch_battle_state(ps, static_ctx);
            }
            reset_scratch_battle_state(&mut s.choice_probe_ws.probe_state, static_ctx);
            s.choice_probe_ws.stage.clear();
        }
        for ps in &mut self.parent_states {
            reset_scratch_battle_state(ps, static_ctx);
        }
        for rw in &mut self.rollout_workspaces {
            reset_scratch_battle_state(&mut rw.base_state, static_ctx);
            reset_scratch_battle_state(&mut rw.pilot_state, static_ctx);
        }
    }

    fn new(
        static_ctx: &Arc<RootStaticContext>,
        worker_count: usize,
        transposition_entry_limit: usize,
    ) -> Self {
        Self {
            scratches: (0..worker_count)
                .map(|_| WorkerScratch::new(static_ctx.clone()))
                .collect(),
            parent_states: (0..worker_count)
                .map(|_| empty_scratch_state(static_ctx.clone()))
                .collect(),
            rollout_workspaces: (0..worker_count)
                .map(|_| crate::rollout::RolloutWorkspace::new(static_ctx.clone()))
                .collect(),
            node_arena: NodeArena::with_capacity(32_768, 32_768),
            prune_scratch: PruneScratch::default(),
            flat_tasks: Vec::with_capacity(128),
            step_arena: MainStateArena::default(),
            prev_worker_slabs: (0..worker_count).map(|_| LocalStateSlab::default()).collect(),
            turn_staging_arena: MainStateArena::default(),
            tt: ShardedParetoTT::new(transposition_entry_limit.max(65_536)),
            choice_probe_cache: ChoiceProbeCache::new(),
            turn_rollout_cache: TurnRolloutCache::new(),
            stand_pat_seen: hashbrown::HashSet::with_hasher(ahash::RandomState::with_seeds(
                0x3141_5926_5358_9793,
                0x2718_2818_2845_9045,
                0x1618_0339_8874_9895,
                0x1414_2135_6237_3095,
            )),
            sort_list: Vec::with_capacity(2048),
            parent_slices: (0..128).map(|_| AtomicU64::new(0)).collect(),
            active_parent_slices: Vec::with_capacity(128),
            tt_group_accepted: Box::new(std::array::from_fn(|_| Vec::with_capacity(64))),
            tt_accepted_epoch: vec![0u8; 512],
            tt_cur_epoch: 0,
            tt_shard_buckets: (0..TT_SHARD_COUNT).map(|_| Vec::with_capacity(8)).collect(),
            tt_accepted_flags: (0..512).map(|_| AtomicU8::new(0)).collect(),
            tt_flat_refs: Vec::with_capacity(512),
            accepted_mid_turn: Vec::with_capacity(512),
            mid_turn_ords: Vec::with_capacity(512),
            surviving_ords: Vec::with_capacity(256),
            surviving_commit_order: Vec::with_capacity(256),
            rollout_results: Vec::with_capacity(128),
        }
    }

    fn reset_for_pass(&mut self) {
        for s in &mut self.scratches {
            s.eval_intent_cache.clear();
            s.choice_probe_ws.intent_cache.clear();
            s.fatal_error = None;
        }
        for rw in &mut self.rollout_workspaces {
            rw.intent_cache.clear();
        }
        self.node_arena.clear();
        self.flat_tasks.clear();
        self.step_arena.clear();
        for slab in &mut self.prev_worker_slabs {
            slab.clear();
        }
        self.turn_staging_arena.clear();
        self.tt.reset_generation();
        self.tt.branches_pruned = 0;
        self.stand_pat_seen.clear();
        self.sort_list.clear();
        self.active_parent_slices.clear();
        for b in &mut self.tt_shard_buckets {
            b.clear();
        }
        self.tt_flat_refs.clear();
        self.accepted_mid_turn.clear();
        self.mid_turn_ords.clear();
        self.surviving_ords.clear();
        self.surviving_commit_order.clear();
        self.rollout_results.clear();
    }
}

#[cold]
#[inline(never)]
fn clone_cow_str_owned_cold(src: &Cow<'static, str>, dst: &mut Cow<'static, str>) {
    match src {
        Cow::Borrowed(sb) => *dst = Cow::Borrowed(sb),
        Cow::Owned(ss) => match dst {
            Cow::Owned(ds) => {
                if ds != ss {
                    ds.clone_from(ss);
                }
            }
            Cow::Borrowed(_) => *dst = src.clone(),
        },
    }
}

#[inline(always)]
fn clone_cow_str_into(src: &Cow<'static, str>, dst: &mut Cow<'static, str>) {
    if let (Cow::Borrowed(sb), Cow::Borrowed(db)) = (src, &mut *dst) {
        if db.as_ptr() != sb.as_ptr() || db.len() != sb.len() {
            *db = sb;
        }
        return;
    }
    clone_cow_str_owned_cold(src, dst);
}

#[inline(always)]
fn copy_smallvec_copy<A: smallvec::Array>(src: &SmallVec<A>, dst: &mut SmallVec<A>)
where
    A::Item: Copy,
{
    let sl = src.len();
    if sl == 0 {
        if !dst.is_empty() {
            dst.clear();
        }
        return;
    }
    if dst.len() == sl {
        dst.as_mut_slice().copy_from_slice(src.as_slice());
        return;
    }
    dst.clear();
    dst.extend_from_slice(src.as_slice());
}

#[inline(always)]
fn copy_vec_copy<T: Copy>(src: &[T], dst: &mut Vec<T>) {
    let sl = src.len();
    if sl == 0 {
        if !dst.is_empty() {
            dst.clear();
        }
        return;
    }
    if dst.capacity() >= sl {
        // SAFETY: `dst.capacity() >= sl` and `T: Copy` has no Drop glue; elements in `0..sl` are initialized.
        unsafe {
            std::ptr::copy_nonoverlapping(src.as_ptr(), dst.as_mut_ptr(), sl);
            dst.set_len(sl);
        }
        return;
    }
    dst.clear();
    dst.extend_from_slice(src);
}

#[cold]
#[inline(never)]
fn clone_opt_cow_owned_cold(src: &Option<Cow<'static, str>>, dst: &mut Option<Cow<'static, str>>) {
    *dst = src.clone();
}

#[cold]
#[inline(never)]
fn clear_opt_cow_owned_cold(dst: &mut Option<Cow<'static, str>>) {
    *dst = None;
}

#[inline(always)]
fn clone_opt_cow_str_into(
    src: &Option<Cow<'static, str>>,
    dst: &mut Option<Cow<'static, str>>,
) {
    if let (None, None) = (&*dst, src) {
        return;
    }
    if let (Some(Cow::Borrowed(db)), Some(Cow::Borrowed(sb))) = (&mut *dst, src) {
        if db.as_ptr() != sb.as_ptr() || db.len() != sb.len() {
            *db = sb;
        }
        return;
    }
    match (dst, src) {
        (Some(dc), Some(sc)) => clone_cow_str_into(sc, dc),
        (dst_slot, Some(Cow::Borrowed(sb))) => match dst_slot {
            // SAFETY: `None` has no destructor drop glue.
            None => unsafe {
                std::ptr::write(dst_slot, Some(Cow::Borrowed(sb)));
            },
            Some(_) => unreachable!(),
        },
        (dst_slot, Some(_)) => clone_opt_cow_owned_cold(src, dst_slot),
        (dst_slot, None) => match dst_slot {
            None => {}
            // SAFETY: `Some(Cow::Borrowed(_))` has no destructor drop glue.
            Some(Cow::Borrowed(_)) => unsafe {
                std::ptr::write(dst_slot, None);
            },
            Some(Cow::Owned(_)) => clear_opt_cow_owned_cold(dst_slot),
        },
    }
}

#[inline(always)]
fn clone_small_cow_strings_into(
    src: &[Cow<'static, str>],
    dst: &mut Vec<Cow<'static, str>>,
) {
    let sl = src.len();
    if sl == 0 {
        if !dst.is_empty() {
            dst.clear();
        }
        return;
    }
    let dl = dst.len();
    if dl == sl {
        for (dc, sc) in dst.iter_mut().zip(src.iter()) {
            if let (Cow::Borrowed(db), Cow::Borrowed(sb)) = (&*dc, sc) {
                if db.as_ptr() == sb.as_ptr() && db.len() == sb.len() {
                    continue;
                }
            }
            clone_cow_str_into(sc, dc);
        }
        return;
    }
    let keep = dl.min(sl);
    for (dc, sc) in dst[..keep].iter_mut().zip(src[..keep].iter()) {
        if let (Cow::Borrowed(db), Cow::Borrowed(sb)) = (&*dc, sc) {
            if db.as_ptr() == sb.as_ptr() && db.len() == sb.len() {
                continue;
            }
        }
        clone_cow_str_into(sc, dc);
    }
    if sl > keep {
        dst.reserve(sl - keep);
        for s in &src[keep..] {
            match s {
                Cow::Borrowed(sb) => dst.push(Cow::Borrowed(sb)),
                Cow::Owned(_) => dst.push(s.clone()),
            }
        }
    } else if dl > keep {
        dst.truncate(keep);
    }
}

#[inline]
fn clone_field_map_into(src: &FieldMap, dst: &mut FieldMap) {
    src.clone_into_map(dst);
}

#[inline]
fn clone_semantic_history_into(src: &SemanticHistory, dst: &mut SemanticHistory) {
    copy_vec_copy(&src.exhausts, &mut dst.exhausts);
    copy_vec_copy(&src.card_block_gains, &mut dst.card_block_gains);
    copy_vec_copy(&src.orb_channels, &mut dst.orb_channels);
    copy_vec_copy(&src.energy_spent, &mut dst.energy_spent);
    copy_vec_copy(&src.card_drawn, &mut dst.card_drawn);

    if src.actor_events.is_empty() {
        if !dst.actor_events.is_empty() {
            dst.actor_events.clear();
        }
    } else {
        let keep = dst.actor_events.len().min(src.actor_events.len());
        for i in 0..keep {
            clone_cow_str_into(&src.actor_events[i].0, &mut dst.actor_events[i].0);
            dst.actor_events[i].1 = src.actor_events[i].1;
            dst.actor_events[i].2 = src.actor_events[i].2;
        }
        if src.actor_events.len() > keep {
            dst.actor_events.reserve(src.actor_events.len() - keep);
            for item in &src.actor_events[keep..] {
                dst.actor_events.push(item.clone());
            }
        } else if dst.actor_events.len() > keep {
            dst.actor_events.truncate(keep);
        }
    }

    dst.growth_rewards = src.growth_rewards;
    dst.brightest_flame_max_hp_spent = src.brightest_flame_max_hp_spent;
    dst.prior_player_unblocked_hits = src.prior_player_unblocked_hits;
    dst.prior_player_damaged_turn = src.prior_player_damaged_turn;
    dst.prior_exhaust_count = src.prior_exhaust_count;
    // 两个记账字段也要拷：漏拷时复用的草稿状态一直留着上一个状态的值，偷牌怪（SwipePower）每在推演里死一次
    // 就往这份旧列表上再追加一张，跨节点、跨求解（常驻句柄复用资源）无限增长，打包 / 解包随之变慢、内存涨到数 GB。
    dst.gold_recoverable_on_victory = src.gold_recoverable_on_victory;
    copy_vec_copy(&src.thief_returned_deck_cards, &mut dst.thief_returned_deck_cards);
    dst.turn_cache = src.turn_cache;
}

#[inline]
fn clone_hook_cache_into(src: &ActiveHookCache, dst: &mut ActiveHookCache) {
    let prev_dst_dirty = dst.dirty_mask;
    dst.dirty_mask = src.dirty_mask;
    if src.dirty_mask == HOOK_DIRTY_ALL {
        return;
    }
    if prev_dst_dirty == 0 && src.dirty_mask == 0 && src.revision != 0 && dst.revision == src.revision {
        #[cfg(debug_assertions)]
        debug_assert!(dst.exact_eq(src), "ActiveHookCache revision hit diverged");
        return;
    }
    dst.masks = src.masks;
    dst.in_combat_mask = src.in_combat_mask;
    dst.in_combat_overflow = src.in_combat_overflow;
    dst.combat_has_player = src.combat_has_player;
    dst.has_active_history_course_relic = src.has_active_history_course_relic;
    dst.living_check_player_idx = src.living_check_player_idx;
    dst.primary_enemy_indices = src.primary_enemy_indices;
    dst.primary_enemy_count = src.primary_enemy_count;
    dst.enemy_power_flags = src.enemy_power_flags;
    dst.flat_slot_words = src.flat_slot_words;
    dst.revision = src.revision;
    dst.cached_tables = src.cached_tables;
    dst.listener_dominion = src.listener_dominion;
    copy_vec_copy(&src.listener_pre_player, &mut dst.listener_pre_player);
    copy_vec_copy(&src.listener_post_player, &mut dst.listener_post_player);
    copy_vec_copy(&src.listener_relics, &mut dst.listener_relics);
    copy_vec_copy(&src.listener_potions, &mut dst.listener_potions);
    copy_vec_copy(&src.listener_orbs, &mut dst.listener_orbs);
    copy_vec_copy(&src.listener_hand, &mut dst.listener_hand);
    copy_vec_copy(&src.listener_draw, &mut dst.listener_draw);
    copy_vec_copy(&src.listener_discard, &mut dst.listener_discard);
    copy_vec_copy(&src.listener_exhaust, &mut dst.listener_exhaust);
    copy_vec_copy(&src.listener_play, &mut dst.listener_play);
    if dst.listener_deck != src.listener_deck {
        copy_vec_copy(&src.listener_deck, &mut dst.listener_deck);
    }
    copy_vec_copy(&src.listener_run_models, &mut dst.listener_run_models);
    if src.flat_slot_words != 0 {
        let dst_masks = dst
            .slot_listener_masks
            .get_or_insert_with(|| Box::new([0u64; sts2_kernel::state::HOOK_SLOT_TABLE_LEN]));
        if let Some(src_masks) = src.slot_listener_masks.as_deref() {
            dst_masks.copy_from_slice(src_masks);
        }
        if src.flat_slot_words >= 2 {
            let dst_ext = dst.slot_listener_masks_ext.get_or_insert_with(|| {
                Box::new([[0u64; sts2_kernel::state::HOOK_SLOT_TABLE_LEN]; 3])
            });
            if let Some(src_ext) = src.slot_listener_masks_ext.as_deref() {
                let active_planes = (src.flat_slot_words as usize - 1).min(3);
                for p in 0..active_planes {
                    dst_ext[p].copy_from_slice(&src_ext[p]);
                }
            }
        }
        if !dst.flat_masks_w0.is_empty() {
            dst.flat_masks_w0.clear();
            dst.flat_masks_w1.clear();
            dst.flat_masks_w2.clear();
        }
    } else {
        copy_vec_copy(&src.flat_masks_w0, &mut dst.flat_masks_w0);
        copy_vec_copy(&src.flat_masks_w1, &mut dst.flat_masks_w1);
        copy_vec_copy(&src.flat_masks_w2, &mut dst.flat_masks_w2);
    }
    copy_vec_copy(&src.flat_listeners, &mut dst.flat_listeners);
}

#[inline]
pub(crate) fn clone_battle_state_into(src: &BattleState, dst: &mut BattleState) {
    let same_root = Arc::ptr_eq(&dst.static_ctx, &src.static_ctx);
    let prefix_len = src.static_ctx.root_deck_prefix_len;
    let skip_immutable_deck = same_root
        && !src.deck_dirty.0
        && !dst.deck_dirty.0
        && prefix_len > 0
        && dst.cards.len() >= prefix_len
        && src.cards.len() >= prefix_len;
    if !same_root {
        dst.static_ctx = Arc::clone(&src.static_ctx);
    }
    dst.current_side = src.current_side;
    dst.round_number = src.round_number;
    dst.is_in_progress = src.is_in_progress;
    dst.is_starting = src.is_starting;
    dst.won = src.won;
    dst.is_player_extra_turn = src.is_player_extra_turn;
    dst.gold_was_stolen = src.gold_was_stolen;
    dst.battleworn_dummy_timed_out = src.battleworn_dummy_timed_out;
    dst.end_player_turn_requested = src.end_player_turn_requested;
    dst.card_action_boundary_depth = src.card_action_boundary_depth;
    dst.next_creature_id = src.next_creature_id;
    dst.initial_encounter_monster_count = src.initial_encounter_monster_count;
    dst.next_card_handle = src.next_card_handle;
    dst.next_creature_handle = src.next_creature_handle;
    dst.next_power_handle = src.next_power_handle;
    dst.next_attack_id = src.next_attack_id;
    dst.run_rngs.seed = src.run_rngs.seed;
    dst.run_rngs.streams = src.run_rngs.streams;
    if !Arc::ptr_eq(&dst.run_rngs.string_seed, &src.run_rngs.string_seed) {
        dst.run_rngs.string_seed = Arc::clone(&src.run_rngs.string_seed);
    }
    dst.player_rngs = src.player_rngs;

    // Copy PlayerInst with in-place map/vec reuse
    let sp = &src.player;
    let dp = &mut dst.player;
    dp.creature_handle = sp.creature_handle;
    dp.current_hp = sp.current_hp;
    dp.max_hp = sp.max_hp;
    dp.block = sp.block;
    dp.cumulative_hp_lost = sp.cumulative_hp_lost;
    dp.gold = sp.gold;
    dp.max_energy = sp.max_energy;
    dp.base_orb_slot_count = sp.base_orb_slot_count;
    dp.is_active_for_hooks = sp.is_active_for_hooks;
    dp.can_use_or_remove_potions = sp.can_use_or_remove_potions;
    dp.energy = sp.energy;
    dp.stars = sp.stars;
    dp.phase = sp.phase;
    dp.turn_number = sp.turn_number;
    dp.counters = sp.counters;
    copy_vec_copy(&sp.hand, &mut dp.hand);
    copy_vec_copy(&sp.draw, &mut dp.draw);
    copy_vec_copy(&sp.discard, &mut dp.discard);
    copy_vec_copy(&sp.exhaust, &mut dp.exhaust);
    copy_vec_copy(&sp.play, &mut dp.play);
    if skip_immutable_deck && dp.deck.len() == sp.deck.len() {
        #[cfg(debug_assertions)]
        debug_assert_eq!(dp.deck.as_slice(), sp.deck.as_slice());
    } else {
        copy_vec_copy(&sp.deck, &mut dp.deck);
    }
    copy_smallvec_copy(&sp.potion_slots, &mut dp.potion_slots);
    dp.combat_generated_potion_mask = sp.combat_generated_potion_mask;
    dp.orb_capacity = sp.orb_capacity;
    copy_vec_copy(&sp.orbs, &mut dp.orbs);
    copy_vec_copy(&sp.arrows, &mut dp.arrows);
    dp.card_or_potion_effect_depth = sp.card_or_potion_effect_depth;
    if same_root
        && src.static_ctx.has_root_relics
        && dp.relics.len() == sp.relics.len()
        && sp.relics.len() <= 64
    {
        let valid_mask = if sp.relics.len() == 64 {
            u64::MAX
        } else {
            (1u64 << sp.relics.len()) - 1
        };
        let mut dirty = (src.relic_dirty_mask.0 | dst.relic_dirty_mask.0) & valid_mask;
        while dirty != 0 {
            let i = dirty.trailing_zeros() as usize;
            dirty &= dirty - 1;
            let sr = &sp.relics[i];
            let dr = &mut dp.relics[i];
            dr.id = sr.id;
            dr.is_wax = sr.is_wax;
            dr.is_melted = sr.is_melted;
            dr.stack_count = sr.stack_count;
            dr.floor_added_to_deck = sr.floor_added_to_deck;
            if !sr.private_fields.is_empty() || !dr.private_fields.is_empty() {
                clone_field_map_into(&sr.private_fields, &mut dr.private_fields);
            }
        }
        #[cfg(debug_assertions)]
        debug_assert_eq!(dp.relics, sp.relics);
    } else {
        let relic_keep = dp.relics.len().min(sp.relics.len());
        for (dr, sr) in dp.relics[..relic_keep].iter_mut().zip(sp.relics[..relic_keep].iter()) {
            dr.id = sr.id;
            dr.is_wax = sr.is_wax;
            dr.is_melted = sr.is_melted;
            dr.stack_count = sr.stack_count;
            dr.floor_added_to_deck = sr.floor_added_to_deck;
            if !sr.private_fields.is_empty() || !dr.private_fields.is_empty() {
                clone_field_map_into(&sr.private_fields, &mut dr.private_fields);
            }
        }
        if sp.relics.len() > relic_keep {
            dp.relics.reserve(sp.relics.len() - relic_keep);
            for sr in &sp.relics[relic_keep..] {
                dp.relics.push(sr.clone());
            }
        } else if dp.relics.len() > relic_keep {
            dp.relics.truncate(sp.relics.len());
        }
    }

    if skip_immutable_deck {
        #[cfg(debug_assertions)]
        debug_assert_eq!(&dst.cards[..prefix_len], &src.cards[..prefix_len]);
        let tail_src = &src.cards[prefix_len..];
        let total_cards = src.cards.len();
        if dst.cards.capacity() >= total_cards {
            // SAFETY: `dst.cards[..prefix_len]` is preserved and `capacity >= total_cards`.
            unsafe {
                std::ptr::copy_nonoverlapping(
                    tail_src.as_ptr(),
                    dst.cards.as_mut_ptr().add(prefix_len),
                    tail_src.len(),
                );
                dst.cards.set_len(total_cards);
            }
        } else {
            dst.cards.truncate(prefix_len);
            dst.cards.extend_from_slice(tail_src);
        }
    } else {
        copy_vec_copy(&src.cards, &mut dst.cards);
    }

    if src.card_extensions.is_empty() {
        dst.card_extensions.clear();
    } else {
        let ext_keep = dst.card_extensions.len().min(src.card_extensions.len());
        for (de, se) in dst.card_extensions[..ext_keep]
            .iter_mut()
            .zip(src.card_extensions[..ext_keep].iter())
        {
            copy_vec_copy(&se.local_energy_modifiers, &mut de.local_energy_modifiers);
            if se.enchantment.is_some() || de.enchantment.is_some() {
                match (&mut de.enchantment, &se.enchantment) {
                    (Some(de_e), Some(se_e)) => {
                        de_e.id = se_e.id;
                        de_e.amount = se_e.amount;
                        de_e.status = se_e.status;
                        if !se_e.private_fields.is_empty() || !de_e.private_fields.is_empty() {
                            clone_field_map_into(&se_e.private_fields, &mut de_e.private_fields);
                        }
                    }
                    _ => de.enchantment.clone_from(&se.enchantment),
                }
            }
            if !se.private_fields.is_empty() || !de.private_fields.is_empty() {
                clone_field_map_into(&se.private_fields, &mut de.private_fields);
            }
        }
        if src.card_extensions.len() > ext_keep {
            dst.card_extensions
                .reserve(src.card_extensions.len() - ext_keep);
            for se in &src.card_extensions[ext_keep..] {
                dst.card_extensions.push(se.clone());
            }
        } else if dst.card_extensions.len() > ext_keep {
            dst.card_extensions.truncate(src.card_extensions.len());
        }
    }

    let cr_keep = dst.creatures.len().min(src.creatures.len());
    for (dc, sc) in dst.creatures[..cr_keep]
        .iter_mut()
        .zip(src.creatures[..cr_keep].iter())
    {
        let prev_c_handle = dc.handle;
        dc.handle = sc.handle;
        dc.combat_id = sc.combat_id;
        dc.side = sc.side;
        clone_opt_cow_str_into(&sc.slot_name, &mut dc.slot_name);
        dc.is_player = sc.is_player;
        dc.pet_owner_player_index = sc.pet_owner_player_index;
        dc.monster_id = sc.monster_id;
        dc.current_hp = sc.current_hp;
        dc.max_hp = sc.max_hp;
        dc.block = sc.block;
        dc.cumulative_hp_lost = sc.cumulative_hp_lost;
        dc.is_detached = sc.is_detached;
        dc.has_minion_power = sc.has_minion_power;
        copy_vec_copy(&sc.powers, &mut dc.powers);
        match (&mut dc.monster, &sc.monster) {
            (Some(dm), Some(sm)) => {
                let prev_mid = dm.monster_id;
                dm.monster_id = sm.monster_id;
                dm.rng = sm.rng;
                dm.is_performing_move = sm.is_performing_move;
                dm.spawned_this_turn = sm.spawned_this_turn;
                clone_cow_str_into(&sm.current_state_id, &mut dm.current_state_id);
                clone_opt_cow_str_into(&sm.next_move_id, &mut dm.next_move_id);
                dm.next_move_can_transition_away = sm.next_move_can_transition_away;
                dm.performed_first_move = sm.performed_first_move;
                clone_small_cow_strings_into(&sm.state_log_ids, &mut dm.state_log_ids);
                clone_opt_cow_str_into(
                    &sm.transient_move_follow_up_state_id,
                    &mut dm.transient_move_follow_up_state_id,
                );
                if !sm.setup_fields.is_empty() || !dm.setup_fields.is_empty() {
                    let skip_setup = same_root
                        && prev_c_handle == sc.handle
                        && prev_mid == sm.monster_id
                        && dm.setup_fields.len() == sm.setup_fields.len();
                    if skip_setup {
                        #[cfg(debug_assertions)]
                        debug_assert_eq!(dm.setup_fields, sm.setup_fields);
                    } else {
                        clone_field_map_into(&sm.setup_fields, &mut dm.setup_fields);
                    }
                }
                if !sm.private_fields.is_empty() || !dm.private_fields.is_empty() {
                    clone_field_map_into(&sm.private_fields, &mut dm.private_fields);
                }
            }
            _ => dc.monster.clone_from(&sc.monster),
        }
    }
    if src.creatures.len() > cr_keep {
        dst.creatures.reserve(src.creatures.len() - cr_keep);
        for sc in &src.creatures[cr_keep..] {
            dst.creatures.push(sc.clone());
        }
    } else if dst.creatures.len() > cr_keep {
        dst.creatures.truncate(src.creatures.len());
    }

    if src.power_extensions.is_empty() {
        dst.power_extensions.clear();
    } else {
        let pe_keep = dst.power_extensions.len().min(src.power_extensions.len());
        for (dp, sp) in dst.power_extensions[..pe_keep]
            .iter_mut()
            .zip(src.power_extensions[..pe_keep].iter())
        {
            dp.attack_command_id = sp.attack_command_id;
            dp.amount_when_attack_started = sp.amount_when_attack_started;
            if !sp.impaled_arrows.is_empty() || !dp.impaled_arrows.is_empty() {
                copy_smallvec_copy(&sp.impaled_arrows, &mut dp.impaled_arrows);
            }
            dp.hit_counter = sp.hit_counter;
            if !sp.private_fields.is_empty() || !dp.private_fields.is_empty() {
                clone_field_map_into(&sp.private_fields, &mut dp.private_fields);
            }
        }
        if src.power_extensions.len() > pe_keep {
            dst.power_extensions
                .reserve(src.power_extensions.len() - pe_keep);
            for sp in &src.power_extensions[pe_keep..] {
                dst.power_extensions.push(sp.clone());
            }
        } else if dst.power_extensions.len() > pe_keep {
            dst.power_extensions.truncate(src.power_extensions.len());
        }
    }

    copy_vec_copy(&src.ally_handles, &mut dst.ally_handles);
    copy_vec_copy(&src.enemy_handles, &mut dst.enemy_handles);
    copy_smallvec_copy(&src.escaped_handles, &mut dst.escaped_handles);
    copy_smallvec_copy(&src.removed_handles, &mut dst.removed_handles);
    copy_smallvec_copy(&src.spawned_enemy_handles, &mut dst.spawned_enemy_handles);
    copy_smallvec_copy(&src.pet_handles, &mut dst.pet_handles);
    copy_vec_copy(&src.damage_history, &mut dst.damage_history);
    clone_semantic_history_into(&src.semantic_history, &mut dst.semantic_history);
    if src.pending.is_none() {
        if dst.pending.is_some() {
            dst.pending = None;
        }
    } else {
        dst.pending.clone_from(&src.pending);
    }
    dst.vakuu_auto_select_depth = src.vakuu_auto_select_depth;
    clone_hook_cache_into(&src.hook_cache, &mut dst.hook_cache);
    dst.deck_dirty = src.deck_dirty;
    dst.relic_dirty_mask = src.relic_dirty_mask;
    dst.handle_layout = src.handle_layout;
    dst.card_meta_dirty = src.card_meta_dirty;
    dst.extra_clutter_hint = src.extra_clutter_hint;
    dst.eot_card_cleanup_dirty = src.eot_card_cleanup_dirty;
}

struct BeamRunOutput {
    best_node: Option<NodeId>,
    best_turn: i32,
    nodes_in_arena: usize,
    root_baseline: RootEvalBaseline,
    won: bool,
    survives: bool,
    is_event_defeat: bool,
    death_save_use_count: i32,
    player_hp: i32,
    end_player_max_hp: i32,
    all_forced_uses_satisfied: bool,
    strategic_hp_deficit: i32,
    net_persistent_hp_delta_centi: i32,
    net_potion_opportunity_cost_centi: i32,
    strategy_goal_hp_credit: i32,
    strategy_goal_count: i32,
    growth_rewards: GrowthCounters,
    relic_eval: RelicCounterEvaluation,
    recovered_hp: i32,
    hp_lost: i32,
    potion_count: usize,
    explicit_potion_count: usize,
    optional_potion_count: usize,
    optional_paid_potion_count: usize,
    optional_potion_strategic_cost: i32,
    optional_ambergris_count: i32,
    used_potion_slot_mask: u16,
    alchemize_count: u8,
    empty_potion_slots: u8,
    outstanding_stolen: i32,
    forfeits_gold: bool,
    has_completed_turn_ongoing: bool,
    completed_ongoing_turn: i32,
    score: i64,
    actions: Vec<PlannedAction>,
    expanded_nodes: usize,
    transition_count: u64,
    choice_replay_attempts: u64,
    tt_pruned: u64,
    incumbent_pruned: u64,
    por_pruned: u64,
    packed_state_bytes_total: u64,
    termination: &'static str,
    terminal_cards_hint: Vec<sts2_types::CardId>,
    early_turn_frontiers: Vec<crate::early_turn::EarlyTurnFrontierCandidate>,
    boss_tempo_prefixes: Vec<BossTempoPrefix>,
}

fn target_candidates_for(
    state: &BattleState,
    target_type: TargetType,
) -> SmallVec<[Option<CreatureHandle>; 8]> {
    let mut out = SmallVec::new();
    match target_type {
        TargetType::AnyEnemy => {
            for &eh in &state.enemy_handles {
                if state.creature(eh).is_some_and(|c| c.is_alive()) && state.contains_creature(eh) {
                    out.push(Some(eh));
                }
            }
        }
        TargetType::AnyAlly => {
            for &ah in &state.ally_handles {
                if ah != state.player.creature_handle
                    && state.creature(ah).is_some_and(|c| c.is_alive())
                {
                    out.push(Some(ah));
                }
            }
        }
        TargetType::AnyPlayer => {
            if state.player_creature().is_some_and(|c| c.is_alive()) {
                out.push(Some(state.player.creature_handle));
            }
        }
        _ => out.push(None),
    }
    out
}

#[allow(clippy::too_many_arguments)]
fn enumerate_parent_tasks(
    parent_rank: u32,
    parent_id: NodeId,
    node: &SearchNode,
    parent_has_choice_lookahead: bool,
    parent_choice_lookahead_score: Option<f64>,
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    sensitivity: &CombatOrderSensitivity,
    root_baseline: &RootEvalBaseline,
    allow_paid_optional_potions: bool,
    tasks_out: &mut Vec<ActionTask>,
    por_pruned: &mut u64,
) {
    if !state.is_in_progress || state.won || state.pending.is_some() {
        return;
    }

    let parent_filled_potions = state
        .player
        .potion_slots
        .iter()
        .filter(|s| s.is_some())
        .count()
        .min(u8::MAX as usize) as u8;

    let prev_por = node.por_class();
    let prev_turn = node.action_turn();
    let curr_turn = state.player.turn_number;

    let mut action_ord = 0u32;

    let make_task = |action_ord: u32,
                     spec: ActionSpec,
                     has_la: bool,
                     la_score: Option<f64>| ActionTask {
        parent_rank,
        parent_id,
        parent_turn: node.turn as i32,
        parent_action_count: node.action_count,
        parent_potion_count: node.potion_count as u16,
        parent_explicit_potion_count: node.explicit_potion_count as u16,
        parent_optional_paid_potion_count: node.optional_paid_potion_count as u16,
        parent_automatic_potion_count: node.automatic_potion_count as u16,
        parent_filled_potions,
        parent_used_potion_slot_mask: node.used_potion_slot_mask,
        parent_potion_cost: node.potion_strategic_cost as i32,
        parent_optional_paid_potion_cost: node.optional_paid_potion_cost as i32,
        parent_ambergris_count: node.ambergris_count as u16,
        parent_forced_used_mask: node.forced_used_mask,
        parent_forced_ambergris_count: node.forced_ambergris_count as u16,
        parent_has_choice_lookahead: has_la,
        parent_choice_lookahead_score: la_score,
        action_ord,
        spec,
    };

    if state.player.phase == PlayerTurnPhase::Play {
        let hand_cards = dedup_playable_hand_cards(
            state,
            content,
            policy.accelerations.enable_hand_potion_dedup,
        );
        let max_branches = if (32..64).contains(&profile.max_card_branches_per_node) {
            64
        } else {
            profile.max_card_branches_per_node
        };
        let mut play_candidates: SmallVec<[(usize, CardHandle, Option<CreatureHandle>, PorActionClass); 64]> =
            SmallVec::new();
        let mut max_target_rank = 0usize;

        for ch in hand_cards {
            let Some((card_id, meta)) = state
                .card(ch)
                .and_then(|c| state.fast_card_meta(content, c.id).ok().map(|m| (c.id, m)))
            else {
                continue;
            };
            let eff_target = state
                .fast_card_resolved_target_type(content, ch, card_id, meta)
                .unwrap_or(meta.target_type);
            let targets = target_candidates_for(state, eff_target);
            let mut rank_for_card = 0usize;
            for target_handle in targets {
                let por_class = classify_card_for_por(state, content, ch, target_handle);
                if policy.accelerations.enable_por
                    && por_should_skip(
                        sensitivity.por_safe,
                        prev_turn,
                        curr_turn,
                        prev_por,
                        por_class,
                    )
                {
                    *por_pruned += 1;
                    continue;
                }
                max_target_rank = max_target_rank.max(rank_for_card);
                play_candidates.push((rank_for_card, ch, target_handle, por_class));
                rank_for_card += 1;
            }
        }

        if play_candidates.len() <= max_branches {
            for &(_, card_handle, target_handle, por_class) in &play_candidates {
                tasks_out.push(make_task(
                    action_ord,
                    ActionSpec::PlayCard {
                        card_handle,
                        target_handle,
                        por_class,
                    },
                    parent_has_choice_lookahead,
                    parent_choice_lookahead_score,
                ));
                action_ord += 1;
            }
        } else {
            let mut keep_mask: SmallVec<[bool; 64]> =
                smallvec::smallvec![false; play_candidates.len()];
            let mut remaining = max_branches;
            for target_rank in 0..=max_target_rank {
                if remaining == 0 {
                    break;
                }
                for (i, &(rank, _, _, _)) in play_candidates.iter().enumerate() {
                    if remaining == 0 {
                        break;
                    }
                    if rank == target_rank {
                        keep_mask[i] = true;
                        remaining -= 1;
                    }
                }
            }
            for (i, &(_, card_handle, target_handle, por_class)) in
                play_candidates.iter().enumerate()
            {
                if !keep_mask[i] {
                    continue;
                }
                tasks_out.push(make_task(
                    action_ord,
                    ActionSpec::PlayCard {
                        card_handle,
                        target_handle,
                        por_class,
                    },
                    parent_has_choice_lookahead,
                    parent_choice_lookahead_score,
                ));
                action_ord += 1;
            }
        }

        if policy.allows_any_potion() {
            let potions = dedup_and_filter_potions_with_root(
                state,
                sensitivity,
                policy,
                Some(root_baseline),
                policy.accelerations.enable_hand_potion_dedup,
                allow_paid_optional_potions,
                root_baseline.renewable_potion_shaped_rock,
            );
            for (slot, pid, cls) in potions {
                let Ok(meta) = content.potion_meta(pid) else {
                    continue;
                };
                if !policy.allow_rng_potions() && meta.uses_rng {
                    continue;
                }
                let targets = target_candidates_for(state, meta.target_type);
                for target_handle in targets {
                    tasks_out.push(make_task(
                        action_ord,
                        ActionSpec::UsePotion {
                            potion_slot: slot,
                            potion_id: pid,
                            target_handle,
                            is_generated: cls.is_generated,
                            is_forced: cls.is_forced,
                            optional_paid_cost_delta: cls.optional_paid_cost_delta,
                            optional_paid_count_delta: cls.optional_paid_count_delta,
                            root_potion_slot_bit: cls.root_potion_slot_bit,
                            forced_bit: cls.forced_bit,
                        },
                        parent_has_choice_lookahead,
                        parent_choice_lookahead_score,
                    ));
                    action_ord += 1;
                }
            }
        }
    }

    // EndTurn action
    tasks_out.push(make_task(action_ord, ActionSpec::EndTurn, false, None));
}

struct StagedCandidateFields {
    has_extra_end_turn: bool,
    state_slab_idx: u32,
    state_off: u32,
    state_len: u32,
    state_hash: StateHash,
    turn: i32,
    turn_completed: bool,
    action_count: u16,
    potion_count: u16,
    explicit_potion_count: u16,
    optional_paid_potion_count: u16,
    automatic_potion_count: u16,
    used_potion_slot_mask: u16,
    potion_strategic_cost: i32,
    optional_paid_potion_cost: i32,
    ambergris_count: u16,
    forced_used_mask: u64,
    forced_ambergris_count: u16,
    is_terminal: bool,
    fast_eval: FastEvalSummary,
    full_eval: Option<FullEvalDetails>,
    label: TranspositionLabel,
    of_hash: u64,
    tac_sig: u64,
}

#[allow(clippy::too_many_arguments)]
fn prepare_staged_candidate(
    scratch: &mut WorkerScratch,
    task: &ActionTask,
    has_extra_end_turn: bool,
    check_local_choice_tt: bool,
    inherit_lookahead: bool,
    use_choice_slab: bool,
    defer_pack: bool,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
) -> Option<StagedCandidateFields> {
    if policy.brightest_flame_max_hp_loss_limit.is_some()
        && !allows_brightest_flame(
            policy.brightest_flame_max_hp_loss_limit,
            root_baseline.initial_brightest_flame_max_hp_spent,
            root_baseline.brightest_flame_spent(&scratch.state),
        )
    {
        return None;
    }
    let mut final_extra_end = has_extra_end_turn;
    if !final_extra_end
        && policy.accelerations.enable_forced_end_turn_compression
        && !matches!(task.spec, ActionSpec::EndTurn | ActionSpec::TurnSetup)
        && scratch.state.is_in_progress
        && !scratch.state.won
        && scratch.state.pending.is_none()
        && scratch.state.player.phase == PlayerTurnPhase::Play
    {
        let has_card = has_any_playable_hand_card(&mut scratch.state, content);
        let has_potion = !has_card
            && policy.allows_any_potion()
            && has_any_usable_potion_with_root(
                &scratch.state,
                sensitivity,
                policy,
                Some(root_baseline),
                allow_paid_optional_potions,
                root_baseline.renewable_potion_shaped_rock,
            );
        if !has_card && !has_potion {
            clone_battle_state_into(&scratch.state, &mut scratch.pre_end_turn_state);
            match CombatEngine::end_player_turn(&mut scratch.state, content) {
                Ok(StepOutcome::Completed) | Ok(StepOutcome::CombatEnded { .. }) => {
                    if policy.brightest_flame_max_hp_loss_limit.is_some()
                        && !allows_brightest_flame(
                            policy.brightest_flame_max_hp_loss_limit,
                            root_baseline.initial_brightest_flame_max_hp_spent,
                            root_baseline.brightest_flame_spent(&scratch.state),
                        )
                    {
                        return None;
                    }
                    final_extra_end = true;
                }
                Ok(StepOutcome::NeedsChoice(_)) => {
                    std::mem::swap(&mut scratch.state, &mut scratch.pre_end_turn_state);
                }
                Err(err) => {
                    if should_abort_search_on_kernel_error(&err) {
                        scratch.record_fatal_error(err);
                        return None;
                    }
                    std::mem::swap(&mut scratch.state, &mut scratch.pre_end_turn_state);
                }
            }
        }
    }

    let fast_eval = evaluate_fast(&scratch.state, content, root_baseline, None);

    let (
        explicit_delta,
        optional_paid_count_delta,
        optional_paid_cost_delta,
        slot_cost_raw,
        ambergris_delta,
        slot_mask_bit,
        forced_mask_bit,
        forced_amb_delta,
    ) = match task.spec {
        ActionSpec::UsePotion {
            potion_id,
            is_generated,
            is_forced,
            optional_paid_cost_delta,
            optional_paid_count_delta,
            root_potion_slot_bit,
            forced_bit,
            ..
        } => {
            if is_generated {
                (1u16, 0u16, 0i32, 0i32, 0u16, 0u16, 0u64, 0u16)
            } else {
                let cost = if is_forced {
                    PotionValuationRegistry::strategic_hp_cost_for_root(
                        potion_id,
                        root_baseline.renewable_potion_shaped_rock,
                        root_baseline.initial_player_max_hp,
                        &policy.potion_hp_threshold_overrides,
                        &policy.pricing.potion_tier_cost,
                    )
                } else {
                    optional_paid_cost_delta
                };
                let amb = u16::from(potion_id == PotionId::Ambergris);
                let f_bit = forced_bit.filter(|&b| b < 64).map_or(0u64, |b| 1u64 << b);
                let newly_forced = f_bit != 0 && (task.parent_forced_used_mask & f_bit) == 0;
                (
                    1u16,
                    optional_paid_count_delta,
                    optional_paid_cost_delta,
                    cost,
                    amb,
                    root_potion_slot_bit,
                    f_bit,
                    if newly_forced { amb } else { 0 },
                )
            }
        }
        _ => (0u16, 0u16, 0i32, 0i32, 0u16, 0u16, 0u64, 0u16),
    };

    let after_filled = scratch
        .state
        .player
        .potion_slots
        .iter()
        .filter(|s| s.is_some())
        .count() as i32;
    let total_consumed = (i32::from(task.parent_filled_potions) - after_filled).max(0);
    let auto_delta = (total_consumed - i32::from(explicit_delta)).max(0) as u16;

    let potion_count = task.parent_potion_count + explicit_delta + auto_delta;
    let explicit_potion_count = task.parent_explicit_potion_count + explicit_delta;
    let optional_paid_potion_count =
        task.parent_optional_paid_potion_count + optional_paid_count_delta;
    let automatic_potion_count = task.parent_automatic_potion_count + auto_delta;
    let used_potion_slot_mask = task.parent_used_potion_slot_mask | slot_mask_bit;
    let potion_strategic_cost = task.parent_potion_cost + slot_cost_raw;
    let optional_paid_potion_cost =
        task.parent_optional_paid_potion_cost + optional_paid_cost_delta;
    let ambergris_count = task.parent_ambergris_count + ambergris_delta;
    let forced_used_mask = task.parent_forced_used_mask | forced_mask_bit;
    let forced_ambergris_count = task.parent_forced_ambergris_count + forced_amb_delta;
    let action_count = task.parent_action_count + 1 + u16::from(final_extra_end);
    let turn = scratch.state.player.turn_number;
    let turn_completed = matches!(task.spec, ActionSpec::EndTurn)
        || final_extra_end
        || turn > task.parent_turn;
    let is_terminal = !scratch.state.is_in_progress
        || fast_eval.won
        || fast_eval.player_dead
        || fast_eval.is_event_defeat
        || turn - root_baseline.start_turn_number >= policy.max_turns;

    let net_potion_cost_centi = PotionUsePolicy::compute_net_potion_opportunity_cost_from_raw_centi(
        root_baseline.paid_raw_cost_centi(used_potion_slot_mask, optional_paid_potion_cost),
        optional_paid_potion_count as i32,
        fast_eval.alchemize_count as i32,
        fast_eval.empty_potion_slots as i32,
        root_baseline,
    );

    let trace_hash = if crate::ref_trace::enabled() {
        Some(hash_canonical_key(&scratch.state))
    } else {
        None
    };
    let trace_of = if trace_hash.is_some() {
        nonzero_sig(crate::packer::hash_order_free_key(&scratch.state).0 as u64)
    } else {
        0
    };
    if !is_terminal
        && policy.accelerations.enable_closure_pruning
        && frozen_incumbent.is_pruned(
            cert,
            root_baseline,
            fast_eval.player_hp,
            fast_eval.player_max_hp,
            fast_eval.death_save_hp_restored,
            fast_eval.death_save_use_count,
            fast_eval.feed_count,
            fast_eval.won,
            fast_eval.player_dead,
            turn,
            optional_paid_potion_count as usize,
            explicit_potion_count as usize,
            net_potion_cost_centi,
            policy.theft_policy == SolverTheftPolicy::PreserveResources,
            scratch.state.player.gold,
        )
    {
        scratch.incumbent_pruned += 1;
        if let Some(h) = trace_hash {
            crate::ref_trace::record_stage2(h, trace_of, "incumbentPruned");
        }
        return None;
    }

    let state_hash = trace_hash.unwrap_or_else(|| hash_canonical_key(&scratch.state));
    if check_local_choice_tt && !scratch.try_insert_local_choice_tt(state_hash) {
        if trace_hash.is_some() {
            crate::ref_trace::record_stage2(state_hash, trace_of, "localChoiceDup");
        }
        return None;
    }
    if !is_terminal {
        tt.prefetch(state_hash);
    }
    let full_eval = if !is_terminal {
        let mut full = evaluate_full_details_cached(
            &scratch.state,
            content,
            &fast_eval,
            root_baseline,
            Some(&mut scratch.eval_intent_cache),
        );
        full.beam_rank_score = compute_beam_rank_score_with_centi(
            &fast_eval,
            &full,
            root_baseline,
            profile.base_score_only,
            profile.boss_tempo_hp_pricing,
            profile.beam_weight_perturbation,
            eval_mode,
            net_potion_cost_centi,
            action_count,
        );
        if inherit_lookahead && !turn_completed && task.parent_has_choice_lookahead {
            full.has_choice_lookahead = true;
            full.choice_lookahead_score = task.parent_choice_lookahead_score;
        }
        Some(full)
    } else {
        None
    };

    let tt_score = full_eval
        .as_ref()
        .map_or(fast_eval.base_score, |f| f.beam_rank_score);
    let label = TranspositionLabel::new(
        forced_used_mask,
        fast_eval.death_save_use_count,
        potion_count,
        optional_paid_potion_cost,
        0,
        fast_eval.cumulative_hp_lost,
        action_count,
        tt_score,
    );

    if trace_hash.is_some() {
        if let Some((p, eq)) = crate::ref_trace::lookup2(state_hash, trace_of) {
            crate::ref_trace::record(
                p,
                crate::ref_trace::RefEvent {
                    stage: if is_terminal { "genTerminal" } else { "gen" },
                    beam_rank_score: Some(tt_score),
                    potion_count: Some(u32::from(potion_count)),
                    equiv: eq.then_some(true),
                    ..Default::default()
                },
            );
        }
    }
    if !is_terminal && tt.probe_dominated(state_hash, &label) {
        scratch.tt_probe_pruned += 1;
        if trace_hash.is_some() {
            crate::ref_trace::record_stage2(state_hash, trace_of, "ttDominated");
        }
        return None;
    }

    let (state_slab_idx, state_off, state_len) = if is_terminal || defer_pack {
        (0, 0, 0)
    } else {
        pack_state(&scratch.state, &mut scratch.pack_buf);
        if use_choice_slab {
            scratch.choice_slab.alloc_slice(&scratch.pack_buf)
        } else {
            scratch.slab.alloc_slice(&scratch.pack_buf)
        }
    };

    let (of_hash, tac_sig) = if clone_sigs_wanted(policy) || trace_hash.is_some() {
        let of = if trace_of != 0 {
            trace_of
        } else if policy.clone_signature == crate::CloneSignatureKind::OrderFree {
            nonzero_sig(crate::packer::hash_order_free_key(&scratch.state).0 as u64)
        } else {
            0
        };
        let tac = if trace_hash.is_some() || policy.clone_signature == crate::CloneSignatureKind::Tactical {
            tactical_signature(
                &fast_eval,
                full_eval.as_ref(),
                turn,
                used_potion_slot_mask,
                potion_count,
                root_baseline,
                policy,
            )
        } else {
            0
        };
        (of, tac)
    } else {
        (0, 0)
    };

    Some(StagedCandidateFields {
        has_extra_end_turn: final_extra_end,
        state_slab_idx,
        state_off,
        state_len,
        state_hash,
        turn,
        turn_completed,
        action_count,
        potion_count,
        explicit_potion_count,
        optional_paid_potion_count,
        automatic_potion_count,
        used_potion_slot_mask,
        potion_strategic_cost,
        optional_paid_potion_cost,
        ambergris_count,
        forced_used_mask,
        forced_ambergris_count,
        is_terminal,
        fast_eval,
        full_eval,
        label,
        of_hash,
        tac_sig,
    })
}

/// 是否要给候选算克隆签名（克隆上限开着）。
#[inline]
fn clone_sigs_wanted(policy: &SearchPolicy) -> bool {
    policy.mid_turn_clone_cap > 0 || policy.boundary_clone_cap > 0
}

#[inline]
fn nonzero_sig(x: u64) -> u64 {
    if x == 0 { 1 } else { x }
}

#[inline]
fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    x = (x ^ (x >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    x ^ (x >> 31)
}

/// 照上游 C# `HotBeamRetention.ComputeTacticalSignature` 的字段算的战术签名（不看节点号与牌堆次序）：
/// 回合、用过的药水栏 / 瓶数、复活次数、存活 / 复活中敌人数、能量、累计受伤 / 回血、生命、敌血、
/// 最大生命差、有效防御、选择余地、可打出手牌数、铺垫、铺场、暗球、毒 / 灾厄；有成长 / 遗物目标、
/// 保资源时另加相应字段。终局候选（没有完整评估）给 0（不受上限约束）。
fn tactical_signature(
    f: &FastEvalSummary,
    full: Option<&FullEvalDetails>,
    turn: i32,
    used_potion_slot_mask: u16,
    potion_count: u16,
    root: &RootEvalBaseline,
    policy: &SearchPolicy,
) -> u64 {
    let Some(full) = full else { return 0 };
    let w0 = (turn as u8 as u64)
        | ((used_potion_slot_mask as u64) << 8)
        | (((potion_count as u8) as u64) << 24)
        | (((f.death_save_use_count as u8) as u64) << 32)
        | (((f.alive_enemy_count as u8) as u64) << 40)
        | (((f.reviving_enemy_count as u8) as u64) << 48)
        | (((f.energy as u8) as u64) << 56);
    let w1 = (f.cumulative_hp_lost as u32 as u64) | ((f.recovered_hp as u32 as u64) << 32);
    let w2 = (f.player_hp as u32 as u64) | ((f.enemy_hp as u32 as u64) << 32);
    let w3 = ((f.player_max_hp - root.initial_player_max_hp) as u16 as u64)
        | ((full.effective_defense as u16 as u64) << 16)
        | (((full.playable_card_count + full.next_turn_draw) as u16 as u64) << 32)
        | ((full.playable_card_count as u16 as u64) << 48);
    let w4 = (full.setup_score as u32 as u64) | ((full.board_investment as u32 as u64) << 32);
    let w5 = (full.max_dark_evoke as u32 as u64) | ((full.total_poison_and_doom as u32 as u64) << 32);
    let mut h = 0xD1B5_4A32_D192_ED03u64;
    for w in [w0, w1, w2, w3, w4, w5] {
        h = splitmix64(h ^ w);
    }
    if policy.theft_policy == SolverTheftPolicy::PreserveResources {
        h = splitmix64(h ^ ((f.outstanding_stolen as u16 as u64) | (u64::from(f.forfeits_gold) << 16)));
    }
    if !root.ignore_long_term_rewards && !root.effective_growth_budgets.is_zero() {
        h = splitmix64(
            h ^ ((f.growth_hp_credit as u16 as u64)
                | ((f.growth_reward_count as u8 as u64) << 16)
                | ((f.alchemize_count as u64) << 32)
                | ((f.feed_count as u64) << 40)),
        );
    }
    if !root.ignore_long_term_rewards && !root.active_relic_targets.is_empty() {
        h = splitmix64(
            h ^ ((f.strategic_hp_credit as u16 as u64) | ((f.strategy_goal_count as u16 as u64) << 16)),
        );
    }
    nonzero_sig(h)
}

#[inline]
fn rare_eval_opt(f: &FastEvalSummary) -> Option<RareNodeEval> {
    if f.growth_rewards.is_zero() && f.relic_eval.target_mask == 0 {
        None
    } else {
        Some(RareNodeEval {
            growth_rewards: f.growth_rewards,
            relic_eval: f.relic_eval,
        })
    }
}

#[inline]
fn choice_probe_limits(
    profile: &SolverSearchProfile,
    first_pile: PileType,
    is_end_turn: bool,
    is_turn_setup: bool,
) -> (bool, usize) {
    let max_branches = if is_turn_setup {
        profile.beam_width.max(64).min(CHOICE_RESOLVED_CAPACITY)
    } else if first_pile == PileType::Hand {
        profile.max_hand_choice_branches_per_action
    } else {
        profile.max_pile_choice_branches_per_action
    }
    .max(1);
    let is_delayed_or_end_turn = is_end_turn
        || is_turn_setup
        || matches!(
            first_pile,
            PileType::Draw | PileType::Discard | PileType::Exhaust
        );
    (is_delayed_or_end_turn, max_branches)
}

#[allow(clippy::too_many_arguments)]
fn finalize_candidate(
    scratch: &mut WorkerScratch,
    task: &ActionTask,
    action: CompactAction,
    por_key: u64,
    has_extra_end_turn: bool,
    choices: &[SmallVec<[usize; 8]>],
    choice_ord: u32,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
) {
    let Some(s) = prepare_staged_candidate(
        scratch,
        task,
        has_extra_end_turn,
        false,
        choices.is_empty(),
        false,
        false,
        content,
        root_baseline,
        policy,
        profile,
        cert,
        frozen_incumbent,
        tt,
        sensitivity,
        allow_paid_optional_potions,
        eval_mode,
    ) else {
        return;
    };

    let (choices_offset, choices_len) = scratch.staged_choices.push_choices(choices);
    let base_score = s.fast_eval.base_score;
    let rare_eval = rare_eval_opt(&s.fast_eval);
    let stored_fast = StoredFastEval::from(&s.fast_eval);
    let stored_full = s.full_eval.map(|f| f.to_stored());
    let fast_beam_score = stored_full
        .as_ref()
        .map_or(base_score, |f| f.beam_rank_score);
    scratch.cand_shards.push(if s.is_terminal {
        u16::MAX
    } else {
        s.state_hash.shard_index() as u16
    });
    scratch.cand_fast_meta.push(WorkerCandFastMeta {
        flags: u8::from(s.is_terminal) | (u8::from(s.turn_completed) << 1),
        potion_count: s.potion_count.min(u8::MAX as u16) as u8,
        explicit_potion_count: s.explicit_potion_count.min(u8::MAX as u16) as u8,
        _pad: [0; 5],
        beam_score: fast_beam_score,
    });
    scratch.candidates.push(WorkerCandidate {
        sort_key: (task.parent_rank, task.action_ord, choice_ord),
        parent_id: task.parent_id,
        action,
        por_key,
        has_extra_end_turn: s.has_extra_end_turn,
        choices_offset,
        choices_len,
        state_slab_idx: s.state_slab_idx,
        state_off: s.state_off,
        state_len: s.state_len,
        state_hash: s.state_hash,
        turn: s.turn,
        turn_completed: s.turn_completed,
        action_count: s.action_count,
        potion_count: s.potion_count,
        explicit_potion_count: s.explicit_potion_count,
        optional_paid_potion_count: s.optional_paid_potion_count,
        automatic_potion_count: s.automatic_potion_count,
        used_potion_slot_mask: s.used_potion_slot_mask,
        potion_strategic_cost: s.potion_strategic_cost,
        optional_paid_potion_cost: s.optional_paid_potion_cost,
        ambergris_count: s.ambergris_count,
        forced_used_mask: s.forced_used_mask,
        forced_ambergris_count: s.forced_ambergris_count,
        is_terminal: s.is_terminal,
        base_score,
        fast_eval: stored_fast,
        full_eval: stored_full,
        rare_eval,
        label: s.label,
        of_hash: s.of_hash,
        tac_sig: s.tac_sig,
    });
}

fn replay_deferred_choice_state_from_arena(
    paused_base: &BattleState,
    dst: &mut BattleState,
    choice_arena: &ChoiceArena,
    choices_offset: u32,
    choices_len: u8,
    has_extra_end_turn: bool,
    content: &dyn ContentDispatcher,
) -> bool {
    clone_battle_state_into(paused_base, dst);
    let mut sel_buf: SmallVec<[usize; 16]> = SmallVec::new();
    for step_idx in 0..(choices_len as usize) {
        choice_arena.copy_step_indices(choices_offset, step_idx, &mut sel_buf);
        if CombatEngine::resume_choice(dst, content, &sel_buf).is_err() {
            return false;
        }
    }
    if has_extra_end_turn {
        match CombatEngine::end_player_turn(dst, content) {
            Ok(StepOutcome::Completed) | Ok(StepOutcome::CombatEnded { .. }) => {}
            _ => return false,
        }
    }
    true
}

#[allow(clippy::too_many_arguments)]
fn stage_resolved_choice(
    scratch: &mut WorkerScratch,
    task: &ActionTask,
    action: CompactAction,
    por_key: u64,
    choices: &[SmallVec<[usize; 8]>],
    is_delayed_or_end_turn: bool,
    max_branches: usize,
    defer_pack: bool,
    likely_runs_mini_rollout: bool,
    static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    probe_cache: &mut ProbeCacheAccess<'_>,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
) {
    let Some(s) = prepare_staged_candidate(
        scratch,
        task,
        false,
        true,
        false,
        true,
        defer_pack,
        content,
        root_baseline,
        policy,
        profile,
        cert,
        frozen_incumbent,
        tt,
        sensitivity,
        allow_paid_optional_potions,
        eval_mode,
    ) else {
        return;
    };

    let (choices_offset, choices_len) = scratch.choice_staging_choices.push_choices(choices);
    let already_resolved = scratch.choice_resolved.len();
    let should_probe_in_mem = !s.is_terminal
        && (likely_runs_mini_rollout
            || (is_delayed_or_end_turn && already_resolved >= 1)
            || (!is_delayed_or_end_turn && already_resolved >= max_branches));
    let (
        lookahead_score,
        lookahead_hp_lost,
        lookahead_board_investment,
        has_lookahead,
        lookahead_victory,
    ) = if should_probe_in_mem {
        let probe_opt = if s.state_len > 0 {
            let packed_fallback =
                scratch
                    .choice_slab
                    .get(s.state_slab_idx, s.state_off, s.state_len);
            evaluate_choice_probe_in_place(
                &mut scratch.choice_probe_ws,
                &mut scratch.state,
                packed_fallback,
                s.state_hash,
                probe_cache,
                static_ctx,
                content,
                root_baseline,
                profile,
                eval_mode,
                1,
                s.optional_paid_potion_cost,
                s.optional_paid_potion_count as usize,
                s.action_count,
            )
        } else {
            let paused_base = &scratch.choice_paused_states[0];
            let arena_ref = &scratch.choice_staging_choices;
            let has_extra_end = s.has_extra_end_turn;
            evaluate_choice_probe_in_place_with_restore(
                &mut scratch.choice_probe_ws,
                &mut scratch.state,
                |st| {
                    replay_deferred_choice_state_from_arena(
                        paused_base,
                        st,
                        arena_ref,
                        choices_offset,
                        choices_len,
                        has_extra_end,
                        content,
                    )
                },
                s.state_hash,
                probe_cache,
                content,
                root_baseline,
                profile,
                eval_mode,
                1,
                s.optional_paid_potion_cost,
                s.optional_paid_potion_count as usize,
                s.action_count,
            )
        };
        if let Some(probe) = probe_opt {
            let encoded = encode_choice_probe_rank_score(&probe);
            (
                encoded,
                probe.hp_lost,
                probe.board_investment,
                true,
                probe.is_victory,
            )
        } else {
            (
                0.0,
                s.fast_eval.cumulative_hp_lost,
                s.full_eval.as_ref().map_or(0, |f| f.board_investment),
                false,
                s.fast_eval.won,
            )
        }
    } else {
        (
            0.0,
            s.fast_eval.cumulative_hp_lost,
            s.full_eval.as_ref().map_or(0, |f| f.board_investment),
            false,
            s.fast_eval.won,
        )
    };

    let terminal_probe_score = if s.is_terminal {
        let net_potion_cost_centi =
            PotionUsePolicy::compute_net_potion_opportunity_cost_centi(
                s.optional_paid_potion_cost,
                s.optional_paid_potion_count as i32,
                s.fast_eval.alchemize_count as i32,
                s.fast_eval.empty_potion_slots as i32,
                root_baseline,
            );
        compute_beam_rank_score_with_centi(
            &s.fast_eval,
            &FullEvalDetails::default(),
            root_baseline,
            profile.base_score_only,
            profile.boss_tempo_hp_pricing,
            profile.beam_weight_perturbation,
            eval_mode,
            net_potion_cost_centi,
            s.action_count,
        )
    } else {
        0.0
    };
    let base_score = s.fast_eval.base_score;
    let rare_eval = rare_eval_opt(&s.fast_eval);
    let stored_fast = StoredFastEval::from(&s.fast_eval);
    let stored_full = s.full_eval.map(|f| f.to_stored());
    scratch.choice_resolved.push(ResolvedChoiceCandidate {
        choices_offset,
        choices_len,
        action,
        por_key,
        has_extra_end_turn: s.has_extra_end_turn,
        state_slab_idx: s.state_slab_idx,
        state_off: s.state_off,
        state_len: s.state_len,
        state_hash: s.state_hash,
        turn: s.turn,
        turn_completed: s.turn_completed,
        action_count: s.action_count,
        potion_count: s.potion_count,
        explicit_potion_count: s.explicit_potion_count,
        optional_paid_potion_count: s.optional_paid_potion_count,
        automatic_potion_count: s.automatic_potion_count,
        used_potion_slot_mask: s.used_potion_slot_mask,
        potion_strategic_cost: s.potion_strategic_cost,
        optional_paid_potion_cost: s.optional_paid_potion_cost,
        ambergris_count: s.ambergris_count,
        forced_used_mask: s.forced_used_mask,
        forced_ambergris_count: s.forced_ambergris_count,
        is_terminal: s.is_terminal,
        base_score,
        fast_eval: stored_fast,
        full_eval: stored_full,
        rare_eval,
        label: s.label,
        of_hash: s.of_hash,
        tac_sig: s.tac_sig,
        terminal_probe_score,
        lookahead_score,
        lookahead_hp_lost,
        lookahead_board_investment,
        has_lookahead,
        lookahead_victory,
    });
}

#[allow(clippy::too_many_arguments)]
fn probe_choice_selection_1t(
    scratch: &mut WorkerScratch,
    _static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    profile: &SolverSearchProfile,
    eval_mode: EvalMode,
    probe_cache: &mut ProbeCacheAccess<'_>,
    task: &ActionTask,
    sel: &[usize],
) -> f64 {
    clone_battle_state_into(&scratch.choice_paused_states[0], &mut scratch.state);
    scratch.choice_replay_attempts += 1;
    scratch.transitions += 1;
    let mut out = match CombatEngine::resume_choice(&mut scratch.state, content, sel) {
        Ok(out) => out,
        Err(err) => {
            if should_abort_search_on_kernel_error(&err) {
                scratch.record_fatal_error(err);
            }
            return f64::NEG_INFINITY;
        }
    };
    let mut step_guard = 0usize;
    while let StepOutcome::NeedsChoice(sub_req) = out {
        step_guard += 1;
        if step_guard >= 4 || sub_req.candidates.is_empty() {
            if sub_req.min_count == 0 {
                scratch.choice_replay_attempts += 1;
                match CombatEngine::resume_choice(&mut scratch.state, content, &[]) {
                    Ok(next) => {
                        out = next;
                        continue;
                    }
                    Err(err) => {
                        if should_abort_search_on_kernel_error(&err) {
                            scratch.record_fatal_error(err);
                        }
                    }
                }
            }
            return f64::NEG_INFINITY;
        }
        let fallback_sel: SmallVec<[usize; 8]> = if sub_req.min_count == 0 {
            SmallVec::new()
        } else {
            let take = sub_req.min_count.min(sub_req.candidates.len());
            let start = sub_req.candidates.len() - take;
            (start..sub_req.candidates.len()).collect()
        };
        scratch.choice_replay_attempts += 1;
        let next = match CombatEngine::resume_choice(&mut scratch.state, content, &fallback_sel) {
            Ok(next) => next,
            Err(err) => {
                if should_abort_search_on_kernel_error(&err) {
                    scratch.record_fatal_error(err);
                }
                return f64::NEG_INFINITY;
            }
        };
        out = next;
    }

    let (opt_cost, opt_count) = match task.spec {
        ActionSpec::UsePotion {
            optional_paid_cost_delta,
            optional_paid_count_delta,
            ..
        } => (
            task.parent_optional_paid_potion_cost + optional_paid_cost_delta,
            task.parent_optional_paid_potion_count + optional_paid_count_delta,
        ),
        _ => (
            task.parent_optional_paid_potion_cost,
            task.parent_optional_paid_potion_count,
        ),
    };
    let state_hash = hash_canonical_key(&scratch.state);
    let paused_base = &scratch.choice_paused_states[0];
    let mut restore_fatal: Option<KernelError> = None;
    let probe_opt = evaluate_choice_probe_in_place_with_restore(
        &mut scratch.choice_probe_ws,
        &mut scratch.state,
        |s| {
            clone_battle_state_into(paused_base, s);
            let mut re_out = match CombatEngine::resume_choice(s, content, sel) {
                Ok(out) => out,
                Err(err) => {
                    if should_abort_search_on_kernel_error(&err) {
                        restore_fatal = Some(err);
                    }
                    return false;
                }
            };
            let mut re_guard = 0usize;
            while let StepOutcome::NeedsChoice(sub_req) = re_out {
                re_guard += 1;
                if re_guard >= 4 || sub_req.candidates.is_empty() {
                    if sub_req.min_count == 0 {
                        match CombatEngine::resume_choice(s, content, &[]) {
                            Ok(next) => {
                                re_out = next;
                                continue;
                            }
                            Err(err) => {
                                if should_abort_search_on_kernel_error(&err) {
                                    restore_fatal = Some(err);
                                }
                            }
                        }
                    }
                    return false;
                }
                let fallback_sel: SmallVec<[usize; 8]> = if sub_req.min_count == 0 {
                    SmallVec::new()
                } else {
                    let take = sub_req.min_count.min(sub_req.candidates.len());
                    let start = sub_req.candidates.len() - take;
                    (start..sub_req.candidates.len()).collect()
                };
                let next = match CombatEngine::resume_choice(s, content, &fallback_sel) {
                    Ok(next) => next,
                    Err(err) => {
                        if should_abort_search_on_kernel_error(&err) {
                            restore_fatal = Some(err);
                        }
                        return false;
                    }
                };
                re_out = next;
            }
            true
        },
        state_hash,
        probe_cache,
        content,
        root_baseline,
        profile,
        eval_mode,
        1,
        opt_cost,
        opt_count as usize,
        task.parent_action_count + 1,
    );
    if let Some(err) = restore_fatal {
        scratch.record_fatal_error(err);
        return f64::NEG_INFINITY;
    }
    let Some(probe) = probe_opt else {
        return f64::NEG_INFINITY;
    };
    encode_choice_probe_rank_score(&probe)
}

#[allow(clippy::too_many_arguments)]
fn screen_high_branching_multi_pick(
    scratch: &mut WorkerScratch,
    choices_so_far: &mut SmallVec<[SmallVec<[usize; 8]>; 2]>,
    task: &ActionTask,
    action: CompactAction,
    por_key: u64,
    is_delayed_or_end_turn: bool,
    is_turn_setup: bool,
    max_branches: usize,
    static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    probe_cache: &mut ProbeCacheAccess<'_>,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
    req: &sts2_kernel::continuation::ChoiceRequest,
) -> bool {
    let n = req.candidates.len();
    let mut groups: SmallVec<[(usize, SmallVec<[usize; 4]>); 24]> = SmallVec::new();
    if policy.accelerations.enable_multiset_choice_dedup {
        let mut keys: SmallVec<[HandCardEquivKey; 24]> = SmallVec::with_capacity(n);
        for i in 0..n {
            let k = card_equiv_key(
                &mut scratch.choice_paused_states[0],
                content,
                req.candidates[i],
            );
            if let Some(pos) = keys.iter().position(|&ek| ek == k) {
                groups[pos].1.push(i);
            } else {
                keys.push(k);
                groups.push((i, smallvec::smallvec![i]));
            }
        }
    } else {
        for i in 0..n {
            groups.push((i, smallvec::smallvec![i]));
        }
    }

    let distinct_n = groups.len();
    let is_optional_multi = req.min_count == 0 && req.max_count > 1 && distinct_n > 6;
    let is_fixed_k_multi =
        req.min_count > 1 && req.max_count >= req.min_count && distinct_n > 10;
    if !is_optional_multi && !is_fixed_k_multi {
        return false;
    }

    if is_optional_multi {
        let mut scores = std::mem::take(&mut scratch.marginal_scores);
        let mut order = std::mem::take(&mut scratch.marginal_order);
        scores.clear();
        order.clear();
        scores.reserve(distinct_n);
        order.reserve(distinct_n);
        for g in 0..distinct_n {
            if scratch.fatal_error.is_some() {
                break;
            }
            let rep = groups[g].0;
            let sc = probe_choice_selection_1t(
                scratch,
                static_ctx,
                content,
                root_baseline,
                profile,
                eval_mode,
                probe_cache,
                task,
                &[rep],
            );
            scores.push(sc);
            order.push(g);
        }
        if scratch.fatal_error.is_some() {
            scratch.marginal_scores = scores;
            scratch.marginal_order = order;
            return true;
        }
        order.sort_unstable_by(|&a, &b| scores[b].total_cmp(&scores[a]).then_with(|| a.cmp(&b)));

        let mut greedy_flat: SmallVec<[usize; 24]> = SmallVec::new();
        for &g in &order {
            greedy_flat.extend_from_slice(&groups[g].1);
        }
        let max_greedy = greedy_flat.len().min(req.max_count).min(15);
        for subset_size in 7..=max_greedy {
            if scratch.fatal_error.is_some()
                || scratch.choice_resolved.len() >= CHOICE_RESOLVED_CAPACITY
            {
                break;
            }
            let mut sel: SmallVec<[usize; 8]> = greedy_flat[..subset_size].iter().copied().collect();
            sel.sort_unstable();
            clone_battle_state_into(&scratch.choice_paused_states[0], &mut scratch.state);
            scratch.choice_replay_attempts += 1;
            scratch.transitions += 1;
            let outcome = match CombatEngine::resume_choice(&mut scratch.state, content, &sel) {
                Ok(outcome) => outcome,
                Err(err) => {
                    if should_abort_search_on_kernel_error(&err) {
                        scratch.record_fatal_error(err);
                        break;
                    }
                    continue;
                }
            };
            choices_so_far.push(sel);
            match outcome {
                StepOutcome::Completed | StepOutcome::CombatEnded { .. } => {
                    stage_resolved_choice(
                        scratch,
                        task,
                        action,
                        por_key,
                        choices_so_far.as_slice(),
                        is_delayed_or_end_turn,
                        max_branches,
                        !is_turn_setup,
                        true,
                        static_ctx,
                        content,
                        root_baseline,
                        policy,
                        profile,
                        cert,
                        frozen_incumbent,
                        tt,
                        probe_cache,
                        sensitivity,
                        allow_paid_optional_potions,
                        eval_mode,
                    );
                }
                StepOutcome::NeedsChoice(_) => {
                    if allows_brightest_flame(
                        policy.brightest_flame_max_hp_loss_limit,
                        root_baseline.initial_brightest_flame_max_hp_spent,
                        root_baseline.brightest_flame_spent(&scratch.state),
                    ) {
                        clone_battle_state_into(
                            &scratch.state,
                            &mut scratch.choice_paused_states[1],
                        );
                        resolve_choices_recursive(
                            scratch,
                            choices_so_far,
                            1,
                            task,
                            action,
                            por_key,
                            is_delayed_or_end_turn,
                            is_turn_setup,
                            max_branches,
                            static_ctx,
                            content,
                            root_baseline,
                            policy,
                            profile,
                            cert,
                            frozen_incumbent,
                            tt,
                            probe_cache,
                            sensitivity,
                            allow_paid_optional_potions,
                            eval_mode,
                        );
                    }
                }
            }
            choices_so_far.pop();
        }

        let keep_groups = 6.min(distinct_n);
        let mut kept_orig: SmallVec<[usize; 24]> = SmallVec::new();
        for &g in &order[..keep_groups] {
            kept_orig.extend_from_slice(&groups[g].1);
        }
        kept_orig.sort_unstable();
        kept_orig.dedup();
        scratch.marginal_scores = scores;
        scratch.marginal_order = order;
        if scratch.fatal_error.is_some() {
            return true;
        }

        let mut sub_req = req.clone();
        sub_req.candidates = kept_orig.iter().map(|&idx| req.candidates[idx]).collect();
        sub_req.max_count = sub_req.max_count.min(kept_orig.len());
        let mut sub_choices = std::mem::take(&mut scratch.choice_enum_bufs[0]);
        let mut enum_scratch = std::mem::take(&mut scratch.choice_enum_scratch);
        enumerate_canonical_choices_with_scratch(
            &mut scratch.choice_paused_states[0],
            content,
            &sub_req,
            CHOICE_RESOLVED_CAPACITY,
            policy.accelerations.enable_multiset_choice_dedup,
            &mut enum_scratch,
            &mut sub_choices,
        );
        scratch.choice_enum_scratch = enum_scratch;
        for v in &mut sub_choices {
            for j in v.iter_mut() {
                *j = kept_orig[*j];
            }
            v.sort_unstable();
        }
        scratch.choice_enum_bufs[0] = sub_choices;
        return true;
    }

    // Fixed-k multi-pick (distinct_n > 10)
    let k = req.min_count.min(n);
    let mut tail_anchors: SmallVec<[usize; 8]> = SmallVec::new();
    for g in (0..distinct_n).rev().take(k + 1) {
        tail_anchors.push(groups[g].0);
    }
    let mut head_anchors: SmallVec<[usize; 8]> = SmallVec::new();
    for cand_g in [
        0usize,
        distinct_n / 2,
        1usize,
        (distinct_n / 2) + 1,
        2usize,
        (distinct_n / 2) + 2,
    ] {
        if cand_g < distinct_n {
            let rep = groups[cand_g].0;
            if !head_anchors.contains(&rep) {
                head_anchors.push(rep);
            }
        }
    }

    let build_k_selection = |pivot: usize, anchors: &[usize]| -> SmallVec<[usize; 8]> {
        let mut sel: SmallVec<[usize; 8]> = SmallVec::new();
        sel.push(pivot);
        for &a in anchors {
            if sel.len() >= k {
                break;
            }
            if !sel.contains(&a) {
                sel.push(a);
            }
        }
        for idx in 0..n {
            if sel.len() >= k {
                break;
            }
            if !sel.contains(&idx) {
                sel.push(idx);
            }
        }
        sel.sort_unstable();
        sel
    };

    let mut scores = std::mem::take(&mut scratch.marginal_scores);
    let mut order = std::mem::take(&mut scratch.marginal_order);
    let mut probed_sels = std::mem::take(&mut scratch.probed_sels);
    scores.clear();
    order.clear();
    probed_sels.clear();
    scores.reserve(distinct_n);
    order.reserve(distinct_n);

    let mut probe_cached_sel =
        |scratch: &mut WorkerScratch, sel: &SmallVec<[usize; 8]>| -> f64 {
            if let Some(&(_, sc, rep_d, trans_d)) =
                probed_sels.iter().find(|(s, _, _, _)| s == sel)
            {
                scratch.choice_replay_attempts += rep_d;
                scratch.transitions += trans_d;
                return sc;
            }
            let rep_before = scratch.choice_replay_attempts;
            let trans_before = scratch.transitions;
            let sc = probe_choice_selection_1t(
                scratch,
                static_ctx,
                content,
                root_baseline,
                profile,
                eval_mode,
                probe_cache,
                task,
                sel,
            );
            probed_sels.push((
                sel.clone(),
                sc,
                scratch.choice_replay_attempts - rep_before,
                scratch.transitions - trans_before,
            ));
            sc
        };

    // Round 1: tail vs head/mid anchors across distinct equivalence reps only
    for g in 0..distinct_n {
        if scratch.fatal_error.is_some() {
            break;
        }
        let rep = groups[g].0;
        let sel_tail = build_k_selection(rep, &tail_anchors);
        let s_tail = probe_cached_sel(scratch, &sel_tail);
        if scratch.fatal_error.is_some() {
            break;
        }
        let sel_head = build_k_selection(rep, &head_anchors);
        let s_head = probe_cached_sel(scratch, &sel_head);
        scores.push(s_tail.max(s_head));
        order.push(g);
    }
    if scratch.fatal_error.is_some() {
        probed_sels.clear();
        scratch.probed_sels = probed_sels;
        scratch.marginal_scores = scores;
        scratch.marginal_order = order;
        return true;
    }

    // Round 2: coordinate ascent against Round-1 MVP anchors (top 3 + last)
    order.sort_unstable_by(|&a, &b| scores[b].total_cmp(&scores[a]).then_with(|| a.cmp(&b)));
    let mut mvp_anchors: SmallVec<[usize; 8]> = SmallVec::new();
    for &g in order.iter().take(3) {
        mvp_anchors.push(groups[g].0);
    }
    if let Some(&last_g) = order.last() {
        let rep = groups[last_g].0;
        if !mvp_anchors.contains(&rep) {
            mvp_anchors.push(rep);
        }
    }
    for g in 0..distinct_n {
        if scratch.fatal_error.is_some() {
            break;
        }
        let sel_mvp = build_k_selection(groups[g].0, &mvp_anchors);
        let s_mvp = probe_cached_sel(scratch, &sel_mvp);
        if s_mvp > scores[g] {
            scores[g] = s_mvp;
        }
    }
    if scratch.fatal_error.is_some() {
        probed_sels.clear();
        scratch.probed_sels = probed_sels;
        scratch.marginal_scores = scores;
        scratch.marginal_order = order;
        return true;
    }
    order.sort_unstable_by(|&a, &b| scores[b].total_cmp(&scores[a]).then_with(|| a.cmp(&b)));

    let target_s = if k <= 2 {
        10
    } else if k == 3 {
        9
    } else {
        7
    };
    let cap_total = target_s.max(k.min(n)).min(n);
    let mut kept_orig: SmallVec<[usize; 16]> = SmallVec::new();
    for &g in order.iter().take(cap_total.min(distinct_n)) {
        kept_orig.push(groups[g].0);
    }
    if kept_orig.len() < cap_total {
        for &g in &order {
            for &idx in groups[g].1.iter().skip(1) {
                if kept_orig.len() >= cap_total {
                    break;
                }
                kept_orig.push(idx);
            }
            if kept_orig.len() >= cap_total {
                break;
            }
        }
    }
    probed_sels.clear();
    scratch.probed_sels = probed_sels;
    scratch.marginal_scores = scores;
    scratch.marginal_order = order;

    let mut sub_req = req.clone();
    sub_req.candidates = kept_orig.iter().map(|&idx| req.candidates[idx]).collect();
    sub_req.max_count = sub_req.max_count.min(kept_orig.len());
    let mut sub_choices = std::mem::take(&mut scratch.choice_enum_bufs[0]);
    let mut enum_scratch = std::mem::take(&mut scratch.choice_enum_scratch);
    enumerate_canonical_choices_with_scratch(
        &mut scratch.choice_paused_states[0],
        content,
        &sub_req,
        CHOICE_RESOLVED_CAPACITY,
        policy.accelerations.enable_multiset_choice_dedup,
        &mut enum_scratch,
        &mut sub_choices,
    );
    scratch.choice_enum_scratch = enum_scratch;
    for v in &mut sub_choices {
        for j in v.iter_mut() {
            *j = kept_orig[*j];
        }
        v.sort_unstable();
    }
    scratch.choice_enum_bufs[0] = sub_choices;
    true
}

#[allow(clippy::too_many_arguments)]
fn resolve_choices_recursive(
    scratch: &mut WorkerScratch,
    choices_so_far: &mut SmallVec<[SmallVec<[usize; 8]>; 2]>,
    depth: usize,
    task: &ActionTask,
    action: CompactAction,
    por_key: u64,
    is_delayed_or_end_turn: bool,
    is_turn_setup: bool,
    max_branches: usize,
    static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    probe_cache: &mut ProbeCacheAccess<'_>,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
) {
    if depth >= 4 || scratch.choice_resolved.len() >= CHOICE_RESOLVED_CAPACITY {
        return;
    }
    let need_screen = depth == 0
        && scratch.choice_paused_states[0]
            .pending
            .as_ref()
            .is_some_and(|p| {
                let req = &p.request;
                let n = req.candidates.len();
                (req.min_count == 0 && req.max_count > 1 && n > 6)
                    || (req.min_count > 1 && req.max_count >= req.min_count && n > 10)
            });
    let screened = if need_screen {
        let req = scratch.choice_paused_states[0]
            .pending
            .as_ref()
            .expect("pending checked above")
            .request
            .clone();
        screen_high_branching_multi_pick(
            scratch,
            choices_so_far,
            task,
            action,
            por_key,
            is_delayed_or_end_turn,
            is_turn_setup,
            max_branches,
            static_ctx,
            content,
            root_baseline,
            policy,
            profile,
            cert,
            frozen_incumbent,
            tt,
            probe_cache,
            sensitivity,
            allow_paid_optional_potions,
            eval_mode,
            &req,
        )
    } else {
        false
    };
    if scratch.fatal_error.is_some() {
        return;
    }

    if !screened {
        let Some(req) = scratch.choice_paused_states[depth]
            .pending
            .as_ref()
            .map(|p| p.request.clone())
        else {
            return;
        };
        let mut buf = std::mem::take(&mut scratch.choice_enum_bufs[depth]);
        let mut enum_scratch = std::mem::take(&mut scratch.choice_enum_scratch);
        enumerate_canonical_choices_with_scratch(
            &mut scratch.choice_paused_states[depth],
            content,
            &req,
            CHOICE_RESOLVED_CAPACITY,
            policy.accelerations.enable_multiset_choice_dedup,
            &mut enum_scratch,
            &mut buf,
        );
        scratch.choice_enum_scratch = enum_scratch;
        scratch.choice_enum_bufs[depth] = buf;
    }

    let choice_options = std::mem::take(&mut scratch.choice_enum_bufs[depth]);
    let num_options = choice_options.len();
    let is_expensive_hook_resume = scratch.choice_paused_states[depth]
        .pending
        .as_ref()
        .is_some_and(|p| {
            p.frames.iter().any(|f| {
                matches!(
                    f,
                    sts2_kernel::continuation::ContinuationFrame::AfterPlayerTurnStartResume { .. }
                        | sts2_kernel::continuation::ContinuationFrame::AfterAutoPostPlayResume { .. }
                        | sts2_kernel::continuation::ContinuationFrame::AfterAutoPostPlayPowerResume { .. }
                        | sts2_kernel::continuation::ContinuationFrame::EndTurnResume { .. }
                        | sts2_kernel::continuation::ContinuationFrame::EnemyTurnResume { .. }
                )
            })
        });
    for (opt_idx, sel) in choice_options.iter().enumerate() {
        if scratch.fatal_error.is_some()
            || scratch.choice_resolved.len() >= CHOICE_RESOLVED_CAPACITY
        {
            break;
        }
        let est_total_options = scratch.choice_resolved.len() + (num_options - opt_idx);
        let likely_runs_mini_rollout = if is_delayed_or_end_turn {
            est_total_options >= 2
        } else {
            est_total_options > max_branches
        };
        let defer_pack = if is_turn_setup
            || (is_expensive_hook_resume && est_total_options <= max_branches * 2)
        {
            false
        } else if est_total_options >= max_branches * 2 {
            true
        } else if est_total_options > max_branches {
            scratch.choice_resolved.len() >= max_branches
        } else {
            false
        };
        if depth > 0 && opt_idx + 1 == num_options {
            std::mem::swap(&mut scratch.choice_paused_states[depth], &mut scratch.state);
        } else {
            clone_battle_state_into(&scratch.choice_paused_states[depth], &mut scratch.state);
        }
        scratch.choice_replay_attempts += 1;
        scratch.transitions += 1;
        let outcome = match CombatEngine::resume_choice(&mut scratch.state, content, sel) {
            Ok(outcome) => outcome,
            Err(err) => {
                if should_abort_search_on_kernel_error(&err) {
                    scratch.record_fatal_error(err);
                    break;
                }
                continue;
            }
        };
        choices_so_far.push(sel.clone());
        match outcome {
            StepOutcome::Completed | StepOutcome::CombatEnded { .. } => {
                stage_resolved_choice(
                    scratch,
                    task,
                    action,
                    por_key,
                    choices_so_far.as_slice(),
                    is_delayed_or_end_turn,
                    max_branches,
                    defer_pack,
                    likely_runs_mini_rollout,
                    static_ctx,
                    content,
                    root_baseline,
                    policy,
                    profile,
                    cert,
                    frozen_incumbent,
                    tt,
                    probe_cache,
                    sensitivity,
                    allow_paid_optional_potions,
                    eval_mode,
                );
            }
            StepOutcome::NeedsChoice(_) => {
                if depth + 1 < 4
                    && allows_brightest_flame(
                        policy.brightest_flame_max_hp_loss_limit,
                        root_baseline.initial_brightest_flame_max_hp_spent,
                        root_baseline.brightest_flame_spent(&scratch.state),
                    )
                {
                    clone_battle_state_into(
                        &scratch.state,
                        &mut scratch.choice_paused_states[depth + 1],
                    );
                    resolve_choices_recursive(
                        scratch,
                        choices_so_far,
                        depth + 1,
                        task,
                        action,
                        por_key,
                        is_delayed_or_end_turn,
                        is_turn_setup,
                        max_branches,
                        static_ctx,
                        content,
                        root_baseline,
                        policy,
                        profile,
                        cert,
                        frozen_incumbent,
                        tt,
                        probe_cache,
                        sensitivity,
                        allow_paid_optional_potions,
                        eval_mode,
                    );
                }
            }
        }
        choices_so_far.pop();
    }
    scratch.choice_enum_bufs[depth] = choice_options;
}

#[cfg(any(debug_assertions, test))]
#[inline]
fn compare_resolved_choice(
    a: &ResolvedChoiceCandidate,
    b: &ResolvedChoiceCandidate,
    criterion: usize,
) -> std::cmp::Ordering {
    let score_of = |c: &ResolvedChoiceCandidate| -> f64 {
        c.full_eval
            .as_ref()
            .map_or(c.base_score, |f| f.beam_rank_score)
    };
    let board_of = |c: &ResolvedChoiceCandidate| -> i32 {
        c.full_eval.as_ref().map_or(0, |f| f.board_investment)
    };
    let opt_of = |c: &ResolvedChoiceCandidate| -> i32 {
        (c.fast_eval.energy as i32).max(0)
            + (c.fast_eval.stars as i32).max(0)
            + c.full_eval
                .as_ref()
                .map_or(0, |f| f.optionality_cards)
    };

    match criterion {
        1 => {
            let cmp = score_of(b).total_cmp(&score_of(a));
            if !cmp.is_eq() {
                return cmp;
            }
        }
        2 => {
            let cmp = a.lookahead_hp_lost.cmp(&b.lookahead_hp_lost);
            if !cmp.is_eq() {
                return cmp;
            }
            let cmp = a
                .fast_eval
                .cumulative_hp_lost
                .cmp(&b.fast_eval.cumulative_hp_lost);
            if !cmp.is_eq() {
                return cmp;
            }
        }
        3 => {
            let cmp = b.lookahead_board_investment.cmp(&a.lookahead_board_investment);
            if !cmp.is_eq() {
                return cmp;
            }
            let cmp = board_of(b).cmp(&board_of(a));
            if !cmp.is_eq() {
                return cmp;
            }
            let cmp = opt_of(b).cmp(&opt_of(a));
            if !cmp.is_eq() {
                return cmp;
            }
        }
        _ => {}
    }

    b.lookahead_victory
        .cmp(&a.lookahead_victory)
        .then_with(|| b.has_lookahead.cmp(&a.has_lookahead))
        .then_with(|| {
            if a.has_lookahead && b.has_lookahead {
                b.lookahead_score.total_cmp(&a.lookahead_score)
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .then_with(|| score_of(b).total_cmp(&score_of(a)))
        .then_with(|| a.state_hash.cmp(&b.state_hash))
}

#[derive(Clone, Copy)]
struct ChoiceSortKey {
    state_hash: StateHash,
    lookahead_score: f64,
    beam_score: f64,
    lookahead_hp_lost: i32,
    cum_hp_lost: i16,
    lookahead_board: i32,
    board: i32,
    opt: i32,
    flags: u8, // bit 0 = lookahead_victory, bit 1 = has_lookahead
}

impl ChoiceSortKey {
    #[inline(always)]
    fn from_candidate(c: &ResolvedChoiceCandidate) -> Self {
        let (beam_score, board, opt_cards) = match c.full_eval.as_ref() {
            Some(f) => (f.beam_rank_score, f.board_investment, f.optionality_cards),
            None => (c.base_score, 0, 0),
        };
        let opt = (c.fast_eval.energy as i32).max(0) + (c.fast_eval.stars as i32).max(0) + opt_cards;
        Self {
            state_hash: c.state_hash,
            lookahead_score: c.lookahead_score,
            beam_score,
            lookahead_hp_lost: c.lookahead_hp_lost,
            cum_hp_lost: c.fast_eval.cumulative_hp_lost,
            lookahead_board: c.lookahead_board_investment,
            board,
            opt,
            flags: u8::from(c.lookahead_victory) | (u8::from(c.has_lookahead) << 1),
        }
    }
}

#[inline(always)]
fn compare_choice_sort_key(
    a: &ChoiceSortKey,
    b: &ChoiceSortKey,
    criterion: usize,
) -> std::cmp::Ordering {
    match criterion {
        1 => {
            let cmp = b.beam_score.total_cmp(&a.beam_score);
            if !cmp.is_eq() {
                return cmp;
            }
        }
        2 => {
            let cmp = a.lookahead_hp_lost.cmp(&b.lookahead_hp_lost);
            if !cmp.is_eq() {
                return cmp;
            }
            let cmp = a.cum_hp_lost.cmp(&b.cum_hp_lost);
            if !cmp.is_eq() {
                return cmp;
            }
        }
        3 => {
            let cmp = b.lookahead_board.cmp(&a.lookahead_board);
            if !cmp.is_eq() {
                return cmp;
            }
            let cmp = b.board.cmp(&a.board);
            if !cmp.is_eq() {
                return cmp;
            }
            let cmp = b.opt.cmp(&a.opt);
            if !cmp.is_eq() {
                return cmp;
            }
        }
        _ => {}
    }

    let b_vic = (b.flags & 1) != 0;
    let a_vic = (a.flags & 1) != 0;
    let b_has = (b.flags & 2) != 0;
    let a_has = (a.flags & 2) != 0;
    b_vic
        .cmp(&a_vic)
        .then_with(|| b_has.cmp(&a_has))
        .then_with(|| {
            if a_has && b_has {
                b.lookahead_score.total_cmp(&a.lookahead_score)
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .then_with(|| b.beam_score.total_cmp(&a.beam_score))
        .then_with(|| a.state_hash.cmp(&b.state_hash))
}

#[allow(clippy::too_many_arguments)]
fn commit_resolved_choices(
    scratch: &mut WorkerScratch,
    task: &ActionTask,
    first_pile: PileType,
    is_end_turn: bool,
    is_turn_setup: bool,
    static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    profile: &SolverSearchProfile,
    eval_mode: EvalMode,
    probe_cache: &mut ProbeCacheAccess<'_>,
) {
    let resolved_count = scratch.choice_resolved.len();
    if resolved_count == 0 {
        return;
    }

    let max_branches = if is_turn_setup {
        profile.beam_width.max(64).min(CHOICE_RESOLVED_CAPACITY)
    } else if first_pile == PileType::Hand {
        profile.max_hand_choice_branches_per_action
    } else {
        profile.max_pile_choice_branches_per_action
    }
    .max(1);

    let is_delayed_or_end_turn = is_end_turn
        || is_turn_setup
        || matches!(
            first_pile,
            PileType::Draw | PileType::Discard | PileType::Exhaust
        );
    let run_mini_rollout =
        resolved_count >= 2 && (resolved_count > max_branches || is_delayed_or_end_turn);

    if run_mini_rollout {
        for i in 0..resolved_count {
            if scratch.choice_resolved[i].has_lookahead {
                let c = &mut scratch.choice_resolved[i];
                if !c.turn_completed {
                    let encoded = c.lookahead_score;
                    if let Some(fe) = c.full_eval.as_mut() {
                        fe.has_choice_lookahead = true;
                        fe.choice_lookahead_score = Some(encoded);
                    }
                }
                continue;
            }
            let (
                is_term,
                slab_idx,
                off,
                len,
                state_hash,
                opt_cost,
                opt_count,
                action_count,
                ch_off,
                ch_len,
                has_extra_end,
            ) = {
                let c = &scratch.choice_resolved[i];
                (
                    c.is_terminal,
                    c.state_slab_idx,
                    c.state_off,
                    c.state_len,
                    c.state_hash,
                    c.optional_paid_potion_cost,
                    c.optional_paid_potion_count,
                    c.action_count,
                    c.choices_offset,
                    c.choices_len,
                    c.has_extra_end_turn,
                )
            };
            let probe = if is_term {
                let c = &scratch.choice_resolved[i];
                ChoiceProbeResult {
                    score: c.terminal_probe_score,
                    hp_lost: c.fast_eval.cumulative_hp_lost as i32,
                    board_investment: 0,
                    is_victory: c.fast_eval.won(),
                    is_defeat: c.fast_eval.player_dead() || c.fast_eval.projected_player_hp <= 0,
                }
            } else if len > 0 {
                let state_bytes = scratch.choice_slab.get(slab_idx, off, len);
                let Some(probe) = evaluate_choice_probe_packed(
                    &mut scratch.choice_probe_ws,
                    state_bytes,
                    state_hash,
                    probe_cache,
                    static_ctx,
                    content,
                    root_baseline,
                    profile,
                    eval_mode,
                    1,
                    opt_cost,
                    opt_count as usize,
                    action_count,
                ) else {
                    continue;
                };
                probe
            } else {
                if !replay_deferred_choice_state_from_arena(
                    &scratch.choice_paused_states[0],
                    &mut scratch.state,
                    &scratch.choice_staging_choices,
                    ch_off,
                    ch_len,
                    has_extra_end,
                    content,
                ) {
                    continue;
                }
                let paused_base = &scratch.choice_paused_states[0];
                let arena_ref = &scratch.choice_staging_choices;
                let Some(probe) = evaluate_choice_probe_in_place_with_restore(
                    &mut scratch.choice_probe_ws,
                    &mut scratch.state,
                    |st| {
                        replay_deferred_choice_state_from_arena(
                            paused_base,
                            st,
                            arena_ref,
                            ch_off,
                            ch_len,
                            has_extra_end,
                            content,
                        )
                    },
                    state_hash,
                    probe_cache,
                    content,
                    root_baseline,
                    profile,
                    eval_mode,
                    1,
                    opt_cost,
                    opt_count as usize,
                    action_count,
                ) else {
                    continue;
                };
                probe
            };
            let encoded = encode_choice_probe_rank_score(&probe);
            let c = &mut scratch.choice_resolved[i];
            c.lookahead_score = encoded;
            c.lookahead_hp_lost = probe.hp_lost;
            c.lookahead_board_investment = probe.board_investment;
            c.lookahead_victory = probe.is_victory;
            c.has_lookahead = true;
            if !c.turn_completed {
                if let Some(fe) = c.full_eval.as_mut() {
                    fe.has_choice_lookahead = true;
                    fe.choice_lookahead_score = Some(encoded);
                }
            }
        }
    } else {
        for c in &mut scratch.choice_resolved[..resolved_count] {
            if c.has_lookahead {
                c.has_lookahead = false;
                c.lookahead_score = 0.0;
                c.lookahead_hp_lost = c.fast_eval.cumulative_hp_lost as i32;
                c.lookahead_board_investment =
                    c.full_eval.as_ref().map_or(0, |f| f.board_investment);
                c.lookahead_victory = c.fast_eval.won();
            }
        }
    }

    let mut keys: [std::mem::MaybeUninit<ChoiceSortKey>; CHOICE_RESOLVED_CAPACITY] =
        [const { std::mem::MaybeUninit::uninit() }; CHOICE_RESOLVED_CAPACITY];
    debug_assert!(resolved_count <= CHOICE_RESOLVED_CAPACITY);
    for (i, c) in scratch.choice_resolved[..resolved_count].iter().enumerate() {
        keys[i].write(ChoiceSortKey::from_candidate(c));
    }
    // SAFETY: `keys[..resolved_count]` was just initialized above.
    let keys = unsafe {
        std::slice::from_raw_parts(keys.as_ptr().cast::<ChoiceSortKey>(), resolved_count)
    };

    let mut selected_indices = [0usize; CHOICE_RESOLVED_CAPACITY];
    let mut selected_len = 0usize;
    if resolved_count <= max_branches {
        for i in 0..resolved_count {
            selected_indices[selected_len] = i;
            selected_len += 1;
        }
        selected_indices[..selected_len].sort_unstable_by(|&ia, &ib| {
            let ord = compare_choice_sort_key(&keys[ia], &keys[ib], 0);
            #[cfg(debug_assertions)]
            debug_assert_eq!(
                ord,
                compare_resolved_choice(
                    &scratch.choice_resolved[ia],
                    &scratch.choice_resolved[ib],
                    0
                )
            );
            ord
        });
    } else {
        let cap = max_branches.min(resolved_count);
        let primary_q = ((cap * 55 + 50) / 100).max(1);
        let immediate_q = if cap >= 4 { ((cap * 15) / 100).max(1) } else { 0 };
        let survival_q = if cap >= 3 { ((cap * 15) / 100).max(1) } else { 0 };
        let invest_q = cap.saturating_sub(primary_q + immediate_q + survival_q);

        #[cfg(debug_assertions)]
        let mut dbg_selected = [0usize; CHOICE_RESOLVED_CAPACITY];
        #[cfg(debug_assertions)]
        let mut dbg_selected_len = 0usize;
        #[cfg(debug_assertions)]
        {
            let mut marks = [false; CHOICE_RESOLVED_CAPACITY];
            for &(take, criterion) in &[
                (primary_q, 0),
                (immediate_q, 1),
                (survival_q, 2),
                (invest_q, 3),
                (cap, 0),
            ] {
                for _ in 0..take {
                    if dbg_selected_len >= cap {
                        break;
                    }
                    let mut best_i: Option<usize> = None;
                    for i in 0..resolved_count {
                        if marks[i] {
                            continue;
                        }
                        if best_i.is_none_or(|bi| {
                            let ord = compare_choice_sort_key(&keys[i], &keys[bi], criterion);
                            debug_assert_eq!(
                                ord,
                                compare_resolved_choice(
                                    &scratch.choice_resolved[i],
                                    &scratch.choice_resolved[bi],
                                    criterion
                                )
                            );
                            ord.is_lt()
                        }) {
                            best_i = Some(i);
                        }
                    }
                    let Some(bi) = best_i else { break };
                    marks[bi] = true;
                    dbg_selected[dbg_selected_len] = bi;
                    dbg_selected_len += 1;
                }
            }
            dbg_selected[..dbg_selected_len].sort_unstable_by(|&ia, &ib| {
                compare_choice_sort_key(&keys[ia], &keys[ib], 0)
            });
        }

        let mut rem = [0usize; CHOICE_RESOLVED_CAPACITY];
        for i in 0..resolved_count {
            rem[i] = i;
        }
        let mut rem_len = resolved_count;
        for &(take, criterion) in &[
            (primary_q, 0),
            (immediate_q, 1),
            (survival_q, 2),
            (invest_q, 3),
            (cap, 0),
        ] {
            let need = take.min(cap - selected_len).min(rem_len);
            if need == 0 {
                continue;
            }
            if need == 1 {
                let mut best_pos = 0usize;
                for p in 1..rem_len {
                    let ia = rem[p];
                    let ib = rem[best_pos];
                    if compare_choice_sort_key(&keys[ia], &keys[ib], criterion)
                        .then_with(|| ia.cmp(&ib))
                        .is_lt()
                    {
                        best_pos = p;
                    }
                }
                selected_indices[selected_len] = rem[best_pos];
                selected_len += 1;
                rem_len -= 1;
                rem[best_pos] = rem[rem_len];
            } else if need == rem_len {
                selected_indices[selected_len..selected_len + need].copy_from_slice(&rem[..need]);
                selected_len += need;
                break;
            } else {
                rem[..rem_len].select_nth_unstable_by(need - 1, |&ia, &ib| {
                    compare_choice_sort_key(&keys[ia], &keys[ib], criterion)
                        .then_with(|| ia.cmp(&ib))
                });
                selected_indices[selected_len..selected_len + need].copy_from_slice(&rem[..need]);
                selected_len += need;
                rem.copy_within(need..rem_len, 0);
                rem_len -= need;
            }
        }
        selected_indices[..selected_len].sort_unstable_by(|&ia, &ib| {
            compare_choice_sort_key(&keys[ia], &keys[ib], 0).then_with(|| ia.cmp(&ib))
        });
        #[cfg(debug_assertions)]
        debug_assert_eq!(
            &selected_indices[..selected_len],
            &dbg_selected[..dbg_selected_len]
        );
    }

    for (choice_ord, &idx) in selected_indices[..selected_len].iter().enumerate() {
        let cand = scratch.choice_resolved[idx];
        let (state_slab_idx, state_off, state_len) = if cand.is_terminal {
            (0, 0, 0)
        } else if cand.state_len > 0 {
            let bytes =
                scratch
                    .choice_slab
                    .get(cand.state_slab_idx, cand.state_off, cand.state_len);
            scratch.slab.alloc_slice(bytes)
        } else {
            let ok = replay_deferred_choice_state_from_arena(
                &scratch.choice_paused_states[0],
                &mut scratch.state,
                &scratch.choice_staging_choices,
                cand.choices_offset,
                cand.choices_len,
                cand.has_extra_end_turn,
                content,
            );
            debug_assert!(ok, "deferred choice replay failed in commit_resolved_choices");
            if !ok {
                continue;
            }
            #[cfg(debug_assertions)]
            debug_assert_eq!(
                hash_canonical_key(&scratch.state),
                cand.state_hash,
                "deferred choice replay state_hash diverged"
            );
            pack_state(&scratch.state, &mut scratch.pack_buf);
            scratch.slab.alloc_slice(&scratch.pack_buf)
        };
        let (choices_offset, choices_len) = scratch.staged_choices.extend_from_arena_slice(
            &scratch.choice_staging_choices,
            cand.choices_offset,
            cand.choices_len,
        );
        scratch.cand_shards.push(if cand.is_terminal {
            u16::MAX
        } else {
            cand.state_hash.shard_index() as u16
        });
        let fast_beam_score = cand
            .full_eval
            .as_ref()
            .map_or(cand.base_score, |f| f.beam_rank_score);
        scratch.cand_fast_meta.push(WorkerCandFastMeta {
            flags: u8::from(cand.is_terminal) | (u8::from(cand.turn_completed) << 1),
            potion_count: cand.potion_count.min(u8::MAX as u16) as u8,
            explicit_potion_count: cand.explicit_potion_count.min(u8::MAX as u16) as u8,
            _pad: [0; 5],
            beam_score: fast_beam_score,
        });
        scratch.candidates.push(WorkerCandidate {
            sort_key: (task.parent_rank, task.action_ord, choice_ord as u32),
            parent_id: task.parent_id,
            action: cand.action,
            por_key: cand.por_key,
            has_extra_end_turn: cand.has_extra_end_turn,
            choices_offset,
            choices_len,
            state_slab_idx,
            state_off,
            state_len,
            state_hash: cand.state_hash,
            turn: cand.turn,
            turn_completed: cand.turn_completed,
            action_count: cand.action_count,
            potion_count: cand.potion_count,
            explicit_potion_count: cand.explicit_potion_count,
            optional_paid_potion_count: cand.optional_paid_potion_count,
            automatic_potion_count: cand.automatic_potion_count,
            used_potion_slot_mask: cand.used_potion_slot_mask,
            potion_strategic_cost: cand.potion_strategic_cost,
            optional_paid_potion_cost: cand.optional_paid_potion_cost,
            ambergris_count: cand.ambergris_count,
            forced_used_mask: cand.forced_used_mask,
            forced_ambergris_count: cand.forced_ambergris_count,
            is_terminal: cand.is_terminal,
            base_score: cand.base_score,
            fast_eval: cand.fast_eval,
            full_eval: cand.full_eval,
            rare_eval: cand.rare_eval,
            label: cand.label,
            of_hash: cand.of_hash,
            tac_sig: cand.tac_sig,
        });
    }
    scratch.choice_resolved.clear();
}

/// 执行一个动作任务。探针缓存的暂存写入以任务序号 `(parent_rank, action_ord)` 为单位：
/// 任务开始时开一个暂存段、结束时关上，同一任务里后面的查询能看到前面的写入，别的任务看不到
/// （见 `ChoiceProbeStage`）。波次末用 [`merge_staged_probe_writes`] 合并。
#[allow(clippy::too_many_arguments)]
fn execute_action_from_parent(
    scratch: &mut WorkerScratch,
    parent_state: &BattleState,
    task: &ActionTask,
    static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    probe_cache: &mut ProbeCacheAccess<'_>,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
) {
    scratch
        .choice_probe_ws
        .stage
        .begin_unit((u64::from(task.parent_rank) << 32) | u64::from(task.action_ord));
    execute_action_from_parent_inner(
        scratch,
        parent_state,
        task,
        static_ctx,
        content,
        root_baseline,
        policy,
        profile,
        cert,
        frozen_incumbent,
        tt,
        probe_cache,
        sensitivity,
        allow_paid_optional_potions,
        eval_mode,
    );
    scratch.choice_probe_ws.stage.end_unit();
}

/// 波次（或整理任务批）结束：把各工作线程暂存的探针写入按任务序号排好、依次写进共享表。
/// 各线程内任务序号递增，排序用稳定排序，同一任务内保持产生次序。
fn merge_staged_probe_writes(probe_cache: &mut ChoiceProbeCache, scratches: &mut [WorkerScratch]) {
    let mut staged = Vec::new();
    for s in scratches.iter_mut() {
        s.choice_probe_ws.stage.drain_into(&mut staged);
    }
    if staged.is_empty() {
        return;
    }
    staged.sort_by_key(|e| e.0);
    probe_cache.merge_staged(&staged);
}

#[allow(clippy::too_many_arguments)]
fn execute_action_from_parent_inner(
    scratch: &mut WorkerScratch,
    parent_state: &BattleState,
    task: &ActionTask,
    static_ctx: &Arc<RootStaticContext>,
    content: &dyn ContentDispatcher,
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    probe_cache: &mut ProbeCacheAccess<'_>,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
) {
    clone_battle_state_into(parent_state, &mut scratch.state);

    let (action, por_key) = match task.spec {
        ActionSpec::TurnSetup => CompactAction::new(
            CompactActionKind::TurnSetup,
            task.parent_turn,
            PorActionClass::Barrier,
        ),
        ActionSpec::PlayCard {
            card_handle,
            target_handle,
            por_class,
        } => CompactAction::new(
            CompactActionKind::PlayCard {
                card_handle: card_handle.0,
                target_handle: target_handle.map(|h| h.0),
            },
            task.parent_turn,
            por_class,
        ),
        ActionSpec::UsePotion {
            potion_slot,
            potion_id,
            target_handle,
            ..
        } => CompactAction::new(
            CompactActionKind::UsePotion {
                potion_slot: potion_slot as u16,
                potion_id,
                target_handle: target_handle.map(|h| h.0),
            },
            task.parent_turn,
            PorActionClass::Barrier,
        ),
        ActionSpec::EndTurn => CompactAction::new(
            CompactActionKind::EndTurn,
            task.parent_turn,
            PorActionClass::Barrier,
        ),
    };

    if matches!(task.spec, ActionSpec::TurnSetup) {
        let Some(req) = scratch.state.pending.as_ref().map(|p| p.request.clone()) else {
            return;
        };
        let first_pile = req.source_pile;
        let (is_delayed_or_end_turn, max_branches) =
            choice_probe_limits(profile, first_pile, false, true);
        scratch.begin_choice_tree();
        clone_battle_state_into(&scratch.state, &mut scratch.choice_paused_states[0]);
        let mut choices_so_far: SmallVec<[SmallVec<[usize; 8]>; 2]> = SmallVec::new();
        resolve_choices_recursive(
            scratch,
            &mut choices_so_far,
            0,
            task,
            action,
            por_key,
            is_delayed_or_end_turn,
            true,
            max_branches,
            static_ctx,
            content,
            root_baseline,
            policy,
            profile,
            cert,
            frozen_incumbent,
            tt,
            probe_cache,
            sensitivity,
            allow_paid_optional_potions,
            eval_mode,
        );
        if scratch.fatal_error.is_some() {
            return;
        }
        commit_resolved_choices(
            scratch,
            task,
            first_pile,
            false,
            true,
            static_ctx,
            content,
            root_baseline,
            profile,
            eval_mode,
            probe_cache,
        );
        return;
    }

    // 参照路线诊断：父节点在参照上时，记下这个动作的去向（出错、要选择、或子状态哈希），
    // 用来区分「动作没生成」与「生成了但子状态与参照不同」。
    let trace_parent = if crate::ref_trace::enabled() {
        crate::ref_trace::lookup2(
            hash_canonical_key(parent_state),
            nonzero_sig(crate::packer::hash_order_free_key(parent_state).0 as u64),
        )
        .map(|(p, _)| p)
    } else {
        None
    };
    let mut empty_q: SmallVec<[Vec<usize>; 2]> = SmallVec::new();
    scratch.transitions += 1;
    let outcome = match task.spec {
        ActionSpec::TurnSetup => unreachable!(),
        ActionSpec::PlayCard {
            card_handle,
            target_handle,
            ..
        } => CombatEngine::play_card_prechecked(
            &mut scratch.state,
            content,
            card_handle,
            target_handle,
            &mut empty_q,
        ),
        ActionSpec::UsePotion {
            potion_slot,
            target_handle,
            ..
        } => CombatEngine::use_potion(
            &mut scratch.state,
            content,
            potion_slot,
            target_handle,
            &mut empty_q,
        ),
        ActionSpec::EndTurn => CombatEngine::end_player_turn(&mut scratch.state, content),
    };

    if let Some(p) = trace_parent {
        let what = match task.spec {
            ActionSpec::PlayCard { card_handle, target_handle, .. } => {
                format!("出牌#{}{}", card_handle.0, target_handle.map(|t| format!("→{}", t.0)).unwrap_or_default())
            }
            ActionSpec::UsePotion { potion_slot, potion_id, .. } => format!("药水{potion_id:?}(栏{potion_slot})"),
            ActionSpec::EndTurn => "结束回合".to_owned(),
            ActionSpec::TurnSetup => "回合开始选择".to_owned(),
        };
        let result = match &outcome {
            Err(err) => format!("出错: {err}"),
            Ok(StepOutcome::NeedsChoice(_)) => "需要选择".to_owned(),
            Ok(_) => format!("子状态 {:032x}", hash_canonical_key(&scratch.state).0),
        };
        crate::ref_trace::record(
            p,
            crate::ref_trace::RefEvent {
                stage: "child",
                note: Some(format!("{what}: {result}")),
                ..Default::default()
            },
        );
    }
    let outcome = match outcome {
        Ok(outcome) => outcome,
        Err(err) => {
            if should_abort_search_on_kernel_error(&err) {
                scratch.record_fatal_error(err);
            }
            return;
        }
    };

    match outcome {
        StepOutcome::Completed | StepOutcome::CombatEnded { .. } => {
            finalize_candidate(
                scratch,
                task,
                action,
                por_key,
                false,
                &[],
                0,
                content,
                root_baseline,
                policy,
                profile,
                cert,
                frozen_incumbent,
                tt,
                sensitivity,
                allow_paid_optional_potions,
                eval_mode,
            );
        }
        StepOutcome::NeedsChoice(req) => {
            if !allows_brightest_flame(
                policy.brightest_flame_max_hp_loss_limit,
                root_baseline.initial_brightest_flame_max_hp_spent,
                root_baseline.brightest_flame_spent(&scratch.state),
            ) {
                return;
            }
            let first_pile = req.source_pile;
            let is_end_turn = matches!(task.spec, ActionSpec::EndTurn);
            let (is_delayed_or_end_turn, max_branches) =
                choice_probe_limits(profile, first_pile, is_end_turn, false);
            scratch.begin_choice_tree();
            clone_battle_state_into(&scratch.state, &mut scratch.choice_paused_states[0]);
            let mut choices_so_far: SmallVec<[SmallVec<[usize; 8]>; 2]> = SmallVec::new();
            resolve_choices_recursive(
                scratch,
                &mut choices_so_far,
                0,
                task,
                action,
                por_key,
                is_delayed_or_end_turn,
                false,
                max_branches,
                static_ctx,
                content,
                root_baseline,
                policy,
                profile,
                cert,
                frozen_incumbent,
                tt,
                probe_cache,
                sensitivity,
                allow_paid_optional_potions,
                eval_mode,
            );
            if scratch.fatal_error.is_some() {
                return;
            }
            commit_resolved_choices(
                scratch,
                task,
                first_pile,
                is_end_turn,
                false,
                static_ctx,
                content,
                root_baseline,
                profile,
                eval_mode,
                probe_cache,
            );
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn expand_wave_tasks(
    parent_slice: &[NodeId],
    dop: usize,
    pool: Option<&rayon::ThreadPool>,
    static_ctx: &Arc<RootStaticContext>,
    arena: &NodeArena,
    parent_source: ParentStateSource<'_>,
    content: &(dyn ContentDispatcher + Sync),
    root_baseline: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    frozen_incumbent: &FrozenIncumbentBound,
    tt: &ShardedParetoTT,
    probe_cache: &ChoiceProbeCache,
    sensitivity: &CombatOrderSensitivity,
    allow_paid_optional_potions: bool,
    eval_mode: EvalMode,
    cancel: &AtomicBool,
    time_up: &AtomicBool,
    abort: &SearchAbortSlot,
    scratches: &mut [WorkerScratch],
    parent_states: &mut [BattleState],
    flat_tasks: &mut Vec<(usize, ActionTask)>,
    parent_slices: &mut Vec<AtomicU64>,
) -> bool {
    if parent_slice.is_empty() {
        for s in scratches.iter_mut() {
            if s.wave_dirty {
                s.reset_for_wave();
            }
        }
        return true;
    }
    if parent_slices.len() < parent_slice.len() {
        parent_slices.resize_with(parent_slice.len(), || AtomicU64::new(0));
    }

    if dop <= 1 || pool.is_none() {
        if scratches[0].wave_dirty {
            scratches[0].reset_for_wave();
        }
        scratches[0].wave_dirty = true;
        for s in &mut scratches[1..] {
            if s.wave_dirty {
                s.reset_for_wave();
            }
        }
        let scratch = &mut scratches[0];
        let parent_state = &mut parent_states[0];
        let mut probe_access = ProbeCacheAccess::Frozen(&*probe_cache);
        for (parent_rank, &pid) in parent_slice.iter().enumerate() {
            if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                parent_slices[parent_rank].store(0, Ordering::Relaxed);
                continue;
            }
            let pnode = arena.get(pid);
            let p_has_la = pnode.has_choice_lookahead();
            let p_la_score = pnode.choice_lookahead_score();
            let pbytes = parent_source.get(pnode.state_handle);
            // SAFETY: `pbytes` was committed from `pack_state` output in this process.
            if unsafe { unpack_state(pbytes, static_ctx, parent_state) }.is_err() {
                parent_slices[parent_rank].store(0, Ordering::Relaxed);
                continue;
            }
            let mut local_tasks = std::mem::take(&mut scratch.action_buf);
            local_tasks.clear();
            enumerate_parent_tasks(
                parent_rank as u32,
                pid,
                pnode,
                p_has_la,
                p_la_score,
                parent_state,
                content,
                policy,
                profile,
                sensitivity,
                root_baseline,
                allow_paid_optional_potions,
                &mut local_tasks,
                &mut scratch.por_pruned,
            );
            let c_start = scratch.candidates.len();
            for task in &local_tasks {
                if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                    break;
                }
                execute_action_from_parent(
                    scratch,
                    parent_state,
                    task,
                    static_ctx,
                    content,
                    root_baseline,
                    policy,
                    profile,
                    cert,
                    frozen_incumbent,
                    tt,
                    &mut probe_access,
                    sensitivity,
                    allow_paid_optional_potions,
                    eval_mode,
                );
                if let Some(err) = scratch.fatal_error.take() {
                    abort.record_error(err);
                    break;
                }
            }
            let c_len = scratch.candidates.len() - c_start;
            parent_slices[parent_rank].store(
                if c_len > 0 {
                    pack_parent_slice(0, c_start, c_len)
                } else {
                    0
                },
                Ordering::Relaxed,
            );
            scratch.action_buf = local_tasks;
        }
        return true;
    }

    let pool = pool.unwrap();
    if parent_slice.len() < dop && parent_slice.len() <= parent_states.len() {
        if scratches[0].wave_dirty {
            scratches[0].reset_for_wave();
        }
        scratches[0].wave_dirty = true;
        flat_tasks.clear();
        let mut unpacked_count = 0usize;
        for (parent_rank, &pid) in parent_slice.iter().enumerate() {
            let pnode = arena.get(pid);
            let p_has_la = pnode.has_choice_lookahead();
            let p_la_score = pnode.choice_lookahead_score();
            let pbytes = parent_source.get(pnode.state_handle);
            let pstate = &mut parent_states[unpacked_count];
            // SAFETY: `pbytes` was committed from `pack_state` output in this process.
            if unsafe { unpack_state(pbytes, static_ctx, pstate) }.is_err() {
                continue;
            }
            let p_idx = unpacked_count;
            let mut local_tasks = std::mem::take(&mut scratches[0].action_buf);
            local_tasks.clear();
            enumerate_parent_tasks(
                parent_rank as u32,
                pid,
                pnode,
                p_has_la,
                p_la_score,
                pstate,
                content,
                policy,
                profile,
                sensitivity,
                root_baseline,
                allow_paid_optional_potions,
                &mut local_tasks,
                &mut scratches[0].por_pruned,
            );
            for t in local_tasks.drain(..) {
                flat_tasks.push((p_idx, t));
            }
            scratches[0].action_buf = local_tasks;
            unpacked_count += 1;
        }

        if flat_tasks.is_empty() {
            for s in &mut scratches[1..] {
                if s.wave_dirty {
                    s.reset_for_wave();
                }
            }
            return false;
        }
        if flat_tasks.len() <= 1 || (parent_slice.len() <= 2 && flat_tasks.len() <= 4) {
            for s in &mut scratches[1..] {
                if s.wave_dirty {
                    s.reset_for_wave();
                }
            }
            let mut probe_access = ProbeCacheAccess::Frozen(&*probe_cache);
            for &(p_idx, ref task) in flat_tasks.iter() {
                if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                    break;
                }
                execute_action_from_parent(
                    &mut scratches[0],
                    &parent_states[p_idx],
                    task,
                    static_ctx,
                    content,
                    root_baseline,
                    policy,
                    profile,
                    cert,
                    frozen_incumbent,
                    tt,
                    &mut probe_access,
                    sensitivity,
                    allow_paid_optional_potions,
                    eval_mode,
                );
                if let Some(err) = scratches[0].fatal_error.take() {
                    abort.record_error(err);
                    break;
                }
            }
            return false;
        }

        let active = dop.min(flat_tasks.len()).min(scratches.len());
        for s in &mut scratches[active..] {
            if s.wave_dirty {
                s.reset_for_wave();
            }
        }
        let next_idx = AtomicUsize::new(0);
        let tasks_ref: &[(usize, ActionTask)] = flat_tasks.as_slice();
        let parents_ref = &parent_states[..unpacked_count];
        let probe_cache_ref: &ChoiceProbeCache = &*probe_cache;
        let (first_scratch, rest_scratches) = scratches[..active]
            .split_first_mut()
            .expect("active >= 1");
        pool.scope(|scope| {
            for scratch in rest_scratches.iter_mut() {
                let next_ref = &next_idx;
                scope.spawn(move |_| {
                    if scratch.wave_dirty {
                        scratch.reset_for_wave();
                    }
                    scratch.wave_dirty = true;
                    let mut probe_access = ProbeCacheAccess::Frozen(probe_cache_ref);
                    loop {
                        if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                            break;
                        }
                        let idx = next_ref.fetch_add(1, Ordering::Relaxed);
                        if idx >= tasks_ref.len() {
                            break;
                        }
                        let (p_idx, ref task) = tasks_ref[idx];
                        execute_action_from_parent(
                            scratch,
                            &parents_ref[p_idx],
                            task,
                            static_ctx,
                            content,
                            root_baseline,
                            policy,
                            profile,
                            cert,
                            frozen_incumbent,
                            tt,
                            &mut probe_access,
                            sensitivity,
                            allow_paid_optional_potions,
                            eval_mode,
                        );
                        if let Some(err) = scratch.fatal_error.take() {
                            abort.record_error(err);
                            break;
                        }
                    }
                });
            }
            let mut probe_access = ProbeCacheAccess::Frozen(probe_cache_ref);
            loop {
                if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                    break;
                }
                let idx = next_idx.fetch_add(1, Ordering::Relaxed);
                if idx >= tasks_ref.len() {
                    break;
                }
                let (p_idx, ref task) = tasks_ref[idx];
                execute_action_from_parent(
                    first_scratch,
                    &parents_ref[p_idx],
                    task,
                    static_ctx,
                    content,
                    root_baseline,
                    policy,
                    profile,
                    cert,
                    frozen_incumbent,
                    tt,
                    &mut probe_access,
                    sensitivity,
                    allow_paid_optional_potions,
                    eval_mode,
                );
                if let Some(err) = first_scratch.fatal_error.take() {
                    abort.record_error(err);
                    break;
                }
            }
        });
        return false;
    }

    for slot in &parent_slices[..parent_slice.len()] {
        slot.store(0, Ordering::Relaxed);
    }
    let total = parent_slice.len();
    let active = dop.min(total).min(scratches.len()).min(parent_states.len());
    for s in &mut scratches[active..] {
        if s.wave_dirty {
            s.reset_for_wave();
        }
    }
    let next_parent = AtomicUsize::new(0);
    let slices_ref = &parent_slices[..total];
    let probe_cache_ref: &ChoiceProbeCache = &*probe_cache;
    let (first_scratch, rest_scratches) = scratches[..active]
        .split_first_mut()
        .expect("active >= 1");
    let (first_parent, rest_parents) = parent_states[..active]
        .split_first_mut()
        .expect("active >= 1");
    pool.scope(|scope| {
        for (i, (scratch, parent_state)) in rest_scratches
            .iter_mut()
            .zip(rest_parents.iter_mut())
            .enumerate()
        {
            let w_idx = i + 1;
            let next_ref = &next_parent;
            scope.spawn(move |_| {
                if scratch.wave_dirty {
                    scratch.reset_for_wave();
                }
                scratch.wave_dirty = true;
                let mut probe_access = ProbeCacheAccess::Frozen(probe_cache_ref);
                loop {
                    if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                        break;
                    }
                    let cur = next_ref.load(Ordering::Relaxed);
                    if cur >= total {
                        break;
                    }
                    let chunk = ((total - cur) / (active * 4)).clamp(1, 4);
                    let batch_start = next_ref.fetch_add(chunk, Ordering::Relaxed);
                    if batch_start >= total {
                        break;
                    }
                    let batch_end = (batch_start + chunk).min(total);
                    for parent_rank in batch_start..batch_end {
                        if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                            break;
                        }
                        let pid = parent_slice[parent_rank];
                        let pnode = arena.get(pid);
                        let p_has_la = pnode.has_choice_lookahead();
                        let p_la_score = pnode.choice_lookahead_score();
                        let pbytes = parent_source.get(pnode.state_handle);
                        // SAFETY: `pbytes` was committed from `pack_state` output in this process.
                        if unsafe { unpack_state(pbytes, static_ctx, parent_state) }.is_err() {
                            continue;
                        }
                        let mut local_tasks = std::mem::take(&mut scratch.action_buf);
                        local_tasks.clear();
                        enumerate_parent_tasks(
                            parent_rank as u32,
                            pid,
                            pnode,
                            p_has_la,
                            p_la_score,
                            parent_state,
                            content,
                            policy,
                            profile,
                            sensitivity,
                            root_baseline,
                            allow_paid_optional_potions,
                            &mut local_tasks,
                            &mut scratch.por_pruned,
                        );
                        let c_start = scratch.candidates.len();
                        for task in &local_tasks {
                            if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                                break;
                            }
                            execute_action_from_parent(
                                scratch,
                                parent_state,
                                task,
                                static_ctx,
                                content,
                                root_baseline,
                                policy,
                                profile,
                                cert,
                                frozen_incumbent,
                                tt,
                                &mut probe_access,
                                sensitivity,
                                allow_paid_optional_potions,
                                eval_mode,
                            );
                            if let Some(err) = scratch.fatal_error.take() {
                                abort.record_error(err);
                                break;
                            }
                        }
                        let c_len = scratch.candidates.len() - c_start;
                        if c_len > 0 {
                            slices_ref[parent_rank]
                                .store(pack_parent_slice(w_idx, c_start, c_len), Ordering::Relaxed);
                        }
                        scratch.action_buf = local_tasks;
                    }
                }
            });
        }
        if first_scratch.wave_dirty {
            first_scratch.reset_for_wave();
        }
        first_scratch.wave_dirty = true;
        let mut probe_access = ProbeCacheAccess::Frozen(probe_cache_ref);
        loop {
            if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                break;
            }
            let cur = next_parent.load(Ordering::Relaxed);
            if cur >= total {
                break;
            }
            let chunk = ((total - cur) / (active * 4)).clamp(1, 4);
            let batch_start = next_parent.fetch_add(chunk, Ordering::Relaxed);
            if batch_start >= total {
                break;
            }
            let batch_end = (batch_start + chunk).min(total);
            for parent_rank in batch_start..batch_end {
                if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                    break;
                }
                let pid = parent_slice[parent_rank];
                let pnode = arena.get(pid);
                let p_has_la = pnode.has_choice_lookahead();
                let p_la_score = pnode.choice_lookahead_score();
                let pbytes = parent_source.get(pnode.state_handle);
                // SAFETY: `pbytes` was committed from `pack_state` output in this process.
                if unsafe { unpack_state(pbytes, static_ctx, first_parent) }.is_err() {
                    continue;
                }
                let mut local_tasks = std::mem::take(&mut first_scratch.action_buf);
                local_tasks.clear();
                enumerate_parent_tasks(
                    parent_rank as u32,
                    pid,
                    pnode,
                    p_has_la,
                    p_la_score,
                    first_parent,
                    content,
                    policy,
                    profile,
                    sensitivity,
                    root_baseline,
                    allow_paid_optional_potions,
                    &mut local_tasks,
                    &mut first_scratch.por_pruned,
                );
                let c_start = first_scratch.candidates.len();
                for task in &local_tasks {
                    if cancel.load(Ordering::Relaxed) || time_up.load(Ordering::Relaxed) || abort.is_tripped() {
                        break;
                    }
                    execute_action_from_parent(
                        first_scratch,
                        first_parent,
                        task,
                        static_ctx,
                        content,
                        root_baseline,
                        policy,
                        profile,
                        cert,
                        frozen_incumbent,
                        tt,
                        &mut probe_access,
                        sensitivity,
                        allow_paid_optional_potions,
                        eval_mode,
                    );
                    if let Some(err) = first_scratch.fatal_error.take() {
                        abort.record_error(err);
                        break;
                    }
                }
                let c_len = first_scratch.candidates.len() - c_start;
                if c_len > 0 {
                    slices_ref[parent_rank]
                        .store(pack_parent_slice(0, c_start, c_len), Ordering::Relaxed);
                }
                first_scratch.action_buf = local_tasks;
            }
        }
    });
    true
}

fn replay_fixed_prefix(
    root: &BattleState,
    prefix: &[PlannedAction],
    policy: &SearchPolicy,
    root_baseline: &RootEvalBaseline,
    content: &dyn ContentDispatcher,
) -> Result<(BattleState, u16, u16, i32, i32, u16, u16, u64, u16), KernelError> {
    let mut state = root.clone();
    let mut potion_count = 0u16;
    let mut optional_paid_count = 0u16;
    let mut potion_cost = 0i32;
    let mut optional_paid_cost = 0i32;
    let mut ambergris_count = 0u16;
    let mut used_potion_slot_mask = 0u16;
    let mut forced_used_mask = 0u64;
    let mut forced_ambergris_count = 0u16;
    for act in prefix {
        match act {
            PlannedAction::TurnSetup { choices } => {
                let q = choices.clone().unwrap_or_default();
                for sel in q {
                    let _ = CombatEngine::resume_choice(&mut state, content, &sel)?;
                }
            }
            PlannedAction::PlayCard {
                card_handle,
                target_handle,
                choices,
            } => {
                let mut q: SmallVec<[Vec<usize>; 2]> =
                    choices.clone().unwrap_or_default().into_iter().collect();
                let mut out = CombatEngine::play_card(
                    &mut state,
                    content,
                    CardHandle(*card_handle as u32),
                    target_handle.map(|h| CreatureHandle(h as u32)),
                    &mut q,
                )?;
                while matches!(out, StepOutcome::NeedsChoice(_)) && !q.is_empty() {
                    let sel = q.remove(0);
                    out = CombatEngine::resume_choice(&mut state, content, &sel)?;
                }
            }
            PlannedAction::UsePotion {
                potion_slot,
                potion_id,
                target_handle,
                choices,
            } => {
                let slot_bit = if *potion_slot < 16 {
                    1u16 << *potion_slot
                } else {
                    0
                };
                let is_generated = (state.player.combat_generated_potion_mask & slot_bit) != 0;
                potion_count += 1;
                if !is_generated {
                    let cost = if *potion_slot < 16 && root_baseline.root_slot_costs[*potion_slot] >= 0
                    {
                        root_baseline.root_slot_costs[*potion_slot] as i32
                    } else {
                        PotionValuationRegistry::strategic_hp_cost_for_root(
                            *potion_id,
                            root_baseline.renewable_potion_shaped_rock,
                            root_baseline.initial_player_max_hp,
                            &policy.potion_hp_threshold_overrides,
                            &policy.pricing.potion_tier_cost,
                        )
                    };
                    let amb = u16::from(*potion_id == PotionId::Ambergris);
                    potion_cost += cost;
                    ambergris_count += amb;
                    used_potion_slot_mask |= slot_bit;
                    if let Some(bit_idx) = policy.forced_bit_for(*potion_slot, *potion_id) {
                        let bit = if bit_idx < 64 { 1u64 << bit_idx } else { 0 };
                        if (forced_used_mask & bit) == 0 {
                            forced_used_mask |= bit;
                            forced_ambergris_count += amb;
                        }
                    } else if cost > 0 {
                        optional_paid_count += 1;
                        optional_paid_cost += cost;
                    }
                }
                let mut q: SmallVec<[Vec<usize>; 2]> =
                    choices.clone().unwrap_or_default().into_iter().collect();
                let mut out = CombatEngine::use_potion(
                    &mut state,
                    content,
                    *potion_slot,
                    target_handle.map(|h| CreatureHandle(h as u32)),
                    &mut q,
                )?;
                while matches!(out, StepOutcome::NeedsChoice(_)) && !q.is_empty() {
                    let sel = q.remove(0);
                    out = CombatEngine::resume_choice(&mut state, content, &sel)?;
                }
            }
            PlannedAction::EndTurn { choices } => {
                let mut q: SmallVec<[Vec<usize>; 2]> =
                    choices.clone().unwrap_or_default().into_iter().collect();
                let mut out = CombatEngine::end_player_turn(&mut state, content)?;
                while matches!(out, StepOutcome::NeedsChoice(_)) && !q.is_empty() {
                    let sel = q.remove(0);
                    out = CombatEngine::resume_choice(&mut state, content, &sel)?;
                }
            }
        }
    }
    Ok((
        state,
        potion_count,
        optional_paid_count,
        potion_cost,
        optional_paid_cost,
        ambergris_count,
        used_potion_slot_mask,
        forced_used_mask,
        forced_ambergris_count,
    ))
}

fn make_stand_pat_task(
    parent_rank: u32,
    parent_id: NodeId,
    pnode: &SearchNode,
    parent_filled_potions: u8,
    action_ord: u32,
) -> ActionTask {
    ActionTask {
        parent_rank,
        parent_id,
        parent_turn: pnode.turn as i32,
        parent_action_count: pnode.action_count,
        parent_potion_count: pnode.potion_count as u16,
        parent_explicit_potion_count: pnode.explicit_potion_count as u16,
        parent_optional_paid_potion_count: pnode.optional_paid_potion_count as u16,
        parent_automatic_potion_count: pnode.automatic_potion_count as u16,
        parent_filled_potions,
        parent_used_potion_slot_mask: pnode.used_potion_slot_mask,
        parent_potion_cost: pnode.potion_strategic_cost as i32,
        parent_optional_paid_potion_cost: pnode.optional_paid_potion_cost as i32,
        parent_ambergris_count: pnode.ambergris_count as u16,
        parent_forced_used_mask: pnode.forced_used_mask,
        parent_forced_ambergris_count: pnode.forced_ambergris_count as u16,
        parent_has_choice_lookahead: false,
        parent_choice_lookahead_score: None,
        action_ord,
        spec: ActionSpec::EndTurn,
    }
}

fn select_stand_pat_candidates(
    active_frontier: &[NodeId],
    arena: &NodeArena,
    max_total: usize,
    prefer_potion_buckets: bool,
) -> SmallVec<[NodeId; 16]> {
    let cap = max_total.min(active_frontier.len()).min(16);
    let mut out = SmallVec::new();
    if cap == 0 {
        return out;
    }

    let mut counts = [0usize; 4];
    for &id in active_frontier {
        let b = (arena.get(id).potion_count as usize).min(3);
        counts[b] += 1;
    }
    let active_buckets = counts.iter().filter(|&&c| c > 0).count();
    if active_buckets <= 1 {
        for &id in active_frontier.iter().take(cap) {
            out.push(id);
        }
        return out;
    }

    let mut quotas = [0usize; 4];
    let mut remaining = cap;
    let start_bucket = usize::from(prefer_potion_buckets);
    while remaining > 0 {
        let mut progressed = false;
        for step in 0..4 {
            if remaining == 0 {
                break;
            }
            let b = (start_bucket + step) % 4;
            if quotas[b] < counts[b] {
                quotas[b] += 1;
                remaining -= 1;
                progressed = true;
            }
        }
        if !progressed {
            break;
        }
    }

    let mut taken = [0usize; 4];
    for &id in active_frontier {
        if out.len() >= cap {
            break;
        }
        let b = (arena.get(id).potion_count as usize).min(3);
        if taken[b] >= quotas[b] {
            continue;
        }
        taken[b] += 1;
        out.push(id);
    }
    out
}

/// 胜利后的回合截断：已有胜利、V 最好的那条结束于 `win_turn` 时，第 `turn` 回合是否已超出可展开的范围。
/// 「干净零代价」的胜利（V 已达上限，只剩回合数这个平局键）只再看 1 回合；其余按
/// `policy.post_victory_extra_turns`。
#[inline]
fn past_post_victory_turn_cap(
    policy: &SearchPolicy,
    best_victory_turn: Option<i32>,
    best_victory_clean_zero_cost: bool,
    turn: i32,
) -> bool {
    let Some(win_turn) = best_victory_turn else {
        return false;
    };
    let extra = if best_victory_clean_zero_cost {
        1
    } else {
        policy.post_victory_extra_turns
    };
    turn > win_turn.saturating_add(extra)
}

#[cfg(test)]
mod post_victory_turn_cap_tests {
    use super::past_post_victory_turn_cap;
    use crate::SearchPolicy;

    #[test]
    fn default_keeps_four_turns_and_clean_keeps_one() {
        let p = SearchPolicy::default();
        assert_eq!(p.post_victory_extra_turns, 4);
        assert!(!past_post_victory_turn_cap(&p, None, false, 99));
        assert!(!past_post_victory_turn_cap(&p, Some(3), false, 7));
        assert!(past_post_victory_turn_cap(&p, Some(3), false, 8));
        assert!(!past_post_victory_turn_cap(&p, Some(3), true, 4));
        assert!(past_post_victory_turn_cap(&p, Some(3), true, 5));
    }

    #[test]
    fn policy_key_changes_only_non_clean_cap() {
        let p = SearchPolicy {
            post_victory_extra_turns: i32::MAX,
            ..SearchPolicy::default()
        };
        assert!(!past_post_victory_turn_cap(&p, Some(3), false, 40));
        assert!(past_post_victory_turn_cap(&p, Some(3), true, 5));
    }
}

#[allow(clippy::too_many_arguments)]
fn record_victory_and_tighten_precomputed(
    root_baseline: &RootEvalBaseline,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    incumbent: &mut FrozenIncumbentBound,
    policy: &SearchPolicy,
    allow_paid_optional_potions: bool,
    fast_eval: &StoredFastEval,
    win_turn: i32,
    total_potions: u16,
    explicit_potion_count: u16,
    optional_paid_potion_count: u16,
    potion_strategic_cost: i32,
    forced_used_mask: u64,
    net_hp_delta_centi: i32,
    net_potion_cost_centi: i32,
    deficit: i32,
    has_victory: &mut bool,
    best_victory_turn: &mut Option<i32>,
    best_victory_key: &mut Option<(i64, i32, i32)>,
    best_victory_clean_zero_cost: &mut bool,
) {
    incumbent_table.tighten(
        PrimaryIncumbentBucket {
            potions: total_potions,
            forfeits_gold: fast_eval.forfeits_gold(),
        },
        PrimarySearchIncumbent {
            strategic_hp_deficit: deficit,
            combat_ended_turn: win_turn,
            potion_strategic_cost,
        },
    );

    let enforce_forced = root_baseline.all_forced_potion_mask != 0;
    let forced_ok = !enforce_forced
        || (forced_used_mask & root_baseline.all_forced_potion_mask)
            == root_baseline.all_forced_potion_mask;
    let req_ok = (explicit_potion_count as usize) >= root_baseline.minimum_required_potion_uses;
    let disabled_ok = root_baseline.effective_potion_policy != SolverPotionPolicy::Disabled
        || (optional_paid_potion_count == 0
            && (explicit_potion_count as usize) <= root_baseline.forced_directive_count);
    if !forced_ok || !req_ok || !disabled_ok {
        return;
    }

    let check_theft = policy.theft_policy == SolverTheftPolicy::PreserveResources;
    incumbent.tighten(
        root_baseline,
        true,
        fast_eval.death_save_use_count as i32,
        net_hp_delta_centi,
        net_potion_cost_centi,
        optional_paid_potion_count as usize,
        explicit_potion_count as usize,
        win_turn,
        fast_eval.outstanding_stolen as i32,
        fast_eval.forfeits_gold(),
        check_theft,
    );

    let v_centi = (net_hp_delta_centi as i64) - (net_potion_cost_centi as i64);
    let key = (-v_centi, -net_hp_delta_centi, win_turn);
    *has_victory = true;
    if best_victory_key.is_none_or(|cur| key < cur) {
        *best_victory_key = Some(key);
        *best_victory_turn = Some(win_turn);
        let can_heal_or_grow = root_baseline.has_any_heal_or_unknown_generation
            || root_baseline.effective_has_growth_targets
            || !root_baseline.active_relic_targets.is_empty()
            || !cert.healing_certified
            || fast_eval.death_save_use_count > 0
            || (check_theft && (fast_eval.outstanding_stolen > 0 || fast_eval.forfeits_gold()))
            // 金币会变且计价、或生成药水留存可能加分时，零掉血零用药也不是 V 的上限
            || (root_baseline.pricing.gold_centi_per_point != 0 && !root_baseline.gold_bound.is_constant())
            || root_baseline.generated_potion_slack_hp > 0
            || (allow_paid_optional_potions
                && (root_baseline.paid_heal_potion_slot_mask != 0
                    || root_baseline.paid_fruit_juice_slot_mask != 0
                    || root_baseline.paid_entropic_brew_slot_mask != 0));
        let lossless = net_hp_delta_centi >= 0
            && optional_paid_potion_count == 0
            && net_potion_cost_centi <= 0;
        *best_victory_clean_zero_cost = lossless && !can_heal_or_grow;
    }
}

#[allow(clippy::too_many_arguments)]
fn record_victory_and_tighten(
    root_baseline: &RootEvalBaseline,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    incumbent: &mut FrozenIncumbentBound,
    policy: &SearchPolicy,
    allow_paid_optional_potions: bool,
    fast_eval: &StoredFastEval,
    win_turn: i32,
    total_potions: u16,
    explicit_potion_count: u16,
    optional_paid_potion_count: u16,
    potion_strategic_cost: i32,
    optional_paid_potion_cost: i32,
    used_potion_slot_mask: u16,
    forced_used_mask: u64,
    has_victory: &mut bool,
    best_victory_turn: &mut Option<i32>,
    best_victory_key: &mut Option<(i64, i32, i32)>,
    best_victory_clean_zero_cost: &mut bool,
) {
    let end_max_hp = if fast_eval.player_max_hp > 0 {
        fast_eval.player_max_hp as i32
    } else {
        root_baseline.initial_player_max_hp.max(1)
    };
    let relic_heal = ActEndingBossPolicy::ranked_post_combat_relic_heal(
        root_baseline.post_combat_relic_heal,
        true,
        fast_eval.player_hp as i32,
        end_max_hp,
    );
    let net_hp_delta_centi = ActEndingBossPolicy::compute_net_persistent_hp_delta_centi(
        fast_eval.player_hp as i32,
        relic_heal,
        root_baseline.initial_player_hp,
        end_max_hp,
        root_baseline.initial_player_max_hp,
        fast_eval.death_save_hp_restored as i32,
        fast_eval.strategic_hp_credit as i32,
        root_baseline.boss_hp_relief,
        root_baseline.ignore_long_term_rewards,
        i32::from(fast_eval.feed_count) * root_baseline.feed_max_hp_per_kill,
        &root_baseline.pricing,
    )
    .saturating_add(i32::from(fast_eval.pricing_residual_centi));
    let net_potion_cost_centi = PotionUsePolicy::compute_net_potion_opportunity_cost_from_raw_centi(
        root_baseline.paid_raw_cost_centi(used_potion_slot_mask, optional_paid_potion_cost),
        optional_paid_potion_count as i32,
        fast_eval.alchemize_count as i32,
        fast_eval.empty_potion_slots as i32,
        root_baseline,
    );
    let deficit = ActEndingBossPolicy::round_centi_to_hp(-net_hp_delta_centi);
    record_victory_and_tighten_precomputed(
        root_baseline,
        cert,
        incumbent_table,
        incumbent,
        policy,
        allow_paid_optional_potions,
        fast_eval,
        win_turn,
        total_potions,
        explicit_potion_count,
        optional_paid_potion_count,
        potion_strategic_cost,
        forced_used_mask,
        net_hp_delta_centi,
        net_potion_cost_centi,
        deficit,
        has_victory,
        best_victory_turn,
        best_victory_key,
        best_victory_clean_zero_cost,
    );
}

#[allow(clippy::too_many_arguments)]
fn run_beam_pass(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    incumbent: &mut FrozenIncumbentBound,
    pool: Option<&rayon::ThreadPool>,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    options: PassSearchOptions,
    fixed_prefix: Option<&[PlannedAction]>,
) -> Result<BeamRunOutput, KernelError> {
    let dop = policy
        .max_degree_of_parallelism
        .clamp(1, crate::eval::weights::MAXIMUM_SEARCH_MAX_DEGREE_OF_PARALLELISM);
    let active_pool = if dop > 1 { pool } else { None };
    let worker_count = if active_pool.is_some() { dop } else { 1 };
    let mut resources = PassResources::acquire(
        &root.static_ctx,
        worker_count,
        policy.transposition_entry_limit,
    );
    run_beam_pass_with_resources(
        root,
        content,
        policy,
        profile,
        cert,
        incumbent_table,
        incumbent,
        pool,
        cancel,
        abort,
        progress_cb,
        options,
        fixed_prefix,
        &mut resources,
    )
}

#[allow(clippy::too_many_arguments)]
fn run_beam_pass_with_resources(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    incumbent: &mut FrozenIncumbentBound,
    pool: Option<&rayon::ThreadPool>,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    options: PassSearchOptions,
    fixed_prefix: Option<&[PlannedAction]>,
    resources: &mut PassResources,
) -> Result<BeamRunOutput, KernelError> {
    let dop = policy
        .max_degree_of_parallelism
        .clamp(1, crate::eval::weights::MAXIMUM_SEARCH_MAX_DEGREE_OF_PARALLELISM);
    if dop > 1 {
        if let Some(p) = pool {
            return p.install(|| {
                run_beam_pass_with_resources_inner(
                    root,
                    content,
                    policy,
                    profile,
                    cert,
                    incumbent_table,
                    incumbent,
                    pool,
                    cancel,
                    abort,
                    progress_cb,
                    options,
                    fixed_prefix,
                    resources,
                )
            });
        }
    }
    run_beam_pass_with_resources_inner(
        root,
        content,
        policy,
        profile,
        cert,
        incumbent_table,
        incumbent,
        pool,
        cancel,
        abort,
        progress_cb,
        options,
        fixed_prefix,
        resources,
    )
}

#[allow(clippy::too_many_arguments)]
/// 参照路线诊断：束截断前后，对输入里属于参照路线的候选记一条「保留 / 丢弃」事件；
/// 并对每次截断记一行克隆汇总（不论有没有参照点）。
///
/// `cf` 给了时（回合内与回合边界截断），对参照点另做几次反事实重截（同一组输入、只改一个旋钮、
/// 新的临时缓冲，不影响搜索），结果写进事件的 `cf`：
/// `bucket` / `bucketCounts` / `bucketQuotas` / `bucketRank`（参照所在药水桶、各桶候选数与名额、桶内
/// 按主分数的名次）、`clonesIn` / `clonesKept`（输入 / 保留里与参照顺序无关哈希相同的份数）、
/// 各反事实下参照（或与它等价的节点）是否保留：`zero60`（零药桶 60%，只在 B 段）、`noBucket`（不分桶）、
/// `clone1`（顺序无关克隆上限 1）、`tac`（战术签名上限，回合内 3、回合边界 2）、`niche50`（小生境份额
/// 减半，只在回合内）、`niche0`（不留小生境、全按主分数，只在回合内）。每项是 `[精确保留, 等价保留]`。
#[allow(clippy::too_many_arguments)]
fn trace_prune<S: PruneSource>(
    source: &S,
    inputs: &[NodeId],
    kept: &[NodeId],
    hash_of: impl Fn(NodeId) -> StateHash,
    use_rollout_scores: bool,
    stage: &'static str,
    width: usize,
    arena: Option<&NodeArena>,
    cf: Option<&dyn Fn(&PruneTuning) -> Vec<NodeId>>,
    tuning: &PruneTuning,
    prefer_potion_buckets: bool,
) {
    if !crate::ref_trace::enabled() || inputs.is_empty() {
        return;
    }
    // 克隆汇总
    {
        let mut of_in: Vec<u64> = inputs.iter().map(|&id| source.clone_sig(id, false)).collect();
        of_in.sort_unstable();
        of_in.dedup();
        let mut of_kept: Vec<u64> = kept.iter().map(|&id| source.clone_sig(id, false)).collect();
        of_kept.sort_unstable();
        let mut hist = [0u32; 8];
        let mut max_clone = 0u32;
        let mut distinct_kept = 0u32;
        let mut i = 0usize;
        while i < of_kept.len() {
            let mut j = i;
            while j < of_kept.len() && of_kept[j] == of_kept[i] {
                j += 1;
            }
            let n = (j - i) as u32;
            distinct_kept += 1;
            max_clone = max_clone.max(n);
            hist[(n as usize).clamp(1, 8) - 1] += 1;
            i = j;
        }
        let mut tac_kept: Vec<u64> = kept.iter().map(|&id| source.clone_sig(id, true)).collect();
        tac_kept.sort_unstable();
        tac_kept.dedup();
        crate::ref_trace::record_clone_summary(crate::ref_trace::CloneSummary {
            stage,
            width: width as u32,
            inputs: inputs.len() as u32,
            kept: kept.len() as u32,
            distinct_inputs: of_in.len() as u32,
            distinct_kept,
            distinct_tac_kept: tac_kept.len() as u32,
            max_clone_kept: max_clone,
            clone_hist_kept: hist,
            ..Default::default()
        });
    }
    let refs: SmallVec<[(NodeId, crate::ref_trace::RefPoint, bool); 4]> = inputs
        .iter()
        .filter_map(|&id| {
            crate::ref_trace::lookup2(hash_of(id), source.clone_sig(id, false)).map(|(p, eq)| (id, p, eq))
        })
        .collect();
    if refs.is_empty() {
        return;
    }
    let kept_set: std::collections::HashSet<u32> = kept.iter().map(|n| n.0).collect();
    let score = |id: NodeId| source.beam_score(id, use_rollout_scores);
    let mut best: Option<(f64, NodeId)> = None;
    let mut cutoff: Option<(f64, NodeId)> = None;
    for &id in kept {
        let sc = score(id);
        if best.is_none_or(|(b, _)| sc > b) {
            best = Some((sc, id));
        }
        if cutoff.is_none_or(|(c, _)| sc < c) {
            cutoff = Some((sc, id));
        }
    }
    let actions_json = |id: NodeId| -> Option<serde_json::Value> {
        arena.and_then(|a| serde_json::to_value(a.reconstruct_actions(id)).ok())
    };
    // 反事实重截（每次截断最多各做一次）
    let is_mid = stage == "pruneMid";
    let cf_runs: Vec<(&'static str, Vec<NodeId>)> = match cf {
        Some(run) => {
            let mut v = Vec::new();
            if prefer_potion_buckets {
                v.push(("zero60", run(&PruneTuning { zero_pct_b: 60, zero_adaptive: false, ..*tuning })));
            }
            v.push(("noBucket", run(&PruneTuning { single_bucket: true, ..*tuning })));
            v.push(("clone1", run(&PruneTuning { clone_cap: 1, tactical_sig: false, ..*tuning })));
            v.push((
                "tac",
                run(&PruneTuning { clone_cap: if is_mid { 3 } else { 2 }, tactical_sig: true, ..*tuning }),
            ));
            if is_mid {
                v.push(("niche50", run(&PruneTuning { niche_scale_pct: 50, ..*tuning })));
                v.push(("niche0", run(&PruneTuning { niche_scale_pct: 0, ..*tuning })));
            }
            v
        }
        None => Vec::new(),
    };
    for (id, p, eq) in refs {
        let sc = score(id);
        let higher = inputs.iter().filter(|&&o| score(o) > sc).count();
        let (brs, rs) = match arena {
            Some(a) => {
                let n = a.get(id);
                (
                    Some(n.beam_rank_score_or_base()),
                    n.has_rollout_score().then_some(n.rollout_score),
                )
            }
            None => (Some(source.beam_score(id, false)), None),
        };
        let is_kept = kept_set.contains(&id.0);
        let my_of = source.clone_sig(id, false);
        let cf_json = cf.map(|_| {
            let (b, counts, quotas, brank) = crate::pruning::diag_bucket_info(
                source,
                inputs,
                width,
                prefer_potion_buckets,
                tuning,
                use_rollout_scores,
                id,
            );
            let same = |n: &NodeId| my_of != 0 && source.clone_sig(*n, false) == my_of;
            let mut m = serde_json::Map::new();
            m.insert("bucket".into(), b.into());
            m.insert("bucketCounts".into(), serde_json::json!(counts));
            m.insert("bucketQuotas".into(), serde_json::json!(quotas));
            m.insert("bucketRank".into(), brank.into());
            m.insert("clonesIn".into(), inputs.iter().filter(|n| same(n)).count().into());
            m.insert("clonesKept".into(), kept.iter().filter(|n| same(n)).count().into());
            for (name, out) in &cf_runs {
                let exact = out.contains(&id);
                let equiv = exact || out.iter().any(|n| same(n));
                m.insert((*name).into(), serde_json::json!([exact, equiv]));
            }
            serde_json::Value::Object(m)
        });
        crate::ref_trace::record(
            p,
            crate::ref_trace::RefEvent {
                stage,
                kept: Some(is_kept),
                rank: Some(higher as u32 + 1),
                total: Some(inputs.len() as u32),
                width: Some(width as u32),
                kept_count: Some(kept.len() as u32),
                score: Some(sc),
                beam_rank_score: brs,
                rollout_score: rs,
                cutoff: cutoff.map(|c| c.0),
                best: best.map(|b| b.0),
                best_actions: if is_kept { None } else { best.and_then(|b| actions_json(b.1)) },
                cutoff_actions: if is_kept { None } else { cutoff.and_then(|c| actions_json(c.1)) },
                potion_count: Some(u32::from(source.potion_count(id))),
                equiv: eq.then_some(true),
                cf: cf_json,
                ..Default::default()
            },
        );
    }
}

fn run_beam_pass_with_resources_inner(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    incumbent: &mut FrozenIncumbentBound,
    pool: Option<&rayon::ThreadPool>,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    options: PassSearchOptions,
    fixed_prefix: Option<&[PlannedAction]>,
    resources: &mut PassResources,
) -> Result<BeamRunOutput, KernelError> {
    let started = Instant::now();
    crate::victory_pool::begin_pass(fixed_prefix);
    // 束截断的实验旋钮（默认值与改动前逐字相同）
    let mid_tuning = PruneTuning {
        clone_cap: policy.mid_turn_clone_cap,
        tactical_sig: policy.clone_signature == crate::CloneSignatureKind::Tactical,
        niche_scale_pct: policy.mid_turn_niche_scale_pct,
        primary_floor_pct: policy.mid_turn_primary_floor_pct,
        zero_pct_b: policy.phase_b_zero_bucket_pct,
        zero_adaptive: policy.phase_b_zero_bucket_adaptive,
        single_bucket: false,
        tie_salt: policy.tie_break_salt,
        jitter_ppm: policy.rank_jitter_ppm,
        jitter_seed: policy.rank_jitter_seed,
    };
    let boundary_tuning = PruneTuning {
        clone_cap: policy.boundary_clone_cap,
        niche_scale_pct: 100,
        primary_floor_pct: 0,
        ..mid_tuning
    };
    if crate::ref_trace::enabled() {
        crate::ref_trace::begin_pass(&format!(
            "W{}{}{:?}{}{}{}{}",
            profile.beam_width,
            if options.allow_paid_optional_potions { "/付费药/" } else { "/无付费药/" },
            options.eval_mode,
            fixed_prefix.map_or(String::new(), |p| format!("/前缀{}", p.len())),
            if options.early_turn_scout_depth > 0 {
                format!("/早期侦察{}", options.early_turn_scout_depth)
            } else {
                String::new()
            },
            if options.boss_tempo_scout_turns > 0 {
                format!("/首领节奏{}", options.boss_tempo_scout_turns)
            } else {
                String::new()
            },
            if options.mid_turn_width_mult > 1 {
                format!("/救援·回合内×{}", options.mid_turn_width_mult)
            } else {
                String::new()
            },
        ));
    }
    // 波次内的工作线程也要守时限：到点后不再展开剩余的父节点，主循环随后以 TimeLimit 结束
    let time_watchdog = TimeWatchdog::start(started, profile.soft_time_budget_ms);
    let root_baseline = RootEvalBaseline::from_state_with_policy(root, content, policy);
    let sensitivity = CombatOrderSensitivity::analyze(root, content);
    let dop = policy
        .max_degree_of_parallelism
        .clamp(1, crate::eval::weights::MAXIMUM_SEARCH_MAX_DEGREE_OF_PARALLELISM);
    let active_pool = if dop > 1 { pool } else { None };
    let worker_count = if active_pool.is_some() { dop } else { 1 };

    resources.reset_for_pass();
    let PassResources {
        scratches,
        parent_states,
        rollout_workspaces,
        node_arena,
        prune_scratch,
        flat_tasks,
        step_arena,
        prev_worker_slabs,
        turn_staging_arena,
        tt,
        choice_probe_cache,
        turn_rollout_cache,
        stand_pat_seen,
        sort_list,
        parent_slices,
        active_parent_slices,
        tt_group_accepted,
        tt_accepted_epoch,
        tt_cur_epoch,
        tt_shard_buckets,
        tt_accepted_flags,
        tt_flat_refs,
        accepted_mid_turn,
        mid_turn_ords,
        surviving_ords,
        surviving_commit_order,
        rollout_results,
    } = resources;
    debug_assert!(scratches.len() >= worker_count && parent_states.len() >= worker_count);

    let (
        start_state,
        prefix_potions,
        prefix_optional_paid_potions,
        prefix_potion_cost,
        prefix_optional_paid_cost,
        prefix_ambergris,
        prefix_used_slot_mask,
        prefix_forced_mask,
        prefix_forced_amb,
    ) = if let Some(prefix) = fixed_prefix {
        replay_fixed_prefix(root, prefix, policy, &root_baseline, content)?
    } else {
        (
            root.clone(),
            0u16,
            0u16,
            0i32,
            0i32,
            0u16,
            0u16,
            0u64,
            0u16,
        )
    };

    let arena = node_arena;
    arena.clear();
    let prefix_len = fixed_prefix.map_or(0, |p| p.len() as u16);

    pack_state(&start_state, &mut scratches[0].pack_buf);
    let mut packed_state_bytes_total: u64 = scratches[0].pack_buf.len() as u64;
    let root_hash = hash_canonical_key(&start_state);
    let root_state_handle = step_arena.commit_slice(&scratches[0].pack_buf);
    let root_fast = evaluate_fast(&start_state, content, &root_baseline, None);
    let mut root_full = evaluate_full(&start_state, content, &root_fast, &root_baseline);
    let prefix_net_potion_cost_centi = PotionUsePolicy::compute_net_potion_opportunity_cost_centi(
        prefix_optional_paid_cost,
        prefix_optional_paid_potions as i32,
        root_fast.alchemize_count as i32,
        root_fast.empty_potion_slots as i32,
        &root_baseline,
    );
    root_full.beam_rank_score = compute_beam_rank_score_with_centi(
        &root_fast,
        &root_full,
        &root_baseline,
        profile.base_score_only,
        profile.boss_tempo_hp_pricing,
        profile.beam_weight_perturbation,
        options.eval_mode,
        prefix_net_potion_cost_centi,
        prefix_len,
    );
    let mut best_seen_max_dark_evoke = root_full.max_dark_evoke;
    let mut best_seen_poison_and_doom = root_full.total_poison_and_doom;
    let mut best_seen_board_investment = root_full.board_investment;
    let root_rare_idx = arena.push_rare_eval(RareNodeEval {
        growth_rewards: root_fast.growth_rewards,
        relic_eval: root_fast.relic_eval,
    });
    let root_terminal =
        !start_state.is_in_progress || root_fast.won || root_fast.player_dead || root_fast.is_event_defeat;
    let mut root_node = SearchNode {
        state_handle: root_state_handle,
        state_hash: root_hash,
        beam_rank_score: root_fast.base_score,
        turn: start_state
            .player
            .turn_number
            .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        action_count: prefix_len,
        potion_count: prefix_potions.min(u8::MAX as u16) as u8,
        explicit_potion_count: prefix_potions.min(u8::MAX as u16) as u8,
        optional_paid_potion_count: prefix_optional_paid_potions.min(u8::MAX as u16) as u8,
        used_potion_slot_mask: prefix_used_slot_mask,
        potion_strategic_cost: prefix_potion_cost.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        optional_paid_potion_cost: prefix_optional_paid_cost
            .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        ambergris_count: prefix_ambergris.min(u8::MAX as u16) as u8,
        forced_used_mask: prefix_forced_mask,
        forced_ambergris_count: prefix_forced_amb.min(u8::MAX as u16) as u8,
        node_flags: if root_terminal {
            NODE_FLAG_IS_TERMINAL
        } else {
            0
        },
        fast_eval: StoredFastEval::from(&root_fast),
        rare_eval_idx: root_rare_idx,
        ..Default::default()
    };
    root_node.set_full_eval(&root_full.to_stored());
    let root_id = arena.push_node(root_node);

    let mut current_turn_frontier: Vec<NodeId> = Vec::new();
    let mut completed: Vec<NodeId> = Vec::new();
    let mut terminal_tracker = crate::eval::FinalPlanTracker::new(
        &root_baseline,
        policy.potion_policy,
        Some(policy.theft_policy),
        root_baseline.minimum_required_potion_uses,
    );
    if arena.get(root_id).is_terminal() {
        terminal_tracker.observe_node(arena, root_id, &root_baseline);
        completed.push(root_id);
    } else {
        current_turn_frontier.push(root_id);
    }

    let mut expanded_nodes = 0usize;
    let mut transition_count = 0u64;
    let mut choice_replay_attempts = 0u64;
    let mut incumbent_pruned = 0u64;
    let mut por_pruned = 0u64;
    let mut termination: &'static str = "None";
    let mut early_turn_frontiers = Vec::new();
    let mut boss_tempo_prefixes = Vec::new();
    let mut latest_completed_turn_nodes: Vec<NodeId> = Vec::new();
    let mut last_active_frontier: Vec<NodeId> = Vec::new();
    let mut active_frontier: Vec<NodeId> = Vec::new();
    let mut next_step_candidates: Vec<NodeId> = Vec::new();
    let mut next_turn_candidates: Vec<NodeId> = Vec::new();
    let mut turn_setup_ended_turn: Vec<NodeId> = Vec::new();
    let mut shortlist_buf: Vec<NodeId> = Vec::new();
    let mut sp_mid_unused: Vec<NodeId> = Vec::new();

    let mut has_victory = completed.iter().any(|&id| arena.get(id).fast_eval.won());
    let mut best_won_hp_lost: Option<i32> = completed
        .iter()
        .filter(|&&id| arena.get(id).fast_eval.won())
        .map(|&id| arena.get(id).fast_eval.cumulative_hp_lost as i32)
        .min();
    let mut last_progress_ms: Option<u64> = None;
    let mut best_seen_enemy_hp = root_fast.enemy_hp;
    let mut best_seen_alive_enemies = root_fast.alive_enemy_count + root_fast.reviving_enemy_count;
    let mut turns_without_progress = 0i32;
    let mut turns_since_enemy_hp_decreased = 0i32;
    let mut best_victory_turn: Option<i32> = None;
    let mut best_victory_key: Option<(i64, i32, i32)> = None;
    let mut best_victory_clean_zero_cost = false;

    const MAX_ACTIONS_PER_TURN: usize = 64;
    let max_turns = policy.max_turns.max(1);
    let beam_width = profile.beam_width.max(1);
    let check_theft = policy.theft_policy == SolverTheftPolicy::PreserveResources;

    #[inline]
    fn push_worker_candidate_node(
        arena: &mut NodeArena,
        cand: &WorkerCandidate,
        state_handle: PackedHandle,
        choices_offset: u32,
        choices_len: u8,
    ) -> NodeId {
        let mut node_flags = 0u8;
        if cand.has_extra_end_turn {
            node_flags |= NODE_FLAG_HAS_EXTRA_END_TURN;
        }
        if cand.is_terminal {
            node_flags |= NODE_FLAG_IS_TERMINAL;
        }
        let rare_eval_idx = arena.push_opt_rare_eval(cand.rare_eval);
        let (
            beam_rank_score,
            rollout_score,
            effective_defense,
            board_investment,
            persistent_buff_value,
            max_dark_evoke,
            total_poison_and_doom,
            setup_score,
            reachable_hand_value,
            optionality_cards,
            best_power_priority,
        ) = if let Some(ref full) = cand.full_eval {
            node_flags |= NODE_FLAG_HAS_FULL_EVAL;
            let rs = if let Some(rs) = full.rollout_score {
                node_flags |= NODE_FLAG_HAS_ROLLOUT_SCORE;
                rs
            } else {
                full.choice_lookahead_score.unwrap_or(0.0)
            };
            if full.has_choice_lookahead {
                node_flags |= NODE_FLAG_HAS_CHOICE_LOOKAHEAD;
            }
            (
                full.beam_rank_score,
                rs,
                full.effective_defense.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.board_investment.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.persistent_buff_value
                    .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.max_dark_evoke.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.total_poison_and_doom
                    .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.setup_score.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.reachable_hand_value
                    .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.optionality_cards.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                full.best_power_priority,
            )
        } else {
            (
                cand.base_score,
                0.0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                PowerRoutePriority::Low,
            )
        };
        let turn = cand.turn.clamp(i16::MIN as i32, i16::MAX as i32) as i16;
        let potion_strategic_cost =
            cand.potion_strategic_cost.clamp(i16::MIN as i32, i16::MAX as i32) as i16;
        let optional_paid_potion_cost = cand
            .optional_paid_potion_cost
            .clamp(i16::MIN as i32, i16::MAX as i32)
            as i16;
        let potion_count = cand.potion_count.min(u8::MAX as u16) as u8;
        let explicit_potion_count = cand.explicit_potion_count.min(u8::MAX as u16) as u8;
        let optional_paid_potion_count =
            cand.optional_paid_potion_count.min(u8::MAX as u16) as u8;
        let automatic_potion_count = cand.automatic_potion_count.min(u8::MAX as u16) as u8;
        let ambergris_count = cand.ambergris_count.min(u8::MAX as u16) as u8;
        let forced_ambergris_count = cand.forced_ambergris_count.min(u8::MAX as u16) as u8;
        let (of_hash, tac_sig) = (cand.of_hash, cand.tac_sig);
        let nid = arena.push_node_with(|| SearchNode {
            state_hash: cand.state_hash,
            forced_used_mask: cand.forced_used_mask,
            beam_rank_score,
            rollout_score,
            por_key: cand.por_key,
            fast_eval: cand.fast_eval,
            state_handle,
            action: cand.action,
            parent_raw: cand.parent_id.0,
            choices_offset,
            rare_eval_idx,
            effective_defense,
            board_investment,
            persistent_buff_value,
            max_dark_evoke,
            total_poison_and_doom,
            turn,
            action_count: cand.action_count,
            used_potion_slot_mask: cand.used_potion_slot_mask,
            potion_strategic_cost,
            optional_paid_potion_cost,
            setup_score,
            reachable_hand_value,
            optionality_cards,
            choices_len,
            potion_count,
            explicit_potion_count,
            optional_paid_potion_count,
            automatic_potion_count,
            ambergris_count,
            forced_ambergris_count,
            boundary_rank: 0,
            best_power_priority,
            node_flags,
        });
        if of_hash != 0 || tac_sig != 0 {
            arena.set_sigs(nid, of_hash, tac_sig);
        }
        nid
    }

    #[inline]
    #[allow(clippy::too_many_arguments)]
    fn commit_one_accepted(
        w_idx: usize,
        c_idx: usize,
        cand: &WorkerCandidate,
        slab: &LocalStateSlab,
        staged_choices: &ChoiceArena,
        root_baseline: &RootEvalBaseline,
        policy: &SearchPolicy,
        cert: &ClosureCertificate,
        incumbent_table: &PrimaryIncumbentTable,
        incumbent: &mut FrozenIncumbentBound,
        allow_paid_optional_potions: bool,
        check_theft: bool,
        options: &PassSearchOptions,
        arena: &mut NodeArena,
        turn_arena: &mut MainStateArena,
        completed: &mut Vec<NodeId>,
        terminal_tracker: &mut crate::eval::FinalPlanTracker,
        next_step_candidates: &mut Vec<NodeId>,
        next_turn_candidates: &mut Vec<NodeId>,
        defer_mid_turn: Option<&mut Vec<AcceptedMidTurn>>,
        packed_state_bytes_total: &mut u64,
        has_victory: &mut bool,
        best_won_hp_lost: &mut Option<i32>,
        best_victory_turn: &mut Option<i32>,
        best_victory_key: &mut Option<(i64, i32, i32)>,
        best_victory_clean_zero_cost: &mut bool,
        hp_target_reached: &mut bool,
    ) {
        if cand.is_terminal {
            if cand.fast_eval.won() && crate::victory_pool::enabled() {
                let key = crate::victory_pool::ResourceKey {
                    player_hp: cand.fast_eval.player_hp,
                    player_max_hp: cand.fast_eval.player_max_hp,
                    used_potion_slot_mask: cand.used_potion_slot_mask,
                    death_save_use_count: cand.fast_eval.death_save_use_count,
                };
                if crate::victory_pool::wants(&key, cand.action_count as usize) {
                    let acts = arena.reconstruct_actions_with_tail(
                        cand.parent_id,
                        cand.has_extra_end_turn,
                        cand.action,
                        staged_choices.materialize(cand.choices_offset, cand.choices_len),
                    );
                    crate::victory_pool::record(key, acts);
                }
            }
            let turn = cand.turn.clamp(i16::MIN as i32, i16::MAX as i32);
            let optional_paid_potion_cost = cand
                .optional_paid_potion_cost
                .clamp(i16::MIN as i32, i16::MAX as i32)
                as i16;
            let potion_count = cand.potion_count.min(u8::MAX as u16) as u8;
            let explicit_potion_count = cand.explicit_potion_count.min(u8::MAX as u16) as u8;
            let optional_paid_potion_count =
                cand.optional_paid_potion_count.min(u8::MAX as u16) as u8;
            let ambergris_count = cand.ambergris_count.min(u8::MAX as u16) as u8;
            let forced_ambergris_count = cand.forced_ambergris_count.min(u8::MAX as u16) as u8;
            if !cand.fast_eval.won()
                && terminal_tracker.can_fast_reject_non_victory(
                    &cand.fast_eval,
                    cand.action_count,
                    cand.forced_used_mask,
                    explicit_potion_count,
                    optional_paid_potion_count,
                    root_baseline,
                )
            {
                return;
            }
            let rare = cand.rare_eval.unwrap_or_default();
            let beam_rank_score = cand
                .full_eval
                .as_ref()
                .map_or(cand.base_score, |f| f.beam_rank_score);
            let (eval_cand, satisfies_hard) = terminal_tracker.evaluate_raw(
                NodeId(0),
                &cand.fast_eval,
                rare,
                cand.action_count,
                turn,
                potion_count,
                explicit_potion_count,
                optional_paid_potion_count,
                optional_paid_potion_cost,
                ambergris_count,
                cand.forced_used_mask,
                forced_ambergris_count,
                cand.used_potion_slot_mask,
                0,
                beam_rank_score,
                cand.state_hash,
                root_baseline,
            );
            if cand.fast_eval.won() {
                *best_won_hp_lost = Some(match *best_won_hp_lost {
                    Some(cur) => cur.min(cand.fast_eval.cumulative_hp_lost as i32),
                    None => cand.fast_eval.cumulative_hp_lost as i32,
                });
                record_victory_and_tighten_precomputed(
                    root_baseline,
                    cert,
                    incumbent_table,
                    incumbent,
                    policy,
                    allow_paid_optional_potions,
                    &cand.fast_eval,
                    cand.turn,
                    cand.potion_count,
                    cand.explicit_potion_count,
                    cand.optional_paid_potion_count,
                    cand.potion_strategic_cost,
                    cand.forced_used_mask,
                    eval_cand.net_persistent_hp_delta_centi,
                    eval_cand.net_potion_opportunity_cost_centi,
                    eval_cand.quality.strategic_hp_deficit,
                    has_victory,
                    best_victory_turn,
                    best_victory_key,
                    best_victory_clean_zero_cost,
                );
                if !*hp_target_reached
                    && options.early_turn_scout_depth == 0
                    && options.boss_tempo_scout_turns == 0
                    && has_reached_acceptable_battle_hp_loss_raw(
                        root_baseline,
                        policy,
                        &cand.fast_eval,
                        &rare,
                        cand.action_count,
                        cand.forced_used_mask,
                        optional_paid_potion_count,
                        explicit_potion_count,
                    )
                    && (!options.allow_paid_optional_potions
                        || !PotionUsePolicy::can_any_paid_potion_improve_on(
                            true,
                            true,
                            cand.fast_eval.death_save_use_count as i32,
                            cand.fast_eval.player_hp as i32,
                            cand.fast_eval.player_max_hp as i32,
                            cand.used_potion_slot_mask,
                            cand.fast_eval.outstanding_stolen as i32,
                            cand.fast_eval.forfeits_gold(),
                            check_theft,
                            root_baseline,
                        ))
                {
                    *hp_target_reached = true;
                }
            }
            if terminal_tracker.would_improve(&eval_cand, satisfies_hard) {
                let (choices_offset, choices_len) = arena.choices.extend_from_arena_slice(
                    staged_choices,
                    cand.choices_offset,
                    cand.choices_len,
                );
                let nid = push_worker_candidate_node(
                    arena,
                    cand,
                    PackedHandle::default(),
                    choices_offset,
                    choices_len,
                );
                terminal_tracker.record(nid, eval_cand, satisfies_hard);
                completed.push(nid);
            }
            return;
        }
        if !cand.turn_completed {
            if let Some(buf) = defer_mid_turn {
                let beam_score = cand
                    .full_eval
                    .as_ref()
                    .map_or(cand.base_score, |f| f.beam_rank_score);
                buf.push(AcceptedMidTurn {
                    w_idx: w_idx as u16,
                    potion_count: cand.potion_count.min(u8::MAX as u16) as u8,
                    explicit_potion_count: cand.explicit_potion_count.min(u8::MAX as u16) as u8,
                    c_idx: c_idx as u32,
                    beam_score,
                });
                return;
            }
        }
        let state_handle = if cand.turn_completed {
            let state_bytes = slab.get(cand.state_slab_idx, cand.state_off, cand.state_len);
            *packed_state_bytes_total += state_bytes.len() as u64;
            turn_arena.commit_slice(state_bytes)
        } else {
            PackedHandle {
                slab: w_idx as u32,
                offset: c_idx as u32,
                len: 0,
            }
        };
        let (choices_offset, choices_len) = arena.choices.extend_from_arena_slice(
            staged_choices,
            cand.choices_offset,
            cand.choices_len,
        );
        let nid = push_worker_candidate_node(arena, cand, state_handle, choices_offset, choices_len);

        if cand.turn_completed {
            next_turn_candidates.push(nid);
        } else {
            next_step_candidates.push(nid);
        }
    }

    let mut commit_wave_candidates =
        |scratches: &mut [WorkerScratch],
         tt: &mut ShardedParetoTT,
         arena: &mut NodeArena,
         turn_arena: &mut MainStateArena,
         incumbent: &mut FrozenIncumbentBound,
         completed: &mut Vec<NodeId>,
         terminal_tracker: &mut crate::eval::FinalPlanTracker,
         next_step_candidates: &mut Vec<NodeId>,
         next_turn_candidates: &mut Vec<NodeId>,
         mut defer_mid_turn: Option<&mut Vec<AcceptedMidTurn>>,
         transition_count: &mut u64,
         choice_replay_attempts: &mut u64,
         incumbent_pruned: &mut u64,
         por_pruned: &mut u64,
         packed_state_bytes_total: &mut u64,
         has_victory: &mut bool,
         best_won_hp_lost: &mut Option<i32>,
         best_victory_turn: &mut Option<i32>,
         best_victory_key: &mut Option<(i64, i32, i32)>,
         best_victory_clean_zero_cost: &mut bool,
         hp_target_reached: &mut bool,
         parent_count: usize,
         parent_slices_valid: bool,
         parent_slices: &[AtomicU64],
         sort_list: &mut Vec<(usize, usize, (u32, u32, u32))>| {
            let mut total_cands = 0usize;
            for wo in scratches.iter() {
                debug_assert_eq!(wo.candidates.len(), wo.cand_shards.len());
                debug_assert_eq!(wo.candidates.len(), wo.cand_fast_meta.len());
                total_cands += wo.candidates.len();
                *transition_count += wo.transitions;
                *choice_replay_attempts += wo.choice_replay_attempts;
                *incumbent_pruned += wo.incumbent_pruned;
                tt.branches_pruned += wo.tt_probe_pruned;
                *por_pruned += wo.por_pruned;
            }
            if let Some(buf) = defer_mid_turn.as_deref_mut() {
                buf.reserve(total_cands);
            } else {
                next_step_candidates.reserve(total_cands);
            }

            if let Some(pool) = active_pool.filter(|_| total_cands >= 1024) {
                if parent_slices_valid {
                    active_parent_slices.clear();
                    let mut base_sort = 0u32;
                    for slice_atom in &parent_slices[..parent_count] {
                        let raw = slice_atom.load(Ordering::Relaxed);
                        if raw == 0 {
                            continue;
                        }
                        let (w_idx, start, len) = unpack_parent_slice(raw);
                        active_parent_slices.push((
                            base_sort,
                            w_idx as u16,
                            start as u32,
                            len as u32,
                        ));
                        base_sort += len as u32;
                    }
                    let scratches_ref: &[WorkerScratch] = &*scratches;
                    pool.install(|| {
                        tt.insert_grouped_parallel_from_slices(
                            active_parent_slices,
                            tt_group_accepted,
                            |w| scratches_ref[w].cand_shards.as_slice(),
                            |w, c| {
                                let cand = &scratches_ref[w].candidates[c];
                                (cand.state_hash, cand.label)
                            },
                        );
                    });
                    *tt_cur_epoch = tt_cur_epoch.wrapping_add(1);
                    if *tt_cur_epoch == 0 {
                        tt_accepted_epoch.fill(0);
                        *tt_cur_epoch = 1;
                    }
                    let epoch = *tt_cur_epoch;
                    if tt_accepted_epoch.len() < total_cands {
                        tt_accepted_epoch.resize(total_cands, 0);
                    }
                    for acc in tt_group_accepted.iter() {
                        for &idx in acc {
                            tt_accepted_epoch[idx as usize] = epoch;
                        }
                    }
                    #[cfg(debug_assertions)]
                    let mut prev_sort_key: Option<(u32, u32, u32)> = None;
                    for &(base_sort, w_idx_u16, start_u32, len_u32) in active_parent_slices.iter() {
                        let w_idx = w_idx_u16 as usize;
                        let wo = &scratches[w_idx];
                        let start = start_u32 as usize;
                        let len = len_u32 as usize;
                        for i in 0..len {
                            let c_idx = start + i;
                            let sort_idx = base_sort as usize + i;
                            let fmeta = wo.cand_fast_meta[c_idx];
                            let is_terminal = (fmeta.flags & 1) != 0;
                            #[cfg(debug_assertions)]
                            {
                                let cand = &wo.candidates[c_idx];
                                debug_assert_eq!(is_terminal, cand.is_terminal);
                                debug_assert_eq!((fmeta.flags & 2) != 0, cand.turn_completed);
                                debug_assert!(
                                    prev_sort_key.is_none_or(|p| p <= cand.sort_key),
                                    "parent_slices commit out of sort_key order: {:?} > {:?}",
                                    prev_sort_key,
                                    cand.sort_key
                                );
                                prev_sort_key = Some(cand.sort_key);
                            }
                            if !is_terminal
                                && tt_accepted_epoch[sort_idx] != epoch
                                && crate::ref_trace::enabled()
                            {
                                crate::ref_trace::record_stage(
                                    wo.candidates[c_idx].state_hash,
                                    "ttReject",
                                );
                            }
                            if is_terminal || tt_accepted_epoch[sort_idx] == epoch {
                                if fmeta.flags == 0 {
                                    if let Some(buf) = defer_mid_turn.as_deref_mut() {
                                        buf.push(AcceptedMidTurn {
                                            w_idx: w_idx as u16,
                                            potion_count: fmeta.potion_count,
                                            explicit_potion_count: fmeta.explicit_potion_count,
                                            c_idx: c_idx as u32,
                                            beam_score: fmeta.beam_score,
                                        });
                                        continue;
                                    }
                                }
                                let cand = &wo.candidates[c_idx];
                                commit_one_accepted(
                                    w_idx,
                                    c_idx,
                                    cand,
                                    &wo.slab,
                                    &wo.staged_choices,
                                    &root_baseline,
                                    policy,
                                    cert,
                                    incumbent_table,
                                    incumbent,
                                    options.allow_paid_optional_potions,
                                    check_theft,
                                    &options,
                                    arena,
                                    turn_arena,
                                    completed,
                                    terminal_tracker,
                                    next_step_candidates,
                                    next_turn_candidates,
                                    defer_mid_turn.as_deref_mut(),
                                    packed_state_bytes_total,
                                    has_victory,
                                    best_won_hp_lost,
                                    best_victory_turn,
                                    best_victory_key,
                                    best_victory_clean_zero_cost,
                                    hp_target_reached,
                                );
                            }
                        }
                    }
                } else {
                    tt_flat_refs.clear();
                    tt_flat_refs.reserve(total_cands);
                    for b in tt_shard_buckets.iter_mut() {
                        b.clear();
                    }
                    sort_list.clear();
                    for (w_idx, wo) in scratches.iter().enumerate() {
                        for (c_idx, cand) in wo.candidates.iter().enumerate() {
                            sort_list.push((w_idx, c_idx, cand.sort_key));
                        }
                    }
                    sort_list.sort_unstable_by_key(|&(_, _, sk)| sk);
                    for &(w_idx, c_idx, _) in sort_list.iter() {
                        let cand = &scratches[w_idx].candidates[c_idx];
                        let sort_idx = tt_flat_refs.len();
                        tt_flat_refs.push((w_idx, c_idx));
                        if !cand.is_terminal {
                            tt_shard_buckets[cand.state_hash.shard_index()].push((
                                sort_idx,
                                cand.state_hash,
                                cand.label,
                            ));
                        }
                    }
                    if tt_accepted_flags.len() < tt_flat_refs.len() {
                        tt_accepted_flags.resize_with(tt_flat_refs.len(), || AtomicU8::new(0));
                    }
                    let flags_slice = &tt_accepted_flags[..tt_flat_refs.len()];
                    pool.install(|| {
                        tt.insert_sharded_batch_atomic_flags(tt_shard_buckets, true, flags_slice);
                    });
                    for (sort_idx, &(w_idx, c_idx)) in tt_flat_refs.iter().enumerate() {
                        let wo = &scratches[w_idx];
                        let cand = &wo.candidates[c_idx];
                        let accepted =
                            cand.is_terminal || flags_slice[sort_idx].load(Ordering::Relaxed) != 0;
                        if !accepted && crate::ref_trace::enabled() {
                            crate::ref_trace::record_stage2(cand.state_hash, cand.of_hash, "ttReject");
                        }
                        if accepted {
                            commit_one_accepted(
                                w_idx,
                                c_idx,
                                cand,
                                &wo.slab,
                                &wo.staged_choices,
                                &root_baseline,
                                policy,
                                cert,
                                incumbent_table,
                                incumbent,
                                options.allow_paid_optional_potions,
                                check_theft,
                                &options,
                                arena,
                                turn_arena,
                                completed,
                                terminal_tracker,
                                next_step_candidates,
                                next_turn_candidates,
                                defer_mid_turn.as_deref_mut(),
                                packed_state_bytes_total,
                                has_victory,
                                best_won_hp_lost,
                                best_victory_turn,
                                best_victory_key,
                                best_victory_clean_zero_cost,
                                hp_target_reached,
                            );
                        }
                    }
                }
            } else if parent_slices_valid {
                #[cfg(debug_assertions)]
                let mut prev_sort_key: Option<(u32, u32, u32)> = None;
                for slice_atom in &parent_slices[..parent_count] {
                    let raw = slice_atom.load(Ordering::Relaxed);
                    if raw == 0 {
                        continue;
                    }
                    let (w_idx, start, len) = unpack_parent_slice(raw);
                    let wo = &scratches[w_idx];
                    let end = start + len;
                    for c_idx in start..end {
                        if c_idx + 4 < end && wo.cand_shards[c_idx + 4] != u16::MAX {
                            tt.prefetch(wo.candidates[c_idx + 4].state_hash);
                        }
                        let fmeta = wo.cand_fast_meta[c_idx];
                        let is_terminal = (fmeta.flags & 1) != 0;
                        let cand = &wo.candidates[c_idx];
                        #[cfg(debug_assertions)]
                        {
                            debug_assert_eq!(is_terminal, cand.is_terminal);
                            debug_assert_eq!((fmeta.flags & 2) != 0, cand.turn_completed);
                            debug_assert!(
                                prev_sort_key.is_none_or(|p| p <= cand.sort_key),
                                "parent_slices commit out of sort_key order: {:?} > {:?}",
                                prev_sort_key,
                                cand.sort_key
                            );
                            prev_sort_key = Some(cand.sort_key);
                        }
                        let accepted = is_terminal || tt.try_insert_single(cand.state_hash, cand.label);
                        if !accepted && crate::ref_trace::enabled() {
                            crate::ref_trace::record_stage2(cand.state_hash, cand.of_hash, "ttReject");
                        }
                        if accepted {
                            if fmeta.flags == 0 {
                                if let Some(buf) = defer_mid_turn.as_deref_mut() {
                                    buf.push(AcceptedMidTurn {
                                        w_idx: w_idx as u16,
                                        potion_count: fmeta.potion_count,
                                        explicit_potion_count: fmeta.explicit_potion_count,
                                        c_idx: c_idx as u32,
                                        beam_score: fmeta.beam_score,
                                    });
                                    continue;
                                }
                            }
                            commit_one_accepted(
                                w_idx,
                                c_idx,
                                cand,
                                &wo.slab,
                                &wo.staged_choices,
                                &root_baseline,
                                policy,
                                cert,
                                incumbent_table,
                                incumbent,
                                options.allow_paid_optional_potions,
                                check_theft,
                                &options,
                                arena,
                                turn_arena,
                                completed,
                                terminal_tracker,
                                next_step_candidates,
                                next_turn_candidates,
                                defer_mid_turn.as_deref_mut(),
                                packed_state_bytes_total,
                                has_victory,
                                best_won_hp_lost,
                                best_victory_turn,
                                best_victory_key,
                                best_victory_clean_zero_cost,
                                hp_target_reached,
                            );
                        }
                    }
                }
            } else {
                sort_list.clear();
                for (w_idx, wo) in scratches.iter().enumerate() {
                    for (c_idx, cand) in wo.candidates.iter().enumerate() {
                        sort_list.push((w_idx, c_idx, cand.sort_key));
                    }
                }
                sort_list.sort_unstable_by_key(|&(_, _, sk)| sk);
                for &(w_idx, c_idx, _) in sort_list.iter() {
                    let wo = &scratches[w_idx];
                    let cand = &wo.candidates[c_idx];
                    let accepted =
                        cand.is_terminal || tt.try_insert_single(cand.state_hash, cand.label);
                    if !accepted && crate::ref_trace::enabled() {
                        crate::ref_trace::record_stage2(cand.state_hash, cand.of_hash, "ttReject");
                    }
                    if accepted {
                        commit_one_accepted(
                            w_idx,
                            c_idx,
                            cand,
                            &wo.slab,
                            &wo.staged_choices,
                            &root_baseline,
                            policy,
                            cert,
                            incumbent_table,
                            incumbent,
                            options.allow_paid_optional_potions,
                            check_theft,
                            &options,
                            arena,
                            turn_arena,
                            completed,
                            terminal_tracker,
                            next_step_candidates,
                            next_turn_candidates,
                            defer_mid_turn.as_deref_mut(),
                            packed_state_bytes_total,
                            has_victory,
                            best_won_hp_lost,
                            best_victory_turn,
                            best_victory_key,
                            best_victory_clean_zero_cost,
                            hp_target_reached,
                        );
                    }
                }
            }
        };

    // Depth-0 TurnSetup expansion when root state starts paused on a pending choice
    // (e.g., GamblingChip / ToolsOfTheTrade / HistoryCourse / Dread / Entropy / Toolbox).
    if !arena.get(root_id).is_terminal() && start_state.pending.is_some() {
        for s in scratches.iter_mut() {
            if s.wave_dirty {
                s.reset_for_wave();
            }
        }
        scratches[0].wave_dirty = true;
        let filled_at_start = start_state
            .player
            .potion_slots
            .iter()
            .filter(|s| s.is_some())
            .count()
            .min(u8::MAX as usize) as u8;
        let setup_task = ActionTask {
            parent_rank: 0,
            parent_id: root_id,
            parent_turn: start_state.player.turn_number,
            parent_action_count: prefix_len,
            parent_potion_count: prefix_potions,
            parent_explicit_potion_count: prefix_potions,
            parent_optional_paid_potion_count: prefix_optional_paid_potions,
            parent_automatic_potion_count: 0,
            parent_filled_potions: filled_at_start,
            parent_used_potion_slot_mask: prefix_used_slot_mask,
            parent_potion_cost: prefix_potion_cost,
            parent_optional_paid_potion_cost: prefix_optional_paid_cost,
            parent_ambergris_count: prefix_ambergris,
            parent_forced_used_mask: prefix_forced_mask,
            parent_forced_ambergris_count: prefix_forced_amb,
            parent_has_choice_lookahead: false,
            parent_choice_lookahead_score: None,
            action_ord: 0,
            spec: ActionSpec::TurnSetup,
        };
        let frozen_setup_inc = *incumbent;
        let mut setup_hp_target = false;
        if parent_slices.is_empty() {
            parent_slices.push(AtomicU64::new(0));
        }
        {
            let mut probe_access = ProbeCacheAccess::SingleThread(choice_probe_cache);
            execute_action_from_parent(
                &mut scratches[0],
                &start_state,
                &setup_task,
                &root.static_ctx,
                content,
                &root_baseline,
                policy,
                profile,
                cert,
                &frozen_setup_inc,
                tt,
                &mut probe_access,
                &sensitivity,
                options.allow_paid_optional_potions,
                options.eval_mode,
            );
        }
        if let Some(err) = scratches[0].fatal_error.take() {
            abort.record_error(err);
            return Err(abort.clone_error().expect("abort error recorded"));
        }
        let setup_len = scratches[0].candidates.len();
        parent_slices[0].store(
            if setup_len > 0 {
                pack_parent_slice(0, 0, setup_len)
            } else {
                0
            },
            Ordering::Relaxed,
        );
        next_step_candidates.clear();
        turn_setup_ended_turn.clear();
        commit_wave_candidates(
            scratches,
            tt,
            arena,
            turn_staging_arena,
            incumbent,
            &mut completed,
            &mut terminal_tracker,
            &mut next_step_candidates,
            &mut turn_setup_ended_turn,
            None,
            &mut transition_count,
            &mut choice_replay_attempts,
            &mut incumbent_pruned,
            &mut por_pruned,
            &mut packed_state_bytes_total,
            &mut has_victory,
            &mut best_won_hp_lost,
            &mut best_victory_turn,
            &mut best_victory_key,
            &mut best_victory_clean_zero_cost,
            &mut setup_hp_target,
            1,
            true,
            parent_slices,
            sort_list,
        );

        current_turn_frontier.clear();
        if setup_hp_target {
            termination = "HpTarget";
        } else if !next_step_candidates.is_empty() {
            step_arena.clear();
            for &nid in &next_step_candidates {
                let tmp_h = arena.get(nid).state_handle;
                let wo = &scratches[tmp_h.slab as usize];
                let cand = &wo.candidates[tmp_h.offset as usize];
                let bytes = wo.slab.get(cand.state_slab_idx, cand.state_off, cand.state_len);
                packed_state_bytes_total += bytes.len() as u64;
                arena.get_mut(nid).state_handle = step_arena.commit_slice(bytes);
            }

            let mut use_setup_rollout = false;
            let has_time_for_setup_rollout = profile.soft_time_budget_ms == 0
                || (started.elapsed().as_millis() as u64) < profile.soft_time_budget_ms;
            if next_step_candidates.len() > beam_width
                && options.rollout_horizon_turns > 0
                && !cancel.load(Ordering::Relaxed)
                && has_time_for_setup_rollout
            {
                let shortlist_cap = next_step_candidates.len().min(beam_width * 2);
                if next_step_candidates.len() > shortlist_cap {
                    BeamRetentionPolicy::prune_wave_with_rollout_into(
                        arena,
                        &next_step_candidates,
                        shortlist_cap,
                        profile.potion_free_beam_width,
                        profile.potion_beam_width,
                        &root_baseline,
                        profile.second_rank_band,
                        profile.aggressive_power_commitment,
                        false,
                        false,
                        active_pool,
                        &mut shortlist_buf,
                        prune_scratch,
                    );
                } else {
                    shortlist_buf.clear();
                    shortlist_buf.extend_from_slice(&next_step_candidates);
                }
                let rollout_deadline = (profile.soft_time_budget_ms > 0)
                    .then(|| started + Duration::from_millis(profile.soft_time_budget_ms));
                evaluate_turn_boundary_rollouts_into(
                    step_arena,
                    arena,
                    &shortlist_buf,
                    &root.static_ctx,
                    content,
                    &root_baseline,
                    policy,
                    profile,
                    options.eval_mode,
                    2,
                    rollout_deadline,
                    active_pool,
                    cancel,
                    rollout_workspaces,
                    Some(turn_rollout_cache),
                    rollout_results,
                );
                for (idx, maybe_rr) in rollout_results.drain(..).enumerate() {
                    let Some(rr) = maybe_rr else { continue };
                    let pid = shortlist_buf[idx];
                    arena.get_mut(pid).set_rollout_score(rr.rollout_score);
                    if let Some(pv) = rr.promoted_victory {
                        let pnode = arena.get(pid).clone();
                        let mut cur_parent = pid;
                        let total_acts = pv.steps.len();
                        let mut cur_turn = pnode.turn as i32;
                        let mut final_nid = pid;
                        for (step_idx, step) in pv.steps.iter().enumerate() {
                            let is_last = step_idx + 1 == total_acts;
                            let (kind, step_turn) = if step.is_end_turn != 0 {
                                let t = cur_turn;
                                cur_turn += 1;
                                (CompactActionKind::EndTurn, t)
                            } else {
                                (
                                    CompactActionKind::PlayCard {
                                        card_handle: step.card_handle,
                                        target_handle: if step.target_handle == u32::MAX {
                                            None
                                        } else {
                                            Some(step.target_handle)
                                        },
                                    },
                                    cur_turn,
                                )
                            };
                            let (c_off, c_len) = arena.choices.push_raw_slab_slice(
                                &pv.choices.steps_meta,
                                &pv.choices.indices,
                                step.choices_offset,
                                step.choices_len,
                            );
                            let node_turn = if is_last { pv.final_turn } else { step_turn };
                            let rare_eval_idx = if is_last {
                                arena.push_rare_eval(RareNodeEval {
                                    growth_rewards: pv.final_fast.growth_rewards,
                                    relic_eval: pv.final_fast.relic_eval,
                                })
                            } else {
                                pnode.rare_eval_idx
                            };
                            let (step_action, step_por_key) =
                                CompactAction::new(kind, step_turn, PorActionClass::Barrier);
                            let nid = arena.push_node(SearchNode {
                                parent_raw: cur_parent.0,
                                action: step_action,
                                por_key: step_por_key,
                                choices_offset: c_off,
                                choices_len: c_len,
                                state_handle: PackedHandle::default(),
                                state_hash: if is_last {
                                    pv.final_state_hash
                                } else {
                                    pnode.state_hash
                                },
                                beam_rank_score: if is_last {
                                    pv.final_fast.base_score
                                } else {
                                    pnode.beam_rank_score
                                },
                                turn: node_turn.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                                action_count: pnode.action_count + step_idx as u16 + 1,
                                potion_count: if is_last {
                                    (pnode.potion_count as u16 + pv.auto_potions_used)
                                        .min(u8::MAX as u16) as u8
                                } else {
                                    pnode.potion_count
                                },
                                explicit_potion_count: pnode.explicit_potion_count,
                                optional_paid_potion_count: pnode.optional_paid_potion_count,
                                automatic_potion_count: if is_last {
                                    (pnode.automatic_potion_count as u16 + pv.auto_potions_used)
                                        .min(u8::MAX as u16) as u8
                                } else {
                                    pnode.automatic_potion_count
                                },
                                used_potion_slot_mask: pnode.used_potion_slot_mask,
                                potion_strategic_cost: pnode.potion_strategic_cost,
                                optional_paid_potion_cost: pnode.optional_paid_potion_cost,
                                ambergris_count: pnode.ambergris_count,
                                forced_used_mask: pnode.forced_used_mask,
                                forced_ambergris_count: pnode.forced_ambergris_count,
                                node_flags: if is_last { NODE_FLAG_IS_TERMINAL } else { 0 },
                                fast_eval: if is_last {
                                    StoredFastEval::from(&pv.final_fast)
                                } else {
                                    pnode.fast_eval
                                },
                                rare_eval_idx,
                                ..Default::default()
                            });
                            cur_parent = nid;
                            final_nid = nid;
                        }
                        let promoted_fast = StoredFastEval::from(&pv.final_fast);
                        record_victory_and_tighten(
                            &root_baseline,
                            cert,
                            incumbent_table,
                            incumbent,
                            policy,
                            options.allow_paid_optional_potions,
                            &promoted_fast,
                            pv.final_turn,
                            pnode.potion_count as u16 + pv.auto_potions_used,
                            pnode.explicit_potion_count as u16,
                            pnode.optional_paid_potion_count as u16,
                            pnode.potion_strategic_cost as i32,
                            pnode.optional_paid_potion_cost as i32,
                            pnode.used_potion_slot_mask,
                            pnode.forced_used_mask,
                            &mut has_victory,
                            &mut best_victory_turn,
                            &mut best_victory_key,
                            &mut best_victory_clean_zero_cost,
                        );
                        if pv.final_fast.won {
                            best_won_hp_lost = Some(match best_won_hp_lost {
                                Some(cur) => cur.min(pv.final_fast.cumulative_hp_lost),
                                None => pv.final_fast.cumulative_hp_lost,
                            });
                        }
                        terminal_tracker.observe_node(arena, final_nid, &root_baseline);
                        completed.push(final_nid);
                    }
                }
                std::mem::swap(&mut next_step_candidates, &mut shortlist_buf);
                shortlist_buf.clear();
                use_setup_rollout = true;
            }
            BeamRetentionPolicy::prune_wave_with_rollout_into(
                arena,
                &next_step_candidates,
                beam_width,
                profile.potion_free_beam_width,
                profile.potion_beam_width,
                &root_baseline,
                profile.second_rank_band,
                profile.aggressive_power_commitment,
                false,
                use_setup_rollout,
                active_pool,
                &mut current_turn_frontier,
                prune_scratch,
            );
            if crate::escort::enabled() {
                let a: &NodeArena = &*arena;
                crate::escort::fix_kept(
                    crate::escort::STAGE_BOUNDARY,
                    &next_step_candidates,
                    &mut current_turn_frontier,
                    beam_width,
                    |id| a.get(id).state_hash,
                    |id| a.clone_sig(id, false),
                    |id| a.beam_score(id, use_setup_rollout),
                );
            }
            if crate::ref_trace::enabled() {
                let a: &NodeArena = &*arena;
                trace_prune(
                    a,
                    &next_step_candidates,
                    &current_turn_frontier,
                    |id| a.get(id).state_hash,
                    use_setup_rollout,
                    "pruneSetup",
                    beam_width,
                    Some(a),
                    None,
                    &PruneTuning::DEFAULT,
                    false,
                );
            }
        }
    }

    for turn_layer in 0..max_turns {
        if termination == "HpTarget" {
            break;
        }
        if current_turn_frontier.is_empty() && (turn_layer > 0 || turn_setup_ended_turn.is_empty()) {
            break;
        }
        if has_victory
            && past_post_victory_turn_cap(
                policy,
                best_victory_turn,
                best_victory_clean_zero_cost,
                root_baseline.start_turn_number + turn_layer,
            )
        {
            break;
        }
        if let Some(err) = abort.clone_error() {
            return Err(err);
        }
        if cancel.load(Ordering::Relaxed) {
            termination = "Cancelled";
            break;
        }
        if expanded_nodes >= profile.max_expanded_nodes {
            termination = BeamWidthPortfolio::NODE_LIMIT_TERMINATION;
            break;
        }
        if profile.soft_time_budget_ms > 0
            && (started.elapsed().as_millis() as u64) >= profile.soft_time_budget_ms
        {
            termination = "TimeLimit";
            break;
        }

        if turn_layer > 0 {
            turn_staging_arena.clear();
        }
        active_frontier.clear();
        active_frontier.append(&mut current_turn_frontier);
        next_turn_candidates.clear();
        if turn_layer == 0 && !turn_setup_ended_turn.is_empty() {
            next_turn_candidates.append(&mut turn_setup_ended_turn);
        }
        let remaining_pass_nodes = profile.max_expanded_nodes.saturating_sub(expanded_nodes);
        let per_turn_cap = if has_victory {
            remaining_pass_nodes
        } else {
            remaining_pass_nodes
                .min((beam_width * 40).max(profile.max_expanded_nodes / 4))
                .max(
                    crate::eval::weights::MINIMUM_TURN_LAYER_EXPANDED_NODES
                        .min(remaining_pass_nodes.max(1)),
                )
        };
        let mut expanded_this_turn = 0usize;
        let mut last_turn_hit_per_turn_cap = false;
        let mut aborted_limit = false;
        let mut hp_target_reached = false;
        let mut frontier_in_worker_slabs = false;

        for _action_depth in 0..=MAX_ACTIONS_PER_TURN {
            if active_frontier.is_empty() {
                break;
            }
            if let Some(err) = abort.clone_error() {
                return Err(err);
            }
            if cancel.load(Ordering::Relaxed) {
                termination = "Cancelled";
                aborted_limit = true;
                break;
            }
            if expanded_nodes >= profile.max_expanded_nodes {
                termination = BeamWidthPortfolio::NODE_LIMIT_TERMINATION;
                aborted_limit = true;
                break;
            }
            if expanded_this_turn >= per_turn_cap {
                last_turn_hit_per_turn_cap = true;
                break;
            }
            if profile.soft_time_budget_ms > 0
                && (started.elapsed().as_millis() as u64) >= profile.soft_time_budget_ms
            {
                termination = "TimeLimit";
                aborted_limit = true;
                break;
            }

            let allowed = (profile.max_expanded_nodes - expanded_nodes)
                .min(per_turn_cap - expanded_this_turn);
            let wave_count = active_frontier.len().min(allowed);
            if wave_count == 0 {
                break;
            }

            let parent_slice = &active_frontier[..wave_count];
            expanded_nodes += wave_count;
            expanded_this_turn += wave_count;
            if crate::ref_trace::enabled() {
                crate::ref_trace::set_layer(turn_layer, _action_depth as i32);
                for &pid in parent_slice {
                    if let Some((p, eq)) =
                        crate::ref_trace::lookup2(arena.get(pid).state_hash, arena.sigs(pid).0)
                    {
                        crate::ref_trace::record(
                            p,
                            crate::ref_trace::RefEvent {
                                stage: "expand",
                                equiv: eq.then_some(true),
                                best_actions: serde_json::to_value(arena.reconstruct_actions(pid))
                                    .ok(),
                                ..Default::default()
                            },
                        );
                    }
                }
                if wave_count < active_frontier.len() {
                    for &pid in &active_frontier[wave_count..] {
                        crate::ref_trace::record_stage2(
                            arena.get(pid).state_hash,
                            arena.sigs(pid).0,
                            "notExpandedBudget",
                        );
                    }
                }
            }

            let frozen_incumbent = *incumbent;
            let parent_source = if frontier_in_worker_slabs {
                ParentStateSource::WorkerSlabs(prev_worker_slabs.as_slice())
            } else {
                ParentStateSource::Main(step_arena)
            };
            let parent_slices_valid = expand_wave_tasks(
                parent_slice,
                dop,
                active_pool,
                &root.static_ctx,
                arena,
                parent_source,
                content,
                &root_baseline,
                policy,
                profile,
                cert,
                &frozen_incumbent,
                tt,
                &*choice_probe_cache,
                &sensitivity,
                options.allow_paid_optional_potions,
                options.eval_mode,
                cancel,
                &time_watchdog.time_up,
                abort,
                scratches,
                parent_states,
                flat_tasks,
                parent_slices,
            );
            merge_staged_probe_writes(choice_probe_cache, scratches);
            if let Some(err) = abort.clone_error() {
                return Err(err);
            }

            next_step_candidates.clear();
            accepted_mid_turn.clear();
            commit_wave_candidates(
                scratches,
                tt,
                arena,
                turn_staging_arena,
                incumbent,
                &mut completed,
                &mut terminal_tracker,
                &mut next_step_candidates,
                &mut next_turn_candidates,
                Some(accepted_mid_turn),
                &mut transition_count,
                &mut choice_replay_attempts,
                &mut incumbent_pruned,
                &mut por_pruned,
                &mut packed_state_bytes_total,
                &mut has_victory,
                &mut best_won_hp_lost,
                &mut best_victory_turn,
                &mut best_victory_key,
                &mut best_victory_clean_zero_cost,
                &mut hp_target_reached,
                parent_slice.len(),
                parent_slices_valid,
                parent_slices,
                sort_list,
            );

            if hp_target_reached {
                termination = "HpTarget";
                break;
            }

            if accepted_mid_turn.is_empty() {
                active_frontier.clear();
                if frontier_in_worker_slabs {
                    for slab in prev_worker_slabs.iter_mut() {
                        slab.clear();
                    }
                    frontier_in_worker_slabs = false;
                }
            } else {
                mid_turn_ords.clear();
                mid_turn_ords.extend((0..accepted_mid_turn.len() as u32).map(NodeId));
                let cand_source = WorkerCandidateSource {
                    scratches,
                    accepted: accepted_mid_turn,
                };
                let mid_turn_width = if options.mid_turn_width_mult > 1 && !has_victory {
                    beam_width.saturating_mul(options.mid_turn_width_mult)
                } else {
                    beam_width
                };
                BeamRetentionPolicy::prune_with_source_into(
                    &cand_source,
                    mid_turn_ords,
                    mid_turn_width,
                    profile.potion_free_beam_width,
                    profile.potion_beam_width,
                    &root_baseline,
                    profile.second_rank_band,
                    profile.aggressive_power_commitment,
                    options.prefer_potion_buckets,
                    false,
                    false,
                    active_pool,
                    surviving_ords,
                    prune_scratch,
                    &mid_tuning,
                );
                if crate::escort::enabled() {
                    let hash_of = |id: NodeId| {
                        let acc = cand_source.accepted[id.0 as usize];
                        cand_source.scratches[acc.w_idx as usize].candidates[acc.c_idx as usize].state_hash
                    };
                    crate::escort::fix_kept(
                        crate::escort::STAGE_MID,
                        mid_turn_ords,
                        surviving_ords,
                        mid_turn_width,
                        hash_of,
                        |id| cand_source.clone_sig(id, false),
                        |id| cand_source.beam_score(id, false),
                    );
                }
                if crate::ref_trace::enabled() {
                    let ords: &[NodeId] = mid_turn_ords;
                    let rerun = |t: &PruneTuning| -> Vec<NodeId> {
                        let mut out = Vec::new();
                        let mut sc = PruneScratch::default();
                        BeamRetentionPolicy::prune_with_source_into(
                            &cand_source,
                            ords,
                            mid_turn_width,
                            profile.potion_free_beam_width,
                            profile.potion_beam_width,
                            &root_baseline,
                            profile.second_rank_band,
                            profile.aggressive_power_commitment,
                            options.prefer_potion_buckets,
                            false,
                            false,
                            None,
                            &mut out,
                            &mut sc,
                            t,
                        );
                        out
                    };
                    trace_prune(
                        &cand_source,
                        ords,
                        surviving_ords,
                        |id| {
                            let acc = cand_source.accepted[id.0 as usize];
                            cand_source.scratches[acc.w_idx as usize].candidates
                                [acc.c_idx as usize]
                                .state_hash
                        },
                        false,
                        "pruneMid",
                        mid_turn_width,
                        None,
                        Some(&rerun),
                        &mid_tuning,
                        options.prefer_potion_buckets,
                    );
                }
                active_frontier.resize(surviving_ords.len(), NodeId(0));
                surviving_commit_order.clear();
                surviving_commit_order.extend(0..surviving_ords.len());
                surviving_commit_order.sort_unstable_by_key(|&k| surviving_ords[k].0);
                let surv_len = surviving_commit_order.len();
                for pos in 0..surv_len {
                    #[cfg(target_arch = "x86_64")]
                    if surv_len >= 16 && pos + 2 < surv_len {
                        let k2 = surviving_commit_order[pos + 2];
                        let acc2 = accepted_mid_turn[surviving_ords[k2].0 as usize];
                        let wo2 = &scratches[acc2.w_idx as usize];
                        let cand2 = &wo2.candidates[acc2.c_idx as usize];
                        unsafe {
                            std::arch::x86_64::_mm_prefetch(
                                (cand2 as *const WorkerCandidate).cast::<i8>(),
                                std::arch::x86_64::_MM_HINT_T0,
                            );
                        }
                    }
                    let k = surviving_commit_order[pos];
                    let ord = surviving_ords[k].0 as usize;
                    let acc = accepted_mid_turn[ord];
                    let (w_idx, c_idx) = (acc.w_idx as usize, acc.c_idx as usize);
                    let wo = &scratches[w_idx];
                    let cand = &wo.candidates[c_idx];
                    debug_assert!(w_idx < 65536 && cand.state_slab_idx < 65536);
                    packed_state_bytes_total += u64::from(cand.state_len);
                    let state_handle = PackedHandle {
                        slab: ((w_idx as u32) << 16) | (cand.state_slab_idx & 0xFFFF),
                        offset: cand.state_off,
                        len: cand.state_len,
                    };
                    let (choices_offset, choices_len) = arena.choices.extend_from_arena_slice(
                        &wo.staged_choices,
                        cand.choices_offset,
                        cand.choices_len,
                    );
                    let nid = push_worker_candidate_node(
                        arena,
                        cand,
                        state_handle,
                        choices_offset,
                        choices_len,
                    );
                    active_frontier[k] = nid;
                }
                for (s, prev) in scratches.iter_mut().zip(prev_worker_slabs.iter_mut()) {
                    std::mem::swap(&mut s.slab, prev);
                    s.slab.clear();
                }
                frontier_in_worker_slabs = true;
            }

            if let Some(cb) = progress_cb {
                let elapsed_ms = started.elapsed().as_millis() as u64;
                if last_progress_ms.is_none_or(|prev| elapsed_ms.saturating_sub(prev) >= 100) {
                    last_progress_ms = Some(elapsed_ms);
                    cb(&SearchProgress {
                        nodes_expanded: expanded_nodes,
                        transition_count,
                        choice_replay_attempts,
                        current_turn: root_baseline.start_turn_number + turn_layer,
                        best_won: has_victory,
                        best_hp_lost: best_won_hp_lost.map(|v| {
                            (v - root_baseline.initial_cumulative_hp_lost).max(0)
                        }),
                        elapsed_ms,
                    });
                }
            }
        }

        // Bounded StandPat EndTurn flush when a turn ended with mid-turn nodes still active
        let need_stand_pat = !hp_target_reached
            && !cancel.load(Ordering::Relaxed)
            && !active_frontier.is_empty()
            && ((next_turn_candidates.len() < beam_width && !aborted_limit)
                || (!has_victory
                    && latest_completed_turn_nodes.is_empty()
                    && next_turn_candidates.is_empty()));
        if need_stand_pat {
            let sp_ids = select_stand_pat_candidates(
                &active_frontier,
                arena,
                16,
                options.prefer_potion_buckets,
            );
            let mut uncached_sp_ids: SmallVec<[NodeId; 16]> = SmallVec::new();
            for nid in sp_ids {
                let h = arena.get(nid).state_hash;
                if stand_pat_seen.insert(h) {
                    uncached_sp_ids.push(nid);
                }
            }
            if !uncached_sp_ids.is_empty() {
                for s in scratches.iter_mut() {
                    if s.wave_dirty {
                        s.reset_for_wave();
                    }
                }
                let frozen_incumbent = *incumbent;
                let sp_slice = uncached_sp_ids.as_slice();
                if parent_slices.len() < sp_slice.len() {
                    parent_slices.resize_with(sp_slice.len(), || AtomicU64::new(0));
                }
                for slot in &parent_slices[..sp_slice.len()] {
                    slot.store(0, Ordering::Relaxed);
                }
                if let Some(pool) = active_pool.filter(|_| sp_slice.len() > 2) {
                    let workers = dop.min(sp_slice.len()).min(scratches.len()).min(parent_states.len());
                    let next_idx = AtomicUsize::new(0);
                    let arena_ref: &NodeArena = &*arena;
                    let sp_parent_source = if frontier_in_worker_slabs {
                        ParentStateSource::WorkerSlabs(prev_worker_slabs.as_slice())
                    } else {
                        ParentStateSource::Main(step_arena)
                    };
                    let tt_ref: &ShardedParetoTT = &*tt;
                    let probe_cache_ref: &ChoiceProbeCache = &*choice_probe_cache;
                    let rb_ref: &RootEvalBaseline = &root_baseline;
                    let static_ctx_ref = &root.static_ctx;
                    let sens_ref = &sensitivity;
                    let slices_ref = &parent_slices[..sp_slice.len()];
                    pool.scope(|scope| {
                        for (w_idx, (scratch, parent_state)) in scratches
                            .iter_mut()
                            .zip(parent_states.iter_mut())
                            .take(workers)
                            .enumerate()
                        {
                            let next_ref = &next_idx;
                            scope.spawn(move |_| {
                                scratch.wave_dirty = true;
                                let mut probe_access = ProbeCacheAccess::Frozen(probe_cache_ref);
                                loop {
                                    if cancel.load(Ordering::Relaxed) || abort.is_tripped() {
                                        break;
                                    }
                                    let rank = next_ref.fetch_add(1, Ordering::Relaxed);
                                    if rank >= sp_slice.len() {
                                        break;
                                    }
                                    let nid = sp_slice[rank];
                                    let pnode = arena_ref.get(nid);
                                    let pbytes = sp_parent_source.get(pnode.state_handle);
                                    // SAFETY: `pbytes` was committed from `pack_state` output in this process.
                                    if unsafe { unpack_state(pbytes, static_ctx_ref, parent_state) }
                                        .is_err()
                                    {
                                        continue;
                                    }
                                    let filled = parent_state
                                        .player
                                        .potion_slots
                                        .iter()
                                        .filter(|s| s.is_some())
                                        .count()
                                        .min(u8::MAX as usize) as u8;
                                    let task =
                                        make_stand_pat_task(rank as u32, nid, pnode, filled, 0);
                                    let c_start = scratch.candidates.len();
                                    execute_action_from_parent(
                                        scratch,
                                        parent_state,
                                        &task,
                                        static_ctx_ref,
                                        content,
                                        rb_ref,
                                        policy,
                                        profile,
                                        cert,
                                        &frozen_incumbent,
                                        tt_ref,
                                        &mut probe_access,
                                        sens_ref,
                                        options.allow_paid_optional_potions,
                                        options.eval_mode,
                                    );
                                    if let Some(err) = scratch.fatal_error.take() {
                                        abort.record_error(err);
                                        break;
                                    }
                                    let c_len = scratch.candidates.len() - c_start;
                                    if c_len > 0 {
                                        slices_ref[rank].store(
                                            pack_parent_slice(w_idx, c_start, c_len),
                                            Ordering::Relaxed,
                                        );
                                    }
                                }
                            });
                        }
                    });
                } else {
                    scratches[0].wave_dirty = true;
                    let sp_parent_source = if frontier_in_worker_slabs {
                        ParentStateSource::WorkerSlabs(prev_worker_slabs.as_slice())
                    } else {
                        ParentStateSource::Main(step_arena)
                    };
                    let mut probe_access = ProbeCacheAccess::Frozen(&*choice_probe_cache);
                    for (rank, &nid) in sp_slice.iter().enumerate() {
                        if cancel.load(Ordering::Relaxed) || abort.is_tripped() {
                            break;
                        }
                        let pnode = arena.get(nid).clone();
                        let pbytes = sp_parent_source.get(pnode.state_handle);
                        // SAFETY: `pbytes` was committed from `pack_state` output in this process.
                        if unsafe { unpack_state(pbytes, &root.static_ctx, &mut parent_states[0]) }
                            .is_err()
                        {
                            continue;
                        }
                        let filled = parent_states[0]
                            .player
                            .potion_slots
                            .iter()
                            .filter(|s| s.is_some())
                            .count()
                            .min(u8::MAX as usize) as u8;
                        let task = make_stand_pat_task(rank as u32, nid, &pnode, filled, 0);
                        let c_start = scratches[0].candidates.len();
                        execute_action_from_parent(
                            &mut scratches[0],
                            &parent_states[0],
                            &task,
                            &root.static_ctx,
                            content,
                            &root_baseline,
                            policy,
                            profile,
                            cert,
                            &frozen_incumbent,
                            tt,
                            &mut probe_access,
                            &sensitivity,
                            options.allow_paid_optional_potions,
                            options.eval_mode,
                        );
                        if let Some(err) = scratches[0].fatal_error.take() {
                            abort.record_error(err);
                            break;
                        }
                        let c_len = scratches[0].candidates.len() - c_start;
                        if c_len > 0 {
                            parent_slices[rank].store(
                                pack_parent_slice(0, c_start, c_len),
                                Ordering::Relaxed,
                            );
                        }
                    }
                }
                merge_staged_probe_writes(choice_probe_cache, scratches);
                if let Some(err) = abort.clone_error() {
                    return Err(err);
                }
                sp_mid_unused.clear();
                commit_wave_candidates(
                    scratches,
                    tt,
                    arena,
                    turn_staging_arena,
                    incumbent,
                    &mut completed,
                    &mut terminal_tracker,
                    &mut sp_mid_unused,
                    &mut next_turn_candidates,
                    None,
                    &mut transition_count,
                    &mut choice_replay_attempts,
                    &mut incumbent_pruned,
                    &mut por_pruned,
                    &mut packed_state_bytes_total,
                    &mut has_victory,
                    &mut best_won_hp_lost,
                    &mut best_victory_turn,
                    &mut best_victory_key,
                    &mut best_victory_clean_zero_cost,
                    &mut hp_target_reached,
                    sp_slice.len(),
                    true,
                    parent_slices,
                    sort_list,
                );
                if hp_target_reached {
                    termination = "HpTarget";
                }
            }
        }

        if !active_frontier.is_empty() {
            std::mem::swap(&mut last_active_frontier, &mut active_frontier);
            active_frontier.clear();
        }

        if !next_turn_candidates.is_empty()
            && (!aborted_limit || latest_completed_turn_nodes.is_empty())
        {
            latest_completed_turn_nodes.clear();
            latest_completed_turn_nodes.extend(
                next_turn_candidates
                    .iter()
                    .copied()
                    .filter(|&nid| {
                        let n = arena.get(nid);
                        !n.fast_eval.player_dead() && n.fast_eval.projected_player_hp > 0
                    }),
            );
        }

        let completed_turns = turn_layer + 1;
        if options.early_turn_scout_depth > 0 && completed_turns <= options.early_turn_scout_depth
        {
            let f = select_early_turn_frontier(
                arena,
                &next_turn_candidates,
                root_baseline.start_turn_number,
                completed_turns,
            );
            early_turn_frontiers.extend(f);
            if completed_turns >= options.early_turn_scout_depth {
                termination = "ScoutDepth";
                break;
            }
        }

        if options.boss_tempo_scout_turns > 0
            && completed_turns >= options.boss_tempo_scout_turns
        {
            for &nid in &next_turn_candidates {
                let n = arena.get(nid);
                if !n.fast_eval.player_dead() {
                    let eliminated = (root_baseline.initial_enemy_count as i32)
                        - (n.fast_eval.alive_enemy_count as i32);
                    let rank = n.beam_rank_score_or_base();
                    let mut actions = fixed_prefix.map_or_else(Vec::new, |p| p.to_vec());
                    actions.extend(arena.reconstruct_actions(nid));
                    let forced_uses_satisfied = (n.forced_used_mask
                        & root_baseline.all_forced_potion_mask)
                        == root_baseline.all_forced_potion_mask;
                    retain_boss_tempo_prefixes(
                        &mut boss_tempo_prefixes,
                        BossTempoPrefix {
                            actions,
                            state_hash: n.state_hash,
                            forced_uses_satisfied,
                            eliminated_enemies: eliminated,
                            potion_count: n.potion_count as usize,
                            rank,
                        },
                    );
                }
            }
            termination = "BossTempoScout";
            break;
        }

        if hp_target_reached || aborted_limit {
            break;
        }

        if next_turn_candidates.is_empty() {
            if last_turn_hit_per_turn_cap && !has_victory && termination == "None" {
                termination = BeamWidthPortfolio::NODE_LIMIT_TERMINATION;
            }
            break;
        }
        if has_victory
            && past_post_victory_turn_cap(
                policy,
                best_victory_turn,
                best_victory_clean_zero_cost,
                root_baseline.start_turn_number + turn_layer + 1,
            )
        {
            break;
        }

        let has_time_for_rollout = profile.soft_time_budget_ms == 0
            || (started.elapsed().as_millis() as u64) < profile.soft_time_budget_ms;
        let ran_rollout = if options.rollout_horizon_turns > 0
            && !cancel.load(Ordering::Relaxed)
            && has_time_for_rollout
        {
            let shortlist_cap = (beam_width * 2).min(next_turn_candidates.len());
            if next_turn_candidates.len() > shortlist_cap {
                BeamRetentionPolicy::prune_wave_with_rollout_tuned_into(
                    arena,
                    &next_turn_candidates,
                    shortlist_cap,
                    profile.potion_free_beam_width,
                    profile.potion_beam_width,
                    &root_baseline,
                    profile.second_rank_band,
                    profile.aggressive_power_commitment,
                    options.prefer_potion_buckets,
                    false,
                    active_pool,
                    &mut shortlist_buf,
                    prune_scratch,
                    &boundary_tuning,
                );
                if crate::escort::enabled() {
                    let a: &NodeArena = &*arena;
                    crate::escort::fix_kept(
                        crate::escort::STAGE_BOUNDARY,
                        &next_turn_candidates,
                        &mut shortlist_buf,
                        shortlist_cap,
                        |id| a.get(id).state_hash,
                        |id| a.clone_sig(id, false),
                        |id| a.beam_score(id, false),
                    );
                }
                if crate::ref_trace::enabled() {
                    let a: &NodeArena = &*arena;
                    let ins: &[NodeId] = &next_turn_candidates;
                    let rerun = |t: &PruneTuning| -> Vec<NodeId> {
                        let mut out = Vec::new();
                        let mut sc = PruneScratch::default();
                        BeamRetentionPolicy::prune_wave_with_rollout_tuned_into(
                            a,
                            ins,
                            shortlist_cap,
                            profile.potion_free_beam_width,
                            profile.potion_beam_width,
                            &root_baseline,
                            profile.second_rank_band,
                            profile.aggressive_power_commitment,
                            options.prefer_potion_buckets,
                            false,
                            None,
                            &mut out,
                            &mut sc,
                            t,
                        );
                        out
                    };
                    trace_prune(
                        a,
                        ins,
                        &shortlist_buf,
                        |id| a.get(id).state_hash,
                        false,
                        "pruneShortlist",
                        shortlist_cap,
                        Some(a),
                        Some(&rerun),
                        &boundary_tuning,
                        options.prefer_potion_buckets,
                    );
                }
            } else {
                shortlist_buf.clear();
                shortlist_buf.extend_from_slice(&next_turn_candidates);
            }
            let rollout_deadline = (profile.soft_time_budget_ms > 0)
                .then(|| started + Duration::from_millis(profile.soft_time_budget_ms));
            evaluate_turn_boundary_rollouts_into(
                turn_staging_arena,
                arena,
                &shortlist_buf,
                &root.static_ctx,
                content,
                &root_baseline,
                policy,
                profile,
                options.eval_mode,
                options.rollout_horizon_turns,
                rollout_deadline,
                active_pool,
                cancel,
                rollout_workspaces,
                Some(turn_rollout_cache),
                rollout_results,
            );
            for (idx, maybe_rr) in rollout_results.drain(..).enumerate() {
                let Some(rr) = maybe_rr else { continue };
                let pid = shortlist_buf[idx];
                arena.get_mut(pid).set_rollout_score(rr.rollout_score);
                if let Some(pv) = rr.promoted_victory {
                    let pnode = arena.get(pid).clone();
                    let mut cur_parent = pid;
                    let mut cur_turn = pnode.turn as i32;
                    let total_acts = pv.steps.len();
                    let mut final_nid = pid;
                    for (step_idx, step) in pv.steps.iter().enumerate() {
                        let is_last = step_idx + 1 == total_acts;
                        let (kind, step_turn) = if step.is_end_turn != 0 {
                            let t = cur_turn;
                            cur_turn += 1;
                            (CompactActionKind::EndTurn, t)
                        } else {
                            (
                                CompactActionKind::PlayCard {
                                    card_handle: step.card_handle,
                                    target_handle: if step.target_handle == u32::MAX {
                                        None
                                    } else {
                                        Some(step.target_handle)
                                    },
                                },
                                cur_turn,
                            )
                        };
                        let (c_off, c_len) = arena.choices.push_raw_slab_slice(
                            &pv.choices.steps_meta,
                            &pv.choices.indices,
                            step.choices_offset,
                            step.choices_len,
                        );
                        let node_turn = if is_last { pv.final_turn } else { step_turn };
                        let rare_eval_idx = if is_last {
                            arena.push_rare_eval(RareNodeEval {
                                growth_rewards: pv.final_fast.growth_rewards,
                                relic_eval: pv.final_fast.relic_eval,
                            })
                        } else {
                            pnode.rare_eval_idx
                        };
                        let (step_action, step_por_key) =
                            CompactAction::new(kind, step_turn, PorActionClass::Barrier);
                        let nid = arena.push_node(SearchNode {
                            parent_raw: cur_parent.0,
                            action: step_action,
                            por_key: step_por_key,
                            choices_offset: c_off,
                            choices_len: c_len,
                            state_handle: PackedHandle::default(),
                            state_hash: if is_last {
                                pv.final_state_hash
                            } else {
                                pnode.state_hash
                            },
                            beam_rank_score: if is_last {
                                pv.final_fast.base_score
                            } else {
                                pnode.beam_rank_score
                            },
                            turn: node_turn.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                            action_count: pnode.action_count + step_idx as u16 + 1,
                            potion_count: if is_last {
                                (pnode.potion_count as u16 + pv.auto_potions_used)
                                    .min(u8::MAX as u16) as u8
                            } else {
                                pnode.potion_count
                            },
                            explicit_potion_count: pnode.explicit_potion_count,
                            optional_paid_potion_count: pnode.optional_paid_potion_count,
                            automatic_potion_count: if is_last {
                                (pnode.automatic_potion_count as u16 + pv.auto_potions_used)
                                    .min(u8::MAX as u16) as u8
                            } else {
                                pnode.automatic_potion_count
                            },
                            used_potion_slot_mask: pnode.used_potion_slot_mask,
                            potion_strategic_cost: pnode.potion_strategic_cost,
                            optional_paid_potion_cost: pnode.optional_paid_potion_cost,
                            ambergris_count: pnode.ambergris_count,
                            forced_used_mask: pnode.forced_used_mask,
                            forced_ambergris_count: pnode.forced_ambergris_count,
                            node_flags: if is_last { NODE_FLAG_IS_TERMINAL } else { 0 },
                            fast_eval: if is_last {
                                StoredFastEval::from(&pv.final_fast)
                            } else {
                                pnode.fast_eval
                            },
                            rare_eval_idx,
                            ..Default::default()
                        });
                        cur_parent = nid;
                        final_nid = nid;
                    }
                    let promoted_fast = StoredFastEval::from(&pv.final_fast);
                    record_victory_and_tighten(
                        &root_baseline,
                        cert,
                        incumbent_table,
                        incumbent,
                        policy,
                        options.allow_paid_optional_potions,
                        &promoted_fast,
                        pv.final_turn,
                        pnode.potion_count as u16 + pv.auto_potions_used,
                        pnode.explicit_potion_count as u16,
                        pnode.optional_paid_potion_count as u16,
                        pnode.potion_strategic_cost as i32,
                        pnode.optional_paid_potion_cost as i32,
                        pnode.used_potion_slot_mask,
                        pnode.forced_used_mask,
                        &mut has_victory,
                        &mut best_victory_turn,
                        &mut best_victory_key,
                        &mut best_victory_clean_zero_cost,
                    );
                    if has_reached_acceptable_battle_hp_loss_node(
                        &root_baseline,
                        policy,
                        arena,
                        final_nid,
                    ) && (!options.allow_paid_optional_potions
                        || !PotionUsePolicy::can_any_paid_potion_improve_on(
                            true,
                            true,
                            pv.final_fast.death_save_use_count,
                            pv.final_fast.player_hp,
                            pv.final_fast.player_max_hp,
                            pnode.used_potion_slot_mask,
                            pv.final_fast.outstanding_stolen,
                            pv.final_fast.forfeits_gold,
                            check_theft,
                            &root_baseline,
                        ))
                    {
                        hp_target_reached = true;
                    }
                    if pv.final_fast.won {
                        best_won_hp_lost = Some(match best_won_hp_lost {
                            Some(cur) => cur.min(pv.final_fast.cumulative_hp_lost),
                            None => pv.final_fast.cumulative_hp_lost,
                        });
                    }
                    terminal_tracker.observe_node(arena, final_nid, &root_baseline);
                    completed.push(final_nid);
                }
            }
            std::mem::swap(&mut next_turn_candidates, &mut shortlist_buf);
            shortlist_buf.clear();
            true
        } else {
            false
        };

        if hp_target_reached {
            termination = "HpTarget";
            break;
        }
        if has_victory
            && past_post_victory_turn_cap(
                policy,
                best_victory_turn,
                best_victory_clean_zero_cost,
                root_baseline.start_turn_number + turn_layer + 1,
            )
        {
            break;
        }

        BeamRetentionPolicy::prune_wave_with_rollout_tuned_into(
            arena,
            &next_turn_candidates,
            beam_width,
            profile.potion_free_beam_width,
            profile.potion_beam_width,
            &root_baseline,
            profile.second_rank_band,
            profile.aggressive_power_commitment,
            options.prefer_potion_buckets,
            ran_rollout,
            active_pool,
            &mut current_turn_frontier,
            prune_scratch,
            &boundary_tuning,
        );
        if crate::escort::enabled() {
            let a: &NodeArena = &*arena;
            crate::escort::fix_kept(
                crate::escort::STAGE_BOUNDARY,
                &next_turn_candidates,
                &mut current_turn_frontier,
                beam_width,
                |id| a.get(id).state_hash,
                |id| a.clone_sig(id, false),
                |id| a.beam_score(id, ran_rollout),
            );
        }
        if crate::ref_trace::enabled() {
            let a: &NodeArena = &*arena;
            let ins: &[NodeId] = &next_turn_candidates;
            let rerun = |t: &PruneTuning| -> Vec<NodeId> {
                let mut out = Vec::new();
                let mut sc = PruneScratch::default();
                BeamRetentionPolicy::prune_wave_with_rollout_tuned_into(
                    a,
                    ins,
                    beam_width,
                    profile.potion_free_beam_width,
                    profile.potion_beam_width,
                    &root_baseline,
                    profile.second_rank_band,
                    profile.aggressive_power_commitment,
                    options.prefer_potion_buckets,
                    ran_rollout,
                    None,
                    &mut out,
                    &mut sc,
                    t,
                );
                out
            };
            trace_prune(
                a,
                ins,
                &current_turn_frontier,
                |id| a.get(id).state_hash,
                ran_rollout,
                "pruneTurn",
                beam_width,
                Some(a),
                Some(&rerun),
                &boundary_tuning,
                options.prefer_potion_buckets,
            );
        }

        // 多开局候选的只读导出（关着时只读一次原子数；不改任何搜索状态）
        if turn_layer == 0 && fixed_prefix.is_none() && crate::opening_export::enabled() {
            let a: &NodeArena = &*arena;
            crate::opening_export::record_pass(current_turn_frontier.iter().filter_map(|&nid| {
                let n = a.get(nid);
                (!n.is_terminal() && !n.fast_eval.player_dead())
                    .then(|| (a.reconstruct_actions(nid), n.effective_turn_boundary_score()))
            }));
        }

        let mut layer_progressed = false;
        let mut enemy_hp_decreased = false;
        for &nid in &current_turn_frontier {
            let n = arena.get(nid);
            let f = &n.fast_eval;
            let rem_enemies = (f.alive_enemy_count as i32) + (f.reviving_enemy_count as i32);
            if f.enemy_hp < best_seen_enemy_hp {
                best_seen_enemy_hp = f.enemy_hp;
                layer_progressed = true;
                enemy_hp_decreased = true;
            }
            if rem_enemies < best_seen_alive_enemies {
                best_seen_alive_enemies = rem_enemies;
                layer_progressed = true;
            }
            if n.has_full_eval() {
                if (n.max_dark_evoke as i32) > best_seen_max_dark_evoke {
                    best_seen_max_dark_evoke = n.max_dark_evoke as i32;
                    layer_progressed = true;
                }
                if (n.total_poison_and_doom as i32) > best_seen_poison_and_doom {
                    best_seen_poison_and_doom = n.total_poison_and_doom as i32;
                    layer_progressed = true;
                }
                if (n.board_investment as i32) > best_seen_board_investment {
                    best_seen_board_investment = n.board_investment as i32;
                    layer_progressed = true;
                }
            }
        }
        turns_without_progress = if layer_progressed { 0 } else { turns_without_progress + 1 };
        turns_since_enemy_hp_decreased = if enemy_hp_decreased {
            0
        } else {
            turns_since_enemy_hp_decreased + 1
        };
        if turns_without_progress >= crate::eval::weights::SETUP_VALUE_HORIZON_TURNS {
            if !has_victory {
                termination = "TurnLimit";
            }
            break;
        }
        if root.static_ctx.room_type == RoomType::Boss
            && turn_layer + 1 >= 28
            && turns_since_enemy_hp_decreased > 2
        {
            if !has_victory && termination == "None" {
                termination = "TurnLimit";
            }
            break;
        }
        step_arena.clear();
        for &nid in &current_turn_frontier {
            let tmp_h = arena.get(nid).state_handle;
            if tmp_h.len > 0 {
                let bytes = turn_staging_arena.get(tmp_h);
                arena.get_mut(nid).state_handle = step_arena.commit_slice(bytes);
            }
        }
        turn_staging_arena.clear();
        for slab in prev_worker_slabs.iter_mut() {
            slab.clear();
        }
        tt.reset_generation();
        stand_pat_seen.clear();
    }

    if !has_victory && (termination != "None" || completed.is_empty()) {
        if !latest_completed_turn_nodes.is_empty() {
            completed.extend(latest_completed_turn_nodes.iter().copied());
        } else if !current_turn_frontier.is_empty() {
            completed.extend(current_turn_frontier.iter().copied());
        } else if completed.is_empty() && !last_active_frontier.is_empty() {
            completed.extend(last_active_frontier.iter().copied());
        }
    }

    if crate::victory_pool::enabled() {
        for &nid in &completed {
            let n = arena.get(nid);
            if !n.fast_eval.won() {
                continue;
            }
            let key = crate::victory_pool::ResourceKey {
                player_hp: n.fast_eval.player_hp,
                player_max_hp: n.fast_eval.player_max_hp,
                used_potion_slot_mask: n.used_potion_slot_mask,
                death_save_use_count: n.fast_eval.death_save_use_count,
            };
            if crate::victory_pool::wants(&key, n.action_count as usize) {
                crate::victory_pool::record(key, arena.reconstruct_actions(nid));
            }
        }
    }
    let selected = select_final_plan(
        arena,
        &completed,
        &root_baseline,
        policy.potion_policy,
        Some(policy.theft_policy),
        root_baseline.potion_replacement_hp_credit,
        root_baseline.minimum_required_potion_uses,
    );

    let (
        best_node,
        best_turn,
        won,
        survives,
        is_event_defeat,
        death_save_use_count,
        player_hp,
        end_player_max_hp,
        all_forced_uses_satisfied,
        strategic_hp_deficit,
        net_persistent_hp_delta_centi,
        net_potion_opportunity_cost_centi,
        strategy_goal_hp_credit,
        strategy_goal_count,
        growth_rewards,
        relic_eval,
        recovered_hp,
        hp_lost,
        potion_count,
        optional_potion_count,
        optional_paid_potion_count,
        optional_potion_strategic_cost,
        optional_ambergris_count,
        used_potion_slot_mask,
        alchemize_count,
        empty_potion_slots,
        outstanding_stolen,
        forfeits_gold,
        score,
        actions,
    ) = match selected {
        Some(sel) => {
            let mut acts = fixed_prefix.map_or_else(Vec::new, |p| p.to_vec());
            acts.extend(arena.reconstruct_actions(sel.node_id));
            (
                Some(sel.node_id),
                sel.turn,
                sel.won,
                sel.survives,
                sel.is_event_defeat,
                sel.death_save_use_count,
                sel.player_hp,
                sel.end_player_max_hp,
                sel.all_forced_uses_satisfied,
                sel.strategic_hp_deficit,
                sel.net_persistent_hp_delta_centi,
                sel.net_potion_opportunity_cost_centi,
                sel.strategy_goal_hp_credit,
                sel.strategy_goal_count,
                sel.growth_rewards,
                sel.relic_eval,
                sel.recovered_hp,
                sel.hp_lost,
                sel.potion_count,
                sel.optional_potion_count,
                sel.optional_paid_potion_count,
                sel.optional_potion_strategic_cost,
                sel.optional_ambergris_count,
                sel.used_potion_slot_mask,
                sel.alchemize_count,
                sel.empty_potion_slots,
                sel.outstanding_stolen,
                sel.forfeits_gold,
                sel.score,
                acts,
            )
        }
        None => (
            None,
            start_state.player.turn_number,
            false,
            false,
            false,
            0,
            0,
            root_baseline.initial_player_max_hp,
            root_baseline.all_forced_potion_mask == 0,
            i32::MAX,
            i32::MIN / 2,
            0,
            0,
            0,
            GrowthCounters::default(),
            RelicCounterEvaluation::default(),
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            root_baseline.empty_root_potion_slots,
            0,
            false,
            0,
            Vec::new(),
        ),
    };

    let frontier_exhausted_in_event_defeat =
        !has_victory && !won && termination == "None" && is_event_defeat;
    if frontier_exhausted_in_event_defeat {
        termination = "EventDefeat";
    }

    let (has_completed_turn_ongoing, completed_ongoing_turn) = match best_node {
        Some(nid)
            if !won
                && survives
                && !is_event_defeat
                && !latest_completed_turn_nodes.is_empty() =>
        {
            (true, arena.get(nid).turn as i32)
        }
        _ => (false, -1),
    };

    let terminal_cards_hint = start_state
        .player
        .hand
        .iter()
        .filter_map(|&ch| start_state.card(ch).map(|c| c.id))
        .collect();

    let explicit_potion_count =
        best_node.map_or(0, |nid| arena.get(nid).explicit_potion_count as usize);
    let nodes_in_arena = arena.len();

    Ok(BeamRunOutput {
        best_node,
        best_turn,
        nodes_in_arena,
        root_baseline,
        won,
        survives,
        is_event_defeat,
        death_save_use_count,
        player_hp,
        end_player_max_hp,
        all_forced_uses_satisfied,
        strategic_hp_deficit,
        net_persistent_hp_delta_centi,
        net_potion_opportunity_cost_centi,
        strategy_goal_hp_credit,
        strategy_goal_count,
        growth_rewards,
        relic_eval,
        recovered_hp,
        hp_lost,
        potion_count,
        explicit_potion_count,
        optional_potion_count,
        optional_paid_potion_count,
        optional_potion_strategic_cost,
        optional_ambergris_count,
        used_potion_slot_mask,
        alchemize_count,
        empty_potion_slots,
        outstanding_stolen,
        forfeits_gold,
        has_completed_turn_ongoing,
        completed_ongoing_turn,
        score,
        actions,
        expanded_nodes,
        transition_count,
        choice_replay_attempts,
        tt_pruned: tt.branches_pruned,
        incumbent_pruned,
        por_pruned,
        packed_state_bytes_total,
        termination,
        terminal_cards_hint,
        early_turn_frontiers,
        boss_tempo_prefixes,
    })
}

fn run_novelty_pass(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    _incumbent_table: &PrimaryIncumbentTable,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    options: &NoveltySearchOptions,
) -> Result<BeamRunOutput, KernelError> {
    let started = Instant::now();
    let root_baseline = RootEvalBaseline::from_state_with_policy(root, content, policy);
    let sensitivity = CombatOrderSensitivity::analyze(root, content);
    let mut arena = NodeArena::default();
    let mut main_arena = MainStateArena::default();
    let mut scratch = WorkerScratch::new(root.static_ctx.clone());
    let mut parent_state = empty_scratch_state(root.static_ctx.clone());
    let tt = ShardedParetoTT::new(policy.transposition_entry_limit.max(65_536));
    let mut probe_cache = ChoiceProbeCache::new();
    let frozen_incumbent = FrozenIncumbentBound::default();

    pack_state(root, &mut scratch.pack_buf);
    let root_hash = hash_canonical_key(root);
    let root_fast = evaluate_fast(root, content, &root_baseline, None);
    let root_full = evaluate_full(root, content, &root_fast, &root_baseline);
    let root_rare_idx = arena.push_rare_eval(RareNodeEval {
        growth_rewards: root_fast.growth_rewards,
        relic_eval: root_fast.relic_eval,
    });
    let root_terminal =
        !root.is_in_progress || root_fast.won || root_fast.player_dead || root_fast.is_event_defeat;
    let mut root_node = SearchNode {
        state_handle: main_arena.commit_slice(&scratch.pack_buf),
        state_hash: root_hash,
        beam_rank_score: root_fast.base_score,
        turn: root
            .player
            .turn_number
            .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        node_flags: if root_terminal {
            NODE_FLAG_IS_TERMINAL
        } else {
            0
        },
        fast_eval: StoredFastEval::from(&root_fast),
        rare_eval_idx: root_rare_idx,
        ..Default::default()
    };
    root_node.set_full_eval(&root_full.to_stored());
    let root_id = arena.push_node(root_node);

    let mut open = BfwsBoundedOpen::new(options.max_open);
    let mut novelty = BfwsPackedNovelty::new(options.width, options.max_novelty_entries);
    let mut escapes: Vec<BfwsEscapeBudget> = Vec::new();
    let mut facts_buf: Vec<BfwsFact> = Vec::with_capacity(64);
    let mut completed = Vec::new();
    let mut sequence = 0u64;

    capture_novelty_facts(root, &root_fast, &root_full, &mut facts_buf);
    let w0 = novelty.evaluate((root_fast.enemy_hp / 10, 0), &facts_buf);
    if arena.get(root_id).is_terminal() {
        completed.push(root_id);
    } else {
        let esc_idx = if options.familiar_allowance > 0 {
            let i = escapes.len();
            escapes.push(BfwsEscapeBudget::new(options.familiar_allowance));
            Some(i)
        } else {
            None
        };
        open.enqueue(
            NoveltyOpenNode {
                node_id: root_id,
                escape_idx: esc_idx,
            },
            w0 as i32,
            root_fast.base_score,
            sequence,
        );
        sequence += 1;
    }

    let mut expanded_nodes = 0usize;
    let mut por_pruned = 0u64;
    let mut termination = "OpenExhausted";

    while let Some(item) = open.dequeue() {
        if let Some(err) = abort.clone_error() {
            return Err(err);
        }
        if cancel.load(Ordering::Relaxed) {
            termination = "Cancelled";
            break;
        }
        if expanded_nodes >= profile.max_expanded_nodes {
            termination = BeamWidthPortfolio::NODE_LIMIT_TERMINATION;
            break;
        }
        if profile.soft_time_budget_ms > 0
            && (started.elapsed().as_millis() as u64) >= profile.soft_time_budget_ms
        {
            termination = "TimeLimit";
            break;
        }

        let pnode = arena.get(item.node_id).clone();
        if pnode.action_count as usize >= options.max_actions
            || (pnode.turn as i32) >= root_baseline.start_turn_number + options.max_turns
        {
            continue;
        }

        expanded_nodes += 1;
        let pbytes = main_arena.get(pnode.state_handle);
        // SAFETY: `pbytes` was committed from `pack_state` output in this process.
        if unsafe { unpack_state(pbytes, &root.static_ctx, &mut parent_state) }.is_err() {
            continue;
        }
        let p_has_la = pnode.has_choice_lookahead();
        let p_la_score = pnode.choice_lookahead_score();
        let pfast = evaluate_fast(&parent_state, content, &root_baseline, None);
        let pfull = evaluate_full(&parent_state, content, &pfast, &root_baseline);
        capture_novelty_facts(&parent_state, &pfast, &pfull, &mut facts_buf);
        novelty.prepare_parent(
            (pnode.fast_eval.enemy_hp / 10, pnode.potion_count as i32),
            &facts_buf,
        );

        let mut tasks = Vec::new();
        enumerate_parent_tasks(
            0,
            item.node_id,
            &pnode,
            p_has_la,
            p_la_score,
            &mut parent_state,
            content,
            policy,
            profile,
            &sensitivity,
            &root_baseline,
            true,
            &mut tasks,
            &mut por_pruned,
        );

        scratch.candidates.clear();
        {
            let mut probe_access = ProbeCacheAccess::SingleThread(&mut probe_cache);
            for task in &tasks {
                execute_action_from_parent(
                    &mut scratch,
                    &parent_state,
                    task,
                    &root.static_ctx,
                    content,
                    &root_baseline,
                    policy,
                    profile,
                    cert,
                    &frozen_incumbent,
                    &tt,
                    &mut probe_access,
                    &sensitivity,
                    true,
                    EvalMode::Balanced,
                );
                if let Some(err) = scratch.fatal_error.take() {
                    abort.record_error(err);
                    return Err(abort.clone_error().expect("abort error recorded"));
                }
            }
        }

        let children: Vec<WorkerCandidate> = scratch.candidates.drain(..).collect();
        for cand in children {
            let (choices_offset, choices_len) = arena.choices.extend_from_arena_slice(
                &scratch.staged_choices,
                cand.choices_offset,
                cand.choices_len,
            );
            if cand.is_terminal {
                let mut node_flags = NODE_FLAG_IS_TERMINAL;
                if cand.has_extra_end_turn {
                    node_flags |= NODE_FLAG_HAS_EXTRA_END_TURN;
                }
                let rare_eval_idx = arena.push_opt_rare_eval(cand.rare_eval);
                let mut node = SearchNode {
                    parent_raw: cand.parent_id.0,
                    action: cand.action,
                    por_key: cand.por_key,
                    choices_offset,
                    choices_len,
                    state_handle: PackedHandle::default(),
                    state_hash: cand.state_hash,
                    beam_rank_score: cand.base_score,
                    turn: cand.turn.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                    action_count: cand.action_count,
                    potion_count: cand.potion_count.min(u8::MAX as u16) as u8,
                    explicit_potion_count: cand.explicit_potion_count.min(u8::MAX as u16) as u8,
                    optional_paid_potion_count: cand
                        .optional_paid_potion_count
                        .min(u8::MAX as u16) as u8,
                    automatic_potion_count: cand.automatic_potion_count.min(u8::MAX as u16)
                        as u8,
                    used_potion_slot_mask: cand.used_potion_slot_mask,
                    potion_strategic_cost: cand
                        .potion_strategic_cost
                        .clamp(i16::MIN as i32, i16::MAX as i32)
                        as i16,
                    optional_paid_potion_cost: cand
                        .optional_paid_potion_cost
                        .clamp(i16::MIN as i32, i16::MAX as i32)
                        as i16,
                    ambergris_count: cand.ambergris_count.min(u8::MAX as u16) as u8,
                    forced_used_mask: cand.forced_used_mask,
                    forced_ambergris_count: cand.forced_ambergris_count.min(u8::MAX as u16)
                        as u8,
                    node_flags,
                    fast_eval: cand.fast_eval,
                    rare_eval_idx,
                    ..Default::default()
                };
                if let Some(ref f) = cand.full_eval {
                    node.set_full_eval(f);
                }
                let cid = arena.push_node(node);
                completed.push(cid);
                if has_reached_acceptable_battle_hp_loss_node(
                    &root_baseline,
                    policy,
                    &arena,
                    cid,
                ) {
                    termination = "HpTarget";
                    break;
                }
                continue;
            }
            let state_bytes = scratch.slab.get(cand.state_slab_idx, cand.state_off, cand.state_len);
            // SAFETY: `state_bytes` was written by `pack_state` in this process.
            if unsafe { unpack_state(state_bytes, &root.static_ctx, &mut scratch.state) }.is_err() {
                continue;
            }
            let cfast = evaluate_fast(&scratch.state, content, &root_baseline, None);
            let cfull = evaluate_full(&scratch.state, content, &cfast, &root_baseline);
            capture_novelty_facts(&scratch.state, &cfast, &cfull, &mut facts_buf);
            let w = novelty.evaluate(
                (cand.fast_eval.enemy_hp / 10, cand.potion_count as i32),
                &facts_buf,
            );

            let rare_eval_idx = arena.push_opt_rare_eval(cand.rare_eval);
            let mut node_flags = 0u8;
            if cand.has_extra_end_turn {
                node_flags |= NODE_FLAG_HAS_EXTRA_END_TURN;
            }
            let mut node = SearchNode {
                parent_raw: cand.parent_id.0,
                action: cand.action,
                por_key: cand.por_key,
                choices_offset,
                choices_len,
                state_handle: main_arena.commit_slice(state_bytes),
                state_hash: cand.state_hash,
                beam_rank_score: cand.base_score,
                turn: cand.turn.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                action_count: cand.action_count,
                potion_count: cand.potion_count.min(u8::MAX as u16) as u8,
                explicit_potion_count: cand.explicit_potion_count.min(u8::MAX as u16) as u8,
                optional_paid_potion_count: cand
                    .optional_paid_potion_count
                    .min(u8::MAX as u16) as u8,
                automatic_potion_count: cand.automatic_potion_count.min(u8::MAX as u16) as u8,
                used_potion_slot_mask: cand.used_potion_slot_mask,
                potion_strategic_cost: cand
                    .potion_strategic_cost
                    .clamp(i16::MIN as i32, i16::MAX as i32)
                    as i16,
                optional_paid_potion_cost: cand
                    .optional_paid_potion_cost
                    .clamp(i16::MIN as i32, i16::MAX as i32)
                    as i16,
                ambergris_count: cand.ambergris_count.min(u8::MAX as u16) as u8,
                forced_used_mask: cand.forced_used_mask,
                forced_ambergris_count: cand.forced_ambergris_count.min(u8::MAX as u16) as u8,
                node_flags,
                fast_eval: cand.fast_eval,
                rare_eval_idx,
                ..Default::default()
            };
            node.set_full_eval(&cfull.to_stored());
            let cid = arena.push_node(node);

            let mut admitted = w <= options.width;
            if !admitted {
                if let Some(ei) = item.escape_idx {
                    admitted = escapes[ei].try_admit();
                }
            }
            if !admitted {
                continue;
            }
            let child_escape = if options.familiar_allowance > 0 {
                if w <= options.width {
                    let i = escapes.len();
                    escapes.push(BfwsEscapeBudget::new(options.familiar_allowance));
                    Some(i)
                } else {
                    item.escape_idx
                }
            } else {
                None
            };
            open.enqueue(
                NoveltyOpenNode {
                    node_id: cid,
                    escape_idx: child_escape,
                },
                w as i32,
                cand.base_score,
                sequence,
            );
            sequence += 1;
        }
        if termination == "HpTarget" || novelty.limit_reached {
            break;
        }
    }

    let selected = select_final_plan(
        &arena,
        &completed,
        &root_baseline,
        policy.potion_policy,
        Some(policy.theft_policy),
        root_baseline.potion_replacement_hp_credit,
        root_baseline.minimum_required_potion_uses,
    );
    let (
        best_node,
        best_turn,
        won,
        survives,
        is_event_defeat,
        death_save_use_count,
        player_hp,
        end_player_max_hp,
        all_forced_uses_satisfied,
        strategic_hp_deficit,
        net_persistent_hp_delta_centi,
        net_potion_opportunity_cost_centi,
        strategy_goal_hp_credit,
        strategy_goal_count,
        growth_rewards,
        relic_eval,
        recovered_hp,
        hp_lost,
        potion_count,
        optional_potion_count,
        optional_paid_potion_count,
        optional_potion_strategic_cost,
        optional_ambergris_count,
        used_potion_slot_mask,
        alchemize_count,
        empty_potion_slots,
        outstanding_stolen,
        forfeits_gold,
        score,
        actions,
    ) = match selected {
        Some(sel) => (
            Some(sel.node_id),
            sel.turn,
            sel.won,
            sel.survives,
            sel.is_event_defeat,
            sel.death_save_use_count,
            sel.player_hp,
            sel.end_player_max_hp,
            sel.all_forced_uses_satisfied,
            sel.strategic_hp_deficit,
            sel.net_persistent_hp_delta_centi,
            sel.net_potion_opportunity_cost_centi,
            sel.strategy_goal_hp_credit,
            sel.strategy_goal_count,
            sel.growth_rewards,
            sel.relic_eval,
            sel.recovered_hp,
            sel.hp_lost,
            sel.potion_count,
            sel.optional_potion_count,
            sel.optional_paid_potion_count,
            sel.optional_potion_strategic_cost,
            sel.optional_ambergris_count,
            sel.used_potion_slot_mask,
            sel.alchemize_count,
            sel.empty_potion_slots,
            sel.outstanding_stolen,
            sel.forfeits_gold,
            sel.score,
            arena.reconstruct_actions(sel.node_id),
        ),
        None => (
            None,
            root.player.turn_number,
            false,
            false,
            false,
            0,
            0,
            root_baseline.initial_player_max_hp,
            root_baseline.all_forced_potion_mask == 0,
            i32::MAX,
            i32::MIN / 2,
            0,
            0,
            0,
            GrowthCounters::default(),
            RelicCounterEvaluation::default(),
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            root_baseline.empty_root_potion_slots,
            0,
            false,
            0,
            Vec::new(),
        ),
    };

    let total_committed = main_arena.total_bytes_committed;
    let explicit_potion_count =
        best_node.map_or(0, |nid| arena.get(nid).explicit_potion_count as usize);
    let nodes_in_arena = arena.len();
    Ok(BeamRunOutput {
        best_node,
        best_turn,
        nodes_in_arena,
        root_baseline,
        won,
        survives,
        is_event_defeat,
        death_save_use_count,
        player_hp,
        end_player_max_hp,
        all_forced_uses_satisfied,
        strategic_hp_deficit,
        net_persistent_hp_delta_centi,
        net_potion_opportunity_cost_centi,
        strategy_goal_hp_credit,
        strategy_goal_count,
        growth_rewards,
        relic_eval,
        recovered_hp,
        hp_lost,
        potion_count,
        explicit_potion_count,
        optional_potion_count,
        optional_paid_potion_count,
        optional_potion_strategic_cost,
        optional_ambergris_count,
        used_potion_slot_mask,
        alchemize_count,
        empty_potion_slots,
        outstanding_stolen,
        forfeits_gold,
        has_completed_turn_ongoing: false,
        completed_ongoing_turn: -1,
        score,
        actions,
        expanded_nodes,
        transition_count: scratch.transitions,
        choice_replay_attempts: scratch.choice_replay_attempts,
        tt_pruned: tt.branches_pruned,
        incumbent_pruned: scratch.incumbent_pruned,
        por_pruned,
        packed_state_bytes_total: total_committed,
        termination,
        terminal_cards_hint: Vec::new(),
        early_turn_frontiers: Vec::new(),
        boss_tempo_prefixes: Vec::new(),
    })
}

fn run_boss_tempo_depth_first(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    _incumbent_table: &PrimaryIncumbentTable,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    options: &BossTempoSearchOptions,
) -> Result<BeamRunOutput, KernelError> {
    let started = Instant::now();
    let root_baseline = RootEvalBaseline::from_state_with_policy(root, content, policy);
    let sensitivity = CombatOrderSensitivity::analyze(root, content);
    let mut arena = NodeArena::default();
    let mut main_arena = MainStateArena::default();
    let mut scratch = WorkerScratch::new(root.static_ctx.clone());
    let mut parent_state = empty_scratch_state(root.static_ctx.clone());
    let tt = ShardedParetoTT::new(16_384);
    let mut probe_cache = ChoiceProbeCache::new();
    let frozen_incumbent = FrozenIncumbentBound::default();
    let mut tempo_tt = BossTempoTranspositions::new(32_768);
    let mut boss_profile = profile.clone();
    boss_profile.boss_tempo_hp_pricing = true;

    pack_state(root, &mut scratch.pack_buf);
    let root_hash = hash_canonical_key(root);
    let root_fast = evaluate_fast(root, content, &root_baseline, None);
    let root_full = evaluate_full(root, content, &root_fast, &root_baseline);
    let root_rare_idx = arena.push_rare_eval(RareNodeEval {
        growth_rewards: root_fast.growth_rewards,
        relic_eval: root_fast.relic_eval,
    });
    let root_terminal =
        !root.is_in_progress || root_fast.won || root_fast.player_dead || root_fast.is_event_defeat;
    let mut root_node = SearchNode {
        state_handle: main_arena.commit_slice(&scratch.pack_buf),
        state_hash: root_hash,
        beam_rank_score: root_fast.base_score,
        turn: root
            .player
            .turn_number
            .clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        node_flags: if root_terminal {
            NODE_FLAG_IS_TERMINAL
        } else {
            0
        },
        fast_eval: StoredFastEval::from(&root_fast),
        rare_eval_idx: root_rare_idx,
        ..Default::default()
    };
    root_node.set_full_eval(&root_full.to_stored());
    let root_id = arena.push_node(root_node);

    let mut pending = vec![BossTempoPendingItem {
        node_id: root_id,
        remaining_discrepancies: options.discrepancy_allowance,
    }];
    let mut completed = Vec::new();
    let mut expanded_nodes = 0usize;
    let mut por_pruned = 0u64;
    let mut termination = "IterationExhausted";

    while let Some(item) = pending.pop() {
        if let Some(err) = abort.clone_error() {
            return Err(err);
        }
        if cancel.load(Ordering::Relaxed) {
            termination = "Cancelled";
            break;
        }
        if expanded_nodes >= profile.max_expanded_nodes {
            termination = BeamWidthPortfolio::NODE_LIMIT_TERMINATION;
            break;
        }
        if profile.soft_time_budget_ms > 0
            && (started.elapsed().as_millis() as u64) >= profile.soft_time_budget_ms
        {
            termination = "TimeLimit";
            break;
        }
        let pnode = arena.get(item.node_id).clone();
        if pnode.is_terminal() {
            completed.push(item.node_id);
            continue;
        }
        if !tempo_tt.try_mark(
            pnode.state_hash,
            item.remaining_discrepancies,
            pnode.fast_eval.transposition_label(
                pnode.beam_rank_score_or_base(),
                pnode.potion_count,
                pnode.potion_strategic_cost as i32,
                0,
                pnode.action_count,
                pnode.forced_used_mask,
            ),
        ) {
            continue;
        }
        expanded_nodes += 1;
        let pbytes = main_arena.get(pnode.state_handle);
        // SAFETY: `pbytes` was committed from `pack_state` output in this process.
        if unsafe { unpack_state(pbytes, &root.static_ctx, &mut parent_state) }.is_err() {
            continue;
        }
        let p_has_la = pnode.has_choice_lookahead();
        let p_la_score = pnode.choice_lookahead_score();
        let mut tasks = Vec::new();
        enumerate_parent_tasks(
            0,
            item.node_id,
            &pnode,
            p_has_la,
            p_la_score,
            &mut parent_state,
            content,
            policy,
            &boss_profile,
            &sensitivity,
            &root_baseline,
            true,
            &mut tasks,
            &mut por_pruned,
        );
        scratch.candidates.clear();
        {
            let mut probe_access = ProbeCacheAccess::SingleThread(&mut probe_cache);
            for task in &tasks {
                execute_action_from_parent(
                    &mut scratch,
                    &parent_state,
                    task,
                    &root.static_ctx,
                    content,
                    &root_baseline,
                    policy,
                    &boss_profile,
                    cert,
                    &frozen_incumbent,
                    &tt,
                    &mut probe_access,
                    &sensitivity,
                    true,
                    EvalMode::Balanced,
                );
                if let Some(err) = scratch.fatal_error.take() {
                    abort.record_error(err);
                    return Err(abort.clone_error().expect("abort error recorded"));
                }
            }
        }

        let mut next_nodes = Vec::new();
        for cand in scratch.candidates.drain(..) {
            let state_handle = if cand.is_terminal {
                PackedHandle::default()
            } else {
                let state_bytes =
                    scratch.slab.get(cand.state_slab_idx, cand.state_off, cand.state_len);
                main_arena.commit_slice(state_bytes)
            };
            let rank_score = cand.full_eval.map_or(cand.base_score, |f| f.beam_rank_score);
            let rare_eval_idx = arena.push_opt_rare_eval(cand.rare_eval);
            let (choices_offset, choices_len) = arena.choices.extend_from_arena_slice(
                &scratch.staged_choices,
                cand.choices_offset,
                cand.choices_len,
            );
            let mut node_flags = 0u8;
            if cand.has_extra_end_turn {
                node_flags |= NODE_FLAG_HAS_EXTRA_END_TURN;
            }
            if cand.is_terminal {
                node_flags |= NODE_FLAG_IS_TERMINAL;
            }
            let mut node = SearchNode {
                parent_raw: cand.parent_id.0,
                action: cand.action,
                por_key: cand.por_key,
                choices_offset,
                choices_len,
                state_handle,
                state_hash: cand.state_hash,
                beam_rank_score: cand.base_score,
                turn: cand.turn.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
                action_count: cand.action_count,
                potion_count: cand.potion_count.min(u8::MAX as u16) as u8,
                explicit_potion_count: cand.explicit_potion_count.min(u8::MAX as u16) as u8,
                optional_paid_potion_count: cand
                    .optional_paid_potion_count
                    .min(u8::MAX as u16) as u8,
                automatic_potion_count: cand.automatic_potion_count.min(u8::MAX as u16) as u8,
                used_potion_slot_mask: cand.used_potion_slot_mask,
                potion_strategic_cost: cand
                    .potion_strategic_cost
                    .clamp(i16::MIN as i32, i16::MAX as i32)
                    as i16,
                optional_paid_potion_cost: cand
                    .optional_paid_potion_cost
                    .clamp(i16::MIN as i32, i16::MAX as i32)
                    as i16,
                ambergris_count: cand.ambergris_count.min(u8::MAX as u16) as u8,
                forced_used_mask: cand.forced_used_mask,
                forced_ambergris_count: cand.forced_ambergris_count.min(u8::MAX as u16) as u8,
                node_flags,
                fast_eval: cand.fast_eval,
                rare_eval_idx,
                ..Default::default()
            };
            if let Some(ref cfull) = cand.full_eval {
                node.set_full_eval(cfull);
            }
            let cid = arena.push_node(node);
            if cand.is_terminal {
                completed.push(cid);
            } else if !cand.fast_eval.player_dead() {
                next_nodes.push((cid, cand.turn > (pnode.turn as i32), rank_score));
            }
        }
        next_nodes.sort_by(|a, b| a.1.cmp(&b.1).then_with(|| b.2.total_cmp(&a.2)));
        if let Some(&(best_cid, _, _)) = next_nodes.first() {
            for &(cid, _, _) in next_nodes.iter().skip(1).rev() {
                if item.remaining_discrepancies > 0 {
                    pending.push(BossTempoPendingItem {
                        node_id: cid,
                        remaining_discrepancies: item.remaining_discrepancies - 1,
                    });
                }
            }
            pending.push(BossTempoPendingItem {
                node_id: best_cid,
                remaining_discrepancies: item.remaining_discrepancies,
            });
        }
    }

    let selected = select_final_plan(
        &arena,
        &completed,
        &root_baseline,
        policy.potion_policy,
        Some(policy.theft_policy),
        root_baseline.potion_replacement_hp_credit,
        root_baseline.minimum_required_potion_uses,
    );
    let (
        best_node,
        best_turn,
        won,
        survives,
        is_event_defeat,
        death_save_use_count,
        player_hp,
        end_player_max_hp,
        all_forced_uses_satisfied,
        strategic_hp_deficit,
        net_persistent_hp_delta_centi,
        net_potion_opportunity_cost_centi,
        strategy_goal_hp_credit,
        strategy_goal_count,
        growth_rewards,
        relic_eval,
        recovered_hp,
        hp_lost,
        potion_count,
        optional_potion_count,
        optional_paid_potion_count,
        optional_potion_strategic_cost,
        optional_ambergris_count,
        used_potion_slot_mask,
        alchemize_count,
        empty_potion_slots,
        outstanding_stolen,
        forfeits_gold,
        score,
        actions,
    ) = match selected {
        Some(sel) => (
            Some(sel.node_id),
            sel.turn,
            sel.won,
            sel.survives,
            sel.is_event_defeat,
            sel.death_save_use_count,
            sel.player_hp,
            sel.end_player_max_hp,
            sel.all_forced_uses_satisfied,
            sel.strategic_hp_deficit,
            sel.net_persistent_hp_delta_centi,
            sel.net_potion_opportunity_cost_centi,
            sel.strategy_goal_hp_credit,
            sel.strategy_goal_count,
            sel.growth_rewards,
            sel.relic_eval,
            sel.recovered_hp,
            sel.hp_lost,
            sel.potion_count,
            sel.optional_potion_count,
            sel.optional_paid_potion_count,
            sel.optional_potion_strategic_cost,
            sel.optional_ambergris_count,
            sel.used_potion_slot_mask,
            sel.alchemize_count,
            sel.empty_potion_slots,
            sel.outstanding_stolen,
            sel.forfeits_gold,
            sel.score,
            arena.reconstruct_actions(sel.node_id),
        ),
        None => (
            None,
            root.player.turn_number,
            false,
            false,
            false,
            0,
            0,
            root_baseline.initial_player_max_hp,
            root_baseline.all_forced_potion_mask == 0,
            i32::MAX,
            i32::MIN / 2,
            0,
            0,
            0,
            GrowthCounters::default(),
            RelicCounterEvaluation::default(),
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            root_baseline.empty_root_potion_slots,
            0,
            false,
            0,
            Vec::new(),
        ),
    };

    let total_committed = main_arena.total_bytes_committed;
    let explicit_potion_count =
        best_node.map_or(0, |nid| arena.get(nid).explicit_potion_count as usize);
    let nodes_in_arena = arena.len();
    Ok(BeamRunOutput {
        best_node,
        best_turn,
        nodes_in_arena,
        root_baseline,
        won,
        survives,
        is_event_defeat,
        death_save_use_count,
        player_hp,
        end_player_max_hp,
        all_forced_uses_satisfied,
        strategic_hp_deficit,
        net_persistent_hp_delta_centi,
        net_potion_opportunity_cost_centi,
        strategy_goal_hp_credit,
        strategy_goal_count,
        growth_rewards,
        relic_eval,
        recovered_hp,
        hp_lost,
        potion_count,
        explicit_potion_count,
        optional_potion_count,
        optional_paid_potion_count,
        optional_potion_strategic_cost,
        optional_ambergris_count,
        used_potion_slot_mask,
        alchemize_count,
        empty_potion_slots,
        outstanding_stolen,
        forfeits_gold,
        has_completed_turn_ongoing: false,
        completed_ongoing_turn: -1,
        score,
        actions,
        expanded_nodes,
        transition_count: scratch.transitions,
        choice_replay_attempts: scratch.choice_replay_attempts,
        tt_pruned: tt.branches_pruned,
        incumbent_pruned: scratch.incumbent_pruned,
        por_pruned,
        packed_state_bytes_total: total_committed,
        termination,
        terminal_cards_hint: Vec::new(),
        early_turn_frontiers: Vec::new(),
        boss_tempo_prefixes: Vec::new(),
    })
}

#[inline(always)]
#[allow(clippy::too_many_arguments)]
fn has_reached_acceptable_battle_hp_loss_raw(
    root: &RootEvalBaseline,
    policy: &SearchPolicy,
    f: &StoredFastEval,
    rare: &RareNodeEval,
    action_count: u16,
    forced_used_mask: u64,
    optional_paid_potion_count: u8,
    explicit_potion_count: u8,
) -> bool {
    let complete_victory = !f.is_event_defeat()
        && crate::eval::RouteQualityPolicy::is_complete_victory(
            action_count as usize,
            f.all_enemies_dead() || f.won(),
            f.player_dead(),
            f.projected_player_hp as i32,
        );
    let check_theft = policy.theft_policy == SolverTheftPolicy::PreserveResources;
    let all_forced_ok =
        (forced_used_mask & root.all_forced_potion_mask) == root.all_forced_potion_mask;
    root.can_stop_at_hp_target
        && complete_victory
        && !f.player_dead()
        && f.projected_player_hp > 0
        && f.death_save_use_count == 0
        && (!check_theft || (f.outstanding_stolen == 0 && !f.forfeits_gold()))
        && all_forced_ok
        && root.growth_target_satisfied(&rare.growth_rewards)
        && root.relic_targets_satisfied(&rare.relic_eval)
        && optional_paid_potion_count == 0
        && (root.effective_potion_policy != SolverPotionPolicy::RequireAtLeastOne
            || (explicit_potion_count as usize) >= root.minimum_required_potion_uses)
        && root.prior_battle_hp_lost
            + ((f.cumulative_hp_lost as i32) - root.initial_cumulative_hp_lost).max(0)
            <= policy.acceptable_battle_hp_loss
        && root.hp_target_heal_ok(f.player_hp as i32, f.player_max_hp as i32)
}

fn has_reached_acceptable_battle_hp_loss_node(
    root: &RootEvalBaseline,
    policy: &SearchPolicy,
    arena: &NodeArena,
    nid: NodeId,
) -> bool {
    let node = arena.get(nid);
    let rare = arena.rare_eval(nid);
    has_reached_acceptable_battle_hp_loss_raw(
        root,
        policy,
        &node.fast_eval,
        &rare,
        node.action_count,
        node.forced_used_mask,
        node.optional_paid_potion_count,
        node.explicit_potion_count,
    )
}

fn has_reached_acceptable_battle_hp_loss(
    root: &RootEvalBaseline,
    policy: &SearchPolicy,
    out: &BeamRunOutput,
) -> bool {
    let check_theft = policy.theft_policy == SolverTheftPolicy::PreserveResources;
    root.can_stop_at_hp_target
        && out.won
        && out.survives
        && out.death_save_use_count == 0
        && (!check_theft || (out.outstanding_stolen == 0 && !out.forfeits_gold))
        && out.all_forced_uses_satisfied
        && root.growth_target_satisfied(&out.growth_rewards)
        && root.relic_targets_satisfied(&out.relic_eval)
        && out.optional_paid_potion_count == 0
        && (root.effective_potion_policy != SolverPotionPolicy::RequireAtLeastOne
            || out.explicit_potion_count >= root.minimum_required_potion_uses)
        && root.prior_battle_hp_lost
            + (out.hp_lost - root.initial_cumulative_hp_lost).max(0)
            <= policy.acceptable_battle_hp_loss
        && root.hp_target_heal_ok(out.player_hp, out.end_player_max_hp)
}

fn can_finish_target_portfolio(
    root: &RootEvalBaseline,
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    out: &BeamRunOutput,
    cert: &ClosureCertificate,
) -> bool {
    profile.stop_portfolio_at_hp_target
        && cert.healing_certified
        && out.recovered_hp == 0
        && has_reached_acceptable_battle_hp_loss(root, policy, out)
}

#[inline]
fn satisfies_run_output_hard_constraints(out: &BeamRunOutput) -> bool {
    let root = &out.root_baseline;
    let require_hard = root.has_active_hard_potion_constraint();
    if require_hard && out.best_node.is_none() {
        return false;
    }
    let policy_ok = match root.effective_potion_policy {
        SolverPotionPolicy::Disabled => {
            out.optional_paid_potion_count == 0
                && out.explicit_potion_count <= root.forced_directive_count
        }
        SolverPotionPolicy::RequireAtLeastOne => {
            !require_hard || out.explicit_potion_count >= root.minimum_required_potion_uses
        }
        SolverPotionPolicy::Smart => true,
    };
    out.all_forced_uses_satisfied
        && (!require_hard || out.explicit_potion_count >= root.minimum_required_potion_uses)
        && policy_ok
}

fn is_better_run_output(cand: &BeamRunOutput, cur: &BeamRunOutput) -> bool {
    is_better_run_output_with_policy(cand, cur, None, None)
}

fn is_better_run_output_with_policy(
    cand: &BeamRunOutput,
    cur: &BeamRunOutput,
    policy: Option<&SearchPolicy>,
    _zero_potion_baseline: Option<&BeamRunOutput>,
) -> bool {
    let cand_hard = satisfies_run_output_hard_constraints(cand);
    let cur_hard = satisfies_run_output_hard_constraints(cur);
    if cand_hard != cur_hard {
        return cand_hard;
    }
    if cand.all_forced_uses_satisfied != cur.all_forced_uses_satisfied {
        return cand.all_forced_uses_satisfied;
    }
    if !cand.won && !cur.won {
        if cand.has_completed_turn_ongoing != cur.has_completed_turn_ongoing {
            return cand.has_completed_turn_ongoing;
        }
        if cand.has_completed_turn_ongoing
            && cand.survives
            && cur.survives
            && cand.completed_ongoing_turn != cur.completed_ongoing_turn
        {
            if cand.completed_ongoing_turn > cur.completed_ongoing_turn && cur.termination == "None"
            {
                return true;
            }
            if cur.completed_ongoing_turn > cand.completed_ongoing_turn && cand.termination == "None"
            {
                return false;
            }
        }
    }
    if cand.won != cur.won {
        return cand.won;
    }
    if cand.survives != cur.survives {
        return cand.survives;
    }
    if cand.is_event_defeat != cur.is_event_defeat {
        return !cand.is_event_defeat;
    }
    if cand.death_save_use_count != cur.death_save_use_count {
        return cand.death_save_use_count < cur.death_save_use_count;
    }

    let check_theft = policy
        .map_or(cand.root_baseline.theft_policy, |p| p.theft_policy)
        == SolverTheftPolicy::PreserveResources;
    if check_theft {
        if cand.outstanding_stolen != cur.outstanding_stolen {
            return cand.outstanding_stolen < cur.outstanding_stolen;
        }
        if cand.forfeits_gold != cur.forfeits_gold {
            return !cand.forfeits_gold;
        }
    }

    let cand_v = (cand.net_persistent_hp_delta_centi as i64)
        - (cand.net_potion_opportunity_cost_centi as i64);
    let cur_v = (cur.net_persistent_hp_delta_centi as i64)
        - (cur.net_potion_opportunity_cost_centi as i64);
    if cand_v != cur_v {
        return cand_v > cur_v;
    }
    if cand.net_persistent_hp_delta_centi != cur.net_persistent_hp_delta_centi {
        return cand.net_persistent_hp_delta_centi > cur.net_persistent_hp_delta_centi;
    }
    if cand.strategy_goal_hp_credit != cur.strategy_goal_hp_credit {
        return cand.strategy_goal_hp_credit > cur.strategy_goal_hp_credit;
    }
    if cand.strategy_goal_count != cur.strategy_goal_count {
        return cand.strategy_goal_count > cur.strategy_goal_count;
    }
    // 策略键 tieBreakHpLostFirst：C# 现行次序，生命打平时先比本场受伤与用药数，最后才比结束回合。
    if cand.root_baseline.tie_break_hp_lost_first {
        if cand.hp_lost != cur.hp_lost {
            return cand.hp_lost < cur.hp_lost;
        }
        if cand.potion_count != cur.potion_count {
            return cand.potion_count < cur.potion_count;
        }
    }
    if !cand.won && !cand.survives && !cur.won && !cur.survives {
        if cand.best_turn != cur.best_turn {
            return cand.best_turn > cur.best_turn;
        }
    } else if cand.best_turn != cur.best_turn {
        return cand.best_turn < cur.best_turn;
    }
    if cand.hp_lost != cur.hp_lost {
        return cand.hp_lost < cur.hp_lost;
    }
    if cand.potion_count != cur.potion_count {
        return cand.potion_count < cur.potion_count;
    }
    cand.score > cur.score
}

/// 诊断开关（默认关）：付费药第二段（B 段）不看药价门、总是跑。见 [`set_force_paid_potion_pass`]。
static FORCE_PAID_POTION_PASS: AtomicBool = AtomicBool::new(false);

/// 诊断：打开后 [`should_run_smart_potion_pass`] 在「智能用药且有付费可选药」时总是返回真，
/// 即自适应各级的 B 段不再由 `PotionUsePolicy::can_any_paid_potion_improve_on`（按当前药价判断
/// A 段最好路线还能不能被喝药改进）挡掉；别的门（节点上限、取消、时间）与其它判断不变。
/// 用于「一次搜索覆盖多种定价」的实验（`docs/search/speed-ceiling-experiments.md` 实验 P 多瓶药补测），
/// 进程级全局开关，不进策略、不进常驻接口；关着时只多读一次原子数。
pub fn set_force_paid_potion_pass(on: bool) {
    FORCE_PAID_POTION_PASS.store(on, Ordering::Relaxed);
}

fn should_run_smart_potion_pass(
    zero_baseline: Option<&BeamRunOutput>,
    root_baseline: &RootEvalBaseline,
    check_theft: bool,
) -> bool {
    if root_baseline.effective_potion_policy != SolverPotionPolicy::Smart
        || root_baseline.paid_optional_potion_count == 0
    {
        return false;
    }
    if FORCE_PAID_POTION_PASS.load(Ordering::Relaxed) {
        return true;
    }
    let Some(base) = zero_baseline else {
        return true;
    };
    if !base.won || !base.survives || base.death_save_use_count > 0 {
        return true;
    }
    if check_theft && (base.outstanding_stolen > 0 || base.forfeits_gold) {
        return true;
    }
    if !base.all_forced_uses_satisfied {
        return true;
    }
    PotionUsePolicy::can_any_paid_potion_improve_on(
        base.won,
        base.survives,
        base.death_save_use_count,
        base.player_hp,
        base.end_player_max_hp,
        base.used_potion_slot_mask,
        base.outstanding_stolen,
        base.forfeits_gold,
        check_theft,
        root_baseline,
    )
}

#[allow(clippy::too_many_arguments)]
/// 只读诊断：环境变量 `STS2_ADAPTIVE_TRACE=1` 时，自适应分级每一段向 stderr 打一行
/// `[adaptive] {...}`（JSON）。默认关闭，不改变任何搜索行为。
fn adaptive_trace_enabled() -> bool {
    static ON: OnceLock<bool> = OnceLock::new();
    *ON.get_or_init(|| std::env::var("STS2_ADAPTIVE_TRACE").is_ok_and(|v| v == "1"))
}

fn adaptive_trace_pass(tag: &str, width: usize, budget: usize, total_after: usize, out: &BeamRunOutput) {
    if !adaptive_trace_enabled() {
        return;
    }
    eprintln!(
        "[adaptive] {{\"ev\":\"pass\",\"tag\":\"{}\",\"width\":{},\"budget\":{},\"nodes\":{},\"totalAfter\":{},\"termination\":\"{}\",\"won\":{},\"hp\":{},\"effLoss\":{},\"paid\":{},\"turn\":{},\"hpDeltaCenti\":{},\"potCostCenti\":{},\"bestTurn\":{}}}",
        tag,
        width,
        budget,
        out.expanded_nodes,
        total_after,
        out.termination,
        out.won,
        out.player_hp,
        out.strategic_hp_deficit.max(0),
        out.optional_paid_potion_count,
        out.completed_ongoing_turn,
        out.net_persistent_hp_delta_centi,
        out.net_potion_opportunity_cost_centi,
        out.best_turn,
    );
}

fn run_adaptive_stage(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    base_profile: &SolverSearchProfile,
    root_baseline_info: &RootEvalBaseline,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    shared_incumbent: &mut FrozenIncumbentBound,
    pool: Option<&rayon::ThreadPool>,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    started: &Instant,
    stage_width: usize,
    stage_node_ceiling: usize,
    potion_width_cap: usize,
    eval_mode: EvalMode,
    rollout_horizon_turns: usize,
    mid_turn_width_mult: usize,
    total_expanded: &mut usize,
    total_transitions: &mut u64,
    total_choice_replays: &mut u64,
    total_tt_pruned: &mut u64,
    total_incumbent_pruned: &mut u64,
    total_por_pruned: &mut u64,
    baseline_zero_potion: &mut Option<BeamRunOutput>,
    selected_best: &mut Option<BeamRunOutput>,
    resources: &mut PassResources,
) -> Result<(), KernelError> {
    if let Some(err) = abort.clone_error() {
        return Err(err);
    }
    let stage_available = stage_node_ceiling.saturating_sub(*total_expanded);
    if stage_available == 0 || cancel.load(Ordering::Relaxed) {
        return Ok(());
    }
    let rem_ms = || -> Option<u64> {
        if base_profile.soft_time_budget_ms == 0 {
            Some(0)
        } else {
            let elapsed = started.elapsed().as_millis() as u64;
            if elapsed >= base_profile.soft_time_budget_ms {
                None
            } else {
                Some((base_profile.soft_time_budget_ms - elapsed).max(1))
            }
        }
    };
    let Some(avail_ms_before_a) = rem_ms() else {
        return Ok(());
    };

    let smart_mode = root_baseline_info.effective_potion_policy == SolverPotionPolicy::Smart;
    let is_disabled_mode =
        root_baseline_info.effective_potion_policy == SolverPotionPolicy::Disabled;
    let check_theft = policy.theft_policy == SolverTheftPolicy::PreserveResources;
    let reserve_for_paid_potions =
        smart_mode && root_baseline_info.paid_optional_potion_count > 0;
    let phase_a_allow_paid = !smart_mode && !is_disabled_mode;

    let phase_a_nodes = if reserve_for_paid_potions {
        (stage_available * 60 / 100)
            .max(500.min(stage_available))
            .min(stage_available)
    } else {
        stage_available
    };
    let phase_a_time_ms = if avail_ms_before_a == 0 {
        0
    } else if reserve_for_paid_potions {
        (avail_ms_before_a * 65 / 100).max(50).min(avail_ms_before_a)
    } else {
        avail_ms_before_a
    };

    let mut phase_a_profile = base_profile.clone();
    phase_a_profile.beam_width = stage_width.max(1);
    phase_a_profile.max_expanded_nodes = phase_a_nodes.max(1);
    phase_a_profile.soft_time_budget_ms = phase_a_time_ms;

    let phase_a = run_beam_pass_with_resources(
        root,
        content,
        policy,
        &phase_a_profile,
        cert,
        incumbent_table,
        shared_incumbent,
        pool,
        cancel,
        abort,
        progress_cb,
        PassSearchOptions {
            allow_paid_optional_potions: phase_a_allow_paid,
            prefer_potion_buckets: phase_a_allow_paid
                && root_baseline_info.paid_optional_potion_count > 0,
            eval_mode,
            early_turn_scout_depth: 0,
            boss_tempo_scout_turns: 0,
            rollout_horizon_turns,
            mid_turn_width_mult,
        },
        None,
        resources,
    )?;

    *total_expanded += phase_a.expanded_nodes;
    *total_transitions += phase_a.transition_count;
    *total_choice_replays += phase_a.choice_replay_attempts;
    *total_tt_pruned += phase_a.tt_pruned;
    *total_incumbent_pruned += phase_a.incumbent_pruned;
    *total_por_pruned += phase_a.por_pruned;
    adaptive_trace_pass(
        if phase_a_allow_paid { "A(paid-ok)" } else { "A" },
        stage_width.max(1),
        phase_a_nodes.max(1),
        *total_expanded,
        &phase_a,
    );

    let phase_a_is_zero_baseline = phase_a.optional_paid_potion_count == 0;
    let mut take_a = match selected_best.as_ref() {
        None => true,
        Some(cur) => is_better_run_output_with_policy(
            &phase_a,
            cur,
            Some(policy),
            baseline_zero_potion.as_ref(),
        ),
    };
    let update_zero = if phase_a_is_zero_baseline {
        match baseline_zero_potion.as_ref() {
            None => true,
            Some(cur_z) => is_better_run_output_with_policy(&phase_a, cur_z, Some(policy), None),
        }
    } else {
        false
    };
    if reserve_for_paid_potions
        && should_run_smart_potion_pass(
            if update_zero {
                Some(&phase_a)
            } else {
                baseline_zero_potion.as_ref()
            },
            root_baseline_info,
            check_theft,
        )
        && !cancel.load(Ordering::Relaxed)
        && *total_expanded < stage_node_ceiling
    {
        if let Some(avail_ms_b) = rem_ms() {
            if take_a || update_zero {
                if take_a && !update_zero {
                    *selected_best = Some(phase_a);
                } else if take_a {
                    let summary_clone = BeamRunOutput {
                        best_node: phase_a.best_node,
                        best_turn: phase_a.best_turn,
                        nodes_in_arena: phase_a.nodes_in_arena,
                        root_baseline: phase_a.root_baseline.clone(),
                        won: phase_a.won,
                        survives: phase_a.survives,
                        is_event_defeat: phase_a.is_event_defeat,
                        death_save_use_count: phase_a.death_save_use_count,
                        player_hp: phase_a.player_hp,
                        end_player_max_hp: phase_a.end_player_max_hp,
                        all_forced_uses_satisfied: phase_a.all_forced_uses_satisfied,
                        strategic_hp_deficit: phase_a.strategic_hp_deficit,
                        net_persistent_hp_delta_centi: phase_a.net_persistent_hp_delta_centi,
                        net_potion_opportunity_cost_centi: phase_a
                            .net_potion_opportunity_cost_centi,
                        strategy_goal_hp_credit: phase_a.strategy_goal_hp_credit,
                        strategy_goal_count: phase_a.strategy_goal_count,
                        growth_rewards: phase_a.growth_rewards,
                        relic_eval: phase_a.relic_eval,
                        recovered_hp: phase_a.recovered_hp,
                        hp_lost: phase_a.hp_lost,
                        potion_count: phase_a.potion_count,
                        explicit_potion_count: phase_a.explicit_potion_count,
                        optional_potion_count: phase_a.optional_potion_count,
                        optional_paid_potion_count: phase_a.optional_paid_potion_count,
                        optional_potion_strategic_cost: phase_a.optional_potion_strategic_cost,
                        optional_ambergris_count: phase_a.optional_ambergris_count,
                        used_potion_slot_mask: phase_a.used_potion_slot_mask,
                        alchemize_count: phase_a.alchemize_count,
                        empty_potion_slots: phase_a.empty_potion_slots,
                        outstanding_stolen: phase_a.outstanding_stolen,
                        forfeits_gold: phase_a.forfeits_gold,
                        has_completed_turn_ongoing: phase_a.has_completed_turn_ongoing,
                        completed_ongoing_turn: phase_a.completed_ongoing_turn,
                        score: phase_a.score,
                        actions: phase_a.actions.clone(),
                        expanded_nodes: phase_a.expanded_nodes,
                        transition_count: phase_a.transition_count,
                        choice_replay_attempts: phase_a.choice_replay_attempts,
                        tt_pruned: phase_a.tt_pruned,
                        incumbent_pruned: phase_a.incumbent_pruned,
                        por_pruned: phase_a.por_pruned,
                        packed_state_bytes_total: phase_a.packed_state_bytes_total,
                        termination: phase_a.termination,
                        terminal_cards_hint: phase_a.terminal_cards_hint.clone(),
                        early_turn_frontiers: Vec::new(),
                        boss_tempo_prefixes: Vec::new(),
                    };
                    *selected_best = Some(phase_a);
                    *baseline_zero_potion = Some(summary_clone);
                } else {
                    *baseline_zero_potion = Some(phase_a);
                }
            }

            let phase_b_nodes = stage_node_ceiling.saturating_sub(*total_expanded).max(1);
            let potion_width = adaptive_potion_width(stage_width, potion_width_cap);
            let mut phase_b_profile = base_profile.clone();
            phase_b_profile.beam_width = potion_width;
            phase_b_profile.max_expanded_nodes = phase_b_nodes;
            phase_b_profile.soft_time_budget_ms = avail_ms_b;

            let phase_b = run_beam_pass_with_resources(
                root,
                content,
                policy,
                &phase_b_profile,
                cert,
                incumbent_table,
                shared_incumbent,
                pool,
                cancel,
                abort,
                progress_cb,
                PassSearchOptions {
                    allow_paid_optional_potions: true,
                    prefer_potion_buckets: true,
                    eval_mode,
                    early_turn_scout_depth: 0,
                    boss_tempo_scout_turns: 0,
                    rollout_horizon_turns,
                    mid_turn_width_mult,
                },
                None,
                resources,
            )?;

            *total_expanded += phase_b.expanded_nodes;
            *total_transitions += phase_b.transition_count;
            *total_choice_replays += phase_b.choice_replay_attempts;
            *total_tt_pruned += phase_b.tt_pruned;
            *total_incumbent_pruned += phase_b.incumbent_pruned;
            *total_por_pruned += phase_b.por_pruned;
            adaptive_trace_pass("B", potion_width, phase_b_nodes, *total_expanded, &phase_b);

            let take_b = match selected_best.as_ref() {
                None => true,
                Some(cur) => is_better_run_output_with_policy(
                    &phase_b,
                    cur,
                    Some(policy),
                    baseline_zero_potion.as_ref(),
                ),
            };
            if take_b {
                *selected_best = Some(phase_b);
            } else {
                let phase_b_term = phase_b.termination;
                if phase_b.optional_paid_potion_count == 0
                    && baseline_zero_potion.as_ref().is_none_or(|z| {
                        is_better_run_output_with_policy(&phase_b, z, Some(policy), None)
                    })
                {
                    *baseline_zero_potion = Some(phase_b);
                }
                if let Some(cur) = selected_best.as_mut() {
                    if !cur.won
                        && cur.termination == "None"
                        && matches!(phase_b_term, "TimeLimit" | "NodeLimit")
                    {
                        cur.termination = phase_b_term;
                    }
                }
            }
            return Ok(());
        }
    }

    if take_a {
        if update_zero {
            let zero_clone = BeamRunOutput {
                best_node: phase_a.best_node,
                best_turn: phase_a.best_turn,
                nodes_in_arena: phase_a.nodes_in_arena,
                root_baseline: phase_a.root_baseline.clone(),
                won: phase_a.won,
                survives: phase_a.survives,
                is_event_defeat: phase_a.is_event_defeat,
                death_save_use_count: phase_a.death_save_use_count,
                player_hp: phase_a.player_hp,
                end_player_max_hp: phase_a.end_player_max_hp,
                all_forced_uses_satisfied: phase_a.all_forced_uses_satisfied,
                strategic_hp_deficit: phase_a.strategic_hp_deficit,
                net_persistent_hp_delta_centi: phase_a.net_persistent_hp_delta_centi,
                net_potion_opportunity_cost_centi: phase_a.net_potion_opportunity_cost_centi,
                strategy_goal_hp_credit: phase_a.strategy_goal_hp_credit,
                strategy_goal_count: phase_a.strategy_goal_count,
                growth_rewards: phase_a.growth_rewards,
                relic_eval: phase_a.relic_eval,
                recovered_hp: phase_a.recovered_hp,
                hp_lost: phase_a.hp_lost,
                potion_count: phase_a.potion_count,
                explicit_potion_count: phase_a.explicit_potion_count,
                optional_potion_count: phase_a.optional_potion_count,
                optional_paid_potion_count: phase_a.optional_paid_potion_count,
                optional_potion_strategic_cost: phase_a.optional_potion_strategic_cost,
                optional_ambergris_count: phase_a.optional_ambergris_count,
                used_potion_slot_mask: phase_a.used_potion_slot_mask,
                alchemize_count: phase_a.alchemize_count,
                empty_potion_slots: phase_a.empty_potion_slots,
                outstanding_stolen: phase_a.outstanding_stolen,
                forfeits_gold: phase_a.forfeits_gold,
                has_completed_turn_ongoing: phase_a.has_completed_turn_ongoing,
                completed_ongoing_turn: phase_a.completed_ongoing_turn,
                score: phase_a.score,
                actions: phase_a.actions.clone(),
                expanded_nodes: phase_a.expanded_nodes,
                transition_count: phase_a.transition_count,
                choice_replay_attempts: phase_a.choice_replay_attempts,
                tt_pruned: phase_a.tt_pruned,
                incumbent_pruned: phase_a.incumbent_pruned,
                por_pruned: phase_a.por_pruned,
                packed_state_bytes_total: phase_a.packed_state_bytes_total,
                termination: phase_a.termination,
                terminal_cards_hint: phase_a.terminal_cards_hint.clone(),
                early_turn_frontiers: Vec::new(),
                boss_tempo_prefixes: Vec::new(),
            };
            *baseline_zero_potion = Some(zero_clone);
        }
        *selected_best = Some(phase_a);
        take_a = false;
    } else if update_zero {
        *baseline_zero_potion = Some(phase_a);
    }
    let _ = take_a;
    Ok(())
}

/// 自适应分级里许付费药那一段（B 段）的束宽：本级宽度的 5/4，不小于本级宽度，夹在 `cap`（但不低于本级宽度）。
/// 前三级与败局救援传 `ADAPTIVE_BASE_MAX_WIDTH`（512，沿用原值），追加级传
/// `ADAPTIVE_EXTRA_MAX_WIDTH`（2048），让 W480 / W720 / W1080 级的 B 段随本级宽度放宽。
fn adaptive_potion_width(stage_width: usize, cap: usize) -> usize {
    ((stage_width * 5) / 4).max(stage_width).min(cap.max(stage_width))
}

/// 追加级宽度的上限（第 3 级之后每级 ×3/2：320 → 480 → 720 → 1080 → 1620 → 2048）。
const ADAPTIVE_EXTRA_MAX_WIDTH: usize = 2048;

/// 自适应分级的总预算口径：`maxNodes` 是第 1 级的累计上限，总预算 = `maxNodes × 10/3`
/// （默认档 15 万 → 50 万，与原有三级的比例一致）。
fn adaptive_total_budget(max_nodes: usize) -> usize {
    ((max_nodes as u128 * 10) / 3).min(usize::MAX as u128) as usize
}

/// 第 3 级之后追加的级：`(宽度, 累计节点上限)`。每级宽度 ×3/2（不超过
/// `ADAPTIVE_EXTRA_MAX_WIDTH`）、累计上限 ×2；只收累计上限完整落在总预算内的级，
/// 不截断最后一级——这样预算大的运行在前缀上与预算小的运行逐字相同，只是多跑几级。
fn adaptive_extra_tiers(
    last_width: usize,
    last_ceiling: usize,
    total_budget: usize,
) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let (mut width, mut ceiling) = (last_width.max(1), last_ceiling.max(1));
    loop {
        let next_width = (width * 3 / 2).min(ADAPTIVE_EXTRA_MAX_WIDTH);
        let next_ceiling = ceiling.saturating_mul(2);
        if next_width <= width || next_ceiling > total_budget {
            break;
        }
        out.push((next_width, next_ceiling));
        width = next_width;
        ceiling = next_ceiling;
    }
    out
}

/// 自适应分级的一级：宽度与累计节点上限。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct AdaptiveTier {
    width: usize,
    ceiling: usize,
}

/// 默认档的束宽与第 1 级上限（调好的三级档 96 / 240 / 320、15 万 / 32 万 / 50 万由此按比例得出）。
const ADAPTIVE_DEFAULT_WIDTH: usize = 96;
const ADAPTIVE_DEFAULT_STAGE1_NODES: usize = 150_000;
/// 前三级的宽度上限（沿用原来的 512）。
const ADAPTIVE_BASE_MAX_WIDTH: usize = 512;

/// 自适应分级的全部级（纯函数）。第 1 级总是运行，第 2 级看第 1 级是否收工，
/// 第 3 级及以后看「还需要加宽」与累计上限。
///
/// - 宽度：W、W×5/2、W×10/3（夹在 4–512、且不小于上一级）；W=96 时为 96 / 240 / 320。
/// - 累计上限：取 n = min(maxNodes, 15 万)，三级为 n、n×32/15、n×10/3；上限 ≥ 15 万时
///   固定为 15 万 / 32 万 / 50 万，所以束宽 96 且上限 ≥ 15 万时前三级与原默认档逐字相同。
/// - 追加级：总预算 maxNodes×10/3 超出第 3 级上限的部分，按 `adaptive_extra_tiers` 追加。
fn adaptive_tier_plan(beam_width: usize, max_nodes: usize) -> Vec<AdaptiveTier> {
    let w1 = beam_width.clamp(4, ADAPTIVE_BASE_MAX_WIDTH);
    let w2 = (beam_width.saturating_mul(5) / 2).clamp(w1, ADAPTIVE_BASE_MAX_WIDTH);
    let w3 = (beam_width.saturating_mul(10) / 3).clamp(w2, ADAPTIVE_BASE_MAX_WIDTH);
    let n = max_nodes.clamp(1, ADAPTIVE_DEFAULT_STAGE1_NODES);
    let c1 = n;
    let c2 = (n * 32 / 15).max(c1);
    let c3 = (n * 10 / 3).max(c2);
    let mut plan = vec![
        AdaptiveTier { width: w1, ceiling: c1 },
        AdaptiveTier { width: w2, ceiling: c2 },
        AdaptiveTier { width: w3, ceiling: c3 },
    ];
    plan.extend(
        adaptive_extra_tiers(w3, c3, adaptive_total_budget(max_nodes))
            .into_iter()
            .map(|(width, ceiling)| AdaptiveTier { width, ceiling }),
    );
    plan
}

#[cfg(test)]
mod adaptive_tier_plan_tests {
    use super::{
        adaptive_potion_width, adaptive_tier_plan, adaptive_total_budget, AdaptiveTier,
        ADAPTIVE_BASE_MAX_WIDTH, ADAPTIVE_EXTRA_MAX_WIDTH,
    };

    #[test]
    fn potion_width_base_tiers_unchanged_extra_tiers_proportional() {
        // 前三级（夹 512）与原写法 ((W*5)/4).max(W).min(512) 逐值相同
        for w in [4usize, 96, 120, 240, 300, 320, 400, 409, 410, 512] {
            assert_eq!(
                adaptive_potion_width(w, ADAPTIVE_BASE_MAX_WIDTH),
                ((w * 5) / 4).max(w).min(512)
            );
        }
        // 追加级随本级宽度放宽，安全上限 2048
        assert_eq!(adaptive_potion_width(480, ADAPTIVE_EXTRA_MAX_WIDTH), 600);
        assert_eq!(adaptive_potion_width(720, ADAPTIVE_EXTRA_MAX_WIDTH), 900);
        assert_eq!(adaptive_potion_width(1080, ADAPTIVE_EXTRA_MAX_WIDTH), 1350);
        assert_eq!(adaptive_potion_width(2048, ADAPTIVE_EXTRA_MAX_WIDTH), 2048);
    }

    fn t(width: usize, ceiling: usize) -> AdaptiveTier {
        AdaptiveTier { width, ceiling }
    }

    #[test]
    fn default_profile_three_tiers_unchanged() {
        assert_eq!(
            adaptive_tier_plan(96, 150_000),
            vec![t(96, 150_000), t(240, 320_000), t(320, 500_000)]
        );
        assert_eq!(adaptive_total_budget(150_000), 500_000);
    }

    #[test]
    fn larger_budget_keeps_first_three_and_appends() {
        let base = adaptive_tier_plan(96, 150_000);
        assert_eq!(adaptive_tier_plan(96, 150_001), base);
        assert_eq!(adaptive_tier_plan(96, 299_999), base);
        let mut p300 = base.clone();
        p300.push(t(480, 1_000_000));
        assert_eq!(adaptive_tier_plan(96, 300_000), p300);
        let mut p600 = p300.clone();
        p600.push(t(720, 2_000_000));
        assert_eq!(adaptive_tier_plan(96, 600_000), p600);
        let mut p2m = p600.clone();
        p2m.push(t(1080, 4_000_000));
        assert_eq!(adaptive_tier_plan(96, 2_000_000), p2m);
    }

    #[test]
    fn plans_are_prefixes_as_budget_grows() {
        let ns = [1, 5_000, 20_000, 149_999, 150_000, 300_000, 600_000, 2_000_000, 50_000_000];
        for w in [4, 60, 90, 96, 120, 160, 400, 700] {
            for pair in ns.windows(2) {
                let (a, b) = (adaptive_tier_plan(w, pair[0]), adaptive_tier_plan(w, pair[1]));
                // 上限 ≥ 15 万后前缀逐字不变；小于 15 万时按比例缩放，只要求级数不减、宽度相同。
                if pair[0] >= 150_000 {
                    assert_eq!(&b[..a.len()], &a[..], "w={w} {pair:?}");
                } else {
                    assert!(b.len() >= a.len());
                    for (x, y) in a.iter().zip(&b) {
                        assert_eq!(x.width, y.width);
                        assert!(y.ceiling >= x.ceiling);
                    }
                }
            }
        }
    }

    #[test]
    fn non_default_widths_scale_with_beam() {
        assert_eq!(
            adaptive_tier_plan(90, 150_000),
            vec![t(90, 150_000), t(225, 320_000), t(300, 500_000)]
        );
        assert_eq!(
            adaptive_tier_plan(120, 150_000),
            vec![t(120, 150_000), t(300, 320_000), t(400, 500_000)]
        );
        // 前三级宽度夹在 512；追加级从第 3 级宽度起 ×3/2。
        let p = adaptive_tier_plan(200, 600_000);
        assert_eq!(&p[..3], &[t(200, 150_000), t(500, 320_000), t(512, 500_000)]);
        assert_eq!(&p[3..], &[t(768, 1_000_000), t(1152, 2_000_000)]);
        let p = adaptive_tier_plan(700, 150_000);
        assert_eq!(p, vec![t(512, 150_000), t(512, 320_000), t(512, 500_000)]);
        let p = adaptive_tier_plan(1, 150_000);
        assert_eq!(p[0].width, 4);
        assert!(p.windows(2).all(|x| x[1].width >= x[0].width));
    }

    #[test]
    fn small_budgets_scale_proportionally() {
        assert_eq!(
            adaptive_tier_plan(96, 149_999),
            vec![t(96, 149_999), t(240, 319_997), t(320, 499_996)]
        );
        assert_eq!(
            adaptive_tier_plan(96, 20_000),
            vec![t(96, 20_000), t(240, 42_666), t(320, 66_666)]
        );
        assert_eq!(adaptive_tier_plan(96, 1), vec![t(96, 1), t(240, 2), t(320, 3)]);
        assert_eq!(adaptive_tier_plan(96, 0), vec![t(96, 1), t(240, 2), t(320, 3)]);
    }

    #[test]
    fn extra_tier_width_is_capped() {
        let p = adaptive_tier_plan(96, usize::MAX / 4);
        let widths: Vec<usize> = p.iter().map(|x| x.width).collect();
        assert_eq!(widths, vec![96, 240, 320, 480, 720, 1080, 1620, 2048]);
        assert!(p.windows(2).all(|x| x[1].ceiling > x[0].ceiling));
    }
}

/// 「还需要加宽」：未达标，且未胜 / 不干净 / 战损大 / 精英首领战损或用药多。
/// 与第 3 级的触发条件相同（不含预算、时间、取消这几项）。
/// 自适应分级的「已达标」：达到可接受掉血（生产为零掉血、零付费药、生命项已无法再改进，
/// 见 [`has_reached_acceptable_battle_hp_loss`]），且（Smart 模式下）付费药也改进不了。
/// 没有可用上界时，这就是「结果已到头」的判据。
fn adaptive_meets_target(
    out: &BeamRunOutput,
    root_baseline_info: &RootEvalBaseline,
    policy: &SearchPolicy,
    smart_mode: bool,
    check_theft: bool,
) -> bool {
    has_reached_acceptable_battle_hp_loss(root_baseline_info, policy, out)
        && (!smart_mode
            || !PotionUsePolicy::can_any_paid_potion_improve_on(
                out.won,
                out.survives,
                out.death_save_use_count,
                out.player_hp,
                out.end_player_max_hp,
                out.used_potion_slot_mask,
                out.outstanding_stolen,
                out.forfeits_gold,
                check_theft,
                root_baseline_info,
            ))
}

fn adaptive_needs_widening(
    out: &BeamRunOutput,
    root_baseline_info: &RootEvalBaseline,
    policy: &SearchPolicy,
    smart_mode: bool,
    check_theft: bool,
    is_elite_or_boss: bool,
) -> bool {
    let clean = out.won
        && out.survives
        && out.death_save_use_count == 0
        && (!check_theft || (out.outstanding_stolen == 0 && !out.forfeits_gold));
    let eff_loss = out.strategic_hp_deficit.max(0);
    let paid = out.optional_paid_potion_count;
    let meets_target =
        adaptive_meets_target(out, root_baseline_info, policy, smart_mode, check_theft);
    let root_hp = root_baseline_info.initial_player_hp.max(1);
    !meets_target
        && (!out.won
            || !clean
            || eff_loss >= 18
            || eff_loss * 4 >= root_hp
            || (is_elite_or_boss && (eff_loss >= 12 || paid >= 2)))
}

#[allow(clippy::too_many_arguments)]
fn solve_beam_or_portfolio(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    pool: Option<&rayon::ThreadPool>,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    total_expanded: &mut usize,
    total_transitions: &mut u64,
    total_choice_replays: &mut u64,
    total_tt_pruned: &mut u64,
    total_incumbent_pruned: &mut u64,
    total_por_pruned: &mut u64,
    resources: &mut PassResources,
) -> Result<BeamRunOutput, KernelError> {
    if !policy.use_beam_width_portfolio {
        let mut incumbent = FrozenIncumbentBound::default();
        let out = run_beam_pass_with_resources(
            root,
            content,
            policy,
            profile,
            cert,
            incumbent_table,
            &mut incumbent,
            pool,
            cancel,
            abort,
            progress_cb,
            PassSearchOptions::default(),
            None,
            resources,
        )?;
        *total_expanded += out.expanded_nodes;
        *total_transitions += out.transition_count;
        *total_choice_replays += out.choice_replay_attempts;
        *total_tt_pruned += out.tt_pruned;
        *total_incumbent_pruned += out.incumbent_pruned;
        *total_por_pruned += out.por_pruned;
        return Ok(out);
    }

    let use_adaptive_stages = !policy.use_novelty_search
        && !policy.adaptive_novelty_refinement
        && policy
            .beam_width_portfolio_widths
            .as_ref()
            .is_none_or(|w| w.is_empty())
        && policy.beam_width_portfolio_plain_baseline_member
        && !policy.offensive_refinement_portfolio
        && !policy.bounded_offensive_refinement_portfolio
        && policy.portfolio_scheduling_mode == PortfolioSchedulingMode::Sequential;

    if use_adaptive_stages {
        let started = Instant::now();
        let root_baseline_info = RootEvalBaseline::from_state_with_policy(root, content, policy);
        // 各级宽度与累计上限由 adaptive_tier_plan 按束宽 / 上限按比例算出：束宽 96 且上限 ≥ 15 万时
        // 前三级与原默认档（96 / 240 / 320，15 万 / 32 万 / 50 万）逐字相同，其它配置按比例缩放，
        // 不再有「只认恰好 96 / 150000」的断崖。is_default_adaptive_profile 只用于诊断输出。
        let is_default_adaptive_profile = profile.beam_width == ADAPTIVE_DEFAULT_WIDTH
            && profile.max_expanded_nodes >= ADAPTIVE_DEFAULT_STAGE1_NODES;
        let is_elite_or_boss =
            matches!(root.static_ctx.room_type, RoomType::Elite | RoomType::Boss);
        let smart_mode =
            root_baseline_info.effective_potion_policy == SolverPotionPolicy::Smart;
        let check_theft = policy.theft_policy == SolverTheftPolicy::PreserveResources;

        let tier_plan = adaptive_tier_plan(profile.beam_width, profile.max_expanded_nodes);
        let AdaptiveTier { width: stage1_width, ceiling: stage1_ceiling } = tier_plan[0];
        let AdaptiveTier { width: stage2_width, ceiling: stage2_ceiling } = tier_plan[1];
        let AdaptiveTier { width: stage3_width, ceiling: stage3_ceiling } = tier_plan[2];

        let mut shared_incumbent = FrozenIncumbentBound::default();
        if cancel.load(Ordering::Relaxed) {
            return run_beam_pass_with_resources(
                root,
                content,
                policy,
                profile,
                cert,
                incumbent_table,
                &mut shared_incumbent,
                pool,
                cancel,
                abort,
                progress_cb,
                PassSearchOptions::default(),
                None,
                resources,
            );
        }

        let mut baseline_zero_potion: Option<BeamRunOutput> = None;
        let mut selected_best: Option<BeamRunOutput> = None;

        // Stage 1: W=96 / 150k Balanced, rolloutHorizon=4
        run_adaptive_stage(
            root,
            content,
            policy,
            profile,
            &root_baseline_info,
            cert,
            incumbent_table,
            &mut shared_incumbent,
            pool,
            cancel,
            abort,
            progress_cb,
            &started,
            stage1_width,
            stage1_ceiling,
            ADAPTIVE_BASE_MAX_WIDTH,
            EvalMode::Balanced,
            4,
            1,
            total_expanded,
            total_transitions,
            total_choice_replays,
            total_tt_pruned,
            total_incumbent_pruned,
            total_por_pruned,
            &mut baseline_zero_potion,
            &mut selected_best,
            resources,
        )?;

        let Some(stage1_out) = selected_best.as_ref() else {
            return run_beam_pass_with_resources(
                root,
                content,
                policy,
                profile,
                cert,
                incumbent_table,
                &mut shared_incumbent,
                pool,
                cancel,
                abort,
                progress_cb,
                PassSearchOptions::default(),
                None,
                resources,
            );
        };
        let stage1_clean = stage1_out.won
            && stage1_out.survives
            && stage1_out.death_save_use_count == 0
            && (!check_theft
                || (stage1_out.outstanding_stolen == 0 && !stage1_out.forfeits_gold));
        let stage1_eff_loss = stage1_out.strategic_hp_deficit.max(0);
        let stage1_paid = stage1_out.optional_paid_potion_count;
        let stage1_meets_target =
            has_reached_acceptable_battle_hp_loss(&root_baseline_info, policy, stage1_out)
                && (!smart_mode
                    || !PotionUsePolicy::can_any_paid_potion_improve_on(
                        stage1_out.won,
                        stage1_out.survives,
                        stage1_out.death_save_use_count,
                        stage1_out.player_hp,
                        stage1_out.end_player_max_hp,
                        stage1_out.used_potion_slot_mask,
                        stage1_out.outstanding_stolen,
                        stage1_out.forfeits_gold,
                        check_theft,
                        &root_baseline_info,
                    ));
        let stage1_early_exit = stage1_meets_target
            || (stage1_clean && stage1_eff_loss <= 0 && stage1_paid == 0)
            || (!is_elite_or_boss
                && stage1_clean
                && stage1_eff_loss <= 3
                && stage1_paid == 0
                && stage1_out.termination == "None");

        if adaptive_trace_enabled() {
            eprintln!(
                "[adaptive] {{\"ev\":\"stage1\",\"default\":{},\"eliteOrBoss\":{},\"smart\":{},\"paidAtRoot\":{},\"ceil\":[{},{},{}],\"width\":[{},{},{}],\"total\":{},\"meetsTarget\":{},\"clean\":{},\"effLoss\":{},\"paid\":{},\"termination\":\"{}\",\"earlyExit\":{},\"exitByLe3\":{}}}",
                is_default_adaptive_profile,
                is_elite_or_boss,
                smart_mode,
                root_baseline_info.paid_optional_potion_count,
                stage1_ceiling,
                stage2_ceiling,
                stage3_ceiling,
                stage1_width,
                stage2_width,
                stage3_width,
                *total_expanded,
                stage1_meets_target,
                stage1_clean,
                stage1_eff_loss,
                stage1_paid,
                stage1_out.termination,
                stage1_early_exit,
                !stage1_meets_target
                    && !(stage1_clean && stage1_eff_loss <= 0 && stage1_paid == 0)
                    && stage1_early_exit,
            );
        }
        let mut ran_stage3 = false;
        let has_time_left = profile.soft_time_budget_ms == 0
            || (started.elapsed().as_millis() as u64) < profile.soft_time_budget_ms;
        if !stage1_early_exit
            && !cancel.load(Ordering::Relaxed)
            && has_time_left
            && *total_expanded < stage2_ceiling
        {
            // Stage 2: W=240 / 320k cumulative SetupAndSurvival, rolloutHorizon=6
            run_adaptive_stage(
                root,
                content,
                policy,
                profile,
                &root_baseline_info,
                cert,
                incumbent_table,
                &mut shared_incumbent,
                pool,
                cancel,
                abort,
                progress_cb,
                &started,
                stage2_width,
                stage2_ceiling,
                ADAPTIVE_BASE_MAX_WIDTH,
                EvalMode::SetupAndSurvival,
                6,
                1,
                total_expanded,
                total_transitions,
                total_choice_replays,
                total_tt_pruned,
                total_incumbent_pruned,
                total_por_pruned,
                &mut baseline_zero_potion,
                &mut selected_best,
                resources,
            )?;

            let stage2_out = selected_best.as_ref().expect("Stage 2 produced no output");
            let stage2_clean = stage2_out.won
                && stage2_out.survives
                && stage2_out.death_save_use_count == 0
                && (!check_theft
                    || (stage2_out.outstanding_stolen == 0 && !stage2_out.forfeits_gold));
            let stage2_eff_loss = stage2_out.strategic_hp_deficit.max(0);
            let stage2_paid = stage2_out.optional_paid_potion_count;
            let stage2_meets_target =
                has_reached_acceptable_battle_hp_loss(&root_baseline_info, policy, stage2_out)
                    && (!smart_mode
                        || !PotionUsePolicy::can_any_paid_potion_improve_on(
                            stage2_out.won,
                            stage2_out.survives,
                            stage2_out.death_save_use_count,
                            stage2_out.player_hp,
                            stage2_out.end_player_max_hp,
                            stage2_out.used_potion_slot_mask,
                            stage2_out.outstanding_stolen,
                            stage2_out.forfeits_gold,
                            check_theft,
                            &root_baseline_info,
                        ));
            let root_hp = root_baseline_info.initial_player_hp.max(1);
            let has_time_for_3 = profile.soft_time_budget_ms == 0
                || (started.elapsed().as_millis() as u64) < profile.soft_time_budget_ms;
            let need_stage3 = !stage2_meets_target
                && !cancel.load(Ordering::Relaxed)
                && has_time_for_3
                && *total_expanded < stage3_ceiling
                && (!stage2_out.won
                    || !stage2_clean
                    || stage2_eff_loss >= 18
                    || stage2_eff_loss * 4 >= root_hp
                    || (is_elite_or_boss && (stage2_eff_loss >= 12 || stage2_paid >= 2)));

            if adaptive_trace_enabled() {
                eprintln!(
                    "[adaptive] {{\"ev\":\"stage2\",\"total\":{},\"won\":{},\"clean\":{},\"effLoss\":{},\"paid\":{},\"meetsTarget\":{},\"needStage3\":{},\"stage3BlockedByNonDefault\":{}}}",
                    *total_expanded,
                    stage2_out.won,
                    stage2_clean,
                    stage2_eff_loss,
                    stage2_paid,
                    stage2_meets_target,
                    need_stage3,
                    // 第 3 级不再受「是否默认档」开关限制，这一项恒为 false（保留字段便于对比旧日志）。
                    false,
                );
            }
            if need_stage3 {
                let stage3_mode = if !stage2_out.won {
                    EvalMode::Offense
                } else {
                    EvalMode::Balanced
                };
                run_adaptive_stage(
                    root,
                    content,
                    policy,
                    profile,
                    &root_baseline_info,
                    cert,
                    incumbent_table,
                    &mut shared_incumbent,
                    pool,
                    cancel,
                    abort,
                    progress_cb,
                    &started,
                    stage3_width,
                    stage3_ceiling,
                    ADAPTIVE_BASE_MAX_WIDTH,
                    stage3_mode,
                    6,
                    1,
                    total_expanded,
                    total_transitions,
                    total_choice_replays,
                    total_tt_pruned,
                    total_incumbent_pruned,
                    total_por_pruned,
                    &mut baseline_zero_potion,
                    &mut selected_best,
                    resources,
                )?;

                ran_stage3 = true;
            }
        }

        // 追加级（只在节点上限大于 15 万时存在）。默认口径：第 3 级跑过、且仍满足「还需要加宽」
        // （adaptive_needs_widening，沿用第 3 级阈值）才继续；策略键 adaptiveExtraTiersUntilTarget 开时，
        // 不论前三级停在哪，只要预算有剩、当前最好还没达标（adaptive_meets_target）就继续加宽。
        if ran_stage3 || policy.adaptive_extra_tiers_until_target {
            // 第 4 级起：预算有剩、仍满足「还需要加宽」时追加更宽的级（见 adaptive_extra_tiers）。
            // 与前面各级共用现任解，selected_best 只在更好时替换。
            for (tier_idx, &AdaptiveTier { width: tier_width, ceiling: tier_ceiling }) in
                tier_plan[3..].iter().enumerate()
            {
                let cur = selected_best.as_ref().expect("adaptive stages produced no output");
                let has_time = profile.soft_time_budget_ms == 0
                    || (started.elapsed().as_millis() as u64) < profile.soft_time_budget_ms;
                let meets_target =
                    adaptive_meets_target(cur, &root_baseline_info, policy, smart_mode, check_theft);
                let want = if policy.adaptive_extra_tiers_until_target {
                    !meets_target
                } else {
                    adaptive_needs_widening(
                        cur,
                        &root_baseline_info,
                        policy,
                        smart_mode,
                        check_theft,
                        is_elite_or_boss,
                    )
                };
                let need = want
                    && !cancel.load(Ordering::Relaxed)
                    && has_time
                    && *total_expanded < tier_ceiling;
                if adaptive_trace_enabled() {
                    eprintln!(
                        "[adaptive] {{\"ev\":\"tier\",\"k\":{},\"width\":{},\"ceil\":{},\"total\":{},\"won\":{},\"effLoss\":{},\"meetsTarget\":{},\"run\":{}}}",
                        tier_idx + 4,
                        tier_width,
                        tier_ceiling,
                        *total_expanded,
                        cur.won,
                        cur.strategic_hp_deficit.max(0),
                        meets_target,
                        need,
                    );
                }
                if !need {
                    // 新口径下，只是这一级的累计上限已被前面用掉时跳到下一级（上限更大）。
                    if policy.adaptive_extra_tiers_until_target
                        && want
                        && has_time
                        && !cancel.load(Ordering::Relaxed)
                    {
                        continue;
                    }
                    break;
                }
                let tier_mode = if cur.won {
                    EvalMode::Balanced
                } else {
                    EvalMode::Offense
                };
                run_adaptive_stage(
                    root,
                    content,
                    policy,
                    profile,
                    &root_baseline_info,
                    cert,
                    incumbent_table,
                    &mut shared_incumbent,
                    pool,
                    cancel,
                    abort,
                    progress_cb,
                    &started,
                    tier_width,
                    tier_ceiling,
                    ADAPTIVE_EXTRA_MAX_WIDTH,
                    tier_mode,
                    6,
                    1,
                    total_expanded,
                    total_transitions,
                    total_choice_replays,
                    total_tt_pruned,
                    total_incumbent_pruned,
                    total_por_pruned,
                    &mut baseline_zero_potion,
                    &mut selected_best,
                    resources,
                )?;
            }
        }

        if adaptive_trace_enabled() {
            if let Some(b) = selected_best.as_ref() {
                eprintln!(
                    "[adaptive] {{\"ev\":\"final\",\"total\":{},\"won\":{},\"hp\":{},\"effLoss\":{},\"paid\":{},\"meetsTarget\":{},\"rootHp\":{},\"rootMaxHp\":{},\"hpLost\":{},\"healImpossible\":{},\"planCeil\":{}}}",
                    *total_expanded,
                    b.won,
                    b.player_hp,
                    b.strategic_hp_deficit.max(0),
                    b.optional_paid_potion_count,
                    adaptive_meets_target(b, &root_baseline_info, policy, smart_mode, check_theft),
                    root_baseline_info.initial_player_hp,
                    root_baseline_info.initial_player_max_hp,
                    (b.hp_lost - root_baseline_info.initial_cumulative_hp_lost).max(0),
                    root_baseline_info.in_combat_heal_impossible,
                    tier_plan.last().map_or(0, |t| t.ceiling),
                );
            }
        }
        return Ok(selected_best.expect("adaptive stages produced no output"));
    }

    let started = Instant::now();
    let has_power = PowerCardValuationRegistry::has_reachable_power(root);
    let specs = BeamWidthPortfolio::production_members(
        profile.beam_width,
        policy.beam_width_portfolio_widths.as_deref(),
        policy.beam_width_portfolio_plain_baseline_member,
        has_power,
        policy.offensive_refinement_portfolio,
        policy.bounded_offensive_refinement_portfolio,
    );
    let baseline_info: parking_lot::Mutex<Option<BeamWidthPortfolioBaseline>> =
        parking_lot::Mutex::new(None);
    let best_incumbent_target_hit: parking_lot::Mutex<bool> = parking_lot::Mutex::new(false);
    let pass_error: parking_lot::Mutex<Option<KernelError>> = parking_lot::Mutex::new(None);

    let record_member_res = |beam_width: usize,
                             m_start: Instant,
                             res: Result<BeamRunOutput, KernelError>| {
        match res {
            Ok(out) => {
                {
                    let mut bi = baseline_info.lock();
                    if bi.is_none() {
                        *bi = Some(BeamWidthPortfolioBaseline {
                            frontier_exhausted: out.termination == "None"
                                || out.termination == "HpTarget",
                            // out.hp_lost 是整场累计；「零战损」看的是从根起没掉血
                            proven_zero_damage: out.won
                                && out.hp_lost <= out.root_baseline.initial_cumulative_hp_lost
                                && out.potion_count == 0
                                && cert.healing_certified,
                            elapsed_ms: m_start.elapsed().as_millis() as u64,
                            expanded_nodes: out.expanded_nodes,
                            beam_width,
                        });
                    }
                }
                if can_finish_target_portfolio(&out.root_baseline, policy, profile, &out, cert) {
                    *best_incumbent_target_hit.lock() = true;
                }
                let expanded = out.expanded_nodes;
                let trans = out.transition_count;
                let term = out.termination;
                let won = out.won;
                let hp_lost = out.hp_lost;
                let potions = out.potion_count;
                BeamWidthPortfolioRun {
                    result: Some(out),
                    expanded_nodes: expanded,
                    transition_count: trans,
                    termination: term,
                    terminal: won,
                    won,
                    battle_hp_lost: Some(hp_lost),
                    potion_count: potions,
                    stop_portfolio: cancel.load(Ordering::Relaxed) || abort.is_tripped(),
                    memory_truncated: false,
                }
            }
            Err(e) => {
                let mut pe = pass_error.lock();
                if pe.is_none() {
                    *pe = Some(e);
                }
                BeamWidthPortfolioRun {
                    result: None,
                    expanded_nodes: 0,
                    transition_count: 0,
                    termination: "Error",
                    terminal: false,
                    won: false,
                    battle_hp_lost: None,
                    potion_count: 0,
                    stop_portfolio: true,
                    memory_truncated: false,
                }
            }
        }
    };

    let reject_fn = |spec: &crate::portfolio::BeamWidthPortfolioMemberSpec| {
        let bl = *baseline_info.lock();
        let Some(bl) = bl else {
            return None;
        };
        if *best_incumbent_target_hit.lock() {
            return Some("AcceptableBattleHpLoss");
        }
        if spec.aggressive_power_commitment {
            return PowerCommitmentPortfolioGate::reject(has_power);
        }
        let remaining_ms = profile
            .soft_time_budget_ms
            .saturating_sub(started.elapsed().as_millis() as u64);
        if profile.soft_time_budget_ms == 0 {
            return None;
        }
        BeamWidthPortfolioGate::reject_refinement(
            &bl,
            spec.beam_width,
            profile.max_expanded_nodes.saturating_sub(bl.expanded_nodes),
            remaining_ms,
            profile.soft_time_budget_ms,
        )
    };

    let compare_fn = |cand: &Option<BeamRunOutput>, cur: &Option<BeamRunOutput>| match (cand, cur) {
        (Some(a), Some(b)) => is_better_run_output(a, b),
        (Some(_), None) => true,
        _ => false,
    };

    let outcome = if policy.portfolio_scheduling_mode == PortfolioSchedulingMode::Parallel
        && policy.max_degree_of_parallelism > 1
    {
        BeamWidthPortfolio::run_with_mode(
            &specs,
            profile.max_expanded_nodes,
            profile,
            policy.portfolio_scheduling_mode,
            policy.max_degree_of_parallelism,
            |member_profile| {
                let m_start = Instant::now();
                let mut member_incumbent = FrozenIncumbentBound::default();
                let res = run_beam_pass(
                    root,
                    content,
                    policy,
                    member_profile,
                    cert,
                    incumbent_table,
                    &mut member_incumbent,
                    pool,
                    cancel,
                    abort,
                    None,
                    PassSearchOptions::default(),
                    None,
                );
                record_member_res(member_profile.beam_width, m_start, res)
            },
            compare_fn,
            reject_fn,
        )
    } else {
        BeamWidthPortfolio::run(
            &specs,
            profile.max_expanded_nodes,
            profile,
            |member_profile| {
                let m_start = Instant::now();
                let mut member_incumbent = FrozenIncumbentBound::default();
                let res = run_beam_pass_with_resources(
                    root,
                    content,
                    policy,
                    member_profile,
                    cert,
                    incumbent_table,
                    &mut member_incumbent,
                    pool,
                    cancel,
                    abort,
                    progress_cb,
                    PassSearchOptions::default(),
                    None,
                    resources,
                );
                record_member_res(member_profile.beam_width, m_start, res)
            },
            compare_fn,
            reject_fn,
        )
    };

    if let Some(err) = pass_error.into_inner().or_else(|| abort.clone_error()) {
        return Err(err);
    }
    let out = outcome.selected.expect("portfolio produced no output");
    *total_expanded += outcome.total_expanded_nodes;
    *total_transitions += outcome.total_transition_count;
    *total_choice_replays += out.choice_replay_attempts;
    *total_tt_pruned += out.tt_pruned;
    *total_incumbent_pruned += out.incumbent_pruned;
    *total_por_pruned += out.por_pruned;
    Ok(out)
}

/// 求解前对根做的准备（压缩回合历史、记下根上的随机数 / 遗物 / 牌的基线等）；不需要时返回 `None`。
/// 搜索里所有节点都从准备后的根出发，所以诊断工具算参照路线的状态哈希也要从同一个根出发。
pub fn prepare_root_for_search(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
) -> Option<BattleState> {
    let need_card_floors =
        root.static_ctx.root_card_floors.is_empty() && !root.cards.is_empty();
    let need_clutter_indices = !root.static_ctx.has_root_clutter_indices
        && !root.cards.is_empty()
        && root.cards.len() <= u16::MAX as usize;
    let need_initial_cards = root.static_ctx.root_combat_delta_len == 0
        && !root.cards.is_empty()
        && root.cards.len() <= 512
        && root.cards_are_contiguous();
    let need_card_hook_mask = (root.static_ctx.root_combat_delta_len > 0 || need_initial_cards)
        && !root.static_ctx.has_root_card_hook_mask
        && content.hook_mask_tables().is_some();
    let need_handle_layout = (!root.handle_layout.cards && root.cards_are_contiguous())
        || (!root.handle_layout.creatures && root.creatures_are_contiguous());
    let need_extra_clutter_clear = root.extra_clutter_hint.0
        && !root.cards.is_empty()
        && root.cards.len() <= u16::MAX as usize
        && (!root.static_ctx.has_root_clutter_indices
            || root.cards.len() == root.static_ctx.root_initial_cards_len);
    let need_turn_cache = !root.semantic_history.turn_cache.valid;
    let need_eot_clear = root.eot_card_cleanup_dirty.0
        && !root.cards.iter().any(|c| {
            BattleState::card_has_eot_cleanup_state(c, &root.card_extensions)
        });
    if !root.static_ctx.compact_turn_history
        || !root.static_ctx.has_root_rngs
        || !root.static_ctx.has_root_relics
        || need_card_floors
        || need_clutter_indices
        || need_initial_cards
        || need_card_hook_mask
        || need_handle_layout
        || need_extra_clutter_clear
        || need_turn_cache
        || need_eot_clear
    {
        let mut compacted_root = root.clone();
        if need_eot_clear {
            compacted_root.eot_card_cleanup_dirty =
                sts2_kernel::state::EotCleanupDirtyFlag(false);
        }
        let mut ctx = (*root.static_ctx).clone();
        ctx.compact_turn_history = true;
        if !ctx.has_root_rngs {
            ctx.set_root_rngs(root.run_rngs.streams, root.player_rngs.streams);
        }
        if !ctx.has_root_relics {
            ctx.set_root_relics(&root.player.relics);
            compacted_root.relic_dirty_mask = RelicDirtyMask(0);
        }
        if ctx.root_card_floors.is_empty() && !root.cards.is_empty() {
            ctx.set_root_card_floors(&root.cards);
        }
        if !ctx.has_root_clutter_indices
            && !root.cards.is_empty()
            && root.cards.len() <= u16::MAX as usize
        {
            if let Some(tables) = content.hook_mask_tables() {
                ctx.set_root_clutter_indices(&root.cards, |id| {
                    tables.card_is_status_or_curse(id)
                });
            } else {
                ctx.set_root_clutter_indices(&root.cards, |id| {
                    content.card_meta(id).is_ok_and(|m| {
                        matches!(m.card_type, sts2_types::CardType::Status | sts2_types::CardType::Curse)
                    })
                });
            }
        }
        if ctx.has_root_clutter_indices
            && compacted_root.cards.len() == ctx.root_initial_cards_len
        {
            compacted_root.extra_clutter_hint = sts2_kernel::state::ExtraClutterHintFlag(false);
        }
        ctx.root_deck_contiguous = ctx
            .root_deck_cards
            .iter()
            .enumerate()
            .all(|(i, c)| c.handle.0 == (i + 1) as u32);
        if ctx.root_combat_delta_len == 0 && !root.cards.is_empty() && root.cards.len() <= 512 {
            ctx.set_root_initial_cards(&root.cards, &root.player);
            if ctx.root_combat_delta_len > 0 {
                compacted_root.card_meta_dirty = sts2_kernel::state::CardMetaDirtyMask::CLEAN;
            }
        }
        if ctx.root_combat_delta_len > 0 && !ctx.has_root_card_hook_mask {
            if let Some(tables) = content.hook_mask_tables() {
                ctx.set_root_card_hook_mask(|c| {
                    !c.removed_from_state
                        && (tables.card_has_hook(c.id)
                            || c.ext_index.is_some()
                            || (!tables.afflictions_self_card_entered_only
                                && c.affliction.is_some()))
                });
            }
        }
        if !compacted_root.semantic_history.turn_cache.valid {
            let tk = compacted_root.current_turn_key();
            compacted_root.semantic_history.refresh_turn_cache(&tk);
        }
        compacted_root.recompute_handle_layout();
        compacted_root.static_ctx = Arc::new(ctx);
        Some(compacted_root)
    } else {
        None
    }
}

/// 败局救援（只在 `policy.defeat_rescue` 开、自适应分级的结果一条胜路都没有时调用）。
///
/// 按与自适应分级相同的级序（束宽 W / 2.5W / max(320, 2.5W)，评估 Balanced / SetupAndSurvival / Offense，
/// 推演 4 / 6 / 6 回合）重搜，每一级在找到第一条胜路之前把回合内束放宽到
/// [`DEFEAT_RESCUE_MID_TURN_WIDTH_MULT`] 倍；回合边界的宽度不变。节点额度另计：从救援开始时的累计数起，
/// 三级分别到 +N、+N×32/15、+N×10/3（N = 本次的节点上限，默认档即 15 万 / 32 万 / 50 万）。
/// 找到胜路的那一级之后不再往下跑；结果只在 `is_better_run_output` 时替换原结果。
#[allow(clippy::too_many_arguments)]
fn run_defeat_rescue(
    root: &BattleState,
    content: &(dyn ContentDispatcher + Sync),
    policy: &SearchPolicy,
    profile: &SolverSearchProfile,
    cert: &ClosureCertificate,
    incumbent_table: &PrimaryIncumbentTable,
    pool: Option<&rayon::ThreadPool>,
    cancel: &AtomicBool,
    abort: &SearchAbortSlot,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    started: &Instant,
    selected: BeamRunOutput,
    total_expanded: &mut usize,
    total_transitions: &mut u64,
    total_choice_replays: &mut u64,
    total_tt_pruned: &mut u64,
    total_incumbent_pruned: &mut u64,
    total_por_pruned: &mut u64,
    resources: &mut PassResources,
) -> Result<BeamRunOutput, KernelError> {
    let root_baseline_info = RootEvalBaseline::from_state_with_policy(root, content, policy);
    let base_nodes = profile.max_expanded_nodes.max(1);
    let start_nodes = *total_expanded;
    let w1 = profile.beam_width.clamp(4, 512);
    let w2 = (w1 * 5 / 2).clamp(w1, 512);
    let w3 = w2.max(320).min(512);
    let levels = [
        (w1, base_nodes, EvalMode::Balanced, 4usize),
        (w2, base_nodes * 32 / 15, EvalMode::SetupAndSurvival, 6),
        (w3, base_nodes * 10 / 3, EvalMode::Offense, 6),
    ];
    let mut shared_incumbent = FrozenIncumbentBound::default();
    let mut baseline_zero_potion: Option<BeamRunOutput> = None;
    let mut best = Some(selected);
    for (width, nodes, mode, horizon) in levels {
        if best.as_ref().is_some_and(|b| b.won) || cancel.load(Ordering::Relaxed) {
            break;
        }
        run_adaptive_stage(
            root,
            content,
            policy,
            profile,
            &root_baseline_info,
            cert,
            incumbent_table,
            &mut shared_incumbent,
            pool,
            cancel,
            abort,
            progress_cb,
            started,
            width,
            start_nodes.saturating_add(nodes),
            ADAPTIVE_BASE_MAX_WIDTH,
            mode,
            horizon,
            DEFEAT_RESCUE_MID_TURN_WIDTH_MULT,
            total_expanded,
            total_transitions,
            total_choice_replays,
            total_tt_pruned,
            total_incumbent_pruned,
            total_por_pruned,
            &mut baseline_zero_potion,
            &mut best,
            resources,
        )?;
    }
    Ok(best.expect("rescue keeps the original result"))
}

pub struct CombatSearchCoordinator;

impl CombatSearchCoordinator {
    pub fn solve(
        root: &BattleState,
        policy: &SearchPolicy,
        content: &(dyn ContentDispatcher + Sync),
        cancel: &AtomicBool,
        progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    ) -> Result<InCombatSolveResponse, KernelError> {
        let compacted_root = prepare_root_for_search(root, content);
        let root = compacted_root.as_ref().unwrap_or(root);
        let started = Instant::now();
        let cert = ClosureCertificate::certify(root, content);
        let incumbent_table = PrimaryIncumbentTable::new();

        let dop = policy
            .max_degree_of_parallelism
            .clamp(1, crate::eval::weights::MAXIMUM_SEARCH_MAX_DEGREE_OF_PARALLELISM);
        let scoped_resources = active_solver_resources();
        let pool_ref = match scoped_resources.as_deref() {
            Some(r) => r.search_pool(dop),
            None => shared_search_pool(dop),
        };
        let worker_count = if dop > 1 && pool_ref.is_some() {
            dop
        } else {
            1
        };
        let mut resources = PassResources::acquire(
            &root.static_ctx,
            worker_count,
            policy.transposition_entry_limit,
        );

        let base_profile = SolverSearchProfile {
            beam_width: policy.beam_width.max(1),
            potion_free_beam_width: policy.potion_free_beam_width,
            potion_beam_width: policy.potion_beam_width,
            max_expanded_nodes: policy.max_nodes.max(1),
            max_card_branches_per_node: policy.max_card_branches_per_node.max(1),
            max_pile_choice_branches_per_action: policy.max_pile_choice_branches_per_action.max(1),
            max_hand_choice_branches_per_action: policy.max_hand_choice_branches_per_action.max(1),
            soft_time_budget_ms: policy.time_budget_ms,
            reallocated_refinement_portfolio: policy.reallocated_refinement_portfolio,
            stop_portfolio_at_hp_target: policy.stop_portfolio_at_hp_target,
            ..Default::default()
        };

        let mut total_expanded = 0usize;
        let mut total_transitions = 0u64;
        let mut total_choice_replays = 0u64;
        let mut total_tt_pruned = 0u64;
        let mut total_incumbent_pruned = 0u64;
        let mut total_por_pruned = 0u64;

        let act_ending_boss = root.static_ctx.room_type == RoomType::Boss;
        let abort = SearchAbortSlot::new();

        let mut selected = if policy.use_novelty_search && !policy.adaptive_novelty_refinement {
            if let Some(exp_profile) = policy
                .novelty_budget
                .exploration(&base_profile, act_ending_boss)
            {
                let exp_out = run_novelty_pass(
                    root,
                    content,
                    policy,
                    &exp_profile,
                    &cert,
                    &incumbent_table,
                    cancel,
                    &abort,
                    &policy.novelty_options,
                )?;
                total_expanded += exp_out.expanded_nodes;
                total_transitions += exp_out.transition_count;
                total_choice_replays += exp_out.choice_replay_attempts;
                total_tt_pruned += exp_out.tt_pruned;
                total_incumbent_pruned += exp_out.incumbent_pruned;
                total_por_pruned += exp_out.por_pruned;

                let settled = exp_out.root_baseline.all_forced_potion_mask == 0
                    && has_reached_acceptable_battle_hp_loss(
                        &exp_out.root_baseline,
                        policy,
                        &exp_out,
                    );
                let elapsed_ms = started.elapsed().as_millis() as u64;
                let remaining = NoveltyPortfolioBudget::remaining(
                    &base_profile,
                    elapsed_ms,
                    exp_out.expanded_nodes,
                );
                if settled || remaining.is_none() || cancel.load(Ordering::Relaxed) {
                    exp_out
                } else {
                    let beam_out = solve_beam_or_portfolio(
                        root,
                        content,
                        policy,
                        &remaining.unwrap(),
                        &cert,
                        &incumbent_table,
                        pool_ref,
                        cancel,
                        &abort,
                        progress_cb,
                        &mut total_expanded,
                        &mut total_transitions,
                        &mut total_choice_replays,
                        &mut total_tt_pruned,
                        &mut total_incumbent_pruned,
                        &mut total_por_pruned,
                        &mut resources,
                    )?;
                    if is_better_run_output(&exp_out, &beam_out) {
                        exp_out
                    } else {
                        beam_out
                    }
                }
            } else {
                solve_beam_or_portfolio(
                    root,
                    content,
                    policy,
                    &base_profile,
                    &cert,
                    &incumbent_table,
                    pool_ref,
                    cancel,
                    &abort,
                    progress_cb,
                    &mut total_expanded,
                    &mut total_transitions,
                    &mut total_choice_replays,
                    &mut total_tt_pruned,
                    &mut total_incumbent_pruned,
                    &mut total_por_pruned,
                    &mut resources,
                )?
            }
        } else if policy.adaptive_novelty_refinement {
            let b_start = Instant::now();
            let baseline = solve_beam_or_portfolio(
                root,
                content,
                policy,
                &base_profile,
                &cert,
                &incumbent_table,
                pool_ref,
                cancel,
                &abort,
                progress_cb,
                &mut total_expanded,
                &mut total_transitions,
                &mut total_choice_replays,
                &mut total_tt_pruned,
                &mut total_incumbent_pruned,
                &mut total_por_pruned,
                &mut resources,
            )?;
            let baseline_ms = b_start.elapsed().as_millis() as u64;
            let elapsed_ms = started.elapsed().as_millis() as u64;
            if cancel.load(Ordering::Relaxed)
                || can_finish_target_portfolio(
                    &baseline.root_baseline,
                    policy,
                    &base_profile,
                    &baseline,
                    &cert,
                )
            {
                baseline
            } else if let Some(ref_profile) = policy.novelty_budget.refinement_after_baseline(
                &base_profile,
                baseline_ms,
                baseline.expanded_nodes,
                elapsed_ms,
                act_ending_boss,
            ) {
                let nov_out = run_novelty_pass(
                    root,
                    content,
                    policy,
                    &ref_profile,
                    &cert,
                    &incumbent_table,
                    cancel,
                    &abort,
                    &policy.novelty_options,
                )?;
                total_expanded += nov_out.expanded_nodes;
                total_transitions += nov_out.transition_count;
                total_choice_replays += nov_out.choice_replay_attempts;
                total_tt_pruned += nov_out.tt_pruned;
                total_incumbent_pruned += nov_out.incumbent_pruned;
                total_por_pruned += nov_out.por_pruned;
                if is_better_run_output(&nov_out, &baseline) {
                    nov_out
                } else {
                    baseline
                }
            } else {
                baseline
            }
        } else {
            solve_beam_or_portfolio(
                root,
                content,
                policy,
                &base_profile,
                &cert,
                &incumbent_table,
                pool_ref,
                cancel,
                &abort,
                progress_cb,
                &mut total_expanded,
                &mut total_transitions,
                &mut total_choice_replays,
                &mut total_tt_pruned,
                &mut total_incumbent_pruned,
                &mut total_por_pruned,
                &mut resources,
            )?
        };

        // 败局救援：自适应分级一条胜路都没找到时，回合内束放宽后再搜一遍（打赢了的根不进这里）
        let mut selected = if policy.defeat_rescue
            && policy.use_beam_width_portfolio
            && !selected.won
            && !cancel.load(Ordering::Relaxed)
            && (base_profile.soft_time_budget_ms == 0
                || (started.elapsed().as_millis() as u64) < base_profile.soft_time_budget_ms)
        {
            run_defeat_rescue(
                root,
                content,
                policy,
                &base_profile,
                &cert,
                &incumbent_table,
                pool_ref,
                cancel,
                &abort,
                progress_cb,
                &started,
                selected,
                &mut total_expanded,
                &mut total_transitions,
                &mut total_choice_replays,
                &mut total_tt_pruned,
                &mut total_incumbent_pruned,
                &mut total_por_pruned,
                &mut resources,
            )?
        } else {
            selected
        };

        // Optional Early-Turn Frontier Exploration
        let etc_budget_ms = if policy.early_turn_exploration_budget_ms > 0 {
            policy.early_turn_exploration_budget_ms
        } else {
            policy.time_budget_ms
        };
        let etc_remaining_ms = || {
            etc_budget_ms.saturating_sub(started.elapsed().as_millis() as u64)
        };
        if policy.early_turn_exploration_depth > 0
            && !cancel.load(Ordering::Relaxed)
            && !has_reached_acceptable_battle_hp_loss(&selected.root_baseline, policy, &selected)
            && etc_remaining_ms() > 0
        {
            let mut scout_profile = base_profile.clone();
            scout_profile.beam_width = (base_profile.beam_width * 4).clamp(64, 384);
            scout_profile.max_expanded_nodes = base_profile.max_expanded_nodes.min(150_000);
            scout_profile.soft_time_budget_ms = etc_remaining_ms().max(1);
            let mut etc_incumbent = FrozenIncumbentBound::default();
            match run_beam_pass_with_resources(
                root,
                content,
                policy,
                &scout_profile,
                &cert,
                &incumbent_table,
                &mut etc_incumbent,
                pool_ref,
                cancel,
                &abort,
                None,
                PassSearchOptions {
                    early_turn_scout_depth: policy.early_turn_exploration_depth,
                    ..Default::default()
                },
                None,
                &mut resources,
            ) {
                Ok(scout) => {
                    total_expanded += scout.expanded_nodes;
                    total_transitions += scout.transition_count;
                    total_choice_replays += scout.choice_replay_attempts;
                    if is_better_run_output(&scout, &selected) {
                        selected = scout;
                    } else {
                        let ordered = interleave_potion_frontiers(scout.early_turn_frontiers);
                        let mut cont_budget = EARLY_TURN_EXPLORATION_NODE_BUDGET;
                        for (rank, cand) in ordered
                            .into_iter()
                            .take(EARLY_TURN_EXPLORATION_MAX_RANK_LIMIT)
                            .enumerate()
                        {
                            if rank >= EARLY_TURN_EXPLORATION_INITIAL_RANK_LIMIT && !selected.won {
                                break;
                            }
                            let rem_ms = etc_remaining_ms();
                            if cont_budget < 100 || rem_ms == 0 || cancel.load(Ordering::Relaxed) {
                                break;
                            }
                            let _ = select_early_turn_continuation_incumbent(
                                incumbent_table.try_get(PrimaryIncumbentBucket {
                                    potions: 0,
                                    forfeits_gold: false,
                                }),
                                false,
                                selected.potion_count > 0,
                                cand.actions
                                    .iter()
                                    .any(|a| matches!(a, PlannedAction::UsePotion { .. })),
                            );
                            let mut cont_profile = base_profile.clone();
                            cont_profile.max_expanded_nodes =
                                cont_budget.min(base_profile.max_expanded_nodes);
                            cont_profile.soft_time_budget_ms = rem_ms;
                            match run_beam_pass_with_resources(
                                root,
                                content,
                                policy,
                                &cont_profile,
                                &cert,
                                &incumbent_table,
                                &mut etc_incumbent,
                                pool_ref,
                                cancel,
                                &abort,
                                None,
                                PassSearchOptions::default(),
                                Some(&cand.actions),
                                &mut resources,
                            ) {
                                Ok(cont) => {
                                    cont_budget = cont_budget.saturating_sub(cont.expanded_nodes);
                                    total_expanded += cont.expanded_nodes;
                                    total_transitions += cont.transition_count;
                                    total_choice_replays += cont.choice_replay_attempts;
                                    if is_better_run_output(&cont, &selected) {
                                        selected = cont;
                                    }
                                }
                                Err(err)
                                    if abort.is_tripped()
                                        || should_abort_search_on_kernel_error(&err) =>
                                {
                                    return Err(err);
                                }
                                Err(_) => {}
                            }
                        }
                    }
                }
                Err(err) if abort.is_tripped() || should_abort_search_on_kernel_error(&err) => {
                    return Err(err);
                }
                Err(_) => {}
            }
        }

        // Optional Boss-Tempo Discrepancy Search on Boss Encounters
        if policy.use_boss_tempo_search
            && root.static_ctx.room_type == RoomType::Boss
            && !cancel.load(Ordering::Relaxed)
            && !can_finish_target_portfolio(
                &selected.root_baseline,
                policy,
                &base_profile,
                &selected,
                &cert,
            )
        {
            let tempo_budget = BossTempoSearchOptions::additional_budget(
                &base_profile,
                policy.time_budget_ms.max(1000),
            );
            let mut tempo_incumbent = FrozenIncumbentBound::default();
            match run_beam_pass_with_resources(
                root,
                content,
                policy,
                &tempo_budget,
                &cert,
                &incumbent_table,
                &mut tempo_incumbent,
                pool_ref,
                cancel,
                &abort,
                None,
                PassSearchOptions {
                    boss_tempo_scout_turns: policy.boss_tempo_options.scout_turns.max(1),
                    ..Default::default()
                },
                None,
                &mut resources,
            ) {
                Ok(scout) => {
                    total_expanded += scout.expanded_nodes;
                    total_transitions += scout.transition_count;
                    total_choice_replays += scout.choice_replay_attempts;
                    let prefixes = scout.boss_tempo_prefixes.clone();
                    if is_better_run_output(&scout, &selected) {
                        selected = scout;
                    }
                    for prefix in prefixes.into_iter().take(2) {
                        if cancel.load(Ordering::Relaxed) {
                            break;
                        }
                        match run_beam_pass_with_resources(
                            root,
                            content,
                            policy,
                            &tempo_budget,
                            &cert,
                            &incumbent_table,
                            &mut tempo_incumbent,
                            pool_ref,
                            cancel,
                            &abort,
                            None,
                            PassSearchOptions::default(),
                            Some(&prefix.actions),
                            &mut resources,
                        ) {
                            Ok(cont) => {
                                total_expanded += cont.expanded_nodes;
                                total_transitions += cont.transition_count;
                                total_choice_replays += cont.choice_replay_attempts;
                                if is_better_run_output(&cont, &selected) {
                                    selected = cont;
                                }
                            }
                            Err(err)
                                if abort.is_tripped()
                                    || should_abort_search_on_kernel_error(&err) =>
                            {
                                return Err(err);
                            }
                            Err(_) => {}
                        }
                    }
                }
                Err(err) if abort.is_tripped() || should_abort_search_on_kernel_error(&err) => {
                    return Err(err);
                }
                Err(_) => {}
            }
            match run_boss_tempo_depth_first(
                root,
                content,
                policy,
                &tempo_budget,
                &cert,
                &incumbent_table,
                cancel,
                &abort,
                &policy.boss_tempo_options,
            ) {
                Ok(tempo_out) => {
                    total_expanded += tempo_out.expanded_nodes;
                    total_transitions += tempo_out.transition_count;
                    total_choice_replays += tempo_out.choice_replay_attempts;
                    if is_better_run_output(&tempo_out, &selected) {
                        selected = tempo_out;
                    }
                }
                Err(err) if abort.is_tripped() || should_abort_search_on_kernel_error(&err) => {
                    return Err(err);
                }
                Err(_) => {}
            }
        }

        if let Some(err) = abort.clone_error() {
            return Err(err);
        }

        let is_cancelled = cancel.load(Ordering::Relaxed) || selected.termination == "Cancelled";
        if !is_cancelled
            && selected.root_baseline.has_active_hard_potion_constraint()
            && (selected.best_node.is_none() || !satisfies_run_output_hard_constraints(&selected))
        {
            return Err(KernelError::potion_policy_unsatisfied(
                if selected.root_baseline.all_forced_potion_mask != 0 {
                    "no explored route satisfied all forced potion directives".to_owned()
                } else {
                    format!(
                        "no explored route satisfied minimum required potion uses ({})",
                        selected.root_baseline.minimum_required_potion_uses
                    )
                },
            ));
        }

        let packed_state_bytes_total = selected.packed_state_bytes_total;
        let nodes_in_arena = selected.nodes_in_arena as u64;
        let avg_packed_bytes = if nodes_in_arena > 0 {
            packed_state_bytes_total / nodes_in_arena
        } else {
            0
        };

        let _ = selected.best_node;
        // 内部的 `hp_lost` 是终局节点上的整场累计掉血（含根状态之前已掉的）；对外报告的是
        // 这条路线从根起掉的血，与「从根逐步重走、终局累计减根累计」同一口径。
        let route_hp_lost =
            (selected.hp_lost - selected.root_baseline.initial_cumulative_hp_lost).max(0);

        Ok(InCombatSolveResponse {
            actions: selected.actions,
            score: selected.score,
            nodes_expanded: total_expanded,
            terminal_cards_hint: selected.terminal_cards_hint,
            stats: SearchStatistics {
                won: selected.won,
                strategic_hp_deficit: selected.strategic_hp_deficit,
                hp_lost: route_hp_lost,
                potion_count: selected.potion_count,
                transition_count: total_transitions,
                choice_replay_attempts: total_choice_replays,
                tt_branches_pruned: total_tt_pruned,
                incumbent_branches_pruned: total_incumbent_pruned
                    + incumbent_table.branches_pruned.load(Ordering::Relaxed) as u64,
                por_branches_pruned: total_por_pruned,
                avg_packed_state_bytes: avg_packed_bytes,
                elapsed_ms: started.elapsed().as_millis() as u64,
                closure_healing_certified: cert.healing_certified,
                closure_growth_zero_certified: cert.growth_certified_zero,
                termination: selected.termination.to_owned(),
                solver_objective_centi: i64::from(selected.net_persistent_hp_delta_centi)
                    - i64::from(selected.net_potion_opportunity_cost_centi),
            },
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_resolved(
        hash: u128,
        beam_score: f64,
        board: i32,
        opt_cards: i32,
        energy: i32,
        cum_hp_lost: i32,
        has_lookahead: bool,
        lookahead_victory: bool,
        lookahead_score: f64,
        lookahead_hp_lost: i32,
        lookahead_board_investment: i32,
    ) -> ResolvedChoiceCandidate {
        ResolvedChoiceCandidate {
            choices_offset: 0,
            choices_len: 1,
            action: CompactAction::new(CompactActionKind::EndTurn, 1, PorActionClass::Barrier).0,
            por_key: 0,
            has_extra_end_turn: false,
            state_slab_idx: 0,
            state_off: 0,
            state_len: 0,
            state_hash: StateHash(hash),
            turn: 1,
            turn_completed: false,
            action_count: 1,
            potion_count: 0,
            explicit_potion_count: 0,
            optional_paid_potion_count: 0,
            automatic_potion_count: 0,
            used_potion_slot_mask: 0,
            potion_strategic_cost: 0,
            optional_paid_potion_cost: 0,
            ambergris_count: 0,
            forced_used_mask: 0,
            forced_ambergris_count: 0,
            is_terminal: false,
            base_score: beam_score,
            fast_eval: StoredFastEval {
                energy: energy as i16,
                stars: 1,
                cumulative_hp_lost: cum_hp_lost as i16,
                ..Default::default()
            },
            full_eval: Some(StoredNodeEval {
                beam_rank_score: beam_score,
                board_investment: board,
                optionality_cards: opt_cards,
                ..Default::default()
            }),
            rare_eval: None,
            label: TranspositionLabel::new(0, 0, 0, 0, 0, cum_hp_lost, 1, beam_score),
            of_hash: 0,
            tac_sig: 0,
            terminal_probe_score: 0.0,
            lookahead_score,
            lookahead_hp_lost,
            lookahead_board_investment,
            has_lookahead,
            lookahead_victory,
        }
    }

    #[test]
    fn choice_sort_key_matches_resolved_choice_ordering() {
        let samples = [
            make_resolved(1, 100.0, 5, 2, 2, 4, true, false, 150.0, 4, 6),
            make_resolved(2, 100.0, 8, 1, 1, 6, true, false, 150.0, 4, 6),
            make_resolved(3, 120.0, 3, 4, 3, 2, true, true, 200.0, 1, 4),
            make_resolved(4, 90.0, 9, 5, 0, 1, false, false, 0.0, 1, 9),
            make_resolved(5, 110.0, 8, 3, 2, 4, true, false, 140.0, 3, 7),
        ];
        for criterion in 0..=3 {
            for a in &samples {
                let ka = ChoiceSortKey::from_candidate(a);
                for b in &samples {
                    let kb = ChoiceSortKey::from_candidate(b);
                    assert_eq!(
                        compare_choice_sort_key(&ka, &kb, criterion),
                        compare_resolved_choice(a, b, criterion),
                        "mismatch at criterion={criterion}"
                    );
                }
            }
        }
    }
}
