// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂
        CardId::EvilEye => {
            let v_block = rt::up_at(CardId::EvilEye, 0, 8, 3, lvl);
            let blockGains = (if !(rt::history_exhausted_this_turn(state, owner)) { rt::d(1) } else { rt::d(2) });
            for i_n in rt::to_i32(rt::d(0))?..rt::to_i32(blockGains)? {
                let i = rt::d(i_n);
                if !rt::skip(CardId::EvilEye, 0) {
                    let _ = rt::gain_block(state, content, owner, v_block, ValueProp::MOVE, ctx)?;
                }
            }
            Ok(Some(CardPlayOutcome::default()))
        }
