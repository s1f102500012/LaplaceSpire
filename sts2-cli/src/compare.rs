//! `sts2 compare`：按名字配对两份 `bench` 结果。
//!
//! 默认模式看搜索质量（胜负翻转、掉血净值）；`--exact` 要求动作序列和展开节点数逐字相同。

use crate::bench::{BenchResults, RootOutcome, RootRecord, SearchParams};
use crate::outcome::{fmt_centi, MetricKind};

pub const USAGE: &str = "\
用法:
  sts2 compare <base.json> <cand.json> [--exact] [--metric v2|v2-literal|v1]

  默认    质量对比：胜负翻转、净差、改善/退化根数、节点变化
  --exact 提速验收：每一对的动作序列和展开节点数必须完全相同，否则退出码非 0
  --metric 质量口径，默认 v2（与 tools/reference.py 相同）：
    v2         终局生命 + 终局药水栏价值 − 开战药水栏价值，药水价值取内核计价（9 / 14 / 18 档、龙涎香、
               血药……），并按求解器的整场结算修正：首领战生命缩放、补给抵扣、最大生命增减、战后遗物回血，
               战斗中生成又留到终局的药不计（见 sts2-cli/src/outcome.rs 的 V2Options::ALIGNED）
    v2-literal 字面定义，不带上面的修正（V2Options::LITERAL）
    v1         折算终局生命 = 终局生命 − 9 × 用药瓶数，没打赢 = −9 × 开战持有瓶数
    没打赢都按「生命归零、开战药水全丢」计，任何胜利都不低于失败。净差 = Σ(base 折算 − cand 折算)，
    负数为变好（与旧口径的掉血净值同向）。胜负按进程内回放的结果算。两边有一边缺 v2 字段（v2 之前的
    bench 结果）时退回 v1 并提示。
  旧口径（任一边是没有终局字段的旧格式结果时自动退回，并醒目提示）：可比掉血，没打赢的根按损失
    开战时全部当前生命计（上游对死亡根的 hpLost 不统一）；净值 = Σ(cand − base)，负数为变好。
    缺陷：战斗中回过血的根掉血可能大于开战生命，「负→胜」会被算成退化。
  参数一致性看完整生效策略（结果里的 policy；旧格式按默认策略 + 束宽/节点上限推定）：
  束宽、节点上限和其它策略键不同都算；并行度、时间预算不计入（时间预算非 0 时另行警告）。
  现在的二进制不限时下任意并行度结果逐字相同（docs/DOP-DETERMINISM-2026-12-01.md）；修复前的二进制
  并行度大于 1 时不保证可复现，结果文件里看不出来自哪个二进制，所以 --exact 下任一边并行度大于 1 仍会
  提示，开了 useBeamWidthPortfolio（生产配置、自适应分级）的醒目提示。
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

/// 质量对比用哪种口径。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Metric {
    /// 折算终局生命（两边都有对应终局字段）。
    Adjusted(MetricKind),
    /// 旧的可比掉血。
    LegacyHpLost,
}

/// 所有成功配对的根两边都带所要口径的字段时用它；缺 v2 字段退回 v1；连终局字段都没有退回旧口径。
pub fn choose_metric(p: &Pairing, want: MetricKind) -> Metric {
    let has = |k: MetricKind| {
        p.pairs.iter().all(|(b, c)| match (&b.outcome, &c.outcome) {
            (Some(bo), Some(co)) => [bo, co]
                .iter()
                .all(|o| o.final_outcome.as_ref().is_some_and(|f| k.centi(f).is_some())),
            _ => true,
        })
    };
    if has(want) {
        Metric::Adjusted(want)
    } else if has(MetricKind::V1) {
        Metric::Adjusted(MetricKind::V1)
    } else {
        Metric::LegacyHpLost
    }
}

/// 一根在某口径下的 (胜负, 损失值, 是否折算过)：损失越小越好。新口径损失 = −折算终局生命（centi），
/// 旧口径损失 = 可比掉血 × 100。
fn loss_of(o: &RootOutcome, m: Metric) -> (bool, i64, bool) {
    if let (Metric::Adjusted(k), Some(f)) = (m, &o.final_outcome) {
        if let Some(c) = k.centi(f) {
            return (f.metric_won, -c, false);
        }
    }
    let (l, conv) = effective_loss(o);
    (o.won, i64::from(l) * 100, conv)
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

/// 结果文件的完整生效策略；旧格式没有记录时按 bench 的基准策略 + 束宽/节点上限/并行度/时间预算推定
/// （第二项为 true）。
pub fn effective_policy(r: &BenchResults) -> (serde_json::Value, bool) {
    if let Some(p) = &r.policy {
        return (p.clone(), false);
    }
    let p = sts2_search::SearchPolicy {
        beam_width: r.search.beam_width,
        max_nodes: r.search.max_nodes,
        max_degree_of_parallelism: r.search.dop,
        time_budget_ms: r.search.time_budget_ms,
        ..crate::bench::bench_base_policy()
    };
    (serde_json::to_value(p).unwrap_or_default(), true)
}

/// 束宽、节点上限之外影响结果的策略差异（并行度、时间预算不计入）。
pub fn policy_only_diffs(b: &serde_json::Value, c: &serde_json::Value) -> Vec<String> {
    crate::policy::result_diffs(b, c)
        .into_iter()
        .filter(|d| !d.starts_with("beamWidth:") && !d.starts_with("maxNodes:"))
        .map(|d| format!("策略 {d}"))
        .collect()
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

/// 修复前（docs/DOP-DETERMINISM-2026-12-01.md）的二进制并行度大于 1 时结果不保证可复现（并行波次里共享
/// 缓存的写入次序随线程时序变化）；结果文件里看不出二进制是修复前还是修复后，所以仍然提示。
/// 返回给 `--exact` 的提示；并行度 1 返回 None。修复前实测受影响：生产配置与只开自适应分级的同参数配置。
pub fn parallel_repro_note(side: &str, search: &SearchParams, policy: &serde_json::Value) -> Option<String> {
    if search.dop <= 1 {
        return None;
    }
    let portfolio = policy.get("useBeamWidthPortfolio").and_then(|v| v.as_bool()).unwrap_or(false);
    Some(if portfolio {
        format!(
            "!!! {side} 来自并行度 {} 且开了 useBeamWidthPortfolio（生产配置 / 自适应分级）：若结果来自并行确定性修复 \
             （docs/DOP-DETERMINISM-2026-12-01.md）之前的二进制，这类配置并行度大于 1 时重复运行节点数会变、与并行度 1 \
             也不同；修复后的二进制任意并行度逐字相同。不确定时两边用同一个新二进制重跑",
            search.dop
        )
    } else {
        format!(
            "提示: {side} 来自并行度 {}：并行确定性修复（docs/DOP-DETERMINISM-2026-12-01.md）之前的二进制并行度大于 1 时 \
             不保证逐字可复现；修复后的二进制任意并行度逐字相同",
            search.dop
        )
    })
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

#[derive(Debug, PartialEq)]
pub struct QualityStats {
    pub metric: Metric,
    pub paired: usize,
    pub lost_to_won: Vec<String>,
    pub won_to_lost: Vec<String>,
    /// 新口径：Σ(base 折算 − cand 折算)；旧口径：Σ(cand 可比掉血 − base 可比掉血)。都是负数为变好。centi。
    pub net_hp: i64,
    /// 新口径下两边的折算终局生命合计（centi）。
    pub base_total: i64,
    pub cand_total: i64,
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
    /// 损失值（越小越好，centi）：新口径为 −折算终局生命，旧口径为可比掉血。
    pub base_loss: i64,
    pub cand_loss: i64,
}

pub fn quality(p: &Pairing, want: MetricKind) -> QualityStats {
    let metric = choose_metric(p, want);
    let mut s = QualityStats {
        metric,
        paired: 0,
        lost_to_won: Vec::new(),
        won_to_lost: Vec::new(),
        net_hp: 0,
        base_total: 0,
        cand_total: 0,
        improved: 0,
        regressed: 0,
        unchanged: 0,
        base_converted: 0,
        cand_converted: 0,
        nodes_delta: 0,
        errored: Vec::new(),
        changed: Vec::new(),
    };
    for (b, c) in &p.pairs {
        let (Some(bo), Some(co)) = (&b.outcome, &c.outcome) else {
            s.errored.push(b.name.clone());
            continue;
        };
        s.paired += 1;
        let (bw, bl, bconv) = loss_of(bo, metric);
        let (cw, cl, cconv) = loss_of(co, metric);
        match (bw, cw) {
            (false, true) => s.lost_to_won.push(b.name.clone()),
            (true, false) => s.won_to_lost.push(b.name.clone()),
            _ => {}
        }
        s.base_total -= bl;
        s.cand_total -= cl;
        s.base_converted += usize::from(bconv);
        s.cand_converted += usize::from(cconv);
        s.net_hp += cl - bl;
        match cl.cmp(&bl) {
            std::cmp::Ordering::Less => s.improved += 1,
            std::cmp::Ordering::Greater => s.regressed += 1,
            std::cmp::Ordering::Equal => s.unchanged += 1,
        }
        s.nodes_delta += co.nodes_expanded as i64 - bo.nodes_expanded as i64;
        if bw != cw || bl != cl || bo.hp_lost != co.hp_lost || bo.nodes_expanded != co.nodes_expanded {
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
    let mut want = MetricKind::V2;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--exact" => exact = true,
            "--metric" => want = MetricKind::parse(it.next().ok_or("--metric 后面缺少口径名")?)?,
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
    let mut param_diffs = result_param_diffs(&base.search, &cand.search);
    let (bp, b_inferred) = effective_policy(&base);
    let (cp, c_inferred) = effective_policy(&cand);
    for (side, inferred) in [("base", b_inferred), ("cand", c_inferred)] {
        if inferred {
            println!("提示: {side} 没有记录完整策略（旧格式），按当前程序的默认策略 + 束宽/节点上限推定");
        }
    }
    param_diffs.extend(policy_only_diffs(&bp, &cp));
    for d in &param_diffs {
        println!("!!! 搜索参数不同: {d}");
    }
    for d in ignored_param_diffs(&base.search, &cand.search) {
        println!("提示: {d}（不计入参数一致性判定）");
    }
    if base.search.time_budget_ms != 0 || cand.search.time_budget_ms != 0 {
        println!("警告: 有一边时间预算非 0，结果可能随机器负载变化");
    }
    if exact {
        for (side, r, pol) in [("base", &base, &bp), ("cand", &cand, &cp)] {
            if let Some(n) = parallel_repro_note(side, &r.search, pol) {
                println!("{n}");
            }
        }
    }
    let p = pair(&base.roots, &cand.roots);
    if exact { run_exact(&p, &param_diffs) } else { run_quality(&p, want) }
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

fn run_quality(p: &Pairing, want: MetricKind) -> Result<(), String> {
    let s = quality(p, want);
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
    let new_metric = s.metric != Metric::LegacyHpLost;
    if let Metric::Adjusted(k) = s.metric {
        if k != want {
            println!("!!! 有一边的结果没有 {} 字段（v2 之前的 bench 结果），退回 {}", want.name(), k.name());
        }
        let desc = match k {
            MetricKind::V1 => "终局生命 − 9 × 用药瓶数；没打赢 = −9 × 开战持有瓶数",
            MetricKind::V2 => "终局生命 + 药水栏价值差，内核计价 + 求解器整场结算修正",
            MetricKind::V2Literal => "终局生命 + 终局药水栏价值 − 开战药水栏价值，内核计价、不带修正",
        };
        println!("口径: {}（{desc}），胜负按进程内回放", k.name());
    } else {
        println!("!!! 有一边是旧格式结果（没有 finalHp 等终局字段），退回旧的掉血口径");
        println!("!!! 旧口径的缺陷：战斗中回过血的根掉血可大于开战生命，「负→胜」可能被记成退化；用新版 sts2 bench 重跑两边可避免");
    }
    println!("负→胜 {} 根{}", s.lost_to_won.len(), list_names(&s.lost_to_won));
    println!("胜→负 {} 根{}", s.won_to_lost.len(), list_names(&s.won_to_lost));
    if new_metric {
        println!(
            "折算终局生命净差 {}（Σ base − cand，负数为变好，与旧口径掉血净值同向）  改善 {}  退化 {}  不变 {}",
            signed(s.net_hp),
            s.improved,
            s.regressed,
            s.unchanged
        );
        println!("  折算终局生命合计: base {}，cand {}", fmt_centi(s.base_total), fmt_centi(s.cand_total));
    } else {
        println!(
            "掉血净值 {}（cand − base，负数为变好）  改善 {}  退化 {}  不变 {}",
            signed(s.net_hp),
            s.improved,
            s.regressed,
            s.unchanged
        );
        println!(
            "  其中未取胜按开战时全部当前生命折算: base {} 根，cand {} 根",
            s.base_converted, s.cand_converted
        );
    }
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
        pad(if new_metric { "折算终局" } else { "可比掉血" }, 10),
        pad("差", 5),
        pad("原始掉血", 10)
    );
    for c in &s.changed {
        let wl = |w: bool| if w { "胜" } else { "负" };
        let (bw, cw) = if new_metric {
            (c.base.final_outcome.as_ref().is_some_and(|f| f.metric_won), c.cand.final_outcome.as_ref().is_some_and(|f| f.metric_won))
        } else {
            (c.base.won, c.cand.won)
        };
        // 新口径显示折算终局生命本身（越高越好），差仍按「负数为变好」= base − cand。
        let (bv, cv) = if new_metric { (-c.base_loss, -c.cand_loss) } else { (c.base_loss, c.cand_loss) };
        println!(
            "  {}  {}  {}  {}  {}  {}→{} ({:+})",
            pad(&c.name, name_w),
            pad(&format!("{}→{}", wl(bw), wl(cw)), 6),
            pad(&format!("{}→{}", fmt_centi(bv), fmt_centi(cv)), 10),
            pad(&signed(c.cand_loss - c.base_loss), 5),
            pad(&format!("{}→{}", c.base.hp_lost, c.cand.hp_lost), 10),
            c.base.nodes_expanded,
            c.cand.nodes_expanded,
            c.cand.nodes_expanded as i64 - c.base.nodes_expanded as i64
        );
    }
    Ok(())
}

fn signed(c: i64) -> String {
    if c > 0 { format!("+{}", fmt_centi(c)) } else { fmt_centi(c) }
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
            final_outcome: None,
            boss_policy: false,
            refine: None,
            closure_healing_certified: None,
            closure_growth_zero_certified: None,
            escort: None,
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
        let s = quality(&pair(&base, &cand), MetricKind::V2);
        assert_eq!(s.paired, 4);
        assert_eq!(s.lost_to_won, ["flip_up"]);
        assert_eq!(s.won_to_lost, ["flip_down"]);
        // flip_up: 50→20 (-30)；better: 10→4 (-6)；same 0；flip_down: 5→40 (+35)
        assert_eq!(s.net_hp, -100);
        assert_eq!((s.improved, s.regressed, s.unchanged), (2, 1, 1));
        assert_eq!((s.base_converted, s.cand_converted), (1, 1));
        assert_eq!(s.nodes_delta, 10);
        assert_eq!(s.changed.iter().map(|c| c.name.as_str()).collect::<Vec<_>>(), ["flip_up", "better", "flip_down"]);
    }

    fn with_final(mut o: RootOutcome, won: bool, final_hp: i32, potions: i32, held: i32) -> RootOutcome {
        let (fh, adj) = crate::outcome::metric(won, final_hp, potions, held);
        o.final_outcome = Some(crate::outcome::FinalOutcome {
            metric_won: won,
            final_hp: fh,
            potions_used: potions,
            potions_held_at_start: held,
            adjusted_final_hp: adj,
            final_hp_source: "replay".to_owned(),
            replay: crate::outcome::ReplayInfo {
                ok: true,
                matches_search: true,
                outcome: "CombatEnded".to_owned(),
                use_potion_actions: potions,
                potion_slots_consumed: potions,
                hp_lost: o.hp_lost,
                issues: Vec::new(),
            },
            metric_v2: None,
        });
        o
    }

    #[test]
    fn quality_uses_adjusted_final_hp_when_both_sides_have_it() {
        // 开战 40 血、战斗中回过血：旧口径「负 40 → 胜 85」记成退化，新口径是改善。
        let base = vec![
            rec("healed", with_final(outcome(false, 2, 40, 100, vec![]), false, 0, 0, 2)),
            rec("potion", with_final(outcome(true, 10, 80, 100, vec![]), true, 70, 0, 2)),
        ];
        let cand = vec![
            rec("healed", with_final(outcome(true, 85, 40, 100, vec![]), true, 30, 1, 2)),
            rec("potion", with_final(outcome(true, 5, 80, 100, vec![]), true, 75, 1, 2)),
        ];
        // 结果里没有 v2 字段：要 v2 时退回 v1
        let s = quality(&pair(&base, &cand), MetricKind::V2);
        assert_eq!(s.metric, Metric::Adjusted(MetricKind::V1));
        assert_eq!(s.lost_to_won, ["healed"]);
        // healed: −18 → 21（改善 39）；potion: 70 → 66（退化 4）；净差 = Σ(base − cand) = −39 + 4
        assert_eq!(s.net_hp, -3500);
        assert_eq!((s.base_total, s.cand_total), (5200, 8700));
        assert_eq!((s.improved, s.regressed, s.unchanged), (1, 1, 0));

        // 任一边是旧格式：整体退回旧口径
        let old = vec![rec("healed", outcome(false, 2, 40, 100, vec![])), rec("potion", outcome(true, 10, 80, 100, vec![]))];
        let s = quality(&pair(&old, &cand), MetricKind::V2);
        assert_eq!(s.metric, Metric::LegacyHpLost);
        assert_eq!(s.regressed, 1); // 负 40 → 胜 85 被记成退化（旧口径的已知缺陷）
    }

    #[test]
    fn final_fields_roundtrip_flat_and_old_format_reads_as_none() {
        let o = with_final(outcome(true, 3, 80, 10, vec![end()]), true, 77, 1, 3);
        let r = rec("a", o);
        let v = serde_json::to_value(&r).unwrap();
        assert_eq!(v["finalHp"], 77);
        assert_eq!(v["adjustedFinalHp"], 68);
        assert_eq!(v["potionsHeldAtStart"], 3);
        let back: RootRecord = serde_json::from_value(v).unwrap();
        assert_eq!(back, r);
        let old = serde_json::to_value(rec("b", outcome(true, 1, 80, 10, vec![]))).unwrap();
        assert!(old.get("finalHp").is_none());
        let back: RootRecord = serde_json::from_value(old).unwrap();
        assert!(back.outcome.unwrap().final_outcome.is_none());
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
    fn parallel_repro_note_flags_portfolio_configs() {
        let s1 = SearchParams { beam_width: 96, max_nodes: 150000, dop: 1, time_budget_ms: 0 };
        let s4 = SearchParams { dop: 4, ..s1.clone() };
        let prod = serde_json::json!({"useBeamWidthPortfolio": true});
        let plain = serde_json::json!({"useBeamWidthPortfolio": false});
        assert_eq!(parallel_repro_note("base", &s1, &prod), None);
        assert!(parallel_repro_note("base", &s4, &prod).unwrap().starts_with("!!!"));
        assert!(parallel_repro_note("cand", &s4, &plain).unwrap().starts_with("提示"));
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
    fn full_policy_counts_for_param_consistency() {
        let search = SearchParams { beam_width: 90, max_nodes: 2_000_000, dop: 4, time_budget_ms: 0 };
        let old = BenchResults {
            format_version: 1,
            search: search.clone(),
            roots: vec![],
            summary: Default::default(),
            policy: None,
            policy_file: None,
            boss_policy: None,
            boss_policy_file: None,
            refine_turns: 0,
            refine_parallel: None,
            metric_version: None,
        };
        let (op, inferred) = effective_policy(&old);
        assert!(inferred);
        assert_eq!(op["beamWidth"], 90);
        let mut newer = old.clone();
        let mut p = op.clone();
        p["maxDegreeOfParallelism"] = json!(1);
        newer.policy = Some(p.clone());
        let (np, inferred) = effective_policy(&newer);
        assert!(!inferred);
        assert!(policy_only_diffs(&op, &np).is_empty());
        p["useBeamWidthPortfolio"] = json!(true);
        assert_eq!(policy_only_diffs(&op, &p), ["策略 useBeamWidthPortfolio: false → true"]);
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
