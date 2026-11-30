// 生成代码样例（py/gen.py 的输出片段）：on_play 的一个臂
        CardId::Zap => {
            if !rt::skip(CardId::Zap, 0) {
                rt::channel(state, content, OrbId::LightningOrb)?;
            }
            Ok(Some(CardPlayOutcome::default()))
        }
