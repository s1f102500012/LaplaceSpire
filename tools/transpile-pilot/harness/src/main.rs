//! M3 行为对拍：同一张牌，手写实现（内核自带 `Sts2Content`）与生成实现各打一次，比较结果状态。
//!
//! 用法：transpile-pilot-harness [--seeds N] [--card 名字] [--json 输出路径] [--verbose]
//!
//! 每张生成牌 × 升级与否 × N 个随机局面 × 若干选牌方案；每个用例比较三个时刻的导出状态：
//! 打出后、结束回合并进入下一回合后、（若这张牌回到了手里）再打一次之后。

mod dispatch;
mod rt;
mod scenario;

#[allow(dead_code, unused_variables, unused_mut, unused_imports, unreachable_code, unused_parens, clippy::all)]
mod generated {
    include!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../target/transpile-pilot/gen/all_gen.rs"));
}

use serde_json::Value;
use smallvec::SmallVec;
use std::collections::BTreeMap;
use sts2_content::Sts2Content;
use sts2_kernel::content_dispatch::{CardPlayContext, CardPlayOutcome};
use sts2_kernel::{
    BattleState, CardHandle, CombatEngine, ContentDispatcher, KernelError, StepOutcome, export_live_state,
};
use sts2_types::{CardId, TargetType};

/// 包装分发器。`gen_for = Some(id)` 时，只有这一张牌的出牌走生成代码，其余全部委托给 `Sts2Content`。
pub struct Routed {
    pub inner: Sts2Content,
    pub gen_for: Option<CardId>,
    /// 基线：被测牌的出牌什么也不做（只剩引擎的通用流程）。手写结果与基线相同的用例算「效果没发生」。
    pub noop: bool,
    /// 药水对拍：这一种药水的 OnUse 走生成代码（或在 noop 时什么也不做）
    pub gen_potion: Option<sts2_types::PotionId>,
}

impl Routed {
    fn card_id(&self, state: &BattleState, h: CardHandle) -> Option<CardId> {
        state.card(h).map(|c| c.id)
    }

    pub fn on_play_routed(
        &self,
        state: &mut BattleState,
        ctx: &CardPlayContext,
        choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        if self.noop && self.card_id(state, ctx.card) == self.gen_for {
            return Ok(CardPlayOutcome::default());
        }
        if self.gen_for.is_some() && self.card_id(state, ctx.card) == self.gen_for {
            if let Some(o) = generated::on_play(self, state, ctx, choice_queue, resume_step)? {
                return Ok(o);
            }
        }
        self.inner.card_on_play(state, ctx, choice_queue, resume_step)
    }

    pub fn potion_routed(
        &self,
        state: &mut BattleState,
        id: sts2_types::PotionId,
        target: Option<sts2_kernel::CreatureHandle>,
        choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        if self.gen_potion == Some(id) {
            if self.noop {
                return Ok(CardPlayOutcome::default());
            }
            if let Some(o) = generated::potion_on_use(self, state, id, target, choice_queue)? {
                return Ok(o);
            }
        }
        self.inner.potion_on_use(state, id, target, choice_queue, resume_step)
    }

    pub fn turn_end_routed(&self, state: &mut BattleState, card: CardHandle) -> Result<(), KernelError> {
        if self.card_id(state, card) == self.gen_for && self.gen_for.is_some() {
            if self.noop {
                return Ok(());
            }
            if let Some(()) = generated::on_turn_end_in_hand(self, state, card)? {
                return Ok(());
            }
        }
        self.inner.card_on_turn_end_in_hand(state, card)
    }

    pub fn resume_routed(
        &self,
        state: &mut BattleState,
        ctx: &CardPlayContext,
        selected: &[CardHandle],
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        if self.noop && self.card_id(state, ctx.card) == self.gen_for {
            return Ok(CardPlayOutcome::default());
        }
        if self.gen_for.is_some() && self.card_id(state, ctx.card) == self.gen_for {
            if let Some(o) = generated::on_play_resume(self, state, ctx, selected, resume_step)? {
                return Ok(o);
            }
        }
        self.inner.card_on_play_resume_after_select(state, ctx, selected, resume_step)
    }
}

#[derive(Clone, Copy, Debug)]
enum ChoiceMode {
    /// 选牌下标预先放进队列（不暂停）
    Queued(usize),
    /// 先暂停，再用 resume_choice 续接
    Paused(usize),
}

struct Outcome {
    states: Vec<(String, Result<Value, String>)>,
    raw: Vec<BattleState>,
}

fn export(state: &BattleState) -> Result<Value, String> {
    let s = export_live_state(state).map_err(|e| format!("export: {e}"))?;
    serde_json::to_value(&s).map_err(|e| e.to_string())
}

fn play_once(
    state: &mut BattleState,
    content: &Routed,
    card: CardHandle,
    target: Option<sts2_kernel::CreatureHandle>,
    mode: ChoiceMode,
) -> Result<(), String> {
    let mut queue: SmallVec<[Vec<usize>; 2]> = SmallVec::new();
    if let ChoiceMode::Queued(k) = mode {
        queue.push(vec![k]);
        queue.push(vec![k]);
    }
    let mut out = CombatEngine::play_card(state, content, card, target, &mut queue).map_err(|e| format!("play: {e}"))?;
    let mut guard = 0;
    while let StepOutcome::NeedsChoice(req) = out {
        guard += 1;
        if guard > 4 {
            return Err("too many choices".into());
        }
        let k = match mode {
            ChoiceMode::Queued(k) | ChoiceMode::Paused(k) => k,
        };
        let idx = if req.candidates.is_empty() { vec![] } else { vec![k.min(req.candidates.len() - 1)] };
        let idx = if idx.len() < req.min_count { (0..req.min_count).collect() } else { idx };
        out = CombatEngine::resume_choice(state, content, &idx).map_err(|e| format!("resume: {e}"))?;
    }
    Ok(())
}

fn target_for(state: &BattleState, content: &dyn ContentDispatcher, card: CardHandle, pick: usize) -> Option<sts2_kernel::CreatureHandle> {
    let id = state.card(card)?.id;
    let tt = content.card_meta(id).ok()?.target_type;
    match tt {
        TargetType::AnyEnemy => {
            let alive: Vec<_> = state
                .enemy_handles
                .iter()
                .copied()
                .filter(|&h| state.creature(h).is_some_and(|c| c.is_alive()))
                .collect();
            if alive.is_empty() { None } else { Some(alive[pick % alive.len()]) }
        }
        // AnyAlly：游戏要求存活的「玩家」生物 ≥ 2（CardModel.CanPlay 的 NoLivingAllies），单人战斗永远打不出；
        // 给玩家自己做目标，用例记为未测到。（内核引擎把召唤物也算作队友，见文档「待并入已知问题」）
        TargetType::AnyAlly | TargetType::AnyPlayer => Some(state.player.creature_handle),
        _ => None,
    }
}

/// 在一份状态上跑完整个用例，返回三个时刻的导出状态。
fn run_case(mut state: BattleState, content: &Routed, card: CardHandle, pick: usize, mode: ChoiceMode) -> Outcome {
    let mut states = Vec::new();
    let mut raw = Vec::new();
    let target = target_for(&state, content, card, pick);
    let r = play_once(&mut state, content, card, target, mode);
    states.push(("after_play".to_owned(), r.and_then(|_| export(&state))));
    raw.push(state.clone());
    if states[0].1.is_err() {
        return Outcome { states, raw };
    }
    if state.is_in_progress {
        let r = CombatEngine::end_player_turn(&mut state, content).map_err(|e| format!("end_turn: {e}"));
        states.push(("after_end_turn".to_owned(), r.and_then(|_| export(&state))));
        raw.push(state.clone());
        // 这张牌回到了手里就再打一次（Rampage 这类牌的第二次才看得出差别）
        if state.is_in_progress && state.pending.is_none() && state.player.hand.contains(&card) {
            state.player.energy = 20;
            let target = target_for(&state, content, card, pick + 1);
            let trace = std::env::var("TP_TRACE").is_ok();
            let ids = |s: &BattleState| s.player.hand.iter().map(|&h| format!("{}:{:?}", h.0, s.card(h).map(|c| c.id))).collect::<Vec<_>>().join(" ");
            if trace {
                eprintln!("[{}] before replay hand: {}", if content.noop { "noop" } else if content.gen_for.is_some() { "gen" } else { "hw" }, ids(&state));
            }
            let r = play_once(&mut state, content, card, target, mode);
            if trace {
                eprintln!("[{}] after replay hand: {} | r={:?} exhaust={}", if content.noop { "noop" } else if content.gen_for.is_some() { "gen" } else { "hw" }, ids(&state), r, state.player.exhaust.len());
            }
            states.push(("replay".to_owned(), r.and_then(|_| export(&state))));
            raw.push(state.clone());
        }
    }
    Outcome { states, raw }
}

/// 导出状态一致、但内核内部状态不同时，指出是哪些字段（导出不含的记账字段等）。
fn raw_field_diff(a: &BattleState, b: &BattleState) -> Vec<&'static str> {
    let mut out = Vec::new();
    macro_rules! f {
        ($($name:ident),*) => {
            $( if format!("{:?}", a.$name) != format!("{:?}", b.$name) { out.push(stringify!($name)); } )*
        };
    }
    f!(semantic_history, damage_history, hook_cache, cards, card_extensions, creatures, player, power_extensions,
       run_rngs, player_rngs, pending, next_card_handle, next_power_handle, next_attack_id, deck_dirty,
       card_meta_dirty, eot_card_cleanup_dirty, handle_layout, relic_dirty_mask, extra_clutter_hint);
    out
}

fn diff(a: &Value, b: &Value, path: &mut String, out: &mut Vec<String>) {
    if out.len() >= 12 {
        return;
    }
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            let keys: std::collections::BTreeSet<_> = x.keys().chain(y.keys()).collect();
            for k in keys {
                let l = path.len();
                path.push('.');
                path.push_str(k);
                match (x.get(k), y.get(k)) {
                    (Some(p), Some(q)) => diff(p, q, path, out),
                    (p, q) => out.push(format!("{path}: {} vs {}", short(p), short(q))),
                }
                path.truncate(l);
            }
        }
        (Value::Array(x), Value::Array(y)) => {
            if x.len() != y.len() {
                out.push(format!("{path}: len {} vs {}", x.len(), y.len()));
                return;
            }
            for (i, (p, q)) in x.iter().zip(y).enumerate() {
                let l = path.len();
                path.push_str(&format!("[{i}]"));
                diff(p, q, path, out);
                path.truncate(l);
            }
        }
        _ => {
            if a != b {
                out.push(format!("{path}: {} vs {}", short(Some(a)), short(Some(b))));
            }
        }
    }
}

fn short(v: Option<&Value>) -> String {
    match v {
        None => "<缺>".into(),
        Some(v) => {
            let s = v.to_string();
            if s.len() > 80 { format!("{}…", &s[..80]) } else { s }
        }
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let get = |k: &str| args.iter().position(|a| a == k).and_then(|i| args.get(i + 1)).cloned();
    let seeds: u64 = get("--seeds").and_then(|s| s.parse().ok()).unwrap_or(30);
    let only = get("--card");
    let verbose = args.iter().any(|a| a == "--verbose");
    // 调试：打印某张牌某个局面的牌堆（--show 牌名 种子 升级0/1）
    if let Some(i) = args.iter().position(|a| a == "--show") {
        let name = &args[i + 1];
        let seed: u64 = args[i + 2].parse().unwrap();
        let upg = args[i + 3] == "1";
        let id = generated::GENERATED.iter().copied().find(|c| &format!("{c:?}") == name).expect("card");
        let (st, card) = scenario::random_state(id, upg, seed).unwrap();
        println!("card {card:?} char {:?} stars {} orbs {:?} osty {:?}", st.static_ctx.character_id, st.player.stars, st.player.orbs.iter().map(|o| o.id).collect::<Vec<_>>(), st.osty_handle());
        for (pile, v) in [("hand", &st.player.hand), ("draw", &st.player.draw), ("discard", &st.player.discard), ("exhaust", &st.player.exhaust)] {
            let xs: Vec<String> = v.iter().map(|&h| { let c = st.card(h).unwrap(); format!("{}:{:?}+{}({:?},e{},s{:?})", h.0, c.id, c.upgrade_level, sts2_types::generated_card_meta(c.id).rarity, c.base_energy_cost, sts2_types::generated_card_meta(c.id).canonical_star_cost) }).collect();
            println!("{pile}: {}", xs.join(" "));
        }
        return;
    }
    if args.iter().any(|a| a == "--potions") {
        potions_run(seeds, get("--json"));
        return;
    }
    if args.iter().any(|a| a == "--hooks") {
        hooks_run(seeds, get("--json"));
        return;
    }
    if args.iter().any(|a| a == "--mutate") {
        mutation_run(seeds, only.as_deref(), get("--json"), get("--sample").and_then(|s| s.parse().ok()).unwrap_or(usize::MAX));
        return;
    }
    let mut report = BTreeMap::new();
    let mut total_cases = 0usize;
    let mut total_cmp = 0usize;
    let mut all_same_cards = 0usize;
    let mut total_both_err = 0usize;
    let hand_written = Routed { inner: Sts2Content, gen_for: None, noop: false, gen_potion: None };
    for &id in generated::GENERATED {
        if only.as_deref().is_some_and(|o| o != format!("{id:?}")) {
            continue;
        }
        let generated = Routed { inner: Sts2Content, gen_for: Some(id), noop: false, gen_potion: None };
        let mut cases = 0usize;
        let mut cmps = 0usize;
        let mut mismatches: Vec<Value> = Vec::new();
        let mut skipped = 0usize;
        let mut both_err = 0usize;
        let mut raw_diff = 0usize;
        let mut err_example: Option<String> = None;
        let mut raw_fields: BTreeMap<&'static str, usize> = BTreeMap::new();
        let baseline = Routed { inner: Sts2Content, gen_for: Some(id), noop: true, gen_potion: None };
        let mut effective = 0usize;
        let mut mismatch_effective = 0usize;
        for upgraded in [false, true] {
            for seed in 0..seeds {
                let built = scenario::random_state(id, upgraded, seed);
                let (state, card) = match built {
                    Ok(x) => x,
                    Err(e) => {
                        skipped += 1;
                        if verbose {
                            eprintln!("{id:?} seed {seed} upg {upgraded}: build failed: {e}");
                        }
                        continue;
                    }
                };
                let modes: &[ChoiceMode] = &[ChoiceMode::Queued(0), ChoiceMode::Paused(1), ChoiceMode::Paused(2)];
                for &mode in modes {
                    cases += 1;
                    let a = run_case(state.clone(), &hand_written, card, seed as usize, mode);
                    let b = run_case(state.clone(), &generated, card, seed as usize, mode);
                    let z = run_case(state.clone(), &baseline, card, seed as usize, mode);
                    // 有效：手写实现的结果与「什么也不做」不同（任一时刻），且打出本身没报错
                    let eff = a.states[0].1.is_ok()
                        && (a.states.len() != z.states.len() || a.states.iter().zip(&z.states).any(|(x, y)| x.1 != y.1));
                    effective += eff as usize;
                    let mut first: Option<Value> = None;
                    if let (Err(x), Err(_)) = (&a.states[0].1, &b.states[0].1) {
                        both_err += 1;
                        err_example.get_or_insert(x.clone());
                    }
                    if a.raw.len() == b.raw.len() && a.raw.iter().zip(&b.raw).any(|(x, y)| x != y) {
                        raw_diff += 1;
                        for (x, y) in a.raw.iter().zip(&b.raw) {
                            for f in raw_field_diff(x, y) {
                                *raw_fields.entry(f).or_insert(0usize) += 1;
                            }
                        }
                    }
                    let n = a.states.len().max(b.states.len());
                    for i in 0..n {
                        cmps += 1;
                        let (label, ra) = a.states.get(i).map(|(l, r)| (l.clone(), r.clone())).unwrap_or(("missing".into(), Err("缺".into())));
                        let rb = b.states.get(i).map(|(_, r)| r.clone()).unwrap_or(Err("缺".into()));
                        let d = match (&ra, &rb) {
                            (Ok(x), Ok(y)) => {
                                let mut out = Vec::new();
                                diff(x, y, &mut String::new(), &mut out);
                                out
                            }
                            (Err(x), Err(y)) if x == y => Vec::new(),
                            (x, y) => vec![format!("结果不同: 手写 {:?} / 生成 {:?}", x.as_ref().err(), y.as_ref().err())],
                        };
                        if !d.is_empty() && first.is_none() {
                            first = Some(serde_json::json!({
                                "upgraded": upgraded, "seed": seed, "mode": format!("{mode:?}"), "at": label, "diffs": d,
                            }));
                        }
                    }
                    if let Some(mut f) = first {
                        mismatch_effective += eff as usize;
                        f["effective"] = Value::Bool(eff);
                        mismatches.push(f);
                    }
                }
            }
        }
        total_cases += cases;
        total_both_err += both_err;
        total_cmp += cmps;
        let same = mismatches.is_empty();
        all_same_cards += same as usize;
        println!(
            "{:24} cases {:3} eff {:3} compares {:3} skipped {:2} both-err {:3} raw-neq {:3} {}",
            format!("{id:?}"),
            cases,
            effective,
            cmps,
            skipped,
            both_err,
            raw_diff,
            if same { "SAME".to_owned() } else { format!("DIFF in {} cases", mismatches.len()) }
        );
        if !same && verbose {
            for m in mismatches.iter().take(2) {
                println!("    {m}");
            }
        }
        report.insert(format!("{id:?}"), serde_json::json!({
            "cases": cases, "effective": effective, "mismatch_effective": mismatch_effective, "compares": cmps, "skipped": skipped, "same": same, "both_error": both_err,
            "raw_state_neq": raw_diff, "raw_fields": raw_fields, "error_example": err_example,
            "mismatch_cases": mismatches.len(), "examples": mismatches.into_iter().take(3).collect::<Vec<_>>(),
        }));
    }
    println!(
        "cards {} all-same {}  cases {} (both-error {})  state comparisons {}",
        report.len(),
        all_same_cards,
        total_cases,
        total_both_err,
        total_cmp
    );
    if let Some(p) = get("--json") {
        std::fs::write(&p, serde_json::to_string_pretty(&report).unwrap()).unwrap();
    }
}

/// 变异测试：逐个把生成牌的变量值 +1、逐条删掉效果语句，看对拍能不能发现。检出率衡量测试局面的灵敏度。
/// `--sample K`：每张牌每类变异最多取 K 个（默认全取）。
fn mutation_run(seeds: u64, only: Option<&str>, json_out: Option<String>, sample: usize) {
    let hand_written = Routed { inner: Sts2Content, gen_for: None, noop: false, gen_potion: None };
    let mut totals = BTreeMap::new();
    let mut missed = Vec::new();
    for &id in generated::GENERATED {
        if only.is_some_and(|o| o != format!("{id:?}")) {
            continue;
        }
        let generated_c = Routed { inner: Sts2Content, gen_for: Some(id), noop: false, gen_potion: None };
        let vars: Vec<(String, usize)> = generated::var_slots(id).iter().enumerate().take(sample).map(|(i, n)| (format!("+1 {n}"), i)).collect();
        let effs: Vec<(String, usize)> = (0..generated::effect_slots(id)).take(sample).map(|i| (format!("删效果#{i}"), i)).collect();
        for (kind, list) in [("var", vars), ("effect", effs)] {
            for (name, slot) in list {
                if kind == "var" {
                    *rt::MUTATE.lock().unwrap() = Some((id, slot));
                } else {
                    *rt::SKIP.lock().unwrap() = Some((id, slot));
                }
                let mut hit = false;
                'outer: for upgraded in [false, true] {
                    for seed in 0..seeds {
                        let Ok((state, card)) = scenario::random_state(id, upgraded, seed) else { continue };
                        for &mode in &[ChoiceMode::Queued(0), ChoiceMode::Paused(1)] {
                            let a = run_case(state.clone(), &hand_written, card, seed as usize, mode);
                            let b = run_case(state.clone(), &generated_c, card, seed as usize, mode);
                            // 只看导出状态（Feed 等牌的内部记账本来就不同，算进来会虚报检出）
                            if a.states.len() != b.states.len() || a.states.iter().zip(&b.states).any(|(x, y)| x.1 != y.1) {
                                hit = true;
                                break 'outer;
                            }
                        }
                    }
                }
                *rt::MUTATE.lock().unwrap() = None;
                *rt::SKIP.lock().unwrap() = None;
                let e = totals.entry(kind).or_insert((0usize, 0usize));
                e.0 += 1;
                e.1 += hit as usize;
                if !hit {
                    missed.push(format!("{id:?} {name}"));
                }
            }
        }
    }
    for (k, (t, c)) in &totals {
        println!("{k}: mutations {t}, caught {c}, missed {}", t - c);
    }
    for m in &missed {
        println!("  missed {m}");
    }
    if let Some(p) = json_out {
        std::fs::write(&p, serde_json::to_string_pretty(&serde_json::json!({"totals": totals, "missed": missed})).unwrap()).unwrap();
    }
}

/// 牌的 OnTurnEndInHand：被测牌留在手里，直接结束回合；比较结束回合后的导出状态（手写 / 生成 / 什么也不做）。
fn hooks_run(seeds: u64, json_out: Option<String>) {
    let mut report = BTreeMap::new();
    for &id in generated::HOOK_TURN_END_GENERATED {
        let hand = Routed { inner: Sts2Content, gen_for: Some(id), noop: false, gen_potion: None };
        let hw = Routed { inner: Sts2Content, gen_for: None, noop: false, gen_potion: None };
        let z = Routed { inner: Sts2Content, gen_for: Some(id), noop: true, gen_potion: None };
        let (mut cases, mut eff, mut diff) = (0usize, 0usize, 0usize);
        let mut example = None;
        for upgraded in [false, true] {
            for seed in 0..seeds {
                let Ok((state, _card)) = scenario::random_state(id, upgraded, seed) else { continue };
                cases += 1;
                let run = |c: &Routed| {
                    let mut s = state.clone();
                    CombatEngine::end_player_turn(&mut s, c).map_err(|e| e.to_string()).and_then(|_| export(&s))
                };
                let (a, b, n) = (run(&hw), run(&hand), run(&z));
                eff += (a.is_ok() && a != n) as usize;
                if a != b {
                    diff += 1;
                    if example.is_none() {
                        let mut out = Vec::new();
                        if let (Ok(x), Ok(y)) = (&a, &b) {
                            diff_json(x, y, &mut String::new(), &mut out);
                        } else {
                            out.push(format!("{:?} / {:?}", a.as_ref().err(), b.as_ref().err()));
                        }
                        example = Some(serde_json::json!({"seed": seed, "upgraded": upgraded, "diffs": out}));
                    }
                }
            }
        }
        println!("{:24} cases {:3} eff {:3} {}", format!("{id:?}"), cases, eff, if diff == 0 { "SAME".to_owned() } else { format!("DIFF in {diff}") });
        report.insert(format!("{id:?}"), serde_json::json!({"cases": cases, "effective": eff, "mismatch_cases": diff, "example": example}));
    }
    if let Some(p) = json_out {
        std::fs::write(&p, serde_json::to_string_pretty(&report).unwrap()).unwrap();
    }
}

fn diff_json(a: &Value, b: &Value, path: &mut String, out: &mut Vec<String>) {
    diff(a, b, path, out)
}

/// 药水 OnUse：随机局面里把药水放进第 0 格，按目标类型选目标后使用；比较使用后、结束回合后的导出状态。
fn potions_run(seeds: u64, json_out: Option<String>) {
    let mut report = BTreeMap::new();
    let (mut n_same, mut n_eff) = (0, 0);
    for &pid in generated::POTION_GENERATED {
        let mk = |noop: bool, use_gen: bool| Routed { inner: Sts2Content, gen_for: None, noop, gen_potion: if use_gen || noop { Some(pid) } else { None } };
        let (hw, gn, z) = (mk(false, false), mk(false, true), mk(true, true));
        let (mut cases, mut eff, mut diff, mut both_err) = (0usize, 0usize, 0usize, 0usize);
        let mut example = None;
        let tt = Sts2Content.potion_meta(pid).map(|m| m.target_type).ok();
        for seed in 0..seeds {
            // 借用任意一张牌的局面骨架（种子轮换角色）
            let Ok((mut state, _)) = scenario::random_state(CardId::Dazed, false, seed) else { continue };
            state.player.potion_slots[0] = Some(pid);
            for pick in 0..2usize {
                cases += 1;
                let target = match tt {
                    Some(TargetType::AnyEnemy) => {
                        let alive: Vec<_> = state.enemy_handles.iter().copied().filter(|&h| state.creature(h).is_some_and(|c| c.is_alive())).collect();
                        if alive.is_empty() { None } else { Some(alive[(seed as usize + pick) % alive.len()]) }
                    }
                    Some(TargetType::AnyPlayer) | Some(TargetType::AnyAlly) | Some(TargetType::SelfTarget) => Some(state.player.creature_handle),
                    _ => None,
                };
                let run = |c: &Routed| -> Vec<Result<Value, String>> {
                    let mut s = state.clone();
                    let mut q: SmallVec<[Vec<usize>; 2]> = SmallVec::new();
                    let mut out = vec![];
                    let r = sts2_kernel::commands::potion::use_potion(&mut s, c, 0, target, &mut q).map_err(|e| format!("use: {e}"));
                    out.push(r.and_then(|_| export(&s)));
                    if out[0].is_ok() && s.is_in_progress {
                        let r = CombatEngine::end_player_turn(&mut s, c).map_err(|e| e.to_string());
                        out.push(r.and_then(|_| export(&s)));
                    }
                    out
                };
                let (a, b, n) = (run(&hw), run(&gn), run(&z));
                if a[0].is_err() && b[0].is_err() {
                    both_err += 1;
                }
                eff += (a[0].is_ok() && a != n) as usize;
                if a != b {
                    diff += 1;
                    if example.is_none() {
                        let mut out = Vec::new();
                        for (x, y) in a.iter().zip(&b) {
                            match (x, y) {
                                (Ok(x), Ok(y)) => diff_json(x, y, &mut String::new(), &mut out),
                                _ => out.push(format!("{:?} / {:?}", x.as_ref().err(), y.as_ref().err())),
                            }
                        }
                        example = Some(serde_json::json!({"seed": seed, "pick": pick, "diffs": out}));
                    }
                }
            }
        }
        n_same += (diff == 0) as usize;
        n_eff += (eff > 0) as usize;
        println!("{:24} cases {:3} eff {:3} both-err {:3} {}", format!("{pid:?}"), cases, eff, both_err, if diff == 0 { "SAME".to_owned() } else { format!("DIFF in {diff}") });
        report.insert(format!("{pid:?}"), serde_json::json!({"cases": cases, "effective": eff, "both_error": both_err, "mismatch_cases": diff, "same": diff == 0, "example": example}));
    }
    println!("potions {} same {} effective {}", report.len(), n_same, n_eff);
    if let Some(p) = json_out {
        std::fs::write(&p, serde_json::to_string_pretty(&report).unwrap()).unwrap();
    }
}
