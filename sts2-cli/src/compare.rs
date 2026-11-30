//! `sts2 compare`：按名字配对两份 `bench` 结果。
//!
//! 默认模式看搜索质量（胜负翻转、掉血净值）；`--exact` 要求动作序列和展开节点数逐字相同。

use crate::bench::{BenchResults, RootOutcome, RootRecord, SearchParams};

pub const USAGE: &str = "\
用法:
  sts2 compare <base.json> <cand.json> [--exact]

  默认    质量对比：胜负翻转、掉血净值（cand − base，负数为变好）、改善/退化根数、节点变化
  --exact 提速验收：每一对的动作序列和展开节点数必须完全相同，否则退出码非 0

  掉血口径：没打赢的根按损失开战时全部当前生命计（上游对死亡根的 hpLost 不统一）。
  参数一致性只看束宽和节点上限；并行度、时间预算不计入（时间预算非 0 时另行警告）。
";

pub struct Pairing<'a> {
    pub pairs: Vec<(&'a RootRecord, &'a RootRecord)>,
    pub only_base: Vec<&'a RootRecord>,
    pub only_cand: Vec<&'a RootRecord>,
}

/// 按名字配对，顺序跟随 base。
pub fn pair<'a>(base: &'a [RootRecord], cand: &'a [RootRecord]) -> Pairing<'a> {
    let mut pairs = Vec::new();
    let mut only_base = Vec::new();
    for b in base {
        match cand.iter().find(|c| c.name == b.name) {
            Some(c) => pairs.push((b, c)),
            None => only_base.push(b),
        }
    }
    let only_cand = cand.iter().filter(|c| !base.iter().any(|b| b.name == c.name)).collect();
    Pairing { pairs, only_base, only_cand }
}

/// 可比的掉血：打赢取 hpLost；没打赢按开战时当前生命计。第二项表示是否折算过。
pub fn effective_loss(o: &RootOutcome) -> (i32, bool) {
    if o.won { (o.hp_lost, false) } else { (o.start_hp, true) }
}

/// 影响结果的参数差异（束宽、节点上限）。
pub fn result_param_diffs(b: &SearchParams, c: &SearchParams) -> Vec<String> {
    let mut d = Vec::new();
    if b.beam_width != c.beam_width {
        d.push(format!("束宽 {} → {}", b.beam_width, c.beam_width));
    }
    if b.max_nodes != c.max_nodes {
        d.push(format!("节点上限 {} → {}", b.max_nodes, c.max_nodes));
    }
    d
}

/// 不计入一致性判定的参数差异（并行度、时间预算）。
pub fn ignored_param_diffs(b: &SearchParams, c: &SearchParams) -> Vec<String> {
    let mut d = Vec::new();
    if b.dop != c.dop {
        d.push(format!("并行度 {} → {}", b.dop, c.dop));
    }
    if b.time_budget_ms != c.time_budget_ms {
        d.push(format!("时间预算 {} → {} ms", b.time_budget_ms, c.time_budget_ms));
    }
    d
}

/// `--exact` 判定一对：相同返回 None，否则返回每一处不同的描述。
pub fn exact_mismatch(b: &RootRecord, c: &RootRecord) -> Option<Vec<String>> {
    let (bo, co) = match (&b.outcome, &c.outcome) {
        (Some(bo), Some(co)) => (bo, co),
        _ => {
            let side = |r: &RootRecord| r.error.clone().unwrap_or_else(|| "无结果".to_owned());
            return Some(vec![format!("有一边失败（base: {}；cand: {}）",
                if b.outcome.is_some() { "成功".to_owned() } else { side(b) },
                if c.outcome.is_some() { "成功".to_owned() } else { side(c) })]);
        }
    };
    let mut d = Vec::new();
    if let Some(i) = bo.actions.iter().zip(&co.actions).position(|(x, y)| x != y) {
        d.push(format!(
            "动作第 {} 步起分叉（共 {} / {} 步）：base {}，cand {}",
            i + 1,
            bo.actions.len(),
            co.actions.len(),
            bo.actions[i],
            co.actions[i]
        ));
    } else if bo.actions.len() != co.actions.len() {
        d.push(format!(
            "动作前 {} 步相同，长度不同：base {} 步，cand {} 步",
            bo.actions.len().min(co.actions.len()),
            bo.actions.len(),
            co.actions.len()
        ));
    }
    if bo.nodes_expanded != co.nodes_expanded {
        d.push(format!(
            "展开节点 {} → {}（差 {:+}）",
            bo.nodes_expanded,
            co.nodes_expanded,
            co.nodes_expanded as i64 - bo.nodes_expanded as i64
        ));
    }
    (!d.is_empty()).then_some(d)
}

#[derive(Debug, Default, PartialEq)]
pub struct QualityStats {
    pub paired: usize,
    pub lost_to_won: Vec<String>,
    pub won_to_lost: Vec<String>,
    pub net_hp: i64,
    pub improved: usize,
    pub regressed: usize,
    pub unchanged: usize,
    pub base_converted: usize,
    pub cand_converted: usize,
    pub nodes_delta: i64,
    /// 有一边求解失败、不计入统计的根。
    pub errored: Vec<String>,
    /// 胜负、掉血或节点数有变化的根。
    pub changed: Vec<ChangedRoot>,
}

#[derive(Debug, PartialEq)]
pub struct ChangedRoot {
    pub name: String,
    pub base: RootOutcome,
    pub cand: RootOutcome,
    pub base_loss: i32,
    pub cand_loss: i32,
}

pub fn quality(p: &Pairing) -> QualityStats {
    let mut s = QualityStats::default();
    for (b, c) in &p.pairs {
        let (Some(bo), Some(co)) = (&b.outcome, &c.outcome) else {
            s.errored.push(b.name.clone());
            continue;
        };
        s.paired += 1;
        match (bo.won, co.won) {
            (false, true) => s.lost_to_won.push(b.name.clone()),
            (true, false) => s.won_to_lost.push(b.name.clone()),
            _ => {}
        }
        let (bl, bconv) = effective_loss(bo);
        let (cl, cconv) = effective_loss(co);
        s.base_converted += usize::from(bconv);
        s.cand_converted += usize::from(cconv);
        s.net_hp += i64::from(cl - bl);
        match cl.cmp(&bl) {
            std::cmp::Ordering::Less => s.improved += 1,
            std::cmp::Ordering::Greater => s.regressed += 1,
            std::cmp::Ordering::Equal => s.unchanged += 1,
        }
        s.nodes_delta += co.nodes_expanded as i64 - bo.nodes_expanded as i64;
        if bo.won != co.won || bl != cl || bo.hp_lost != co.hp_lost || bo.nodes_expanded != co.nodes_expanded {
            s.changed.push(ChangedRoot {
                name: b.name.clone(),
                base: bo.clone(),
                cand: co.clone(),
                base_loss: bl,
                cand_loss: cl,
            });
        }
    }
    s
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut paths = Vec::new();
    let mut exact = false;
    for a in args {
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--exact" => exact = true,
            s if s.starts_with('-') => return Err(format!("compare 不认识的参数: {s}\n\n{USAGE}")),
            s => paths.push(s.to_owned()),
        }
    }
    let [base_path, cand_path] = paths.as_slice() else {
        return Err(format!("compare 需要且只需要两个结果文件\n\n{USAGE}"));
    };
    let base = load(base_path)?;
    let cand = load(cand_path)?;

    println!("base: {base_path}");
    println!("cand: {cand_path}");
    let param_diffs = result_param_diffs(&base.search, &cand.search);
    for d in &param_diffs {
        println!("!!! 搜索参数不同: {d}");
    }
    for d in ignored_param_diffs(&base.search, &cand.search) {
        println!("提示: {d}（不计入参数一致性判定）");
    }
    if base.search.time_budget_ms != 0 || cand.search.time_budget_ms != 0 {
        println!("警告: 有一边时间预算非 0，结果可能随机器负载变化");
    }
    let p = pair(&base.roots, &cand.roots);
    if exact { run_exact(&p, &param_diffs) } else { run_quality(&p) }
}

fn run_exact(p: &Pairing, param_diffs: &[String]) -> Result<(), String> {
    let mut failures = 0usize;
    for (b, c) in &p.pairs {
        if let Some(diffs) = exact_mismatch(b, c) {
            failures += 1;
            println!("不同 {}:", b.name);
            for d in diffs {
                println!("    {d}");
            }
        }
    }
    for r in &p.only_base {
        failures += 1;
        println!("只在 base 中: {}", r.name);
    }
    for r in &p.only_cand {
        failures += 1;
        println!("只在 cand 中: {}", r.name);
    }
    if !param_diffs.is_empty() {
        failures += 1;
    }
    if failures == 0 {
        println!("完全一致: {} 根的动作序列与展开节点数全部相同", p.pairs.len());
        Ok(())
    } else {
        Err(format!("--exact 未通过: {failures} 处不一致（配对 {} 根）", p.pairs.len()))
    }
}

fn run_quality(p: &Pairing) -> Result<(), String> {
    let s = quality(p);
    println!("配对 {} 根", s.paired);
    if !s.errored.is_empty() {
        println!("有一边失败、不计入: {}", s.errored.join(", "));
    }
    for r in &p.only_base {
        println!("只在 base 中: {}", r.name);
    }
    for r in &p.only_cand {
        println!("只在 cand 中: {}", r.name);
    }
    println!("负→胜 {} 根{}", s.lost_to_won.len(), list_names(&s.lost_to_won));
    println!("胜→负 {} 根{}", s.won_to_lost.len(), list_names(&s.won_to_lost));
    println!(
        "掉血净值 {:+}（cand − base，负数为变好）  改善 {}  退化 {}  不变 {}",
        s.net_hp, s.improved, s.regressed, s.unchanged
    );
    println!(
        "  其中未取胜按开战时全部当前生命折算: base {} 根，cand {} 根",
        s.base_converted, s.cand_converted
    );
    println!("节点合计变化 {:+}", s.nodes_delta);
    if s.changed.is_empty() {
        println!("没有根发生变化");
        return Ok(());
    }
    let name_w = s
        .changed
        .iter()
        .map(|c| crate::bench::display_width(&c.name))
        .max()
        .unwrap_or(0)
        .max(4);
    println!("有变化的根:");
    let pad = crate::bench::pad;
    println!(
        "  {}  {}  {}  {}  {}  展开节点",
        pad("名字", name_w),
        pad("胜负", 6),
        pad("可比掉血", 10),
        pad("差", 5),
        pad("原始掉血", 10)
    );
    for c in &s.changed {
        let wl = |w: bool| if w { "胜" } else { "负" };
        println!(
            "  {}  {}  {}  {}  {}  {}→{} ({:+})",
            pad(&c.name, name_w),
            pad(&format!("{}→{}", wl(c.base.won), wl(c.cand.won)), 6),
            pad(&format!("{}→{}", c.base_loss, c.cand_loss), 10),
            pad(&format!("{:+}", c.cand_loss - c.base_loss), 5),
            pad(&format!("{}→{}", c.base.hp_lost, c.cand.hp_lost), 10),
            c.base.nodes_expanded,
            c.cand.nodes_expanded,
            c.cand.nodes_expanded as i64 - c.base.nodes_expanded as i64
        );
    }
    Ok(())
}

fn list_names(names: &[String]) -> String {
    if names.is_empty() { String::new() } else { format!(": {}", names.join(", ")) }
}

fn load(path: &str) -> Result<BenchResults, String> {
    let bytes = crate::read_file(path)?;
    let r: BenchResults =
        serde_json::from_slice(&bytes).map_err(|e| format!("{path}: 结果 JSON 解析失败: {e}"))?;
    if r.format_version != crate::bench::FORMAT_VERSION {
        return Err(format!(
            "{path}: 结果格式版本 {}，本程序只认 {}",
            r.format_version,
            crate::bench::FORMAT_VERSION
        ));
    }
    for rec in &r.roots {
        if rec.outcome.is_none() && rec.error.is_none() {
            return Err(format!("{path}: 根 {} 既无结果也无错误信息（文件损坏？）", rec.name));
        }
    }
    Ok(r)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn outcome(won: bool, hp_lost: i32, start_hp: i32, nodes: usize, actions: Vec<serde_json::Value>) -> RootOutcome {
        RootOutcome {
            won,
            hp_lost,
            start_hp,
            start_max_hp: 80,
            nodes_expanded: nodes,
            transition_count: 0,
            elapsed_ms: 0,
            termination: "OpenExhausted".to_owned(),
            score: 0,
            actions,
        }
    }

    fn rec(name: &str, o: RootOutcome) -> RootRecord {
        RootRecord { name: name.to_owned(), path: format!("{name}.json"), error: None, outcome: Some(o) }
    }

    fn end() -> serde_json::Value {
        json!({"kind": "EndTurn", "choices": null})
    }
    fn play(h: i32) -> serde_json::Value {
        json!({"kind": "PlayCard", "cardHandle": h, "targetHandle": null, "choices": null})
    }

    #[test]
    fn pairs_by_name_and_lists_one_sided() {
        let base = vec![rec("a", outcome(true, 1, 80, 10, vec![])), rec("b", outcome(true, 1, 80, 10, vec![]))];
        let cand = vec![rec("c", outcome(true, 1, 80, 10, vec![])), rec("a", outcome(true, 1, 80, 10, vec![]))];
        let p = pair(&base, &cand);
        assert_eq!(p.pairs.len(), 1);
        assert_eq!(p.pairs[0].0.name, "a");
        assert_eq!(p.pairs[0].1.name, "a");
        assert_eq!(p.only_base.iter().map(|r| r.name.as_str()).collect::<Vec<_>>(), ["b"]);
        assert_eq!(p.only_cand.iter().map(|r| r.name.as_str()).collect::<Vec<_>>(), ["c"]);
    }

    #[test]
    fn lost_root_counts_full_start_hp() {
        assert_eq!(effective_loss(&outcome(true, 7, 60, 0, vec![])), (7, false));
        // 死亡根上游可能记 1 或 2，这里一律按开战时当前生命计
        assert_eq!(effective_loss(&outcome(false, 2, 60, 0, vec![])), (60, true));
    }

    #[test]
    fn quality_counts_flips_and_net() {
        let base = vec![
            rec("flip_up", outcome(false, 1, 50, 100, vec![])),
            rec("better", outcome(true, 10, 80, 100, vec![])),
            rec("same", outcome(true, 3, 80, 100, vec![])),
            rec("flip_down", outcome(true, 5, 40, 100, vec![])),
        ];
        let cand = vec![
            rec("flip_up", outcome(true, 20, 50, 120, vec![])),
            rec("better", outcome(true, 4, 80, 90, vec![])),
            rec("same", outcome(true, 3, 80, 100, vec![])),
            rec("flip_down", outcome(false, 2, 40, 100, vec![])),
        ];
        let s = quality(&pair(&base, &cand));
        assert_eq!(s.paired, 4);
        assert_eq!(s.lost_to_won, ["flip_up"]);
        assert_eq!(s.won_to_lost, ["flip_down"]);
        // flip_up: 50→20 (-30)；better: 10→4 (-6)；same 0；flip_down: 5→40 (+35)
        assert_eq!(s.net_hp, -1);
        assert_eq!((s.improved, s.regressed, s.unchanged), (2, 1, 1));
        assert_eq!((s.base_converted, s.cand_converted), (1, 1));
        assert_eq!(s.nodes_delta, 10);
        assert_eq!(s.changed.iter().map(|c| c.name.as_str()).collect::<Vec<_>>(), ["flip_up", "better", "flip_down"]);
    }

    #[test]
    fn exact_detects_divergence_length_and_nodes() {
        let a = rec("x", outcome(true, 1, 80, 100, vec![play(1), play(2), end()]));
        assert_eq!(exact_mismatch(&a, &a.clone()), None);

        let fork = rec("x", outcome(true, 1, 80, 100, vec![play(1), play(3), end()]));
        let d = exact_mismatch(&a, &fork).unwrap();
        assert_eq!(d.len(), 1);
        assert!(d[0].starts_with("动作第 2 步起分叉"), "{d:?}");

        let shorter = rec("x", outcome(true, 1, 80, 97, vec![play(1), play(2)]));
        let d = exact_mismatch(&a, &shorter).unwrap();
        assert_eq!(d.len(), 2);
        assert!(d[0].contains("前 2 步相同"), "{d:?}");
        assert!(d[1].contains("差 -3"), "{d:?}");

        let failed = RootRecord { name: "x".into(), path: "x.json".into(), error: Some("坏了".into()), outcome: None };
        assert!(exact_mismatch(&a, &failed).unwrap()[0].contains("坏了"));
    }

    #[test]
    fn dop_and_time_budget_do_not_count_as_param_diff() {
        let b = SearchParams { beam_width: 60, max_nodes: 20000, dop: 1, time_budget_ms: 0 };
        let c = SearchParams { dop: 4, time_budget_ms: 500, ..b.clone() };
        assert!(result_param_diffs(&b, &c).is_empty());
        assert_eq!(ignored_param_diffs(&b, &c).len(), 2);
        let w = SearchParams { beam_width: 30, ..b.clone() };
        assert_eq!(result_param_diffs(&b, &w), ["束宽 60 → 30"]);
    }

    #[test]
    fn record_roundtrips_with_and_without_outcome() {
        let ok = rec("a", outcome(true, 1, 80, 10, vec![end()]));
        let err = RootRecord { name: "b".into(), path: "b.json".into(), error: Some("读取失败".into()), outcome: None };
        for r in [ok, err] {
            let text = serde_json::to_string(&r).unwrap();
            let back: RootRecord = serde_json::from_str(&text).unwrap();
            assert_eq!(back, r);
        }
    }
}
