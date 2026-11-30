// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂
        CardId::AshenStrike => {
            let v_calculation_base = rt::up_at(CardId::AshenStrike, 0, 6, 0, lvl);
            let v_extra_damage = rt::up_at(CardId::AshenStrike, 1, 3, 1, lvl);
            let target = rt::require_target(ctx)?;
            let _ = rt::attack(state, content, owner, ctx, v_calculation_base.checked_add(v_extra_damage.checked_mul(rt::len(rt::pile_cards(state, PileType::Exhaust).len()))?)?, rt::to_i32(rt::d(1))?, AttackTargetSpec::Single(target))?;
            Ok(Some(CardPlayOutcome::default()))
        }

