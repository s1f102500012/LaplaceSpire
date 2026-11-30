// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂
        CardId::BulletTime => {
            for card in rt::pile_cards(state, PileType::Hand).clone() {
                if !(rt::costs_x(state, content, card)?) {
                    if !rt::skip(CardId::BulletTime, 0) {
                        rt::set_to_free_this_turn(state, card);
                    }
                }
            }
            if !rt::skip(CardId::BulletTime, 1) {
                rt::apply_power(state, content, PowerId::NoDrawPower, owner, rt::d(1), Some(owner), Some(ctx.card))?;
            }
            Ok(Some(CardPlayOutcome::default()))
        }
