//! `sts2 teacher-convert`：把 C#（或任意宿主轨迹形式的）路线解析成 Rust 内核的 `PlannedAction` 序列，
//! 并在 Rust 内核上逐步回放验证。
//!
//! 输入的轨迹与 Rust 求解响应里的 `actions`（`sts2-ffi` 的 `HostActionTraceDto`）同形：
//! 牌 = 「手牌里第几张同 ID 牌」(`cardOccurrence`) + 升级 + 附魔；目标 = `targetCombatId`（没有时按
//! `targetIndex` 取敌人名单下标，≤ −2 为友方）；药水 = 栏位 + ID；选择 = 每次待决选择一个提示，提示里的牌按
//! 「牌 ID + 升级」与同键出现次序（`sourceOccurrence` 是在来源牌堆里的次序，`optionOccurrence` 是在候选里的次序）。
//! 轨迹不含柄号，所以 C# HotKernel 上的路线能在 Rust 的状态上逐步对应回来（`InCombatRustKernelResultMaterializer`
//! 是反方向的同一套规则）。
//!
//! 每一步在当前 Rust 状态上解析出动作（选择一律以空队列先执行、遇到待决选择再按轨迹的提示逐个 resume，
//! 记下候选下标），执行，并记下执行后的局面摘要（与宿主 `--versus` 写的 HotKernel 摘要同形，供逐步比较）。
//! 解析或执行失败即停，报告第几步、原因。
//!
//! 根可以是根状态（`LiveStateJson`，与 `audit-divergence` 同一入口）或宿主求解请求（`RustKernelRequestDto`，
//! 照 `solve_in_combat_host_v1_json` 的做法把元数据写进状态、导入后写 `static_ctx` 的幕序号与地图位置）。

use serde::Serialize;
use serde_json::{Value, json};
use smallvec::SmallVec;
use std::sync::Arc;
use sts2_combat_rs::host_wire::{HostActionTraceDto, HostChoiceTraceDto};
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::{LiveStateJson, import_live_state};
use sts2_kernel::{BattleState, CardHandle, ChoiceRequest, CombatEngine, CreatureHandle, KernelError, StepOutcome};
use sts2_search::PlannedAction;
use sts2_types::PileType;

use crate::outcome;

pub const USAGE: &str = "\
用法:
  sts2 teacher-convert <root.json|host-request.json> <轨迹.json> [--policy <策略.json>] [--json-out <结果.json>]
  sts2 teacher-convert --fidelity <root.json> <host-request.json> [--policy <策略.json>] [--json-out <结果.json>]
  sts2 teacher-convert --audit <root.json|host-request.json> <老师.json> --name <根名> [--policy <策略.json>]
                       [--tolerance N] [--no-refine] [--json-out <结果.json>]

  轨迹文件：JSON 数组，或带 traces 数组的对象（宿主 --versus 写的 teacher/<场>.json 与 rustroute/*/<场>.json）。
  根：顶层有 liveState 视为宿主求解请求（带幕序号/地图位置等元数据），否则视为根状态。
  输出（--json-out，另在标准输出打一行摘要）：ok、actions（PlannedAction 序列，可直接当 audit-divergence 的参照）、
  steps（每步之后的局面摘要）、failStep/failReason、finalOutcome（进程内回放的终局，口径同 bench）。
  --policy（转换模式）：只影响 finalOutcome 的 v2 计价（同 sts2 evaluate 的 --policy）；根是宿主请求且
  isNonFinalAct3Boss 为真时自动写进计价策略。
  --fidelity：同一局面分别从根状态与宿主请求导入，用同一策略（规则同 bench，默认不限时）各求解一次，
  比较两边的幕序号/地图位置、动作序列与终局（核对「从根状态求解」与「走宿主请求求解」是否相同）。
  --audit：同 sts2 audit-divergence（同一个 audit 函数、同样的策略规则），但根可以是宿主请求（保留幕序号与地图位置）；
  参照取老师文件 roots[] 里 name 匹配的一项：根是宿主请求时用 hostActions（在宿主请求导入的状态上转换），否则用 actions。
";

/// 读根：宿主请求或根状态。
pub fn load_any_root(path: &str) -> Result<(BattleState, &'static str), String> {
    let mut v: Value =
        serde_json::from_slice(&crate::read_file(path)?).map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    let Some(obj) = v.as_object_mut() else { return Err(format!("{path}: 不是 JSON 对象")) };
    if !obj.contains_key("liveState") {
        return crate::load_root(path).map(|s| (s, "root"));
    }
    let obj = std::mem::take(obj);
    root_from_host_request(obj).map(|s| (s, "hostRequest")).map_err(|e| format!("{path}: {e}"))
}

/// 宿主求解请求（JSON 对象）→ 根状态：照 `sts2-ffi/src/host_wire.rs` 的导入方式。
pub fn root_from_host_request(mut obj: serde_json::Map<String, Value>) -> Result<BattleState, String> {
    // 照 sts2-ffi/src/host_wire.rs 的 solve_in_combat_host_v1_json：请求里的元数据写进 liveState 再导入。
    let mut live = obj.remove("liveState").unwrap_or(Value::Null);
    let get = |k: &str| obj.get(k).cloned().unwrap_or(Value::Null);
    if let Some(l) = live.as_object_mut() {
        l.insert("characterId".into(), get("characterId"));
        l.insert("ascension".into(), get("ascension"));
        l.insert("gameMode".into(), get("gameMode"));
        l.insert("dominionId".into(), get("dominionId"));
        let run_ids: Vec<Value> = get("runModelIds")
            .as_array()
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .filter(|id| {
                let s = id.as_str().unwrap_or("");
                let e = s.strip_prefix("RUN.").or_else(|| s.strip_prefix("RUN_MODEL.")).unwrap_or(s);
                !matches!(e, "MULTIPLAYER_SCALING_MODEL" | "MULTIPLAYER_SCALING")
            })
            .collect();
        l.insert("runModelIds".into(), Value::Array(run_ids));
        l.insert("encounterIsWeak".into(), get("encounterIsWeak"));
        l.insert("initialEncounterMonsterCount".into(), get("initialEncounterMonsterCount"));
        l.insert("totalFloor".into(), get("totalFloor"));
        l.insert("hasMurderousModifier".into(), get("hasMurderousModifier"));
    }
    let live: LiveStateJson = serde_json::from_value(live).map_err(|e| format!("liveState 解析失败: {e}"))?;
    let mut s = import_live_state(&live, &Sts2Content).map_err(|e| format!("导入失败: {e}"))?;
    let num = |k: &str| obj.get(k).and_then(Value::as_i64).unwrap_or(0) as i32;
    {
        let ctx = Arc::make_mut(&mut s.static_ctx);
        ctx.act_index = num("actIndex");
        ctx.map_col = num("mapCol");
        ctx.map_row = num("mapRow");
    }
    Ok(s)
}

/// 宿主求解请求顶层的 `isNonFinalAct3Boss`（没有或不是请求时为 false）。`tools/batch_bench.py prepare-host`
/// 把它写成旁置策略；直接读请求时由调用方写进策略（v2 的终局首领判断也用它）。
pub fn host_request_is_non_final_act3_boss(path: &str) -> Result<bool, String> {
    let v: Value =
        serde_json::from_slice(&crate::read_file(path)?).map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    Ok(v.get("liveState").is_some() && v.get("isNonFinalAct3Boss").and_then(Value::as_bool).unwrap_or(false))
}

fn load_traces(path: &str) -> Result<Vec<HostActionTraceDto>, String> {
    let v: Value =
        serde_json::from_slice(&crate::read_file(path)?).map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    let arr = if v.is_array() { v } else { v.get("traces").cloned().ok_or_else(|| format!("{path}: 没有 traces"))? };
    serde_json::from_value(arr).map_err(|e| format!("{path}: 轨迹解析失败: {e}"))
}

fn entry_with_upgrade(state: &BattleState, h: CardHandle) -> String {
    match state.card(h) {
        Some(c) if c.upgrade_level > 0 => format!("{}+{}", c.id.model_entry(), c.upgrade_level),
        Some(c) => c.id.model_entry().to_owned(),
        None => format!("?{}", h.0),
    }
}

/// 一步之后的局面摘要，字段与宿主 `VersusRunner.HotStepSummary` 相同。
pub fn step_summary(s: &BattleState) -> Value {
    let enemies: Vec<String> = s
        .enemy_handles
        .iter()
        .filter_map(|&h| s.creature(h))
        .map(|c| format!("{}:{}/{}", c.combat_id.unwrap_or(0), if c.is_alive() { c.current_hp } else { 0 }, c.block))
        .collect();
    json!({
        "turn": s.player.turn_number,
        "hp": s.player.current_hp,
        "maxHp": s.player.max_hp,
        "block": s.player.block,
        "energy": s.player.energy,
        "stars": s.player.stars,
        "hand": s.player.hand.iter().map(|&h| entry_with_upgrade(s, h)).collect::<Vec<_>>(),
        "draw": s.player.draw.len(),
        "discard": s.player.discard.len(),
        "exhaust": s.player.exhaust.len(),
        "enemies": enemies,
        "potions": s.player.potion_slots.iter().map(|p| p.map(|x| x.model_entry().to_owned()).unwrap_or_default()).collect::<Vec<_>>(),
        "ended": !s.is_in_progress,
    })
}

fn find_target(s: &BattleState, t: &HostActionTraceDto) -> Result<Option<i32>, String> {
    if t.target_index <= -2 {
        if let Some(cid) = t.target_combat_id.filter(|&c| c > 0) {
            for &h in &s.ally_handles {
                if s.creature(h).and_then(|c| c.combat_id) == Some(cid) {
                    return Ok(Some(h.0 as i32));
                }
            }
        }
        let pos = (-2 - t.target_index) as usize;
        return s.ally_handles.get(pos).map(|h| Some(h.0 as i32)).ok_or_else(|| format!("友方目标下标 {pos} 越界"));
    }
    if let Some(cid) = t.target_combat_id.filter(|&c| c > 0) {
        for &h in &s.enemy_handles {
            if let Some(c) = s.creature(h) {
                if c.combat_id == Some(cid) && c.is_alive() {
                    return Ok(Some(h.0 as i32));
                }
            }
        }
        return Err(format!("找不到活着的敌人 combatId={cid}"));
    }
    if t.target_index >= 0 {
        return s
            .enemy_handles
            .get(t.target_index as usize)
            .map(|h| Some(h.0 as i32))
            .ok_or_else(|| format!("敌人下标 {} 越界", t.target_index));
    }
    Ok(None)
}

fn pile_of<'a>(s: &'a BattleState, name: &str, req: &ChoiceRequest) -> Option<&'a [CardHandle]> {
    match name {
        "Hand" => Some(&s.player.hand),
        "Draw" => Some(&s.player.draw),
        "Discard" => Some(&s.player.discard),
        "Exhaust" => Some(&s.player.exhaust),
        _ => match req.source_pile {
            PileType::Hand => Some(&s.player.hand),
            PileType::Draw => Some(&s.player.draw),
            PileType::Discard => Some(&s.player.discard),
            PileType::Exhaust => Some(&s.player.exhaust),
            _ => None,
        },
    }
}

/// 把一个提示的牌（按 ID + 升级 + 次序）对应到 Rust 候选下标。
fn map_prompt(s: &BattleState, req: &ChoiceRequest, p: &HostChoiceTraceDto) -> Result<Vec<usize>, String> {
    let pile = pile_of(s, &p.source_pile, req);
    let mut out = Vec::with_capacity(p.cards.len());
    for tok in &p.cards {
        let same = |h: CardHandle| {
            s.card(h).is_some_and(|c| c.id.model_entry() == tok.card_id && c.upgrade_level == tok.upgrade_level)
        };
        let mut found = None;
        // 1) 来源牌堆里的次序
        if tok.source_occurrence >= 0 {
            if let Some(pile) = pile {
                let mut occ = 0;
                for &h in pile {
                    if same(h) {
                        if occ == tok.source_occurrence {
                            found = req.candidates.iter().position(|&c| c == h);
                            break;
                        }
                        occ += 1;
                    }
                }
            }
        }
        // 2) 候选里的次序（生成牌、或来源次序对不上时）
        if found.is_none() {
            let mut occ = 0;
            for (i, &h) in req.candidates.iter().enumerate() {
                if same(h) {
                    if occ == tok.option_occurrence {
                        found = Some(i);
                        break;
                    }
                    occ += 1;
                }
            }
        }
        // 3) 生成牌的升级两边记法可能不同：只按 ID
        if found.is_none() && p.source_pile == "None" {
            let mut occ = 0;
            for (i, &h) in req.candidates.iter().enumerate() {
                if s.card(h).is_some_and(|c| c.id.model_entry() == tok.card_id) {
                    if occ == tok.option_occurrence {
                        found = Some(i);
                        break;
                    }
                    occ += 1;
                }
            }
        }
        match found {
            Some(i) if !out.contains(&i) => out.push(i),
            Some(i) => return Err(format!("选择 {}+{} 重复对应到候选 {i}", tok.card_id, tok.upgrade_level)),
            None => {
                let cands: Vec<String> = req.candidates.iter().map(|&h| entry_with_upgrade(s, h)).collect();
                return Err(format!(
                    "选择 {}+{}（来源次序 {}，候选次序 {}，牌堆 {}）在 Rust 候选 [{}] 里找不到（{}）",
                    tok.card_id,
                    tok.upgrade_level,
                    tok.source_occurrence,
                    tok.option_occurrence,
                    p.source_pile,
                    cands.join(", "),
                    req.source_id
                ));
            }
        }
    }
    Ok(out)
}

/// 轨迹没有提示、但 Rust 要选时的退路：可跳过就跳过；候选数不超过下限就全选（与 Materializer 的强制选择同义）。
fn forced_selection(req: &ChoiceRequest) -> Option<Vec<usize>> {
    if req.min_count == 0 || req.can_skip {
        return Some(Vec::new());
    }
    if req.candidates.len() <= req.min_count {
        return Some((0..req.candidates.len()).collect());
    }
    None
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ConvertResult {
    pub root_kind: String,
    pub ok: bool,
    pub converted: usize,
    pub total: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fail_step: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fail_reason: Option<String>,
    /// 轨迹没给、按强制规则补上的选择次数；轨迹里的空提示（可跳过、Rust 没问）次数；
    /// 轨迹里有牌、但 Rust 没问（隐式结算或内核没有这个选择）的提示次数。
    pub forced_choices: usize,
    pub skipped_prompts: usize,
    pub auto_resolved_prompts: usize,
    pub actions: Vec<PlannedAction>,
    pub steps: Vec<Value>,
    pub final_outcome: Option<outcome::FinalOutcome>,
}

fn source_entry(id: &str) -> &str {
    id.rsplit_once('.').map_or(id, |(_, e)| e)
}

/// 逐个回答 Rust 的待决选择。轨迹的提示按来源（`sourceId`）对齐：Rust 问到来源 X 时，取轨迹里下一个来源为 X 的提示；
/// 中间被越过的提示、以及最后没用上的提示，视为 Rust 自己隐式结算了（候选数不超过要选的张数时原版也不弹窗，
/// HotKernel 却照样记一条选择），计入 `auto_resolved`；结局一致与否由回放核对兜底。
fn run_choices(
    s: &mut BattleState,
    mut o: StepOutcome,
    prompts: &[HostChoiceTraceDto],
    forced: &mut usize,
    skipped: &mut usize,
    auto_resolved: &mut usize,
) -> Result<(StepOutcome, Vec<Vec<usize>>), String> {
    let mut picks = Vec::new();
    let mut pi = 0;
    while let StepOutcome::NeedsChoice(req) = o {
        let entry = source_entry(&req.source_id).to_owned();
        let found = (pi..prompts.len()).find(|&j| source_entry(&prompts[j].source_id) == entry);
        let use_idx = match found {
            Some(j) => Some(j),
            None if pi < prompts.len() => Some(pi),
            None => None,
        };
        let sel = match use_idx {
            Some(j) => {
                for p in &prompts[pi..j] {
                    if p.cards.is_empty() {
                        *skipped += 1;
                    } else {
                        *auto_resolved += 1;
                    }
                }
                pi = j + 1;
                let p = &prompts[j];
                if p.cards.is_empty() { Vec::new() } else { map_prompt(s, &req, p)? }
            }
            None => match forced_selection(&req) {
                Some(f) => {
                    *forced += 1;
                    f
                }
                None => {
                    return Err(format!(
                        "Rust 要求选择（{}，候选 {} 张，至少 {}），轨迹的提示已用完",
                        req.source_id,
                        req.candidates.len(),
                        req.min_count
                    ));
                }
            },
        };
        o = CombatEngine::resume_choice(s, &Sts2Content, &sel).map_err(|e| format!("resume_choice 失败: {e}"))?;
        picks.push(sel);
    }
    for p in &prompts[pi..] {
        if p.cards.is_empty() {
            *skipped += 1;
        } else {
            *auto_resolved += 1;
        }
    }
    Ok((o, picks))
}

/// 把轨迹解析成 `PlannedAction` 并在 Rust 内核上逐步回放；终局 v2 按 `metric_policy` 计价（药水阈值覆盖、首领策略、`isNonFinalAct3Boss` 等；默认用 bench 基准）。
pub fn convert_with(root: &BattleState, root_kind: &str, traces: &[HostActionTraceDto], metric_policy: &sts2_search::SearchPolicy) -> ConvertResult {
    let mut s = root.clone();
    let mut actions = Vec::with_capacity(traces.len());
    let mut steps = Vec::with_capacity(traces.len());
    let (mut forced, mut skipped, mut auto_resolved) = (0usize, 0usize, 0usize);
    let mut fail: Option<(usize, String)> = None;
    let c = &Sts2Content;
    for (i, t) in traces.iter().enumerate() {
        if !s.is_in_progress {
            fail = Some((i, "战斗已结束，轨迹还有动作".to_owned()));
            break;
        }
        let mut q: SmallVec<[Vec<usize>; 2]> = SmallVec::new();
        let res: Result<(PlannedAction, StepOutcome), String> = (|| {
            match t.kind.as_str() {
                "EndTurn" => {
                    let o = CombatEngine::end_player_turn(&mut s, c).map_err(|e| format!("结束回合失败: {e}"))?;
                    let (o, picks) = run_choices(&mut s, o, &t.choices, &mut forced, &mut skipped, &mut auto_resolved)?;
                    Ok((PlannedAction::EndTurn { choices: (!picks.is_empty()).then_some(picks) }, o))
                }
                "PlayCard" => {
                    let mut occ = 0;
                    let mut handle = None;
                    for &h in &s.player.hand {
                        if s.card(h).is_some_and(|x| x.id.model_entry() == t.card_id) {
                            if occ == t.card_occurrence {
                                handle = Some(h);
                                break;
                            }
                            occ += 1;
                        }
                    }
                    let h = handle.ok_or_else(|| format!("手牌里没有第 {} 张 {}", t.card_occurrence, t.card_id))?;
                    let card = s.card(h).ok_or("牌柄失效")?;
                    if card.upgrade_level != t.card_upgrade_level {
                        return Err(format!("{} 升级不同: 轨迹 {} / Rust {}", t.card_id, t.card_upgrade_level, card.upgrade_level));
                    }
                    let ench = s
                        .card_ext(card.ext_index)
                        .and_then(|e| e.enchantment.as_ref())
                        .map(|e| e.id.model_entry().to_owned())
                        .unwrap_or_default();
                    if ench != t.card_enchantment_id {
                        return Err(format!("{} 附魔不同: 轨迹 '{}' / Rust '{}'", t.card_id, t.card_enchantment_id, ench));
                    }
                    let target = find_target(&s, t)?;
                    let o = CombatEngine::play_card(&mut s, c, h, target.map(|x| CreatureHandle(x as u32)), &mut q)
                        .map_err(|e| format!("出牌失败: {e}"))?;
                    let (o, picks) = run_choices(&mut s, o, &t.choices, &mut forced, &mut skipped, &mut auto_resolved)?;
                    Ok((
                        PlannedAction::PlayCard {
                            card_handle: h.0 as i32,
                            target_handle: target,
                            choices: (!picks.is_empty()).then_some(picks),
                        },
                        o,
                    ))
                }
                "UsePotion" => {
                    let slot = usize::try_from(t.potion_slot).map_err(|_| "药水栏位为负".to_owned())?;
                    let pid = s
                        .player
                        .potion_slots
                        .get(slot)
                        .copied()
                        .flatten()
                        .ok_or_else(|| format!("药水栏位 {slot} 是空的"))?;
                    if pid.model_entry() != t.potion_id {
                        return Err(format!("药水栏位 {slot}: 轨迹 {} / Rust {}", t.potion_id, pid.model_entry()));
                    }
                    let mut target = find_target(&s, t)?;
                    let before = s.clone();
                    let first: Result<StepOutcome, KernelError> =
                        CombatEngine::use_potion(&mut s, c, slot, target.map(|x| CreatureHandle(x as u32)), &mut q);
                    let o = match first {
                        Ok(o) => o,
                        Err(e) if target.is_none() && e.to_string().contains("player target") => {
                            // 自用药水：HotKernel 不给目标，Rust 要显式给玩家柄（锁步宿主同样处理）。
                            s = before;
                            let ph = s.player_creature().map(|p| p.handle.0 as i32).ok_or("没有玩家生物")?;
                            target = Some(ph);
                            CombatEngine::use_potion(&mut s, c, slot, Some(CreatureHandle(ph as u32)), &mut q)
                                .map_err(|e| format!("用药失败: {e}"))?
                        }
                        Err(e) => return Err(format!("用药失败: {e}")),
                    };
                    let (o, picks) = run_choices(&mut s, o, &t.choices, &mut forced, &mut skipped, &mut auto_resolved)?;
                    Ok((
                        PlannedAction::UsePotion {
                            potion_slot: slot,
                            potion_id: pid,
                            target_handle: target,
                            choices: (!picks.is_empty()).then_some(picks),
                        },
                        o,
                    ))
                }
                k => Err(format!("不支持的动作类型 {k}")),
            }
        })();
        match res {
            Ok((a, o)) => {
                actions.push(a);
                steps.push(step_summary(&s));
                if matches!(o, StepOutcome::NeedsChoice(_)) {
                    fail = Some((i, "执行后仍停在待决选择上".to_owned()));
                    break;
                }
            }
            Err(e) => {
                fail = Some((i, e));
                break;
            }
        }
    }
    let ok = fail.is_none();
    let final_outcome = ok.then(|| {
        let won = !s.is_in_progress && s.won;
        outcome::evaluate(root, &actions, won, s.player.cumulative_hp_lost - root.player.cumulative_hp_lost, metric_policy)
    });
    ConvertResult {
        root_kind: root_kind.to_owned(),
        ok,
        converted: actions.len(),
        total: traces.len(),
        fail_step: fail.as_ref().map(|f| f.0),
        fail_reason: fail.map(|f| f.1),
        forced_choices: forced,
        skipped_prompts: skipped,
        auto_resolved_prompts: auto_resolved,
        actions,
        steps,
        final_outcome,
    }
}

fn fidelity(root_path: &str, host_path: &str, policy_file: Option<&str>, json_out: Option<String>) -> Result<(), String> {
    let (policy, _) = crate::policy::resolve(crate::bench::bench_base_policy(), policy_file, &crate::policy::CliOverrides::default())?;
    let mut sides = Vec::new();
    let mut routes = Vec::new();
    for p in [root_path, host_path] {
        let (s, kind) = load_any_root(p)?;
        let resp = sts2_search::SearchEngine.solve_state(&s, &policy, &Sts2Content).map_err(|e| format!("{p}: 求解失败: {e}"))?;
        let f = outcome::evaluate(&s, &resp.actions, resp.stats.won, resp.stats.hp_lost - s.player.cumulative_hp_lost, &policy);
        sides.push(json!({
            "kind": kind,
            "actIndex": s.static_ctx.act_index,
            "mapCol": s.static_ctx.map_col,
            "mapRow": s.static_ctx.map_row,
            "won": f.metric_won,
            "finalHp": f.final_hp,
            "potionsUsed": f.potions_used,
            "adjustedFinalHp": f.adjusted_final_hp,
            "replayOk": f.replay.ok,
            "nodes": resp.nodes_expanded,
            "actions": resp.actions.len(),
        }));
        routes.push(resp.actions);
    }
    let same_route = routes[0] == routes[1];
    let same_outcome = sides[0]["adjustedFinalHp"] == sides[1]["adjustedFinalHp"] && sides[0]["won"] == sides[1]["won"];
    let v = json!({ "root": sides[0], "host": sides[1], "sameRoute": same_route, "sameOutcome": same_outcome });
    println!(
        "fidelity: 根 {} / 宿主 {}（幕 {}→{}）同路线 {same_route} 同结局 {same_outcome}",
        sides[0]["adjustedFinalHp"], sides[1]["adjustedFinalHp"], sides[0]["actIndex"], sides[1]["actIndex"]
    );
    if let Some(p) = json_out {
        std::fs::write(&p, serde_json::to_string_pretty(&v).map_err(|e| e.to_string())? + "\n").map_err(|e| format!("写入 {p}: {e}"))?;
    }
    Ok(())
}

fn audit_mode(
    root_path: &str,
    teacher_path: &str,
    name: &str,
    policy_file: Option<&str>,
    tolerance: i32,
    refine: bool,
    json_out: Option<String>,
) -> Result<(), String> {
    let (root, kind) = load_any_root(root_path)?;
    let v: Value =
        serde_json::from_slice(&crate::read_file(teacher_path)?).map_err(|e| format!("{teacher_path}: JSON 解析失败: {e}"))?;
    let r = v
        .get("roots")
        .and_then(Value::as_array)
        .and_then(|a| a.iter().find(|r| r.get("name").and_then(Value::as_str) == Some(name)))
        .ok_or_else(|| format!("{teacher_path}: 找不到根 {name}"))?;
    let key = if kind == "hostRequest" { "hostActions" } else { "actions" };
    let acts = r.get(key).ok_or_else(|| format!("{teacher_path}: 根 {name} 没有 {key}"))?;
    let actions: Vec<PlannedAction> =
        serde_json::from_value(acts.clone()).map_err(|e| format!("{name}: {key} 解析失败: {e}"))?;
    let (policy, policy_value) =
        crate::policy::resolve(crate::bench::bench_base_policy(), policy_file, &crate::policy::CliOverrides::default())?;
    eprintln!("{name}（{kind}）: 参照 {} 个动作，被审策略束宽 {} 节点 {}", actions.len(), policy.beam_width, policy.max_nodes);
    // f 用默认口径 v2（与 sts2 audit-divergence 相同）
    let res = crate::audit::audit(name, &root, &actions, &policy, policy_value, tolerance, refine, outcome::MetricKind::V2)?;
    println!(
        "{name}: 参照 {} / 自己 {} / 遗憾 {} / 第一次达到 k={} 此后保持 k={} / 形状 {} / 求解 {} 次",
        res.reference_adjusted_final_hp,
        res.own_adjusted_final_hp,
        res.regret,
        res.analysis.first_reach,
        res.analysis.stay_from,
        res.shape,
        res.solves
    );
    if let Some(p) = json_out {
        let mut out = serde_json::to_value(&res).map_err(|e| format!("序列化失败: {e}"))?;
        if let Some(o) = out.as_object_mut() {
            o.insert("rootKind".to_owned(), Value::String(kind.to_owned()));
        }
        std::fs::write(&p, serde_json::to_string_pretty(&out).map_err(|e| e.to_string())? + "\n")
            .map_err(|e| format!("写入 {p}: {e}"))?;
    }
    Ok(())
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut pos = Vec::new();
    let mut json_out = None;
    let mut fid = false;
    let mut aud = false;
    let mut refine = true;
    let mut name: Option<String> = None;
    let mut tolerance = 0i32;
    let mut policy_file = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--fidelity" => fid = true,
            "--audit" => aud = true,
            "--no-refine" => refine = false,
            "--name" => name = Some(it.next().ok_or("--name 后面缺少根名")?.clone()),
            "--tolerance" => tolerance = crate::parse_num(a, it.next())?,
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--json-out" => json_out = Some(it.next().ok_or("--json-out 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("teacher-convert 不认识的参数: {s}\n\n{USAGE}")),
            s => pos.push(s.to_owned()),
        }
    }
    let [root_path, trace_path] = pos.as_slice() else {
        return Err(format!("需要两个文件参数\n\n{USAGE}"));
    };
    if fid {
        return fidelity(root_path, trace_path, policy_file.as_deref(), json_out);
    }
    if aud {
        let name = name.ok_or("--audit 需要 --name")?;
        return audit_mode(root_path, trace_path, &name, policy_file.as_deref(), tolerance, refine, json_out);
    }
    let (root, kind) = load_any_root(root_path)?;
    let traces = load_traces(trace_path)?;
    // 终局 v2 的计价策略：bench 基准 + --policy；根是宿主请求且 isNonFinalAct3Boss 为真时写进策略
    let (mut metric_policy, _) =
        crate::policy::resolve(crate::bench::bench_base_policy(), policy_file.as_deref(), &crate::policy::CliOverrides::default())?;
    if host_request_is_non_final_act3_boss(root_path)? {
        metric_policy.is_non_final_act3_boss = true;
    }
    let r = convert_with(&root, kind, &traces, &metric_policy);
    match &r.final_outcome {
        Some(f) => println!(
            "ok {}/{} 动作；终局 {} 生命 {} 用药 {} 折算 {}；补选 {} 跳过提示 {} Rust 未问的提示 {}",
            r.converted,
            r.total,
            if f.metric_won { "胜" } else { "负" },
            f.final_hp,
            f.potions_used,
            f.adjusted_final_hp,
            r.forced_choices,
            r.skipped_prompts,
            r.auto_resolved_prompts
        ),
        None => println!(
            "失败 第 {} 步（共 {}）：{}",
            r.fail_step.map_or(0, |x| x + 1),
            r.total,
            r.fail_reason.as_deref().unwrap_or("")
        ),
    }
    if let Some(p) = json_out {
        let text = serde_json::to_string_pretty(&r).map_err(|e| format!("序列化失败: {e}"))?;
        std::fs::write(&p, text + "\n").map_err(|e| format!("写入 {p}: {e}"))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 选择按「候选里同 ID 同升级的第几张」写成提示（来源次序记 −1，走候选次序那条路）。
    fn choice_tokens(s: &BattleState, a: &PlannedAction) -> Vec<HostChoiceTraceDto> {
        let (choices, mut sim) = (match a {
            PlannedAction::PlayCard { choices, .. }
            | PlannedAction::UsePotion { choices, .. }
            | PlannedAction::EndTurn { choices }
            | PlannedAction::TurnSetup { choices } => choices.clone().unwrap_or_default(),
        }, s.clone());
        if choices.is_empty() {
            return Vec::new();
        }
        let first = match a {
            PlannedAction::PlayCard { choices: _, card_handle, target_handle } => {
                let target = target_handle.map(|x| CreatureHandle(x as u32));
                CombatEngine::play_card(&mut sim, &Sts2Content, CardHandle(*card_handle as u32), target, &mut SmallVec::new())
            }
            PlannedAction::UsePotion { potion_slot, target_handle, .. } => {
                let target = target_handle.map(|x| CreatureHandle(x as u32));
                CombatEngine::use_potion(&mut sim, &Sts2Content, *potion_slot, target, &mut SmallVec::new())
            }
            _ => CombatEngine::end_player_turn(&mut sim, &Sts2Content),
        };
        let mut o = first.unwrap();
        let mut out = Vec::new();
        for sel in choices {
            let StepOutcome::NeedsChoice(req) = o else { break };
            let cards = sel
                .iter()
                .map(|&i| {
                    let h = req.candidates[i];
                    let c = sim.card(h).unwrap();
                    let occ = req.candidates[..i]
                        .iter()
                        .filter(|&&x| sim.card(x).is_some_and(|y| y.id == c.id && y.upgrade_level == c.upgrade_level))
                        .count() as i32;
                    sts2_combat_rs::host_wire::HostChoiceCardTokenDto {
                        card_id: c.id.model_entry().into(),
                        upgrade_level: c.upgrade_level,
                        option_occurrence: occ,
                        source_occurrence: -1,
                    }
                })
                .collect();
            out.push(HostChoiceTraceDto { timing: "Action".into(), source_id: req.source_id.to_string(), source_pile: "None".into(), cards });
            o = CombatEngine::resume_choice(&mut sim, &Sts2Content, &sel).unwrap();
        }
        out
    }

    /// Rust 自己求解的路线 → 宿主轨迹形式（host_wire 的同一套规则）→ teacher-convert → 应得到同样的动作与结局。
    #[test]
    fn round_trips_own_solution_through_host_traces() {
        let path = format!("{}/../scenarios/silent-two-enemies.json", env!("CARGO_MANIFEST_DIR"));
        let sc: crate::scenario::Scenario = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        let root = crate::scenario::build(&sc).unwrap();
        let policy = sts2_search::SearchPolicy { beam_width: 10, max_nodes: 3000, time_budget_ms: 0, ..Default::default() };
        let resp = sts2_search::SearchEngine.solve_state(&root, &policy, &Sts2Content).unwrap();
        // 用 Rust 自己的状态造轨迹：牌按同 ID 次序、目标按 combatId（场景里可能没有 combatId，就按下标）。
        let mut s = root.clone();
        let mut traces = Vec::new();
        for a in &resp.actions {
            let mut t = HostActionTraceDto {
                turn: s.player.turn_number,
                kind: String::new(),
                card_id: String::new(),
                card_occurrence: 0,
                card_upgrade_level: 0,
                card_enchantment_id: String::new(),
                target_index: -1,
                target_combat_id: None,
                potion_id: String::new(),
                potion_slot: -1,
                choices: Vec::new(),
                flashed_relic_ids: Vec::new(),
                killed_enemy_combat_ids: Vec::new(),
            };
            match a {
                PlannedAction::PlayCard { card_handle, target_handle, .. } => {
                    let h = CardHandle(*card_handle as u32);
                    let card = s.card(h).unwrap();
                    t.kind = "PlayCard".into();
                    t.card_id = card.id.model_entry().into();
                    t.card_upgrade_level = card.upgrade_level;
                    t.card_occurrence = s
                        .player
                        .hand
                        .iter()
                        .take_while(|&&x| x != h)
                        .filter(|&&x| s.card(x).unwrap().id == card.id)
                        .count() as i32;
                    if let Some(th) = target_handle {
                        let ch = CreatureHandle(*th as u32);
                        t.target_index = s.enemy_handles.iter().position(|&x| x == ch).unwrap() as i32;
                        t.target_combat_id = s.creature(ch).and_then(|c| c.combat_id);
                    }
                }
                PlannedAction::UsePotion { potion_slot, potion_id, target_handle, .. } => {
                    t.kind = "UsePotion".into();
                    t.potion_slot = *potion_slot as i32;
                    t.potion_id = potion_id.model_entry().into();
                    if let Some(th) = target_handle {
                        let ch = CreatureHandle(*th as u32);
                        if let Some(pos) = s.enemy_handles.iter().position(|&x| x == ch) {
                            t.target_index = pos as i32;
                            t.target_combat_id = s.creature(ch).and_then(|c| c.combat_id);
                        }
                    }
                }
                PlannedAction::EndTurn { .. } => t.kind = "EndTurn".into(),
                other => panic!("测试场景不该有 {other:?}"),
            }
            t.choices = choice_tokens(&s, a);
            outcome::apply(&mut s, a).unwrap();
            traces.push(t);
        }
        let r = convert_with(&root, "root", &traces, &crate::bench::bench_base_policy());
        assert!(r.ok, "{:?}", r.fail_reason);
        assert_eq!(r.actions, resp.actions);
        let f = r.final_outcome.unwrap();
        assert!(f.replay.ok, "{:?}", f.replay.issues);
        assert_eq!(f.metric_won, resp.stats.won);
        assert_eq!(r.steps.len(), traces.len());
    }
}
