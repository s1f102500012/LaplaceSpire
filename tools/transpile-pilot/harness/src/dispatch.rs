//! 包装分发器：除出牌（OnPlay 与选牌后的续接）和 OnTurnEndInHand 外，全部原样委托给内核自带的 `Sts2Content`。
//! 由 `py/gen_dispatch.py` 从 `ContentDispatcher` 特质的签名机械生成，内核改了特质时重生成。
#![allow(clippy::all, unused_variables)]
use smallvec::SmallVec;
use sts2_kernel::content_dispatch::*;
use sts2_kernel::continuation::ChoiceRequest;
use sts2_kernel::state::PowerInst;
use sts2_kernel::{BattleState, CardHandle, CreatureHandle, KernelError};
use sts2_types::*;

use crate::Routed;

impl ContentDispatcher for Routed {
    fn card_meta(&self, id: CardId) -> Result<&'static CardMeta, KernelError> {
        self.inner.card_meta(id)
    }
    fn power_meta(&self, id: PowerId) -> Result<&'static PowerMeta, KernelError> {
        self.inner.power_meta(id)
    }
    fn relic_meta(&self, id: RelicId) -> Result<&'static RelicMeta, KernelError> {
        self.inner.relic_meta(id)
    }
    fn potion_meta(&self, id: PotionId) -> Result<&'static PotionMeta, KernelError> {
        self.inner.potion_meta(id)
    }
    fn monster_meta(&self, id: MonsterId) -> Result<&'static MonsterMeta, KernelError> {
        self.inner.monster_meta(id)
    }
    fn orb_meta(&self, id: OrbId) -> Result<&'static OrbMeta, KernelError> {
        self.inner.orb_meta(id)
    }
    fn card_is_playable(&self, state: &BattleState, card: CardHandle) -> Result<bool, KernelError> {
        self.inner.card_is_playable(state, card)
    }
    fn card_on_play(
        &self,
        state: &mut BattleState,
        ctx: &CardPlayContext,
        choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        self.on_play_routed(state, ctx, choice_queue, resume_step)
    }
    fn card_on_play_resume_after_select(
        &self,
        state: &mut BattleState,
        ctx: &CardPlayContext,
        selected: &[CardHandle],
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        self.resume_routed(state, ctx, selected, resume_step)
    }
    fn card_on_upgrade(&self, state: &mut BattleState, card: CardHandle) -> Result<(), KernelError> {
        self.inner.card_on_upgrade(state, card)
    }
    fn card_on_downgrade(&self, state: &mut BattleState, card: CardHandle) -> Result<(), KernelError> {
        self.inner.card_on_downgrade(state, card)
    }
    fn card_on_turn_end_in_hand(
        &self,
        state: &mut BattleState,
        card: CardHandle,
    ) -> Result<(), KernelError> {
        self.turn_end_routed(state, card)
    }
    fn card_resolved_type(
        &self,
        state: &BattleState,
        card: CardHandle,
    ) -> Result<CardType, KernelError> {
        self.inner.card_resolved_type(state, card)
    }
    fn card_resolved_target_type(
        &self,
        state: &BattleState,
        card: CardHandle,
    ) -> Result<TargetType, KernelError> {
        self.inner.card_resolved_target_type(state, card)
    }
    fn card_default_result_location(
        &self,
        state: &BattleState,
        card: CardHandle,
        is_auto_play: bool,
    ) -> Result<Option<(PileType, CardPilePosition)>, KernelError> {
        self.inner.card_default_result_location(state, card, is_auto_play)
    }
    fn card_thrash_damage_variable(
        &self,
        state: &BattleState,
        card: CardHandle,
    ) -> Result<Dec, KernelError> {
        self.inner.card_thrash_damage_variable(state, card)
    }
    fn card_comparison_base_values(
        &self,
        state: &BattleState,
        card: CardHandle,
    ) -> Result<SmallVec<[(&'static str, Dec); 4]>, KernelError> {
        self.inner.card_comparison_base_values(state, card)
    }
    fn monster_initial_hp_range(
        &self,
        state: &BattleState,
        monster_id: MonsterId,
    ) -> Result<(i32, i32), KernelError> {
        self.inner.monster_initial_hp_range(state, monster_id)
    }
    fn monster_setup_for_combat(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
    ) -> Result<(), KernelError> {
        self.inner.monster_setup_for_combat(state, creature)
    }
    fn monster_after_added_to_room(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
    ) -> Result<(), KernelError> {
        self.inner.monster_after_added_to_room(state, creature)
    }
    fn monster_roll_move(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
    ) -> Result<(), KernelError> {
        self.inner.monster_roll_move(state, creature)
    }
    fn monster_perform_move(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
    ) -> Result<(), KernelError> {
        self.inner.monster_perform_move(state, creature)
    }
    fn monster_resume_move_choice(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
        selected: &[CardHandle],
    ) -> Result<(), KernelError> {
        self.inner.monster_resume_move_choice(state, creature, selected)
    }
    fn monster_attack_intent_hits(
        &self,
        state: &BattleState,
        creature: CreatureHandle,
    ) -> Result<SmallVec<[(Dec, i32); 2]>, KernelError> {
        self.inner.monster_attack_intent_hits(state, creature)
    }
    fn monster_intends_attack(
        &self,
        state: &BattleState,
        creature: CreatureHandle,
    ) -> Result<bool, KernelError> {
        self.inner.monster_intends_attack(state, creature)
    }
    fn orb_passive(
        &self,
        state: &mut BattleState,
        orb_idx: usize,
        target: Option<CreatureHandle>,
    ) -> Result<SmallVec<[CreatureHandle; 4]>, KernelError> {
        self.inner.orb_passive(state, orb_idx, target)
    }
    fn orb_evoke(
        &self,
        state: &mut BattleState,
        orb_idx: usize,
    ) -> Result<SmallVec<[CreatureHandle; 4]>, KernelError> {
        self.inner.orb_evoke(state, orb_idx)
    }
    fn orb_before_turn_end(&self, state: &mut BattleState, orb_idx: usize) -> Result<(), KernelError> {
        self.inner.orb_before_turn_end(state, orb_idx)
    }
    fn orb_after_turn_start(&self, state: &mut BattleState, orb_idx: usize) -> Result<(), KernelError> {
        self.inner.orb_after_turn_start(state, orb_idx)
    }
    fn potion_on_use(
        &self,
        state: &mut BattleState,
        potion_id: PotionId,
        target: Option<CreatureHandle>,
        choice_queue: &mut SmallVec<[Vec<usize>; 2]>,
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        self.inner.potion_on_use(state, potion_id, target, choice_queue, resume_step)
    }
    fn potion_on_use_resume_after_select(
        &self,
        state: &mut BattleState,
        potion_id: PotionId,
        target: Option<CreatureHandle>,
        selected: &[CardHandle],
        resume_step: u8,
    ) -> Result<CardPlayOutcome, KernelError> {
        self.inner.potion_on_use_resume_after_select(state, potion_id, target, selected, resume_step)
    }
    fn resume_hook_choice(
        &self,
        state: &mut BattleState,
        listener: HookListener,
        slot: HookSlot,
        selected: &[CardHandle],
    ) -> Result<HookResult, KernelError> {
        self.inner.resume_hook_choice(state, listener, slot, selected)
    }
    fn resume_auto_post_play_power(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
        power_id: PowerId,
        remaining_iterations: i32,
    ) -> Result<(), KernelError> {
        self.inner.resume_auto_post_play_power(state, creature, power_id, remaining_iterations)
    }
    fn enchantment_on_play(
        &self,
        state: &mut BattleState,
        card: CardHandle,
        ctx: &CardPlayContext,
    ) -> Result<(), KernelError> {
        self.inner.enchantment_on_play(state, card, ctx)
    }
    fn affliction_on_play(
        &self,
        state: &mut BattleState,
        card: CardHandle,
        ctx: &CardPlayContext,
    ) -> Result<(), KernelError> {
        self.inner.affliction_on_play(state, card, ctx)
    }
    fn enchantment_play_count(
        &self,
        state: &BattleState,
        card: CardHandle,
        play_count: i32,
    ) -> Result<i32, KernelError> {
        self.inner.enchantment_play_count(state, card, play_count)
    }
    fn enchantment_damage_additive(
        &self,
        state: &BattleState,
        card: CardHandle,
        amount: Dec,
        props: ValueProp,
    ) -> Result<Dec, KernelError> {
        self.inner.enchantment_damage_additive(state, card, amount, props)
    }
    fn enchantment_damage_multiplicative(
        &self,
        state: &BattleState,
        card: CardHandle,
        amount: Dec,
        props: ValueProp,
    ) -> Result<Dec, KernelError> {
        self.inner.enchantment_damage_multiplicative(state, card, amount, props)
    }
    fn enchantment_should_start_at_bottom(&self, id: EnchantmentId) -> Result<bool, KernelError> {
        self.inner.enchantment_should_start_at_bottom(id)
    }
    fn enchantment_modify_shuffle_order(
        &self,
        state: &BattleState,
        card: CardHandle,
        cards: &mut [CardHandle],
        is_initial_shuffle: bool,
    ) -> Result<(), KernelError> {
        self.inner.enchantment_modify_shuffle_order(state, card, cards, is_initial_shuffle)
    }
    fn power_should_remove_due_to_amount(
        &self,
        power: &PowerInst,
    ) -> Result<bool, KernelError> {
        self.inner.power_should_remove_due_to_amount(power)
    }
    fn category_hook_masks(&self) -> Option<CategoryHookMasks> {
        self.inner.category_hook_masks()
    }
    fn hook_mask_tables(&self) -> Option<&'static HookMaskTableView> {
        self.inner.hook_mask_tables()
    }
    fn card_rollout_profile(&self, id: CardId) -> CardRolloutProfile {
        self.inner.card_rollout_profile(id)
    }
    fn card_hook_mask(&self, id: CardId) -> Result<HookMask, KernelError> {
        self.inner.card_hook_mask(id)
    }
    fn power_hook_mask(&self, id: PowerId) -> Result<HookMask, KernelError> {
        self.inner.power_hook_mask(id)
    }
    fn relic_hook_mask(&self, id: RelicId) -> Result<HookMask, KernelError> {
        self.inner.relic_hook_mask(id)
    }
    fn potion_hook_mask(&self, id: PotionId) -> Result<HookMask, KernelError> {
        self.inner.potion_hook_mask(id)
    }
    fn monster_hook_mask(&self, id: MonsterId) -> Result<HookMask, KernelError> {
        self.inner.monster_hook_mask(id)
    }
    fn orb_hook_mask(&self, id: OrbId) -> Result<HookMask, KernelError> {
        self.inner.orb_hook_mask(id)
    }
    fn enchantment_hook_mask_for_card(
        &self,
        state: &BattleState,
        card: CardHandle,
        id: EnchantmentId,
    ) -> Result<HookMask, KernelError> {
        self.inner.enchantment_hook_mask_for_card(state, card, id)
    }
    fn affliction_hook_mask_for_card(
        &self,
        state: &BattleState,
        card: CardHandle,
        id: AfflictionId,
    ) -> Result<HookMask, KernelError> {
        self.inner.affliction_hook_mask_for_card(state, card, id)
    }
    fn listener_hook_mask(
        &self,
        state: &BattleState,
        listener: HookListener,
    ) -> Result<HookMask, KernelError> {
        self.inner.listener_hook_mask(state, listener)
    }
    fn dispatch_power_hook_resolved(
        &self,
        state: &mut BattleState,
        creature: CreatureHandle,
        power_idx: usize,
        power: PowerInst,
        owner_side: CombatSide,
        slot: HookSlot,
        args: &HookArgs<'_>,
    ) -> Result<HookResult, KernelError> {
        self.inner.dispatch_power_hook_resolved(state, creature, power_idx, power, owner_side, slot, args)
    }
    fn dispatch_hook(
        &self,
        state: &mut BattleState,
        listener: HookListener,
        slot: HookSlot,
        args: &HookArgs<'_>,
    ) -> Result<HookResult, KernelError> {
        self.inner.dispatch_hook(state, listener, slot, args)
    }
    fn check_should_allow_hitting_cached(
        &self,
        state: &mut BattleState,
        target: CreatureHandle,
        bits: u64,
        base: usize,
    ) -> Result<Option<bool>, KernelError> {
        self.inner.check_should_allow_hitting_cached(state, target, bits, base)
    }
    fn check_should_creature_be_removed_after_death_cached(
        &self,
        state: &mut BattleState,
        target: CreatureHandle,
        bits: u64,
        base: usize,
    ) -> Result<Option<bool>, KernelError> {
        self.inner.check_should_creature_be_removed_after_death_cached(state, target, bits, base)
    }
    fn apply_modify_damage_slots_cached(
        &self,
        state: &mut BattleState,
        target: Option<CreatureHandle>,
        dealer: Option<CreatureHandle>,
        damage: Dec,
        props: ValueProp,
        card_source: Option<CardHandle>,
        card_play: Option<CardPlayContext>,
        hook_type: sts2_kernel::hooks::ModifyDamageHookType,
    ) -> Result<Option<Dec>, KernelError> {
        self.inner.apply_modify_damage_slots_cached(state, target, dealer, damage, props, card_source, card_play, hook_type)
    }
    fn dispatch_void_flat_bits_cached(
        &self,
        state: &mut BattleState,
        bits: u64,
        slot: HookSlot,
        args: &HookArgs<'_>,
    ) -> Result<bool, KernelError> {
        self.inner.dispatch_void_flat_bits_cached(state, bits, slot, args)
    }
    fn dispatch_void_flat_multiword_cached(
        &self,
        state: &mut BattleState,
        slot: HookSlot,
        args: &HookArgs<'_>,
    ) -> Result<bool, KernelError> {
        self.inner.dispatch_void_flat_multiword_cached(state, slot, args)
    }
    fn apply_modify_hp_lost_slots_cached(
        &self,
        state: &mut BattleState,
        target: CreatureHandle,
        amount: Dec,
        props: ValueProp,
        dealer: Option<CreatureHandle>,
        card_source: Option<CardHandle>,
        phase: sts2_kernel::hooks::HpLossPhase,
    ) -> Result<Option<(Dec, SmallVec<[HookListener; 4]>)>, KernelError> {
        self.inner.apply_modify_hp_lost_slots_cached(state, target, amount, props, dealer, card_source, phase)
    }
    fn apply_modify_block_slots_cached(
        &self,
        state: &mut BattleState,
        target: CreatureHandle,
        block: Dec,
        props: ValueProp,
        card_source: Option<CardHandle>,
        card_play: Option<CardPlayContext>,
    ) -> Result<Option<(Dec, SmallVec<[HookListener; 4]>)>, KernelError> {
        self.inner.apply_modify_block_slots_cached(state, target, block, props, card_source, card_play)
    }
}
