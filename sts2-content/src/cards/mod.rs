pub mod colorless_special;
pub mod defect;
pub mod fool;
pub mod ironclad;
pub mod necrobinder;
pub mod regent;
pub mod silent;
pub mod thrash_vars;

use smallvec::SmallVec;
use std::sync::LazyLock;
use sts2_kernel::content_dispatch::{CardPlayContext, CardPlayOutcome};
use sts2_kernel::{BattleState, CardHandle, ContentDispatcher, HookArgs, HookResult, KernelError};
use sts2_types::{
    card_partition, CardId, CardMeta, CardPartition, CardPilePosition, CardType, Dec, HookSlot,
    PileType, TargetType,
};

static CARD_META_BY_ID: LazyLock<[&'static CardMeta; CardId::COUNT]> = LazyLock::new(|| {
    std::array::from_fn(|idx| {
        let id: CardId = unsafe { core::mem::transmute(idx as u16) };
        match card_partition(id) {
            CardPartition::Ironclad => ironclad::card_meta(id),
            CardPartition::Silent => silent::card_meta(id),
            CardPartition::Defect => defect::card_meta(id),
            CardPartition::Regent => regent::card_meta(id),
            CardPartition::Necrobinder => necrobinder::card_meta(id),
            CardPartition::Fool => fool::card_meta(id),
            CardPartition::ColorlessSpecial => colorless_special::card_meta(id),
        }
        .expect("valid card meta")
    })
});

#[inline(always)]
pub fn card_meta(id: CardId) -> Result<&'static CardMeta, KernelError> {
    Ok(CARD_META_BY_ID[id as usize])
}

/// 这张牌此刻是否升级过（现读）。各角色 `on_play` 开头取的 `upg` 是打出那一刻的快照；原版的动态变量与
/// `IsUpgraded` 在用到时才读。打出途中 DampenPower 的施加者死去（攻击、伤害、充能球，或经由主宰 /
/// 巧手 / 加速者等钩子造成的伤害），Dampen 移除、这张牌当场重新升级，之后的效果按升级后算
/// （第十轮故障机器人、第十一轮其余角色）。
#[inline]
pub(crate) fn is_upgraded_now(state: &BattleState, card: CardHandle) -> bool {
    state.card(card).is_some_and(|c| c.upgrade_level > 0)
}

pub fn card_is_playable(state: &BattleState, card: CardHandle) -> Result<bool, KernelError> {
    let ci = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?;
    match ci.id {
        CardId::Clash => colorless_special::is_playable(state, card),
        CardId::GrandFinale => silent::is_playable(state, card),
        CardId::HighFive => necrobinder::is_playable(state, card),
        _ => Ok(true),
    }
}

pub fn card_on_play(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    ctx: &CardPlayContext,
    choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
    resume_step: u8,
) -> Result<CardPlayOutcome, KernelError> {
    let id = state
        .card(ctx.card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match card_partition(id) {
        CardPartition::Ironclad => ironclad::on_play(content, state, ctx, choice_queue, resume_step),
        CardPartition::Silent => silent::on_play(content, state, ctx, choice_queue, resume_step),
        CardPartition::Defect => defect::on_play(content, state, ctx, choice_queue, resume_step),
        CardPartition::Regent => regent::on_play(content, state, ctx, choice_queue, resume_step),
        CardPartition::Necrobinder => {
            necrobinder::on_play(content, state, ctx, choice_queue, resume_step)
        }
        CardPartition::Fool => fool::on_play(content, state, ctx, choice_queue, resume_step),
        CardPartition::ColorlessSpecial => {
            colorless_special::on_play(content, state, ctx, choice_queue, resume_step)
        }
    }
}

pub fn card_on_play_resume_after_select(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    ctx: &CardPlayContext,
    selected: &[CardHandle],
    resume_step: u8,
) -> Result<CardPlayOutcome, KernelError> {
    let id = state
        .card(ctx.card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match card_partition(id) {
        CardPartition::Ironclad => {
            ironclad::on_play_resume(content, state, ctx, selected, resume_step)
        }
        CardPartition::Silent => silent::on_play_resume(content, state, ctx, selected, resume_step),
        CardPartition::Defect => defect::on_play_resume(content, state, ctx, selected, resume_step),
        CardPartition::Regent => regent::on_play_resume(content, state, ctx, selected, resume_step),
        CardPartition::Necrobinder => {
            necrobinder::on_play_resume(content, state, ctx, selected, resume_step)
        }
        CardPartition::Fool => fool::on_play_resume(content, state, ctx, selected, resume_step),
        CardPartition::ColorlessSpecial => {
            colorless_special::on_play_resume(content, state, ctx, selected, resume_step)
        }
    }
}

pub fn card_on_upgrade(state: &mut BattleState, card: CardHandle) -> Result<(), KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match card_partition(id) {
        CardPartition::Ironclad => ironclad::on_upgrade(state, card),
        CardPartition::Silent => silent::on_upgrade(state, card),
        CardPartition::Defect => defect::on_upgrade(state, card),
        CardPartition::Regent => regent::on_upgrade(state, card),
        CardPartition::Necrobinder => necrobinder::on_upgrade(state, card),
        CardPartition::Fool => fool::on_upgrade(state, card),
        CardPartition::ColorlessSpecial => colorless_special::on_upgrade(state, card),
    }
}

/// 原版 `CardModel.DowngradeInternal`：动态变量整组换回规范值，再按剩余升级级数重放 `OnUpgrade`、调 `AfterDowngraded`。
/// 内核里以私有字段镜像动态变量的牌，在这里删掉那些字段，让读取处回到「规范值 + 升级级数」的缺省
/// （本函数在升级级数清零之前调用，读取发生在清零之后）。
///
/// 只收录核对过 `AfterDowngraded` 的牌（锤击 / 痛击见下方分支注释）：
/// - 遗传算法：`Increase` 回到规范 3；存档属性 `IncreasedBlock` / `CurrentBlock` 不动（第十轮，KNIGHTS_ELITE 的 DampenPower）。
/// - 爪击：`Increase` 回到规范 2；`Damage` 回到规范 3 再加回战斗中爪击累积的额外伤害（原版 `AfterDowngraded`）。
///   内核的 `Claw._damage` 是「规范 + 每级升级 1 + 累积」合在一起的值，所以减掉升级部分即可。
pub fn card_on_downgrade(state: &mut BattleState, card: CardHandle) -> Result<(), KernelError> {
    let (id, level) = state
        .card(card)
        .map(|c| (c.id, c.upgrade_level))
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?;
    let keys: &[&str] = match id {
        CardId::GeneticAlgorithm => &["GeneticAlgorithm._increase"],
        CardId::Claw => {
            if let Some(ext) = state.card_ext_mut(card) {
                if let Some(sts2_kernel::FieldValue::Decimal(d)) =
                    ext.private_fields.get("Claw._damage").cloned()
                {
                    ext.private_fields.insert(
                        std::borrow::Cow::Borrowed("Claw._damage"),
                        sts2_kernel::FieldValue::Decimal(d.checked_sub(sts2_types::Dec::from_i32(level))?),
                    );
                }
            }
            &["Claw._increase"]
        }
        // 第十一轮：锤击（Maul）与痛击（Thrash）的攻击后读值改成现读之后，降级也要还原，否则
        // 「降级时字段没动、重新升级又 +1 / +2」会让攻击之后现读到的值偏高。
        // - Maul：原版 AfterDowngraded 把 Damage 还原为规范 5 再加回 ExtraDamageFromMaulPlays，Increase 回到规范 2。
        //   内核 `Maul._damage` = 5 + 升级级数 + 累积，减掉升级部分；`_increase` 删掉，读取处回到「2 + 升级」。
        // - Thrash：原版 AfterDowngraded 把 Damage 还原为规范 4 再加回 ExtraDamage。内核 `Thrash._damage`
        //   = 4 + 每级 2 + 吞噬累积，减掉升级部分。
        CardId::Maul | CardId::Thrash => {
            let (key, per_level) = if id == CardId::Maul { ("Maul._damage", 1) } else { ("Thrash._damage", 2) };
            if let Some(ext) = state.card_ext_mut(card) {
                if let Some(sts2_kernel::FieldValue::Decimal(d)) = ext.private_fields.get(key).cloned() {
                    ext.private_fields.insert(
                        std::borrow::Cow::Borrowed(key),
                        sts2_kernel::FieldValue::Decimal(d.checked_sub(sts2_types::Dec::from_i32(level * per_level))?),
                    );
                }
            }
            if id == CardId::Maul {
                &["Maul._increase"]
            } else {
                &[]
            }
        }
        _ => return Ok(()),
    };
    if let Some(ext) = state.card_ext_mut(card) {
        for k in keys {
            ext.private_fields.remove(*k);
        }
    }
    Ok(())
}

pub fn card_comparison_base_values(
    state: &BattleState,
    card: CardHandle,
) -> Result<SmallVec<[(&'static str, Dec); 4]>, KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    if !sts2_kernel::ordering::card_has_dynamic_comparison_values(id) {
        return Ok(SmallVec::new());
    }
    match card_partition(id) {
        CardPartition::Ironclad => ironclad::comparison_base_values(state, card),
        CardPartition::Silent => silent::comparison_base_values(state, card),
        CardPartition::Defect => defect::comparison_base_values(state, card),
        CardPartition::Regent => regent::comparison_base_values(state, card),
        CardPartition::Necrobinder => necrobinder::comparison_base_values(state, card),
        CardPartition::Fool => fool::comparison_base_values(state, card),
        CardPartition::ColorlessSpecial => colorless_special::comparison_base_values(state, card),
    }
}

pub fn dispatch_hook(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    card: CardHandle,
    slot: HookSlot,
    args: &HookArgs<'_>,
) -> Result<HookResult, KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match card_partition(id) {
        CardPartition::Ironclad => ironclad::dispatch_hook(content, state, card, slot, args),
        CardPartition::Silent => silent::dispatch_hook(content, state, card, slot, args),
        CardPartition::Defect => defect::dispatch_hook(content, state, card, slot, args),
        CardPartition::Regent => regent::dispatch_hook(content, state, card, slot, args),
        CardPartition::Necrobinder => necrobinder::dispatch_hook(content, state, card, slot, args),
        CardPartition::Fool => fool::dispatch_hook(content, state, card, slot, args),
        CardPartition::ColorlessSpecial => {
            colorless_special::dispatch_hook(content, state, card, slot, args)
        }
    }
}

pub fn card_on_turn_end_in_hand(
    content: &dyn ContentDispatcher,
    state: &mut BattleState,
    card: CardHandle,
) -> Result<(), KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match card_partition(id) {
        CardPartition::Ironclad => ironclad::on_turn_end_in_hand(content, state, card),
        CardPartition::Silent => silent::on_turn_end_in_hand(content, state, card),
        CardPartition::Defect => defect::on_turn_end_in_hand(content, state, card),
        CardPartition::Regent => regent::on_turn_end_in_hand(content, state, card),
        CardPartition::Necrobinder => necrobinder::on_turn_end_in_hand(content, state, card),
        CardPartition::Fool => fool::on_turn_end_in_hand(content, state, card),
        CardPartition::ColorlessSpecial => {
            colorless_special::on_turn_end_in_hand(content, state, card)
        }
    }
}

#[inline]
pub fn card_resolved_type(state: &BattleState, card: CardHandle) -> Result<CardType, KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match id {
        CardId::MadScience => colorless_special::resolved_type(state, card),
        _ => Ok(CARD_META_BY_ID[id as usize].card_type),
    }
}

#[inline]
pub fn card_resolved_target_type(
    state: &BattleState,
    card: CardHandle,
) -> Result<TargetType, KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match id {
        CardId::Shiv | CardId::SovereignBlade | CardId::MadScience => {
            colorless_special::resolved_target_type(state, card)
        }
        _ => Ok(CARD_META_BY_ID[id as usize].target_type),
    }
}

/// 原版 Thrash.OnPlay：被消耗牌有 CalculatedDamage 时取 `Calculate(null)`，否则取 Damage、
/// 再否则取 OstyDamage 的当前基础值（不分角色）。铁甲战士分区自带完整表；其余分区只手写
/// CalculatedDamage 的牌，战斗中会改写 Damage 的牌（Claw、KinglyPunch、Maul 等）取比较值里的
/// 当前 Damage，剩下的查 `thrash_vars` 静态表（由 tools/gen_thrash_vars.py 生成）。
pub fn card_thrash_damage_variable(
    state: &BattleState,
    card: CardHandle,
) -> Result<Dec, KernelError> {
    let c = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?;
    let (id, upgrade_level) = (c.id, c.upgrade_level);
    let calculated = match card_partition(id) {
        CardPartition::Ironclad => return ironclad::thrash_damage_variable(state, card),
        CardPartition::Silent => silent::thrash_damage_variable(state, card)?,
        CardPartition::Defect => defect::thrash_damage_variable(state, card)?,
        CardPartition::Regent => regent::thrash_damage_variable(state, card)?,
        CardPartition::Necrobinder => necrobinder::thrash_damage_variable(state, card)?,
        CardPartition::Fool => fool::thrash_damage_variable(state, card)?,
        CardPartition::ColorlessSpecial => colorless_special::thrash_damage_variable(state, card)?,
    };
    if let Some(v) = calculated {
        return Ok(v);
    }
    if let Some(&(_, v)) = card_comparison_base_values(state, card)?
        .iter()
        .find(|(k, _)| *k == "Damage" || *k == "OstyDamage")
    {
        return Ok(v);
    }
    Ok(thrash_vars::static_damage_var(id, upgrade_level).unwrap_or(Dec::ZERO))
}

#[inline]
pub fn card_default_result_location(
    state: &BattleState,
    card: CardHandle,
    is_auto_play: bool,
) -> Result<Option<(PileType, CardPilePosition)>, KernelError> {
    let id = state
        .card(card)
        .ok_or_else(|| KernelError::InvalidState("missing card".to_owned()))?
        .id;
    match id {
        CardId::MourningBlow | CardId::TrickShot => {
            fool::default_result_location(state, card, is_auto_play)
        }
        _ => Ok(None),
    }
}

/// 原版 `CardModel.SetToFreeThisTurn`：`EnergyCost.SetThisTurnOrUntilPlayed(0)` +
/// `SetStarCostThisTurn(0)`。前者只在 `cost != 0 || Canonical >= 0` 时加修正
/// （X 费牌的 Canonical 记 0，照加；规范费用为 -1 的不能打出的牌不加）；后者无条件。
/// X 费牌的能量覆盖字段内核不写（X 费的费用不看本地修正，只按原版补上修正列表）。
pub fn set_to_free_this_turn(state: &mut BattleState, handle: CardHandle) {
    let Some(card) = state.card(handle) else {
        return;
    };
    let canonical = i32::from(card.canonical_base_energy_cost);
    let is_x = sts2_types::generated_card_meta(card.id)
        .flags
        .contains(sts2_types::CardStaticFlags::IS_X_ENERGY_COST);
    if is_x || canonical >= 0 {
        if !is_x {
            if let Some(c) = state.card_mut(handle) {
                c.temp_cost_override_this_turn_or_until_played = sts2_kernel::OptI16::some(0);
            }
        }
        if let Some(ext) = state.card_ext_mut(handle) {
            ext.push_local_energy_modifier(sts2_kernel::LocalEnergyModifier {
                kind: sts2_types::LocalEnergyModifierKind::SetThisTurnOrUntilPlayed,
                amount: 0,
                is_reduce_only: false,
            });
        }
    }
    if let Some(c) = state.card_mut(handle) {
        c.temp_star_cost_override_this_turn = sts2_kernel::OptI16::some(0);
    }
    state.mark_eot_card_cleanup_dirty();
}
