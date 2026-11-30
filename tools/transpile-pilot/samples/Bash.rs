// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂
        CardId::Bash => {
            let v_damage = rt::up_at(CardId::Bash, 0, 8, 2, lvl);
            let v_vulnerable_power = rt::up_at(CardId::Bash, 1, 2, 1, lvl);
            let target = rt::require_target(ctx)?;
            let _ = rt::attack(state, content, owner, ctx, v_damage, rt::to_i32(rt::d(1))?, AttackTargetSpec::Single(target))?;
            rt::apply_power(state, content, PowerId::VulnerablePower, target, v_vulnerable_power, owner, ctx.card)?;
            Ok(Some(CardPlayOutcome::default()))
        }

