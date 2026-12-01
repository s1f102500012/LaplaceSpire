use crate::commands::{card_factory, card_pile};
use crate::content_dispatch::ContentDispatcher;
use crate::error::KernelError;
use crate::hooks;
use crate::state::{AfflictionInst, BattleState, CardHandle, CardTempFlags};
use smallvec::SmallVec;
use sts2_types::{AfflictionId, CardId, CardKeywords, CardPilePosition, PileType, RunRngType};

pub fn afflict(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
    affliction_id: AfflictionId,
    amount: i32,
) -> Result<bool, KernelError> {
    let Some((pile, is_same)) = state.card(card).map(|c| {
        (
            c.pile,
            c.affliction
                .as_ref()
                .is_some_and(|a| a.id == affliction_id),
        )
    }) else {
        return Ok(false);
    };
    if !matches!(pile, PileType::None | PileType::Deck) && hooks::is_over_or_ending_checked(state, content)? {
        return Ok(false);
    }
    if let Some(c) = state.card_mut(card) {
        if is_same {
            if let Some(existing) = &mut c.affliction {
                existing.amount += amount;
            }
        } else {
            c.affliction = Some(AfflictionInst {
                id: affliction_id,
                amount,
            });
        }
    }
    if !is_same
        && !state
            .hook_cache
            .cached_tables
            .is_some_and(|t| t.afflictions_self_card_entered_only)
    {
        state.invalidate_pile_hooks(crate::state::pile_dirty_bit(pile));
    }
    if affliction_id == AfflictionId::Bound && state.is_live_combat() {
        state.record_actor_event("BoundAfflicted");
    }
    Ok(true)
}

pub fn clear_affliction(state: &mut BattleState, card: CardHandle) {
    let dirty = if let Some(c) = state.card_mut(card) {
        let had = c.affliction.take().is_some();
        if had {
            crate::state::pile_dirty_bit(c.pile)
        } else {
            0
        }
    } else {
        0
    };
    if dirty != 0
        && !state
            .hook_cache
            .cached_tables
            .is_some_and(|t| t.afflictions_self_card_entered_only)
    {
        state.invalidate_pile_hooks(dirty);
    }
}

pub fn downgrade(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
) -> Result<(), KernelError> {
    if hooks::is_ending_checked(state, content)? {
        return Ok(());
    }
    downgrade_unchecked_not_ending(state, content, card)
}

pub fn downgrade_unchecked_not_ending(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
) -> Result<(), KernelError> {
    #[cfg(debug_assertions)]
    debug_assert!(!hooks::is_ending_checked(state, content)?);
    let Some(ci) = state.card(card) else {
        return Ok(());
    };
    if ci.upgrade_level <= 0 {
        return Err(KernelError::InvalidState(
            "Card is not upgraded.".to_owned(),
        ));
    }
    let meta = state.fast_card_meta(content, ci.id)?;
    content.card_on_downgrade(state, card)?;
    if let Some(c) = state.card_mut(card) {
        c.upgrade_level = 0;
        c.base_energy_cost = c.canonical_base_energy_cost;
        // 原版 CardModel.DowngradeInternal：本地关键词重建为「规范关键词 ∪ 外加 − 外减」，
        // 战斗中外加的关键词（如 MusicBox 复制品的虚无）不会因降级丢失。
        c.local_keywords = (meta.base_keywords | c.keywords_added_from_outside)
            & !c.keywords_removed_from_outside;
    }
    reapply_enchantment_after_downgrade(state, card);
    Ok(())
}

/// 原版 `DowngradeInternal` 末尾的 `Enchantment?.ModifyCard()` → `OnEnchant()`：降级把费用重置回规范费用后，
/// 附魔的 `OnEnchant` 再跑一遍。会改费用的只有 `TezcatarasEmber`（`EnergyCost.UpgradeBy(-GetWithModifiers(None))`，
/// 即基础费用归零、绝对型本地修正夹到 0）。其余附魔的 `OnEnchant` 只加 / 减关键词，降级重建本地关键词时
/// 已经靠「外加 / 外减」保留，不必重放；`Affliction?.AfterApplied()` 在原版里全是空实现（第九轮）。
fn reapply_enchantment_after_downgrade(state: &mut BattleState, card: CardHandle) {
    let is_ember = state
        .card(card)
        .and_then(|c| state.card_ext(c.ext_index))
        .and_then(|e| e.enchantment.as_ref())
        .is_some_and(|e| e.id == sts2_types::EnchantmentId::TezcatarasEmber);
    if !is_ember {
        return;
    }
    let Some(ci) = state.card(card).copied() else {
        return;
    };
    // `UpgradeBy`：X 费或加数为 0 时不动；新基础费用 = max(base + addend, 0) = 0。
    if ci.temp_flags.contains(CardTempFlags::COSTS_X_ENERGY) || ci.base_energy_cost == 0 {
        return;
    }
    let old_base = ci.base_energy_cost;
    if let Some(c) = state.card_mut(card) {
        c.base_energy_cost = 0;
        if old_base > 0 {
            // 与 `upgrade_unchecked_not_ending` 降费时同一口径：绝对型修正（内核拆成三个覆盖字段 + 扩展里的
            // 绝对型本地修正）大于新费用的夹到新费用。
            for f in [
                &mut c.temp_cost_override_this_turn,
                &mut c.temp_cost_override_this_turn_or_until_played,
                &mut c.temp_cost_override_this_combat,
            ] {
                if f.get().is_some_and(|v| v > 0) {
                    *f = crate::state::OptI16::some(0);
                }
            }
        }
    }
    if old_base > 0 && state.card(card).is_some_and(|c| c.ext_index.is_some()) {
        if let Some(ext) = state.card_ext_mut(card) {
            for m in &mut ext.local_energy_modifiers {
                if m.kind.is_absolute() && m.amount > 0 {
                    m.amount = 0;
                }
            }
        }
    }
}

/// 原版 `CardCmd.ApplyKeyword` → `CardModel.AddKeyword`（非升级途中）：加入本地关键词，
/// 同时记进「外加」、从「外减」里去掉。降级重建本地关键词时靠「外加」保留。
pub fn apply_keyword(state: &mut BattleState, card: CardHandle, kw: CardKeywords) {
    if let Some(c) = state.card_mut(card) {
        c.local_keywords.insert(kw);
        c.keywords_added_from_outside.insert(kw);
        c.keywords_removed_from_outside.remove(kw);
    }
}

/// 原版 `CardModel.IsTransformable`：带永恒（`!IsRemovable`，看全部关键词）的牌只有在牌组里才不能变化，
/// 战斗牌堆里的永恒牌可以变化。
pub fn is_transformable(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
    pile: PileType,
) -> Result<bool, KernelError> {
    Ok(pile != PileType::Deck || !card_pile::card_has_keyword(state, content, card, CardKeywords::ETERNAL)?)
}

pub fn transform(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    original: CardHandle,
    replacement_id: CardId,
) -> Result<Option<CardHandle>, KernelError> {
    transform_with_upgrade(state, content, original, replacement_id, 0)
}

pub fn transform_with_upgrade(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    original: CardHandle,
    replacement_id: CardId,
    upgrade_levels: i32,
) -> Result<Option<CardHandle>, KernelError> {
    if state.is_live_combat() && hooks::is_over_or_ending_checked(state, content)? {
        return Ok(None);
    }
    transform_with_upgrade_checked(state, content, original, replacement_id, upgrade_levels)
}

fn transform_with_upgrade_checked(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    original: CardHandle,
    replacement_id: CardId,
    upgrade_levels: i32,
) -> Result<Option<CardHandle>, KernelError> {
    #[cfg(debug_assertions)]
    debug_assert!(!(state.is_live_combat() && hooks::is_over_or_ending_checked(state, content)?));
    let Some(ci) = state.card(original) else {
        return Ok(None);
    };
    let pile = ci.pile;
    if pile == PileType::None {
        return Ok(None);
    }
    if !is_transformable(state, content, original, pile)? {
        return Err(KernelError::InvalidAction(
            "Eternal cards cannot be transformed.".to_owned(),
        ));
    }

    let original_index = match pile {
        PileType::Hand => state.player.hand.iter().position(|&h| h == original),
        PileType::Draw => state.player.draw.iter().position(|&h| h == original),
        PileType::Discard => state.player.discard.iter().position(|&h| h == original),
        PileType::Exhaust => state.player.exhaust.iter().position(|&h| h == original),
        PileType::Play => state.player.play.iter().position(|&h| h == original),
        PileType::Deck => state.player.deck.iter().position(|&h| h == original),
        PileType::None => None,
    }
    .ok_or_else(|| {
        KernelError::InvalidState("Original card not found in its assigned pile.".to_owned())
    })?;

    let tables = content.hook_mask_tables();
    let old_pile = state.remove_card_from_current_pile_with_tables(original, tables);
    if let Some(c) = state.card_mut(original) {
        c.removed_from_state = true;
    }
    let _ = old_pile;

    let rep = card_pile::create_card_in_combat(state, content, replacement_id, upgrade_levels)?;
    finish_transform_in_place(state, content, original, rep, pile, original_index, true)?;
    Ok(Some(rep))
}

/// 原版批量 `CardCmd.Transform(IEnumerable<CardTransformation>, ..)`：逐张记下当前下标后立即移除，
/// 全部移除后按（牌堆、下标）升序依次插回。后面的牌记的是前面的牌移除之后的下标，所以插回位置会前移，
/// 与逐张原位替换不同。
pub fn transform_batch_with_upgrade(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    originals: &[CardHandle],
    replacement_id: CardId,
    upgrade_levels: i32,
) -> Result<SmallVec<[CardHandle; 8]>, KernelError> {
    let mut reps = SmallVec::new();
    if originals.is_empty()
        || (state.is_live_combat() && hooks::is_over_or_ending_checked(state, content)?)
    {
        return Ok(reps);
    }
    let tables = content.hook_mask_tables();
    let mut removed: SmallVec<[(CardHandle, PileType, usize); 8]> = SmallVec::new();
    for &original in originals {
        let Some(ci) = state.card(original) else {
            continue;
        };
        let pile = ci.pile;
        if pile == PileType::None {
            continue;
        }
        if !is_transformable(state, content, original, pile)? {
            return Err(KernelError::InvalidAction(
                "Eternal cards cannot be transformed.".to_owned(),
            ));
        }
        let original_index = match pile {
            PileType::Hand => state.player.hand.iter().position(|&h| h == original),
            PileType::Draw => state.player.draw.iter().position(|&h| h == original),
            PileType::Discard => state.player.discard.iter().position(|&h| h == original),
            PileType::Exhaust => state.player.exhaust.iter().position(|&h| h == original),
            PileType::Play => state.player.play.iter().position(|&h| h == original),
            PileType::Deck => state.player.deck.iter().position(|&h| h == original),
            PileType::None => None,
        }
        .ok_or_else(|| {
            KernelError::InvalidState("Original card not found in its assigned pile.".to_owned())
        })?;
        state.remove_card_from_current_pile_with_tables(original, tables);
        if let Some(c) = state.card_mut(original) {
            c.removed_from_state = true;
        }
        removed.push((original, pile, original_index));
    }
    // 相邻的被移除牌会记下相同下标；原版 List.Sort 在 16 个元素以内走插入排序，相等键保持原顺序，这里用稳定排序
    removed.sort_by_key(|&(_, pile, idx)| (pile as u8, idx));
    for (original, pile, idx) in removed {
        let rep = card_pile::create_card_in_combat(state, content, replacement_id, upgrade_levels)?;
        finish_transform_in_place(state, content, original, rep, pile, idx, true)?;
        reps.push(rep);
    }
    Ok(reps)
}

pub fn transform_with_clone(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    original: CardHandle,
    source_to_clone: CardHandle,
) -> Result<Option<CardHandle>, KernelError> {
    if state.is_live_combat() && hooks::is_over_or_ending_checked(state, content)? {
        return Ok(None);
    }
    let Some(ci) = state.card(original) else {
        return Ok(None);
    };
    let pile = ci.pile;
    if pile == PileType::None {
        return Ok(None);
    }
    if !is_transformable(state, content, original, pile)? {
        return Err(KernelError::InvalidAction(
            "Eternal cards cannot be transformed.".to_owned(),
        ));
    }
    let original_index = match pile {
        PileType::Hand => state.player.hand.iter().position(|&h| h == original),
        PileType::Draw => state.player.draw.iter().position(|&h| h == original),
        PileType::Discard => state.player.discard.iter().position(|&h| h == original),
        PileType::Exhaust => state.player.exhaust.iter().position(|&h| h == original),
        PileType::Play => state.player.play.iter().position(|&h| h == original),
        PileType::Deck => state.player.deck.iter().position(|&h| h == original),
        PileType::None => None,
    }
    .ok_or_else(|| {
        KernelError::InvalidState("Original card not found in its assigned pile.".to_owned())
    })?;

    let tables = content.hook_mask_tables();
    let _old_pile = state.remove_card_from_current_pile_with_tables(original, tables);
    if let Some(c) = state.card_mut(original) {
        c.removed_from_state = true;
    }

    let rep = clone_card_instance(state, source_to_clone)?;
    finish_transform_in_place(state, content, original, rep, pile, original_index, false)?;
    Ok(Some(rep))
}

fn clone_card_instance(
    state: &mut BattleState,
    source: CardHandle,
) -> Result<CardHandle, KernelError> {
    let mut cloned = *state
        .card(source)
        .ok_or_else(|| KernelError::InvalidState("Missing source card to clone.".to_owned()))?;
    let src_ext = state.card_ext(cloned.ext_index).cloned();
    let new_handle = CardHandle(state.next_card_handle);
    state.next_card_handle += 1;
    cloned.handle = new_handle;
    cloned.deck_card_handle = crate::state::OptCardHandle::NONE;
    cloned.clone_of_handle = crate::state::OptCardHandle::some(source);
    cloned.temp_flags.remove(
        CardTempFlags::IS_DUPE | CardTempFlags::EXHAUST_ON_NEXT_PLAY,
    );
    cloned.pile = PileType::None;
    cloned.removed_from_state = false;
    cloned.transform_into_after_play = None;
    cloned.ext_index = src_ext.map(|mut ext| {
        ext.strip_non_cloned_private_fields();
        let idx = state.card_extensions.len();
        state.card_extensions.push(ext);
        idx as u32
    });
    state.push_card(cloned);
    Ok(new_handle)
}

fn finish_transform_in_place(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    _original: CardHandle,
    rep: CardHandle,
    pile: PileType,
    original_index: usize,
    skip_ending_and_new: bool,
) -> Result<(), KernelError> {
    if pile != PileType::Deck && state.is_live_combat() {
        if skip_ending_and_new {
            card_pile::enter_combat_at_index_unchecked_not_ending_new(
                state,
                content,
                rep,
                pile,
                original_index,
                true,
            )?;
        } else {
            card_pile::enter_combat_at_index(state, content, rep, pile, original_index, true)?;
        }
    } else {
        if pile == PileType::Deck {
            let floor_idx = state.static_ctx.act_index;
            if let Some(c) = state.card_mut(rep) {
                c.floor_added_to_deck = crate::state::OptI16::some_clamped(floor_idx);
            }
        }
        state.add_card_to_pile_at(rep, pile, Some(original_index));
        if pile == PileType::Deck {
            hooks::after_card_changed_piles(state, content, rep, PileType::None)?;
        }
    }

    let rep_pile = state.card(rep).map_or(PileType::None, |c| c.pile);
    if matches!(
        rep_pile,
        PileType::Draw | PileType::Hand | PileType::Discard | PileType::Exhaust | PileType::Play
    ) {
        hooks::after_card_generated_for_combat(
            state,
            content,
            rep,
            Some(state.player.creature_handle),
        )?;
    }
    Ok(())
}

pub fn transform_to_random(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    original: CardHandle,
    rng_type: RunRngType,
) -> Result<Option<CardHandle>, KernelError> {
    if state.is_live_combat() && hooks::is_over_or_ending_checked(state, content)? {
        return Ok(None);
    }
    let chosen = card_factory::pick_random_transformation_target(
        state,
        original,
        state.is_live_combat(),
        rng_type,
    )?;
    transform_with_upgrade_checked(state, content, original, chosen, 0)
}

pub fn upgrade(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
) -> Result<(), KernelError> {
    if hooks::is_ending_checked(state, content)? {
        return Ok(());
    }
    upgrade_unchecked_not_ending(state, content, card)
}

pub fn upgrade_unchecked_not_ending(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
) -> Result<(), KernelError> {
    #[cfg(debug_assertions)]
    debug_assert!(!hooks::is_ending_checked(state, content)?);
    let Some(ci) = state.card(card).copied() else {
        return Ok(());
    };
    let max_upgrade = state.fast_card_meta(content, ci.id)?.max_upgrade_level;
    if ci.upgrade_level < max_upgrade {
        let costs_x = ci.temp_flags.contains(CardTempFlags::COSTS_X_ENERGY);
        let old_base = ci.base_energy_cost;
        if let Some(c) = state.card_mut(card) {
            c.upgrade_level += 1;
        }
        content.card_on_upgrade(state, card)?;
        if !costs_x && old_base >= 0 {
            if let Some(c_after) = state.card(card).copied() {
                let new_base = c_after.base_energy_cost;
                if new_base >= 0 && new_base < old_base {
                    let nb_i32 = i32::from(new_base);
                    if let Some(c_mut) = state.card_mut(card) {
                        if let Some(v) = c_mut.temp_cost_override_this_turn.get() {
                            if v > nb_i32 {
                                c_mut.temp_cost_override_this_turn = crate::state::OptI16::some(nb_i32);
                            }
                        }
                        if let Some(v) = c_mut.temp_cost_override_this_turn_or_until_played.get() {
                            if v > nb_i32 {
                                c_mut.temp_cost_override_this_turn_or_until_played = crate::state::OptI16::some(nb_i32);
                            }
                        }
                        if let Some(v) = c_mut.temp_cost_override_this_combat.get() {
                            if v > nb_i32 {
                                c_mut.temp_cost_override_this_combat = crate::state::OptI16::some(nb_i32);
                            }
                        }
                    }
                    // 只在已有扩展时才去夹紧局部费用修正：card_ext_mut 遇到没有扩展的牌会先推一个空扩展，
                    // 空扩展不改变结算，却进搜索打包与去重键，导入时又被丢弃，造成同一状态两种编码。
                    let has_ext = state.card(card).is_some_and(|c| c.ext_index.is_some());
                    if has_ext {
                        if let Some(ext) = state.card_ext_mut(card) {
                            for m in &mut ext.local_energy_modifiers {
                                if m.kind.is_absolute() && m.amount > nb_i32 {
                                    m.amount = nb_i32;
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    Ok(())
}

pub fn apply_single_turn_retain(state: &mut BattleState, card: CardHandle) {
    if let Some(c) = state.card_mut(card) {
        c.temp_flags.insert(CardTempFlags::TEMPORARY_RETAIN_TURN);
        state.mark_eot_card_cleanup_dirty();
    }
}

pub fn apply_single_turn_sly(state: &mut BattleState, card: CardHandle) {
    if let Some(c) = state.card_mut(card) {
        c.temp_flags.insert(CardTempFlags::TEMPORARY_SLY_TURN);
        state.mark_eot_card_cleanup_dirty();
    }
}

pub fn discard_single(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    card: CardHandle,
) -> Result<(), KernelError> {
    discard_batch(state, content, &[card])
}

pub fn discard_batch(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    cards: &[CardHandle],
) -> Result<(), KernelError> {
    discard_and_draw(state, content, cards, 0)
}

/// 原版 `CardCmd.DiscardAndDraw`：逐张弃牌并触发 AfterCardDiscarded，然后抽 `draw_count` 张，
/// 最后才自动打出被弃掉的奇巧（Sly）牌——这时它们可能已经被洗回抽牌堆、甚至又被抽回手里。
/// 战斗正在结束或已结束时整体返回（原版开头判 `IsOverOrEnding`）：不移牌、不记弃牌、不抽、不自动打出。
pub fn discard_and_draw(
    state: &mut BattleState,
    content: &dyn ContentDispatcher,
    cards: &[CardHandle],
    draw_count: i32,
) -> Result<(), KernelError> {
    if cards.is_empty() || hooks::is_over_or_ending_checked(state, content)? {
        return Ok(());
    }
    let mut departed_hand = false;
    let mut sly_cards: SmallVec<[CardHandle; 8]> = SmallVec::new();
    for &h in cards {
        if state.card(h).is_some_and(|c| c.pile == PileType::Hand) {
            departed_hand = true;
            if card_pile::card_has_keyword(state, content, h, CardKeywords::SLY)? {
                sly_cards.push(h);
            }
        }
    }
    for &h in cards {
        card_pile::add_sync(state, h, PileType::Discard, CardPilePosition::Bottom);
        state.player.counters.cards_discarded_this_turn += 1;
        hooks::after_card_discarded(state, content, h)?;
    }
    if draw_count > 0 {
        let _ = card_pile::draw(state, content, draw_count, false)?;
    }
    card_pile::notify_hand_departure(state, content, departed_hand)?;
    if !sly_cards.is_empty() {
        crate::commands::autoplay::from_cards(state, content, &sly_cards, None, false)?;
    }
    Ok(())
}
