//! 生成代码的运行时适配层（手写，一次写成、所有生成牌共用）。
//!
//! 每个函数对应 IR 里的一个游戏 API（见 `tools/transpile-pilot/api_map.tsv`）：
//! - 「一一对应」的只是薄包装，参数顺序贴近游戏 API；
//! - 「需适配」的在这里把游戏的调用形状换成内核的（拼几步、换数据来源）；
//! - 「无对应」的在这里按游戏语义 + 内核的数据表示补一份实现（与 `sts2-content` 里各文件私有的同名辅助等价）。
//!
//! 生成代码只调用这里和内核命令层，不调用 `sts2-content` 的卡牌代码。

use smallvec::SmallVec;
use std::borrow::Cow;
use sts2_kernel::commands::card_select::{self, SelectResult};
use sts2_kernel::commands::{block, card as card_cmd, card_factory, card_pile, damage, power};
use sts2_kernel::content_dispatch::CardPlayContext;
use sts2_kernel::{
    hooks, BattleState, CardHandle, ChoiceTiming, ContentDispatcher, CreatureHandle, DamageResult,
    FieldValue, KernelError, LocalEnergyModifier,
};
use sts2_types::{
    CardId, CardPilePosition, CardStaticFlags, CardType, Dec, LocalEnergyModifierKind, PileType,
    PowerId, RunRngType, ValueProp, generated_card_meta,
};

pub type Results = SmallVec<[DamageResult; 16]>;
pub type Cards = SmallVec<[CardHandle; 16]>;
pub type Creatures = SmallVec<[CreatureHandle; 8]>;

/// 变量值：基础值 + 每级升级增量 × 升级级数（OnUpgrade 的 UpgradeValueBy 每升一级执行一次）。
#[inline]
pub fn up(base: i32, delta: i32, lvl: i32) -> Dec {
    Dec::from_i32(base + delta * lvl)
}

/// 变异测试用：harness 设定 (牌, 变量序号) 后，该变量的值 +1，用来检验测试局面能不能发现数值错误。
pub static MUTATE: std::sync::Mutex<Option<(CardId, usize)>> = std::sync::Mutex::new(None);

#[inline]
pub fn up_at(id: CardId, slot: usize, base: i32, delta: i32, lvl: i32) -> Dec {
    let bump = MUTATE.lock().ok().and_then(|m| *m).is_some_and(|(c, s)| c == id && s == slot) as i32;
    Dec::from_i32(base + delta * lvl + bump)
}

/// 变异测试「删一条效果」：harness 设定 (牌, 效果序号) 后，该语句不执行。
pub static SKIP: std::sync::Mutex<Option<(CardId, usize)>> = std::sync::Mutex::new(None);

#[inline]
pub fn skip(id: CardId, idx: usize) -> bool {
    SKIP.lock().ok().and_then(|m| *m).is_some_and(|(c, s)| c == id && s == idx)
}

#[inline]
pub fn d(n: i32) -> Dec {
    Dec::from_i32(n)
}

#[inline]
pub fn to_i32(x: Dec) -> Result<i32, KernelError> {
    Ok(x.to_i32_trunc()?)
}

#[inline]
pub fn len(n: usize) -> Dec {
    Dec::from_i32(n as i32)
}

pub fn require_target(ctx: &CardPlayContext) -> Result<CreatureHandle, KernelError> {
    ctx.target
        .ok_or_else(|| KernelError::InvalidAction("cardPlay.Target is null".to_owned()))
}

// ---------------------------------------------------------------- 攻击、格挡、伤害、能力

/// DamageCmd.Attack(dmg).FromCard(this, cardPlay).[Targeting|TargetingAllOpponents|TargetingRandomOpponents].WithHitCount(n).Execute()
pub fn attack(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    owner: CreatureHandle,
    ctx: &CardPlayContext,
    dmg: Dec,
    hits: i32,
    spec: damage::AttackTargetSpec,
) -> Result<Results, KernelError> {
    damage::AttackBuilder::from_card(owner, ctx.card, *ctx, dmg, spec)
        .with_hit_count(hits)
        .execute(state, content)
}

/// CreatureCmd.GainBlock(creature, amount, props, cardPlay)
pub fn gain_block(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    target: CreatureHandle,
    amount: Dec,
    props: ValueProp,
    ctx: &CardPlayContext,
) -> Result<Dec, KernelError> {
    block::gain_block(state, content, target, amount, props, Some(ctx.card), Some(*ctx))
}

/// CardPileCmd.Draw(ctx, n, player) → 抽到的牌
pub fn draw(state: &mut BattleState, content: &dyn ContentDispatcher, n: i32) -> Result<Cards, KernelError> {
    Ok(card_pile::draw(state, content, n, false)?.iter().copied().collect())
}

/// CreatureCmd.Damage(choiceContext, target, amount, props, cardSource, cardPlay)：来源取牌的主人
pub fn damage(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    target: CreatureHandle,
    amount: Dec,
    props: ValueProp,
    owner: CreatureHandle,
    ctx: &CardPlayContext,
) -> Result<Results, KernelError> {
    let r = damage::damage_targets(state, content, &[target], amount, props, Some(owner), Some(ctx.card), Some(*ctx))?;
    Ok(r.into_iter().collect())
}

/// PowerCmd.Apply<T>(choiceContext, target, amount, applier, cardSource) → 新/叠加实例的下标
pub fn apply_power(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    id: PowerId,
    target: CreatureHandle,
    amount: Dec,
    applier: Option<CreatureHandle>,
    card: Option<CardHandle>,
) -> Result<Option<usize>, KernelError> {
    power::apply(state, content, id, target, amount, applier, card)
}

/// CreatureCmd.Damage 的完整形式（dealer、cardSource、cardPlay 都按 IR 里的实参传；生成器负责按 C# 重载补 dealer）
#[allow(clippy::too_many_arguments)]
pub fn damage_ex(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    target: CreatureHandle,
    amount: Dec,
    props: ValueProp,
    dealer: Option<CreatureHandle>,
    card: Option<CardHandle>,
    play: Option<CardPlayContext>,
) -> Result<Results, KernelError> {
    let r = damage::damage_targets(state, content, &[target], amount, props, dealer, card, play)?;
    Ok(r.into_iter().collect())
}

/// PowerModel.IncrementSelfDamage()（CrimsonMantlePower / InfernoPower 各自的实现，见内容包辅助）
pub fn increment_self_damage(
    state: &mut BattleState,
    owner: CreatureHandle,
    id: PowerId,
    idx: Option<usize>,
) -> Result<(), KernelError> {
    let Some(idx) = idx else { return Ok(()) };
    let Some(ph) = state.creature(owner).and_then(|c| c.powers.get(idx)).map(|p| p.handle) else {
        return Ok(());
    };
    match id {
        PowerId::CrimsonMantlePower => sts2_content::powers::batch_a_m::crimson_mantle_increment_self_damage(state, owner, ph),
        PowerId::InfernoPower => sts2_content::powers::batch_a_m::inferno_increment_self_damage(state, owner, ph),
        _ => Err(KernelError::unsupported("IncrementSelfDamage", format!("{id:?}"))),
    }
}

// ---------------------------------------------------------------- 状态查询

pub fn pile_cards(state: &BattleState, pile: PileType) -> Cards {
    let v = match pile {
        PileType::Hand => &state.player.hand,
        PileType::Draw => &state.player.draw,
        PileType::Discard => &state.player.discard,
        PileType::Exhaust => &state.player.exhaust,
        PileType::Play => &state.player.play,
        _ => return Cards::new(),
    };
    v.iter().copied().collect()
}

/// CombatState.HittableEnemies：活着、且 ShouldAllowHitting 允许的敌人
pub fn hittable_enemies(state: &mut BattleState, content: &dyn ContentDispatcher) -> Result<Creatures, KernelError> {
    let enemies: Creatures = SmallVec::from_slice(&state.enemy_handles);
    let mut out = Creatures::new();
    for eh in enemies {
        if state.creature(eh).is_some_and(|c| c.is_alive()) && hooks::should_allow_hitting(state, content, eh)? {
            out.push(eh);
        }
    }
    Ok(out)
}

pub fn has_power(state: &BattleState, h: CreatureHandle, id: PowerId) -> bool {
    state.creature(h).is_some_and(|c| c.powers.iter().any(|p| p.id == id))
}

pub fn power_amount(state: &BattleState, h: CreatureHandle, id: PowerId) -> Dec {
    Dec::from_i32(
        state
            .creature(h)
            .and_then(|c| c.powers.iter().find(|p| p.id == id))
            .map_or(0, |p| p.amount),
    )
}

pub fn is_alive(state: &BattleState, h: CreatureHandle) -> bool {
    state.creature(h).is_some_and(|c| c.is_alive())
}

pub fn block_of(state: &BattleState, h: CreatureHandle) -> Dec {
    Dec::from_i32(state.creature(h).map_or(0, |c| c.block))
}

pub fn card_type(state: &BattleState, content: &dyn ContentDispatcher, c: CardHandle) -> Result<CardType, KernelError> {
    if state.card(c).is_none() {
        return Ok(CardType::None);
    }
    content.card_resolved_type(state, c)
}

pub fn is_upgradable(state: &BattleState, content: &dyn ContentDispatcher, c: CardHandle) -> Result<bool, KernelError> {
    let Some(ci) = state.card(c) else { return Ok(false) };
    Ok(ci.upgrade_level < content.card_meta(ci.id)?.max_upgrade_level)
}

pub fn costs_x(state: &BattleState, content: &dyn ContentDispatcher, c: CardHandle) -> Result<bool, KernelError> {
    let Some(ci) = state.card(c) else { return Ok(false) };
    Ok(content.card_meta(ci.id)?.flags.contains(CardStaticFlags::IS_X_ENERGY_COST))
}

pub fn exhaust_count(state: &BattleState) -> Dec {
    len(state.player.exhaust.len())
}

/// CardModel.ResolveEnergyXValue()
pub fn resolve_x(content: &dyn ContentDispatcher, state: &mut BattleState, ctx: &CardPlayContext) -> Result<Dec, KernelError> {
    Ok(Dec::from_i32(hooks::modify_x_value(state, content, ctx.card, ctx.energy_value)?))
}

/// 战斗历史：本回合有没有 actor 消耗过牌（CardExhaustedEntry，HappenedThisTurn && Actor == actor）
pub fn history_exhausted_this_turn(state: &BattleState, _actor: CreatureHandle) -> bool {
    let tk = state.current_turn_key();
    state.semantic_history.exhausts.iter().any(|(t, _)| *t == tk)
}

/// 战斗历史：本回合 receiver 受到过未被格挡的伤害（DamageReceivedEntry，HappenedThisTurn && Receiver == r && UnblockedDamage > 0）
pub fn history_damage_received_this_turn(state: &BattleState, receiver: CreatureHandle) -> bool {
    state.damage_history.iter().any(|e| {
        e.receiver_creature_handle == receiver
            && e.unblocked_damage > 0
            && e.round_number == state.round_number
            && e.current_side == state.current_side
            && e.player_turn_numbers.len() == 1
            && e.player_turn_numbers[0] == state.player.turn_number
    })
}

/// 战斗历史：整场 receiver 受到未被格挡伤害的次数（DamageReceivedEntry 计数）
pub fn history_damage_received_count(state: &BattleState, receiver: CreatureHandle) -> Dec {
    let prior = if receiver == state.player.creature_handle {
        state.semantic_history.prior_player_unblocked_hits
    } else {
        0
    };
    Dec::from_i32(
        prior
            + state
                .damage_history
                .iter()
                .filter(|e| e.receiver_creature_handle == receiver && e.unblocked_damage > 0)
                .count() as i32,
    )
}

// ---------------------------------------------------------------- 牌的操作

/// CardModel.EnergyCost.AddUntilPlayed(amount)
pub fn energy_add_until_played(state: &mut BattleState, c: CardHandle, amount: i32) {
    if amount == 0 {
        return;
    }
    if let Some(ext) = state.card_ext_mut(c) {
        ext.push_local_energy_modifier(LocalEnergyModifier {
            kind: LocalEnergyModifierKind::AddUntilPlayed,
            amount,
            is_reduce_only: false,
        });
    }
}

/// CardModel.SetToFreeThisTurn() = EnergyCost.SetThisTurnOrUntilPlayed(0) + SetStarCostThisTurn(0)。
/// 依据游戏 `CardEnergyCost.SetThisTurnOrUntilPlayed`：只在 `cost != 0 || Canonical >= 0` 时加修正，
/// 其中 `Canonical = CostsX ? 0 : 规范费用`（X 费牌照加；规范费用为 −1 的不能打出的牌不加）。
/// `SetStarCostThisTurn` 无条件加一条临时星费。内核把两者分别存成牌上的覆盖字段 + 本地修正列表。
pub fn set_to_free_this_turn(state: &mut BattleState, c: CardHandle) {
    let Some(card) = state.card(c) else { return };
    let meta = generated_card_meta(card.id);
    let canonical = if meta.flags.contains(CardStaticFlags::IS_X_ENERGY_COST) { 0 } else { meta.canonical_energy_cost };
    if canonical >= 0 {
        if let Some(ci) = state.card_mut(c) {
            ci.temp_cost_override_this_turn_or_until_played = sts2_kernel::OptI16::some(0);
            state.mark_eot_card_cleanup_dirty();
        }
        if let Some(ext) = state.card_ext_mut(c) {
            ext.push_local_energy_modifier(LocalEnergyModifier {
                kind: LocalEnergyModifierKind::SetThisTurnOrUntilPlayed,
                amount: 0,
                is_reduce_only: false,
            });
        }
    }
    if let Some(ci) = state.card_mut(c) {
        ci.temp_star_cost_override_this_turn = sts2_kernel::OptI16::some(0);
        state.mark_eot_card_cleanup_dirty();
    }
}

/// CardModel.CreateClone()：克隆本体（复制品取其原件），清 ExhaustOnNextPlay；新牌未入堆
pub fn create_clone(state: &mut BattleState, orig_handle: CardHandle) -> Result<CardHandle, KernelError> {
    let orig = *state
        .card(orig_handle)
        .ok_or_else(|| KernelError::InvalidState("missing card to clone".to_owned()))?;
    if orig.pile == PileType::Deck {
        return Err(KernelError::InvalidAction("Cannot create a clone of a card that is not in a combat pile.".to_owned()));
    }
    let source_handle = if orig.temp_flags.contains(sts2_kernel::CardTempFlags::IS_DUPE) {
        orig.clone_of_handle.unwrap_or(orig_handle)
    } else {
        orig_handle
    };
    let source = *state
        .card(source_handle)
        .ok_or_else(|| KernelError::InvalidState("missing clone source card".to_owned()))?;
    let new_handle = CardHandle(state.next_card_handle);
    state.next_card_handle += 1;
    let ext_index = if let Some(mut ext) = state.card_ext(source.ext_index).cloned() {
        ext.strip_non_cloned_private_fields();
        let idx = state.card_extensions.len() as u32;
        state.card_extensions.push(ext);
        Some(idx)
    } else {
        None
    };
    let mut temp_flags = source.temp_flags;
    temp_flags.remove(sts2_kernel::CardTempFlags::EXHAUST_ON_NEXT_PLAY | sts2_kernel::CardTempFlags::IS_DUPE);
    state.push_card(sts2_kernel::CardInst {
        handle: new_handle,
        deck_card_handle: sts2_kernel::OptCardHandle::NONE,
        clone_of_handle: sts2_kernel::OptCardHandle::some(source_handle),
        floor_added_to_deck: sts2_kernel::OptI16::NONE,
        ext_index,
        temp_flags,
        pile: PileType::None,
        removed_from_state: false,
        transform_into_after_play: None,
        ..source
    });
    Ok(new_handle)
}

/// CombatState.CreateCard<T>(player)
pub fn create_card(state: &mut BattleState, content: &dyn ContentDispatcher, id: CardId) -> Result<CardHandle, KernelError> {
    card_pile::create_card_in_combat(state, content, id, 0)
}

/// CardPileCmd.AddGeneratedCardToCombat(card, pile, creator)：记生成 → 入堆 → AfterCardGeneratedForCombat
pub fn add_generated(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    c: CardHandle,
    pile: PileType,
    pos: CardPilePosition,
    creator: Option<CreatureHandle>,
) -> Result<(), KernelError> {
    if !state.is_in_progress {
        return Ok(());
    }
    card_pile::enter_combat(state, content, c, pile, pos, true)?;
    hooks::after_card_generated(state, content, c, creator)?;
    hooks::after_card_generated_for_combat(state, content, c, creator)?;
    Ok(())
}

/// CardPileCmd.Add(card, pile, position)
pub fn pile_add(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    c: CardHandle,
    pile: PileType,
    pos: CardPilePosition,
) -> Result<(), KernelError> {
    card_pile::add_and_notify(state, content, &[c], pile, pos)
}

pub fn rng_next_item(state: &mut BattleState, stream: RunRngType, items: &[CardHandle]) -> Option<CardHandle> {
    state.run_rngs.get_mut(stream).next_item(items).copied()
}

/// `CardPool.GetUnlockedCards` 的接收者：角色牌池（`Owner.Character.CardPool`）、`ModelDb.CardPool<ColorlessCardPool>`、`<FoolCardPool>`
#[derive(Clone, Copy)]
pub enum Pool {
    Character,
    Colorless,
    Fool,
}

/// CardFactory.GetDistinctForCombat / GetForCombat(player, 牌池.GetUnlockedCards(..).Where(pred), n, rng)：选 ID 后建牌（未入堆）。
/// 牌池按建局时折算的原始列表传给内核的 `get_*_for_combat_filtered`（它负责「能在战斗中生成、非基础/远古/事件」的筛选）。
pub fn factory_for_combat(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    pool: Pool,
    distinct: bool,
    n: usize,
    stream: RunRngType,
    pred: impl FnMut(CardId) -> bool,
) -> Result<Cards, KernelError> {
    let pool: SmallVec<[CardId; 128]> = match pool {
        Pool::Character => SmallVec::from_slice(card_factory::character_card_pool_raw(state)),
        Pool::Colorless => SmallVec::from_slice(card_factory::colorless_card_pool_raw(state)),
        Pool::Fool => SmallVec::from_slice(sts2_types::generated_ids::CARD_POOL_FOOL),
    };
    let ids = if distinct {
        card_factory::get_distinct_for_combat_filtered(state, &pool, n, stream, pred)
    } else {
        card_factory::get_for_combat_filtered(state, &pool, n, stream, pred)
    };
    if std::env::var("TP_TRACE").is_ok() {
        eprintln!("  factory n={n} -> {:?} in_progress={}", ids, state.is_in_progress);
    }
    let mut out = Cards::new();
    for id in ids {
        out.push(card_pile::create_card_in_combat(state, content, id, 0)?);
    }
    Ok(out)
}

// ---------------------------------------------------------------- 选牌（暂停/续接协议）

fn select(
    state: &BattleState,
    candidates: &[CardHandle],
    min: usize,
    max: usize,
    source: &'static str,
    pile: PileType,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
) -> Result<SelectResult, KernelError> {
    card_select::select_cards(state, candidates, min, max, ChoiceTiming::Action, Cow::Borrowed(source), pile, false, choice_queue)
}

/// CardSelectCmd.FromHand(prefs(min,max), …, filter)
pub fn select_from_hand(
    state: &BattleState,
    min: usize,
    max: usize,
    filter: impl Fn(&BattleState, CardHandle) -> Result<bool, KernelError>,
    source: &'static str,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
) -> Result<SelectResult, KernelError> {
    if hooks::is_over_or_ending(state) || state.player_creature().is_none_or(|c| c.is_dead()) {
        return Ok(SelectResult::Selected(SmallVec::new()));
    }
    let mut cands = Cards::new();
    for &h in &state.player.hand {
        if filter(state, h)? {
            cands.push(h);
        }
    }
    let max = max.min(cands.len()).max(min.min(cands.len()));
    let min = min.min(cands.len());
    select(state, &cands, min, max, source, PileType::Hand, choice_queue)
}

/// CardSelectCmd.FromHandForUpgrade
pub fn select_from_hand_for_upgrade(
    state: &BattleState,
    content: &dyn ContentDispatcher,
    source: &'static str,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
) -> Result<SelectResult, KernelError> {
    if hooks::is_over_or_ending(state) {
        return Ok(SelectResult::Selected(SmallVec::new()));
    }
    let mut cands = Cards::new();
    for &h in &state.player.hand {
        if is_upgradable(state, content, h)? {
            cands.push(h);
        }
    }
    select(state, &cands, 1, 1, source, PileType::Hand, choice_queue)
}

/// 游戏 `CardRarity` 的声明顺序（None, Basic, Common, Uncommon, Rare, Ancient, Event, Token, Status, Curse, Quest）。
/// 内核的 `CardRarity` 判别值顺序不同，排序时必须按游戏的顺序。
fn game_rarity_ordinal(r: sts2_types::CardRarity) -> u8 {
    use sts2_types::CardRarity as R;
    match r {
        R::None => 0,
        R::Basic => 1,
        R::Common => 2,
        R::Uncommon => 3,
        R::Rare => 4,
        R::Ancient => 5,
        R::Event => 6,
        R::Token => 7,
        R::Status => 8,
        R::Curse => 9,
        R::Quest => 10,
    }
}

/// CardSelectCmd.FromCombatPile(pile, prefs(min,max), filter)。
/// 游戏在抽牌堆上选时把候选按 `orderby x.Rarity, x` 排（稳定排序；`CardModel.CompareTo` 依次比 ModelId、升级级数、
/// 附魔、苦痛、费用、重放次数、变量值）。这里实现到「稀有度 → ModelId 序数比较 → 升级级数」，其余键相同时保持牌堆顺序。
pub fn select_from_combat_pile(
    state: &BattleState,
    content: &dyn ContentDispatcher,
    pile: PileType,
    min: usize,
    max: usize,
    filter: impl Fn(&BattleState, CardHandle) -> Result<bool, KernelError>,
    source: &'static str,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
) -> Result<SelectResult, KernelError> {
    let _ = content;
    if hooks::is_ending(state) || state.player_creature().is_none_or(|c| c.is_dead()) {
        return Ok(SelectResult::Selected(SmallVec::new()));
    }
    let mut cands = Cards::new();
    for h in pile_cards(state, pile) {
        if filter(state, h)? {
            cands.push(h);
        }
    }
    if pile == PileType::Draw && cands.len() > 1 {
        let key = |h: CardHandle| {
            let ci = state.card(h);
            let id = ci.map(|c| c.id);
            (
                id.map_or(0, |id| game_rarity_ordinal(generated_card_meta(id).rarity)),
                id.map_or("", |id| id.model_id_str()),
                ci.map_or(0, |c| c.upgrade_level),
            )
        };
        cands.sort_by(|&a, &b| key(a).cmp(&key(b)));
    }
    select(state, &cands, min, max, source, pile, choice_queue)
}

/// 内核在出牌末尾附加的私有记账（游戏里没有：游戏在 BeforeHandDraw 等钩子里查 `CardPlaysFinished` 历史，
/// 内核改为出牌时把回合号记在牌的私有字段里）。键名与值类型是内核约定。
pub fn kernel_after_play(state: &mut BattleState, c: CardHandle, id: CardId) {
    let turn = state.player.turn_number;
    let (key, v) = match id {
        CardId::Bolas => ("Bolas._playedOnTurnNumber", FieldValue::NullableInt(Some(turn))),
        CardId::ThrummingHatchet => ("ThrummingHatchet._playedOnTurnNumber", FieldValue::NullableInt(Some(turn))),
        CardId::Bounce => ("Bounce._lastFinishedPlayerTurn", FieldValue::Int(turn)),
        _ => return,
    };
    if let Some(ext) = state.card_ext_mut(c) {
        ext.private_fields.insert(Cow::Borrowed(key), v);
    }
}

// ---------------------------------------------------------------- 卡牌自身可变的变量

/// 游戏里 `base.DynamicVars.X.BaseValue += …` 改的是这张牌自己的变量；内核把它存在牌的私有字段里，
/// 键名是手写实现定的约定（不在游戏源码里），这里是唯一需要人工维护的对照。
pub fn card_var_key(id: CardId, var: &str) -> Option<&'static str> {
    match (id, var) {
        (CardId::Rampage, "Damage") => Some("Rampage._damage"),
        (CardId::Thrash, "Damage") => Some("Thrash._damage"),
        _ => None,
    }
}

pub fn card_var_get(state: &BattleState, c: CardHandle, key: &'static str, default: Dec) -> Dec {
    state
        .card(c)
        .and_then(|ci| state.card_ext(ci.ext_index))
        .and_then(|e| e.private_fields.get(key))
        .and_then(|fv| match fv {
            FieldValue::Decimal(d) => Some(*d),
            _ => None,
        })
        .unwrap_or(default)
}

pub fn card_var_set(state: &mut BattleState, c: CardHandle, key: &'static str, value: Dec) {
    if let Some(ext) = state.card_ext_mut(c) {
        ext.private_fields.insert(Cow::Borrowed(key), FieldValue::Decimal(value));
    }
}

/// PlayerCombatState.AllCards：五个战斗牌堆（手牌、抽牌、弃牌、消耗、打出）
pub fn all_combat_cards(state: &BattleState) -> Cards {
    let mut out = Cards::new();
    for pile in [&state.player.hand, &state.player.draw, &state.player.discard, &state.player.exhaust, &state.player.play] {
        out.extend(pile.iter().copied());
    }
    out
}

/// CardModel.Tags.Contains(tag)（本版本没有改标签的效果，取元数据）
pub fn card_has_tag(state: &BattleState, c: CardHandle, tag: sts2_types::CardTags) -> bool {
    state.card(c).is_some_and(|ci| generated_card_meta(ci.id).base_tags.contains(tag))
}

// ---------------------------------------------------------------- 角色机制（充能球、召唤物、星、铸造、小刀）

/// OrbCmd.Channel<T>(ctx, player)：内核 `orb::channel` 与游戏同构（无栏位角色先补 1 栏、满了先激发最前一个）
pub fn channel(state: &mut BattleState, content: &dyn ContentDispatcher, id: sts2_types::OrbId) -> Result<(), KernelError> {
    sts2_kernel::commands::orb::channel(state, content, id)
}

/// OrbCmd.AddSlots(player, n)
pub fn add_orb_slots(state: &mut BattleState, content: &dyn ContentDispatcher, n: i32) -> Result<(), KernelError> {
    sts2_kernel::commands::orb::add_slots(state, content, n)
}

/// OrbCmd.RemoveSlots(player, n)
pub fn remove_orb_slots(state: &mut BattleState, content: &dyn ContentDispatcher, n: i32) -> Result<(), KernelError> {
    sts2_kernel::commands::orb::remove_slots(state, content, n)
}

/// Player.IsOstyMissing = !IsOstyAlive（Osty.CheckMissingWithAnim 只多一个表现调用）
pub fn osty_missing(state: &BattleState) -> bool {
    !state.is_osty_alive()
}

/// Player.Osty（游戏里可为 null；生成代码只在确认存活后取）
pub fn osty(state: &BattleState) -> Result<CreatureHandle, KernelError> {
    state.osty_handle().ok_or_else(|| KernelError::InvalidState("Owner.Osty is null".to_owned()))
}

/// OstyCmd.Summon(ctx, player, amount, source)
pub fn summon_osty(state: &mut BattleState, content: &dyn ContentDispatcher, amount: Dec) -> Result<(), KernelError> {
    let _ = sts2_kernel::commands::osty::summon(state, content, amount)?;
    Ok(())
}

/// PlayerCmd.GainStars(amount, player)
pub fn gain_stars(state: &mut BattleState, content: &dyn ContentDispatcher, amount: Dec) -> Result<(), KernelError> {
    sts2_kernel::commands::gold::gain_stars(state, content, amount)
}

/// ForgeCmd.Forge(amount, player, source)
pub fn forge(state: &mut BattleState, content: &dyn ContentDispatcher, amount: Dec) -> Result<(), KernelError> {
    sts2_kernel::commands::forge::forge(state, content, amount)
}

/// Shiv.CreateInHand(owner, count, combat)：IsOverOrEnding 时不做；先建 count 张小刀，再按 AddGeneratedCardsToCombat 逐张入手牌（生成者 = owner）
pub fn shiv_create_in_hand(state: &mut BattleState, content: &dyn ContentDispatcher, count: i32) -> Result<Cards, KernelError> {
    let mut made = Cards::new();
    if count <= 0 || hooks::is_over_or_ending(state) {
        return Ok(made);
    }
    let owner = state.player.creature_handle;
    for _ in 0..count {
        made.push(create_card(state, content, CardId::Shiv)?);
    }
    for &c in &made {
        add_generated(state, content, c, PileType::Hand, CardPilePosition::Bottom, Some(owner))?;
    }
    Ok(made)
}

/// CreatureCmd.Kill(creature, source)
pub fn kill(state: &mut BattleState, content: &dyn ContentDispatcher, c: CreatureHandle, src: Option<CardHandle>) -> Result<(), KernelError> {
    sts2_kernel::commands::creature::kill(state, content, c, src)
}

/// CardCmd.Discard(ctx, cards) = DiscardAndDraw(cards, 0)：IsOverOrEnding 时不做
pub fn discard(state: &mut BattleState, content: &dyn ContentDispatcher, cards: &[CardHandle]) -> Result<(), KernelError> {
    if hooks::is_over_or_ending(state) {
        return Ok(());
    }
    card_cmd::discard_batch(state, content, cards)
}

/// OrbCmd.EvokeNext(ctx, player, dequeue)：有球时激发最前一个
pub fn evoke_next(state: &mut BattleState, content: &dyn ContentDispatcher, dequeue: bool) -> Result<(), KernelError> {
    sts2_kernel::commands::orb::evoke_next(state, content, dequeue)
}

/// OrbCmd.EvokeLast(ctx, player, dequeue)
pub fn evoke_last(state: &mut BattleState, content: &dyn ContentDispatcher, dequeue: bool) -> Result<(), KernelError> {
    sts2_kernel::commands::orb::evoke_last(state, content, dequeue)
}

/// CardCmd.TransformTo<T>(card) / 「CreateCard<T> + 升级 + CardCmd.Transform(card, 新牌)」：
/// 游戏在战斗结束中（IsEnding）什么也不做；内核 `transform_with_upgrade` 自己建新牌并原位替换
pub fn transform_to(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    original: CardHandle,
    id: CardId,
    upgrade_levels: i32,
) -> Result<Option<CardHandle>, KernelError> {
    if hooks::is_ending(state) {
        return Ok(None);
    }
    card_cmd::transform_with_upgrade(state, content, original, id, upgrade_levels)
}

/// Soul.Create(owner, n, combat)：建 n 张灵魂（未入堆）
pub fn create_cards(state: &mut BattleState, content: &dyn ContentDispatcher, id: CardId, n: i32) -> Result<Cards, KernelError> {
    let mut out = Cards::new();
    for _ in 0..n.max(0) {
        out.push(create_card(state, content, id)?);
    }
    Ok(out)
}

/// ArrowCmd.CreatureIsImpaledByPlayersArrow(creature, player)：有施加者是该玩家的 ImpaledPower 实例
pub fn impaled_by(state: &BattleState, c: CreatureHandle, player: CreatureHandle) -> bool {
    state.creature(c).is_some_and(|cr| cr.powers.iter().any(|p| p.id == PowerId::ImpaledPower && p.applier_handle == Some(player)))
}

/// CardModel.Keywords.Contains(kw)：当前关键词（含外部增删）
pub fn card_has_keyword(state: &mut BattleState, content: &dyn ContentDispatcher, c: CardHandle, kw: sts2_types::CardKeywords) -> Result<bool, KernelError> {
    card_pile::card_has_keyword(state, content, c, kw)
}

/// `OfType<牌类>()`：按牌的模型类筛选
pub fn card_id_is(state: &BattleState, c: CardHandle, id: CardId) -> bool {
    state.card(c).is_some_and(|ci| ci.id == id)
}

fn canonical_energy(state: &BattleState, c: CardHandle) -> i32 {
    state.card(c).map_or(-1, |ci| {
        let meta = generated_card_meta(ci.id);
        if meta.flags.contains(CardStaticFlags::IS_X_ENERGY_COST) { 0 } else { meta.canonical_energy_cost }
    })
}

/// CardEnergyCost.SetThisCombat / SetThisTurnOrUntilPlayed(cost, reduceOnly)：`cost != 0 || Canonical >= 0` 时加一条绝对费用修正。
/// 内核约定：非 reduceOnly 的修正同时写牌上的覆盖字段；reduceOnly 不是无条件覆盖，只进修正列表。
pub fn energy_set(state: &mut BattleState, c: CardHandle, kind: LocalEnergyModifierKind, cost: i32, reduce_only: bool) {
    if cost == 0 && canonical_energy(state, c) < 0 {
        return;
    }
    if !reduce_only {
        if let Some(ci) = state.card_mut(c) {
            match kind {
                LocalEnergyModifierKind::SetThisCombat => ci.temp_cost_override_this_combat = sts2_kernel::OptI16::some_clamped(cost),
                LocalEnergyModifierKind::SetThisTurnOrUntilPlayed => ci.temp_cost_override_this_turn_or_until_played = sts2_kernel::OptI16::some_clamped(cost),
                _ => {}
            }
        }
        if kind == LocalEnergyModifierKind::SetThisTurnOrUntilPlayed {
            state.mark_eot_card_cleanup_dirty();
        }
    }
    if let Some(ext) = state.card_ext_mut(c) {
        ext.push_local_energy_modifier(LocalEnergyModifier { kind, amount: cost, is_reduce_only: reduce_only });
    }
}

/// CardEnergyCost.AddThisCombat(amount, reduceOnly)：amount != 0 时加一条本场战斗的相对费用修正
pub fn energy_add_this_combat(state: &mut BattleState, c: CardHandle, amount: i32, reduce_only: bool) {
    if amount == 0 {
        return;
    }
    if let Some(ext) = state.card_ext_mut(c) {
        ext.push_local_energy_modifier(LocalEnergyModifier { kind: LocalEnergyModifierKind::AddThisCombat, amount, is_reduce_only: reduce_only });
    }
}

/// PowerModel.SkipNextDurationTick = v（PowerCmd.Apply 返回的实例）
pub fn power_set_skip_next_duration_tick(state: &mut BattleState, owner: CreatureHandle, idx: Option<usize>, v: bool) {
    let Some(idx) = idx else { return };
    if let Some(p) = state.creature_mut(owner).and_then(|c| c.powers.get_mut(idx)) {
        p.skip_next_duration_tick = v;
    }
}

// ---------------------------------------------------------------- 药水

/// OnUse 的 target 参数（游戏里可为 null，取 .Player 等会抛 NullReference；这里报错）
pub fn potion_target(target: Option<CreatureHandle>) -> Result<CreatureHandle, KernelError> {
    target.ok_or_else(|| KernelError::InvalidAction("potion target is null".to_owned()))
}

/// Creature.Player：单人战斗里只有玩家生物有 Player；别的生物返回 null（游戏里随后的用法会抛异常）
pub fn player_of(state: &BattleState, c: CreatureHandle) -> Result<(), KernelError> {
    if c == state.player.creature_handle {
        Ok(())
    } else {
        Err(KernelError::InvalidAction("Creature.Player is null".to_owned()))
    }
}

/// CreatureCmd.GainBlock(creature, amount, props, cardPlay: null)
pub fn gain_block_ex(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    target: CreatureHandle,
    amount: Dec,
    props: ValueProp,
    card: Option<CardHandle>,
    play: Option<CardPlayContext>,
) -> Result<Dec, KernelError> {
    block::gain_block(state, content, target, amount, props, card, play)
}

/// ArrowCmd.ShootArrowAtTarget(target, player, attackCommand, ctx)：attackCommand = Attack(dmg).FromArrow().FromCard(..).Targeting(t).WithHitCount(n)
#[allow(clippy::too_many_arguments)]
pub fn shoot_arrow_at_target(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    target: CreatureHandle,
    owner: CreatureHandle,
    ctx: &CardPlayContext,
    dmg: Dec,
    hits: i32,
    attack_target: CreatureHandle,
) -> Result<bool, KernelError> {
    let b = damage::AttackBuilder::from_card(owner, ctx.card, *ctx, dmg, damage::AttackTargetSpec::Single(attack_target))
        .with_hit_count(hits)
        .from_arrow();
    sts2_kernel::commands::arrow::shoot_arrow_at_target(state, content, target, b)
}

/// CardPileCmd.Add(IEnumerable<CardModel> cards, pile, position)：批量移动（内核 add_and_notify 本身接收一组牌）
pub fn pile_add_many(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    cs: &[CardHandle],
    pile: PileType,
    pos: CardPilePosition,
) -> Result<(), KernelError> {
    if cs.is_empty() {
        return Ok(());
    }
    card_pile::add_and_notify(state, content, cs, pile, pos)
}
