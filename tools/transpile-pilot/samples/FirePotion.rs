// 生成代码样例：potion_on_use 的一个臂
        PotionId::FirePotion => {
            let v_damage = rt::d(20);
            let _ = rt::potion_target(target)?;
            let _ = rt::damage_ex(state, content, rt::potion_target(target)?, v_damage, ValueProp::UNPOWERED, Some(owner), None, None)?;
            Ok(Some(CardPlayOutcome::default()))
        }
