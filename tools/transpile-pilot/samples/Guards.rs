// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂与选牌后的续接臂
        CardId::Guards => {
            let list: rt::Cards = match rt::select_from_hand(state, rt::to_i32(rt::d(0))? as usize, rt::to_i32(rt::d(999999999))? as usize, |_: &BattleState, _: CardHandle| -> Result<bool, KernelError> { Ok(true) }, CardId::Guards.model_id_str(), choice_queue)? {
                SelectResult::Selected(sel) => sel.iter().copied().collect(),
                SelectResult::NeedsChoice(req) => return Ok(Some(CardPlayOutcome::with_choice(req, 1))),
            };
            for item in list.clone() {
                if !rt::skip(CardId::Guards, 0) {
                    let _ = rt::transform_to(state, content, item, CardId::MinionSacrifice, if upg { 1 } else { 0 })?;
                }
            }
            Ok(Some(CardPlayOutcome::default()))
        }

        (CardId::Guards, 1) => {
            let list: rt::Cards = selected.iter().copied().collect();
            for item in list.clone() {
                if !rt::skip(CardId::Guards, 1) {
                    let _ = rt::transform_to(state, content, item, CardId::MinionSacrifice, if upg { 1 } else { 0 })?;
                }
            }
            Ok(Some(CardPlayOutcome::default()))
        }
