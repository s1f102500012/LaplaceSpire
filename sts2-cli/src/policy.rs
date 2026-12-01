//! 策略文件：对基准 `SearchPolicy` 的部分覆盖（做法来自 `tools/policy-lab`）。
//!
//! 文件顶层是 JSON 对象，键名是 `SearchPolicy` 的 serde 名字（camelCase）。对象逐键递归合并，
//! 其它值（数组、`null`、数字……）整体替换。不认识的键报错，包括嵌套在整体替换的值里的键
//! （合并后反序列化再序列化，与合并结果逐项比对）。

use serde_json::Value;
use sts2_search::SearchPolicy;

/// 值是「ID → 数」映射的策略键：整个映射整体替换（基准里是空映射，逐键合并会把每个 ID 当成未知键）。
/// ID 拼错由反序列化报错。
pub const MAP_KEYS: &[&str] = &["potionHpThresholdOverrides"];

/// 同一个策略键的两个名字：（别名，序列化名）。策略文件里写别名照收；比较两份生效策略时别名按序列化名算。
/// `allowRngPotions` 是 `allowRandomCards` 名副其实的新名（只控制 11 种带随机的药水），序列化仍写旧名。
pub const KEY_ALIASES: &[(&str, &str)] = &[("allowRngPotions", "allowRandomCards")];

/// 把顶层的别名换成序列化名；两个名字同时出现时报错。
pub fn normalize_aliases(v: &Value) -> Result<Value, String> {
    let mut out = v.clone();
    if let Value::Object(o) = &mut out {
        for (old, new) in KEY_ALIASES {
            if let Some(val) = o.remove(*old) {
                if o.contains_key(*new) {
                    return Err(format!("策略键 {old} 与 {new} 是同一个键，两个不能同时写"));
                }
                o.insert((*new).to_owned(), val);
            }
        }
    }
    Ok(out)
}

/// 比较「参数是否相同」时不计入的策略键（并行度大于 1 时结果不保证可复现，见 compare 的 --exact 提示）。
pub const RESULT_NEUTRAL_KEYS: &[&str] = &["maxDegreeOfParallelism", "timeBudgetMs"];

/// 命令行上显式给出的覆盖；在策略文件之后生效。
#[derive(Clone, Debug, Default)]
pub struct CliOverrides {
    pub beam: Option<usize>,
    pub nodes: Option<usize>,
    pub dop: Option<usize>,
    pub time_ms: Option<u64>,
}

impl CliOverrides {
    /// 认出并吃掉一个 `--beam/--nodes/--dop/--time-ms` 参数；不是这几个返回 `Ok(false)`。
    pub fn take<'a>(&mut self, flag: &str, it: &mut impl Iterator<Item = &'a String>) -> Result<bool, String> {
        match flag {
            "--beam" => self.beam = Some(crate::parse_num(flag, it.next())?),
            "--nodes" => self.nodes = Some(crate::parse_num(flag, it.next())?),
            "--dop" => self.dop = Some(crate::parse_num(flag, it.next())?),
            "--time-ms" => self.time_ms = Some(crate::parse_num(flag, it.next())?),
            _ => return Ok(false),
        }
        Ok(true)
    }

    fn apply(&self, p: &mut SearchPolicy) {
        if let Some(v) = self.beam {
            p.beam_width = v;
        }
        if let Some(v) = self.nodes {
            p.max_nodes = v;
        }
        if let Some(v) = self.dop {
            p.max_degree_of_parallelism = v;
        }
        if let Some(v) = self.time_ms {
            p.time_budget_ms = v;
        }
    }
}

/// 把 `over` 合并进 `base`：对象逐键递归，键必须在 `base` 里存在；其它值整体替换。
/// 顶层的 [`MAP_KEYS`] 是映射，整体替换。
pub fn merge(base: &mut Value, over: &Value, path: &str) -> Result<(), String> {
    match (base, over) {
        (b, o) if path.strip_prefix("policy.").is_some_and(|k| MAP_KEYS.contains(&k)) => {
            *b = o.clone();
            Ok(())
        }
        (Value::Object(b), Value::Object(o)) => {
            for (k, v) in o {
                let sub = format!("{path}.{k}");
                let Some(slot) = b.get_mut(k) else {
                    let known: Vec<&str> = b.keys().map(String::as_str).collect();
                    return Err(format!("不认识的策略键 {sub}（这一层可用的键: {}）", known.join(", ")));
                };
                merge(slot, v, &sub)?;
            }
            Ok(())
        }
        (b, o) => {
            *b = o.clone();
            Ok(())
        }
    }
}

/// 两个 JSON 值第一处不同的位置。
fn first_diff(a: &Value, b: &Value, path: &str) -> Option<String> {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            for (k, v) in x {
                match y.get(k) {
                    Some(w) => {
                        if let Some(d) = first_diff(v, w, &format!("{path}.{k}")) {
                            return Some(d);
                        }
                    }
                    None => return Some(format!("{path}.{k}（反序列化后消失：不认识的键）")),
                }
            }
            y.keys().find(|k| !x.contains_key(*k)).map(|k| format!("{path}.{k}"))
        }
        (Value::Array(x), Value::Array(y)) if x.len() == y.len() => {
            x.iter().zip(y).enumerate().find_map(|(i, (v, w))| first_diff(v, w, &format!("{path}[{i}]")))
        }
        _ if a == b => None,
        _ => Some(format!("{path}（写的是 {a}，反序列化后是 {b}）")),
    }
}

/// 基准策略 + 文件覆盖 + 命令行覆盖 → (生效策略, 生效策略的 JSON)。
pub fn resolve(base: SearchPolicy, file: Option<&str>, cli: &CliOverrides) -> Result<(SearchPolicy, Value), String> {
    let mut policy = match file {
        None => base,
        Some(path) => {
            let over: Value = serde_json::from_slice(&crate::read_file(path)?)
                .map_err(|e| format!("{path}: 策略 JSON 解析失败: {e}"))?;
            apply_overrides(base, &over).map_err(|e| format!("{path}: {e}"))?
        }
    };
    cli.apply(&mut policy);
    let value = serde_json::to_value(&policy).map_err(|e| format!("序列化生效策略: {e}"))?;
    Ok((policy, value))
}

/// 把一份覆盖表应用到 `base` 上。
pub fn apply_overrides(base: SearchPolicy, over: &Value) -> Result<SearchPolicy, String> {
    if !over.is_object() {
        return Err("策略文件顶层必须是 JSON 对象".to_owned());
    }
    let mut merged = serde_json::to_value(base).map_err(|e| format!("序列化基准策略: {e}"))?;
    let over = normalize_aliases(over)?;
    merge(&mut merged, &over, "policy")?;
    let policy: SearchPolicy =
        serde_json::from_value(merged.clone()).map_err(|e| format!("策略反序列化失败: {e}"))?;
    let back = serde_json::to_value(&policy).map_err(|e| format!("序列化生效策略: {e}"))?;
    // 嵌套在整体替换的值里（如 null → 对象）的未知键会被 serde 静默丢掉；这里抓出来。
    if let Some(d) = first_diff(&merged, &back, "policy") {
        return Err(format!("策略覆盖没有原样生效: {d}"));
    }
    Ok(policy)
}

/// 两份生效策略里影响结果的差异（跳过 [`RESULT_NEUTRAL_KEYS`]），每项 `路径: a → b`。
pub fn result_diffs(a: &Value, b: &Value) -> Vec<String> {
    let mut out = Vec::new();
    // allowRngPotions 与 allowRandomCards 是同一个键。
    let a = normalize_aliases(a).unwrap_or_else(|_| a.clone());
    let b = normalize_aliases(b).unwrap_or_else(|_| b.clone());
    collect_diffs(&a, &b, "", &mut out);
    out
}

fn collect_diffs(a: &Value, b: &Value, path: &str, out: &mut Vec<String>) {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            let mut keys: Vec<&String> = x.keys().chain(y.keys().filter(|k| !x.contains_key(*k))).collect();
            keys.sort();
            for k in keys {
                if path.is_empty() && RESULT_NEUTRAL_KEYS.contains(&k.as_str()) {
                    continue;
                }
                let sub = if path.is_empty() { k.clone() } else { format!("{path}.{k}") };
                match (x.get(k), y.get(k)) {
                    (Some(v), Some(w)) => collect_diffs(v, w, &sub, out),
                    (v, w) => out.push(format!(
                        "{sub}: {} → {}",
                        v.map_or("（无）".to_owned(), |v| v.to_string()),
                        w.map_or("（无）".to_owned(), |w| w.to_string())
                    )),
                }
            }
        }
        _ if a == b => {}
        _ => out.push(format!("{path}: {a} → {b}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn bench_base() -> SearchPolicy {
        SearchPolicy { time_budget_ms: 0, ..SearchPolicy::default() }
    }

    #[test]
    fn partial_override_and_unknown_keys() {
        let p = apply_overrides(bench_base(), &json!({"useBeamWidthPortfolio": true, "accelerations": {"enablePor": false}}))
            .unwrap();
        assert!(p.use_beam_width_portfolio);
        assert!(!p.accelerations.enable_por);
        assert_eq!(p.beam_width, SearchPolicy::default().beam_width);

        let e = apply_overrides(bench_base(), &json!({"useBeamWidthPortfoli": true})).unwrap_err();
        assert!(e.contains("不认识的策略键 policy.useBeamWidthPortfoli"), "{e}");
        let e = apply_overrides(bench_base(), &json!({"accelerations": {"nope": 1}})).unwrap_err();
        assert!(e.contains("policy.accelerations.nope"), "{e}");
        assert!(apply_overrides(bench_base(), &json!([1])).is_err());
    }

    /// 药水阈值覆盖是「药水 ID → 价格」映射：整体替换，ID 拼错报错。
    #[test]
    fn potion_threshold_overrides_map_replaces_whole() {
        use sts2_types::PotionId;
        let p = apply_overrides(bench_base(), &json!({"potionHpThresholdOverrides": {"SwiftPotion": 5, "BlockPotion": 0}}))
            .unwrap();
        assert_eq!(p.potion_hp_threshold_overrides.get(&PotionId::SwiftPotion), Some(&5));
        assert_eq!(p.potion_hp_threshold_overrides.get(&PotionId::BlockPotion), Some(&0));
        assert_eq!(p.potion_hp_threshold_overrides.len(), 2);
        assert!(apply_overrides(bench_base(), &json!({"potionHpThresholdOverrides": {"NoSuchPotion": 5}})).is_err());
    }

    #[test]
    fn cli_overrides_win_over_file() {
        let dir = std::env::temp_dir().join(format!("sts2-cli-policy-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let f = dir.join("p.json");
        std::fs::write(&f, r#"{"beamWidth": 30, "maxNodes": 1000, "useBeamWidthPortfolio": true}"#).unwrap();
        let cli = CliOverrides { beam: Some(90), ..Default::default() };
        let (p, v) = resolve(bench_base(), Some(f.to_str().unwrap()), &cli).unwrap();
        std::fs::remove_dir_all(&dir).ok();
        assert_eq!((p.beam_width, p.max_nodes, p.time_budget_ms), (90, 1000, 0));
        assert!(p.use_beam_width_portfolio);
        assert_eq!(v["beamWidth"], 90);
        assert_eq!(v["useBeamWidthPortfolio"], true);
    }

    #[test]
    fn diffs_skip_dop_and_time_budget() {
        let a = serde_json::to_value(bench_base()).unwrap();
        let mut b = a.clone();
        b["maxDegreeOfParallelism"] = json!(8);
        b["timeBudgetMs"] = json!(500);
        assert!(result_diffs(&a, &b).is_empty());
        b["useBeamWidthPortfolio"] = json!(true);
        b["accelerations"]["enablePor"] = json!(false);
        assert_eq!(
            result_diffs(&a, &b),
            ["accelerations.enablePor: true → false", "useBeamWidthPortfolio: false → true"]
        );
    }
}
