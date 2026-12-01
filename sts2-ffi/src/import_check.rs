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
    /// `unknownKey` 时：键所在对象的路径（数组下标写成 `[]`，如 `liveState.creatures[]`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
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
        out.push(ImportWarningDto { kind: "poolExtra".to_owned(), pool: pool.to_owned(), count: extra.len(), ids: extra, path: None });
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
            out.push(ImportWarningDto { kind: "poolOrder".to_owned(), pool: pool.to_owned(), count: 1, ids: vec![name(b)], path: None });
        }
    }
    let missing = kernel.iter().filter(|x| !imported.contains(x)).count();
    if missing > 0 {
        out.push(ImportWarningDto { kind: "poolMissing".to_owned(), pool: pool.to_owned(), count: missing, ids: Vec::new(), path: None });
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

// ---------------------------------------------------------------------------------------------
// 战斗状态 JSON 里不认识的键
// ---------------------------------------------------------------------------------------------

use serde_json::Value;
use sts2_kernel::snapshot::LiveStateJson;

/// 抓取器正常会写、内核有意不读的键（路径里数组下标写成 `[]`，相对 `liveState`）。这些不算告警、严格模式也不拒绝。
/// 清单与理由见 `docs/FFI-RESIDENT-HANDLE-2026-12-01.md`「不认识的键」一节。
pub const IGNORED_LIVE_STATE_KEYS: &[&str] = &[];

/// 告警最多报几条（去重之后）。
pub const UNKNOWN_KEY_WARNING_LIMIT: usize = 32;
/// 最多探测几个候选键（每个候选要再反序列化两次整份状态）。
const UNKNOWN_KEY_PROBE_LIMIT: usize = 64;

/// 一个不认识的键：`path` 是去掉数组下标的路径（`liveState.creatures[].foo`），`count` 是出现次数。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UnknownKey {
    pub path: String,
    pub key: String,
    pub count: usize,
}

fn normalized(path: &[PathSeg]) -> String {
    let mut s = String::from("liveState");
    for p in path {
        match p {
            PathSeg::Key(k) => {
                s.push('.');
                s.push_str(k);
            }
            PathSeg::Index(_) => s.push_str("[]"),
        }
    }
    s
}

#[derive(Clone, Debug)]
enum PathSeg {
    Key(String),
    Index(usize),
}

/// 原始 JSON 里有、反序列化再序列化后不见了的键（候选：不认识的键，或取缺省值时序列化跳过的已知键）。
fn collect_candidates(raw: &Value, back: &Value, path: &mut Vec<PathSeg>, out: &mut Vec<Vec<PathSeg>>) {
    match (raw, back) {
        (Value::Object(r), Value::Object(b)) => {
            for (k, v) in r {
                path.push(PathSeg::Key(k.clone()));
                match b.get(k) {
                    Some(bv) => collect_candidates(v, bv, path, out),
                    None => out.push(path.clone()),
                }
                path.pop();
            }
        }
        (Value::Array(r), Value::Array(b)) => {
            for (i, (v, bv)) in r.iter().zip(b).enumerate() {
                path.push(PathSeg::Index(i));
                collect_candidates(v, bv, path, out);
                path.pop();
            }
        }
        _ => {}
    }
}

fn slot_mut<'a>(v: &'a mut Value, path: &[PathSeg]) -> Option<&'a mut Value> {
    let mut cur = v;
    for p in path {
        cur = match p {
            PathSeg::Key(k) => cur.as_object_mut()?.get_mut(k)?,
            PathSeg::Index(i) => cur.as_array_mut()?.get_mut(*i)?,
        };
    }
    Some(cur)
}

/// 候选键是否确实不认识：把它的值换成两种互不兼容的探针（一个对象、一个字符串），整份状态都还能反序列化
/// 才算不认识（serde 对不认识的键什么值都收；已知键至少有一种探针类型对不上）。值类型本身是任意 JSON 的
/// 已知键会被误判为不认识——内核状态里没有这种键（读码确认 `LiveStateJson` 一系没有 `Value` 字段）。
fn is_unknown(raw: &Value, path: &[PathSeg]) -> bool {
    let probes = [serde_json::json!({ "\u{1}probe": 0 }), Value::String("\u{1}probe".to_owned())];
    probes.iter().all(|probe| {
        let mut v = raw.clone();
        match slot_mut(&mut v, path) {
            Some(slot) => *slot = probe.clone(),
            None => return false,
        }
        serde_json::from_value::<LiveStateJson>(v).is_ok()
    })
}

/// 找出战斗状态 JSON 里不认识的键（去重、按路径排序，最多 [`UNKNOWN_KEY_WARNING_LIMIT`] 条；
/// 白名单 [`IGNORED_LIVE_STATE_KEYS`] 里的不报）。状态本身解析不了时返回空（导入会另外报错）。
pub fn unknown_live_state_keys(raw: &Value) -> Vec<UnknownKey> {
    let Ok(parsed) = serde_json::from_value::<LiveStateJson>(raw.clone()) else {
        return Vec::new();
    };
    let Ok(back) = serde_json::to_value(&parsed) else {
        return Vec::new();
    };
    let mut cands = Vec::new();
    collect_candidates(raw, &back, &mut Vec::new(), &mut cands);
    if cands.is_empty() {
        return Vec::new();
    }
    // 同一归一路径只探测第一次出现的那个，其余按同一结论计数。
    let mut verdict: std::collections::BTreeMap<String, (bool, usize)> = std::collections::BTreeMap::new();
    let mut probed = 0usize;
    for c in &cands {
        let norm = normalized(c);
        if IGNORED_LIVE_STATE_KEYS.contains(&norm.strip_prefix("liveState.").unwrap_or(&norm)) {
            continue;
        }
        if let Some(e) = verdict.get_mut(&norm) {
            e.1 += 1;
            continue;
        }
        if probed >= UNKNOWN_KEY_PROBE_LIMIT {
            continue;
        }
        probed += 1;
        verdict.insert(norm, (is_unknown(raw, c), 1));
    }
    verdict
        .into_iter()
        .filter(|(_, (u, _))| *u)
        .take(UNKNOWN_KEY_WARNING_LIMIT)
        .map(|(norm, (_, count))| {
            let (path, key) = match norm.rfind('.') {
                Some(i) => (norm[..i].to_owned(), norm[i + 1..].to_owned()),
                None => (String::new(), norm.clone()),
            };
            UnknownKey { path, key, count }
        })
        .collect()
}

/// 把不认识的键转成告警（`kind = "unknownKey"`，`pool = "liveState"`，`path` = 所在对象的路径，`ids` = [键名]）。
pub fn unknown_key_warnings(keys: &[UnknownKey]) -> Vec<ImportWarningDto> {
    keys.iter()
        .map(|k| ImportWarningDto {
            kind: "unknownKey".to_owned(),
            pool: "liveState".to_owned(),
            ids: vec![k.key.clone()],
            count: k.count,
            path: Some(k.path.clone()),
        })
        .collect()
}

#[cfg(test)]
mod unknown_key_tests {
    use super::*;

    /// 扫语料里的根，列出实际出现的不认识的键（手动跑：`cargo test -p sts2-ffi scan_corpus_unknown_keys -- --ignored --nocapture`）。
    #[test]
    #[ignore]
    fn scan_corpus_unknown_keys() {
        let root = concat!(env!("CARGO_MANIFEST_DIR"), "/..");
        let mut total: std::collections::BTreeMap<String, (usize, usize)> = std::collections::BTreeMap::new();
        for dir in ["corpus/restored/host-requests", "corpus/gatekeeper/host-requests"] {
            let mut files: Vec<_> = std::fs::read_dir(format!("{root}/{dir}")).unwrap().flatten().map(|e| e.path()).collect();
            files.sort();
            for f in files {
                if f.extension().and_then(|e| e.to_str()) != Some("json") {
                    continue;
                }
                let v: Value = serde_json::from_slice(&std::fs::read(&f).unwrap()).unwrap();
                let Some(ls) = v.get("liveState") else { continue };
                for k in unknown_live_state_keys(ls) {
                    let e = total.entry(format!("{}.{}", k.path, k.key)).or_default();
                    e.0 += 1;
                    e.1 += k.count;
                }
            }
        }
        for (k, (roots, n)) in &total {
            println!("{k}\t根 {roots}\t次 {n}");
        }
        println!("不认识的键 {} 种", total.len());
    }

    fn sample_live_state() -> Value {
        let root = concat!(env!("CARGO_MANIFEST_DIR"), "/..");
        let v: Value = serde_json::from_slice(
            &std::fs::read(format!("{root}/corpus/restored/host-requests/q001-q08-ironclad-ovicopter-normal.json")).unwrap(),
        )
        .unwrap();
        v["liveState"].clone()
    }

    /// 语料原样没有不认识的键（取缺省值、序列化时跳过的已知键不误报）；加进去的顶层键与数组元素里的键都能报出，
    /// 路径去掉下标、同一路径去重计数。
    #[test]
    fn unknown_keys_are_reported_with_paths() {
        let mut ls = sample_live_state();
        assert!(unknown_live_state_keys(&ls).is_empty());
        ls["capturedBy"] = Value::String("x".into());
        let creatures = ls["creatures"].as_array_mut().unwrap();
        let n = creatures.len();
        assert!(n >= 2);
        for c in creatures.iter_mut() {
            c["debugTag"] = Value::from(1);
        }
        let ks = unknown_live_state_keys(&ls);
        assert_eq!(
            ks,
            vec![
                UnknownKey { path: "liveState".into(), key: "capturedBy".into(), count: 1 },
                UnknownKey { path: "liveState.creatures[]".into(), key: "debugTag".into(), count: n },
            ]
        );
        let w = unknown_key_warnings(&ks);
        assert_eq!(w[1].kind, "unknownKey");
        assert_eq!(w[1].path.as_deref(), Some("liveState.creatures[]"));
    }
}
