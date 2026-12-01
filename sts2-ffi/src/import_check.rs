//! 进战完整性的附加核对（不改变导入结果，只报告）：
//!
//! - 快照带来的随机生成池（`unlockedCharacterCards` / `unlockedColorlessCards` / `unlockedCurseCards` /
//!   `otherCharacterCards` / `tarotCards` / `unlockedPotions`）与内核自己的静态池逐张核对：
//!   - `poolExtra`：快照池里有、内核静态池里没有的成员（内核按快照池抽，但这张牌 / 药水不在原版该池里，
//!     说明快照来源或内核的池表有一边不对）；
//!   - `poolOrder`：快照池不是内核静态池按同一次序取的子序列（随机抽取按下标取，次序不同结果就不同）；
//!   - `poolMissing`：内核静态池有、快照池没有的成员个数（未解锁的牌 / 药水；正常现象，只作提示）。
//! - 快照池为空时内核退回静态池（`card_factory.rs` 的 `root_pool_cache`），这里不报。
//!
//! 静态池次序：角色、无色、诅咒池按生成表（`CARD_POOL_*`，与原版 `CardPools/*CardPool.cs` 的成员次序相同）；
//! 其他角色池按内核回退时的拼接次序（铁甲、静默、储君、亡灵、故障、愚者，跳过本角色）；药水按角色池、共享池。
//! 这两种拼接次序不保证与原版一致，所以对它们只报 `poolExtra` 与 `poolMissing`，不报 `poolOrder`。

use serde::{Deserialize, Serialize};
use sts2_kernel::BattleState;
use sts2_types::{CardId, CharacterId, PotionId};

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ImportWarningDto {
    /// `poolExtra` | `poolOrder` | `poolMissing`
    pub kind: String,
    /// `characterCards` | `colorlessCards` | `curseCards` | `otherCharacterCards` | `tarotCards` | `potions`
    pub pool: String,
    /// 涉及的 ID（`poolMissing` 时为空，个数见 `count`）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub ids: Vec<String>,
    pub count: usize,
}

/// 导入请求时遇到的不认识的 ID（`errorCode = "UnknownId"` 时给出）。
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct UnknownIdDto {
    /// 类别：`Card` / `Relic` / `Power` / `Potion` / `Monster` / `Enchantment` / `Affliction` / `Orb` /
    /// `Character` / `Dominion` / `RunModel` / `GameMode` / `RunRngStream` / `PlayerRngStream`。
    pub kind: String,
    pub id: String,
}

fn check_one<T: Copy + PartialEq>(
    out: &mut Vec<ImportWarningDto>,
    pool: &str,
    imported: &[T],
    kernel: &[T],
    check_order: bool,
    name: impl Fn(T) -> String,
) {
    if imported.is_empty() {
        return;
    }
    let extra: Vec<String> = imported.iter().copied().filter(|x| !kernel.contains(x)).map(&name).collect();
    if !extra.is_empty() {
        out.push(ImportWarningDto { kind: "poolExtra".to_owned(), pool: pool.to_owned(), count: extra.len(), ids: extra });
    }
    if check_order {
        // 子序列检查：只看两边都有的成员。
        let mut ki = 0usize;
        let mut first_bad: Option<T> = None;
        for &x in imported.iter().filter(|x| kernel.contains(x)) {
            match kernel[ki..].iter().position(|k| *k == x) {
                Some(off) => ki += off + 1,
                None => {
                    first_bad = Some(x);
                    break;
                }
            }
        }
        if let Some(b) = first_bad {
            out.push(ImportWarningDto { kind: "poolOrder".to_owned(), pool: pool.to_owned(), count: 1, ids: vec![name(b)] });
        }
    }
    let missing = kernel.iter().filter(|x| !imported.contains(x)).count();
    if missing > 0 {
        out.push(ImportWarningDto { kind: "poolMissing".to_owned(), pool: pool.to_owned(), count: missing, ids: Vec::new() });
    }
}

/// 对导入后的状态做池核对，返回告警（空 = 一致或快照没带池）。
pub fn check_import_pools(state: &BattleState) -> Vec<ImportWarningDto> {
    let sc = &state.static_ctx;
    let card_name = |c: CardId| c.model_id_str().to_owned();
    let mut out = Vec::new();
    check_one(&mut out, "characterCards", &sc.card_generation_pools, sts2_types::character_card_pool(sc.character_id), true, card_name);
    check_one(&mut out, "colorlessCards", &sc.colorless_card_pool, sts2_types::CARD_POOL_COLORLESS, true, card_name);
    check_one(&mut out, "curseCards", &sc.curse_card_pool, sts2_types::CARD_POOL_CURSE, true, card_name);
    const ALL_CHARS: [CharacterId; 6] = [
        CharacterId::Ironclad,
        CharacterId::Silent,
        CharacterId::Regent,
        CharacterId::Necrobinder,
        CharacterId::Defect,
        CharacterId::Fool,
    ];
    let mut others: Vec<CardId> = Vec::new();
    for c in ALL_CHARS {
        if c != sc.character_id {
            others.extend_from_slice(sts2_types::character_card_pool(c));
        }
    }
    check_one(&mut out, "otherCharacterCards", &sc.other_character_card_pool, &others, false, card_name);
    check_one(&mut out, "tarotCards", &sc.tarot_card_pool, sts2_types::TAROT_CARDS, true, card_name);
    let potions = sts2_content::potions::static_potion_pool(sc.character_id);
    check_one(&mut out, "potions", &sc.potion_generation_pool, &potions, false, |p: PotionId| p.model_id_str().to_owned());
    out
}
