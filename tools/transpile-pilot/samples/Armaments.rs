// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂与选牌后的续接臂
        CardId::Armaments => {
            let v_block = rt::up_at(CardId::Armaments, 0, 5, 0, lvl);
            if !rt::skip(CardId::Armaments, 0) {
                let _ = rt::gain_block(state, content, owner, v_block, ValueProp::MOVE, ctx)?;
            }
            if upg {
                for item in { let mut o = rt::Cards::new(); for c in rt::pile_cards(state, PileType::Hand) { if rt::is_upgradable(state, content, c)? { o.push(c); } } o }.clone() {
                    if !rt::skip(CardId::Armaments, 1) {
                        card_cmd::upgrade(state, content, item)?;
                    }
                }
                return Ok(Some(CardPlayOutcome::default()));
            }
            let cardModel: Option<CardHandle> = match rt::select_from_hand_for_upgrade(state, content, CardId::Armaments.model_id_str(), choice_queue)? {
                SelectResult::Selected(sel) => sel.first().copied(),
                SelectResult::NeedsChoice(req) => return Ok(Some(CardPlayOutcome::with_choice(req, 1))),
            };
            if let Some(cardModel) = cardModel {
                if !rt::skip(CardId::Armaments, 2) {
                    card_cmd::upgrade(state, content, cardModel)?;
                }
            }
            Ok(Some(CardPlayOutcome::default()))
        }

        (CardId::Armaments, 1) => {
            let v_block = rt::up_at(CardId::Armaments, 0, 5, 0, lvl);
            let cardModel: Option<CardHandle> = selected.first().copied();
            if let Some(cardModel) = cardModel {
                if !rt::skip(CardId::Armaments, 3) {
                    card_cmd::upgrade(state, content, cardModel)?;
                }
            }
            Ok(Some(CardPlayOutcome::default()))
        }
