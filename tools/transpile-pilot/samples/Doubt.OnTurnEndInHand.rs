// 生成代码样例：on_turn_end_in_hand 的一个臂
        CardId::Doubt => {
            let v_weak_power = rt::up_at(CardId::Doubt, 0, 1, 0, lvl);
            let alreadyHasWeak = rt::has_power(state, owner, PowerId::WeakPower);
            let powerModel = rt::apply_power(state, content, PowerId::WeakPower, owner, v_weak_power, None, Some(this))?;
            if (powerModel.is_some() && !(alreadyHasWeak)) {
                rt::power_set_skip_next_duration_tick(state, owner, powerModel, true);
            }
            Ok(Some(()))
        }
