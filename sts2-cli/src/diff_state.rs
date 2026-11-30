//! `sts2 diff-state`：按字段路径比较两份战斗状态 JSON。
//!
//! 在 `serde_json::Value` 上做通用递归比较，不依赖 `LiveStateJson` 的具体字段；
//! 只有标识附注（`ID_KEYS`）和牌柄/生物柄注名（`handle_ref_kind`）用到字段名，缺了也只是少附注。

use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::process::ExitCode;

pub const USAGE: &str = "\
用法:
  sts2 diff-state <a.json> <b.json> [--ignore <模式>]... [--ignore-file <文件>] [--max N] [--by-section] [--json] [--canonical]

  输入    顶层同时有 state 和 outcome 视为 step 响应，取其中的 state；否则视为裸 LiveStateJson。
          两边都是 step 响应时，另比 rngStreams、outcome、won、pendingChoice（作为顶层字段）；
          只有一边是时不比这几项。
  路径    对象用 .键，数组用 [下标]；数组元素带标识字段时附注，如
          creatures[2]{handle=3,monsterId=MONSTER.NIBBIT}.powers[0]{powerId=POWER.WEAK_POWER}.amount
  数组    按位置比较；长度不同报一条长度差，公共前缀照常比，多出的元素各报一条。
  数值    按十进制数值精确比较，无容差：1 与 1.0 相同；数字与可解析为十进制的字符串按数值比
          （Dec 反序列化两种都接受）。null 与字段缺失视为相同。
  忽略    模式对不含附注的路径做匹配：* 或 [*] 匹配任意一段键或下标，** 匹配任意多段（含零段）；
          模式匹配路径本身或其任一祖先即忽略，如 rngStreams.*、creatures[*].monster.rng、
          **.floorAddedToDeck（注意 *.floorAddedToDeck 只匹配两段的路径）。
          --ignore 可给多次；--ignore-file 每行一个模式，# 起头为注释，空行忽略。
  --max N       文字输出最多列 N 处（默认 50，0 为不限）
  --by-section  另按顶层字段汇总差异数
  --json        输出机器可读结果（列出全部差异，不受 --max 限制）
  --canonical   比较前把两边状态规范化：牌柄换成「牌堆[位置]:牌ID+升级」引用、牌堆数组换成牌内容
                （player.hand/draw/discard/exhaust/play/deck，顶层 cards 删除，不在牌堆的牌进 offPileCards），
                creatures 换成以 player / c<combatId> 为键的对象，所有引用柄的字段换成引用串。
                用于比较两次独立抓取（柄号各自从 1 编起）或抓取与 step 结果。忽略模式按规范化后的路径写。

  退出码  无差异 0；有差异 1；用法或读文件错误 2。
";

/// 数组元素的标识字段，按显示顺序。生物：handle+monsterId；牌：handle+cardId；
/// 能力：powerId；遗物：relicId；充能球：orbId；附魔/苦痛：enchantmentId/afflictionId。
/// 药水栏 `player.potionSlots` 是字符串数组，值本身就是 ID，不需要附注。
const ID_KEYS: &[&str] =
    &["handle", "monsterId", "cardId", "powerId", "relicId", "orbId", "enchantmentId", "afflictionId"];

/// step 响应里除 state 以外参与比较的字段。
const STEP_META_KEYS: &[&str] = &["rngStreams", "outcome", "won", "pendingChoice"];

const VALUE_WIDTH: usize = 80;

#[derive(Clone, Debug, PartialEq)]
pub enum Seg {
    Key(String),
    Index(usize),
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Kind {
    Changed,
    /// 数组长度不同；a/b 为两边长度。
    Length,
    OnlyA,
    OnlyB,
}

impl Kind {
    fn as_str(self) -> &'static str {
        match self {
            Kind::Changed => "changed",
            Kind::Length => "length",
            Kind::OnlyA => "onlyA",
            Kind::OnlyB => "onlyB",
        }
    }
}

#[derive(Clone, Debug)]
pub struct Diff {
    pub segs: Vec<Seg>,
    /// 带标识附注的路径。
    pub path: String,
    pub kind: Kind,
    pub a: Value,
    pub b: Value,
}

impl Diff {
    pub fn plain_path(&self) -> String {
        plain_path(&self.segs)
    }
    pub fn section(&self) -> String {
        match self.segs.first() {
            Some(Seg::Key(k)) => k.clone(),
            Some(Seg::Index(i)) => format!("[{i}]"),
            None => "(根)".to_owned(),
        }
    }
}

pub fn plain_path(segs: &[Seg]) -> String {
    let mut s = String::new();
    for seg in segs {
        match seg {
            Seg::Key(k) => {
                if !s.is_empty() {
                    s.push('.');
                }
                s.push_str(k);
            }
            Seg::Index(i) => s.push_str(&format!("[{i}]")),
        }
    }
    s
}

// ---------- 输入识别 ----------

#[derive(Debug)]
pub struct Input {
    pub is_step: bool,
    /// state 的字段（step 响应时再并入 STEP_META_KEYS）。
    pub top: Map<String, Value>,
    pub outcome: Option<String>,
    pub error: Option<String>,
}

pub fn classify(v: Value) -> Result<Input, String> {
    let Value::Object(mut obj) = v else {
        return Err("顶层不是 JSON 对象".to_owned());
    };
    if !(obj.contains_key("state") && obj.contains_key("outcome")) {
        return Ok(Input { is_step: false, top: obj, outcome: None, error: None });
    }
    let mut top = match obj.remove("state") {
        Some(Value::Object(m)) => m,
        Some(Value::Null) | None => Map::new(),
        Some(_) => return Err("step 响应的 state 不是对象".to_owned()),
    };
    for k in STEP_META_KEYS {
        top.insert((*k).to_owned(), obj.get(*k).cloned().unwrap_or(Value::Null));
    }
    let outcome = obj.get("outcome").and_then(Value::as_str).map(str::to_owned);
    let error = obj.get("error").and_then(Value::as_str).map(str::to_owned);
    Ok(Input { is_step: true, top, outcome, error })
}

/// 两边都是 step 响应才比 meta 字段；返回是否比了。
fn align_meta(a: &mut Input, b: &mut Input) -> bool {
    if a.is_step && b.is_step {
        return true;
    }
    for side in [a, b] {
        if side.is_step {
            for k in STEP_META_KEYS {
                side.top.remove(*k);
            }
        }
    }
    false
}

// ---------- 数值 ----------

/// 把十进制写法规整成（负号, 有效数字, 指数），数值相同则结果相同。不是十进制数返回 None。
fn canon_decimal(s: &str) -> Option<(bool, String, i64)> {
    let s = s.trim();
    let (neg, s) = match s.as_bytes().first()? {
        b'-' => (true, &s[1..]),
        b'+' => (false, &s[1..]),
        _ => (false, s),
    };
    let (mant, exp) = match s.find(['e', 'E']) {
        Some(i) => (&s[..i], s[i + 1..].parse::<i64>().ok()?),
        None => (s, 0),
    };
    let (int, frac) = mant.split_once('.').unwrap_or((mant, ""));
    if int.is_empty() && frac.is_empty() {
        return None;
    }
    if !int.bytes().chain(frac.bytes()).all(|c| c.is_ascii_digit()) {
        return None;
    }
    let mut digits: String = int.chars().chain(frac.chars()).collect();
    let mut exp = exp.checked_sub(frac.len() as i64)?;
    let lead = digits.len() - digits.trim_start_matches('0').len();
    digits.drain(..lead);
    if digits.is_empty() {
        return Some((false, String::new(), 0));
    }
    let trimmed = digits.trim_end_matches('0').len();
    exp = exp.checked_add((digits.len() - trimmed) as i64)?;
    digits.truncate(trimmed);
    Some((neg, digits, exp))
}

fn number_text(v: &Value) -> Option<String> {
    match v {
        // serde_json 的浮点用最短往返写法输出，同一 f64 写法唯一。
        Value::Number(n) => Some(n.to_string()),
        Value::String(s) => Some(s.clone()),
        _ => None,
    }
}

pub fn scalar_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::String(x), Value::String(y)) => x == y,
        (Value::Number(_), Value::Number(_) | Value::String(_)) | (Value::String(_), Value::Number(_)) => {
            match (number_text(a).and_then(|t| canon_decimal(&t)), number_text(b).and_then(|t| canon_decimal(&t))) {
                (Some(x), Some(y)) => x == y,
                _ => false,
            }
        }
        _ => a == b,
    }
}

// ---------- 比较 ----------

fn ident(v: &Value) -> Option<String> {
    let obj = v.as_object()?;
    let parts: Vec<String> = ID_KEYS
        .iter()
        .filter_map(|k| match obj.get(*k)? {
            Value::String(s) => Some(format!("{k}={s}")),
            n @ (Value::Number(_) | Value::Bool(_)) => Some(format!("{k}={n}")),
            _ => None,
        })
        .collect();
    (!parts.is_empty()).then(|| parts.join(","))
}

fn annotate(a: Option<&Value>, b: Option<&Value>) -> String {
    match (a.and_then(ident), b.and_then(ident)) {
        (Some(x), Some(y)) if x == y => format!("{{{x}}}"),
        (Some(x), Some(y)) => format!("{{{x} ≠ {y}}}"),
        (Some(x), None) | (None, Some(x)) => format!("{{{x}}}"),
        (None, None) => String::new(),
    }
}

fn non_null(v: Option<&Value>) -> Option<&Value> {
    v.filter(|v| !v.is_null())
}

struct Walker {
    segs: Vec<Seg>,
    path: String,
    out: Vec<Diff>,
}

impl Walker {
    fn push(&mut self, kind: Kind, a: Value, b: Value) {
        self.out.push(Diff { segs: self.segs.clone(), path: self.path.clone(), kind, a, b });
    }

    fn enter(&mut self, seg: Seg, note: &str, f: impl FnOnce(&mut Self)) {
        let old = self.path.len();
        match &seg {
            Seg::Key(k) => {
                if !self.path.is_empty() {
                    self.path.push('.');
                }
                self.path.push_str(k);
            }
            Seg::Index(i) => self.path.push_str(&format!("[{i}]")),
        }
        self.path.push_str(note);
        self.segs.push(seg);
        f(self);
        self.segs.pop();
        self.path.truncate(old);
    }

    fn walk(&mut self, a: Option<&Value>, b: Option<&Value>) {
        match (non_null(a), non_null(b)) {
            (None, None) => {}
            (Some(x), None) => self.push(Kind::OnlyA, x.clone(), Value::Null),
            (None, Some(y)) => self.push(Kind::OnlyB, Value::Null, y.clone()),
            (Some(Value::Object(x)), Some(Value::Object(y))) => self.walk_object(x, y),
            (Some(Value::Array(x)), Some(Value::Array(y))) => self.walk_array(x, y),
            (Some(x), Some(y)) => {
                if !scalar_eq(x, y) {
                    self.push(Kind::Changed, x.clone(), y.clone());
                }
            }
        }
    }

    fn walk_object(&mut self, a: &Map<String, Value>, b: &Map<String, Value>) {
        let mut keys: Vec<&String> = a.keys().collect();
        keys.extend(b.keys().filter(|k| !a.contains_key(*k)));
        for k in keys {
            self.enter(Seg::Key(k.clone()), "", |w| w.walk(a.get(k), b.get(k)));
        }
    }

    fn walk_array(&mut self, a: &[Value], b: &[Value]) {
        if a.len() != b.len() {
            self.push(Kind::Length, json!(a.len()), json!(b.len()));
        }
        for i in 0..a.len().max(b.len()) {
            let (x, y) = (a.get(i), b.get(i));
            let note = annotate(x, y);
            self.enter(Seg::Index(i), &note, |w| match (x, y) {
                // 多出的元素即使是 null 也报一条。
                (Some(x), None) => w.push(Kind::OnlyA, x.clone(), Value::Null),
                (None, Some(y)) => w.push(Kind::OnlyB, Value::Null, y.clone()),
                _ => w.walk(x, y),
            });
        }
    }
}

pub fn diff_values(a: &Value, b: &Value) -> Vec<Diff> {
    let mut w = Walker { segs: Vec::new(), path: String::new(), out: Vec::new() };
    w.walk(Some(a), Some(b));
    w.out
}

// ---------- 忽略模式 ----------

#[derive(Clone, Debug, PartialEq)]
enum PSeg {
    Key(String),
    Index(usize),
    Any,
    AnyMany,
}

#[derive(Clone, Debug)]
pub struct Pattern {
    pub text: String,
    segs: Vec<PSeg>,
}

impl Pattern {
    pub fn parse(text: &str) -> Result<Pattern, String> {
        let bad = |why: &str| format!("忽略模式 `{text}` 不合法: {why}");
        let mut segs = Vec::new();
        let mut key = String::new();
        let flush = |key: &mut String, segs: &mut Vec<PSeg>| {
            if !key.is_empty() {
                segs.push(match key.as_str() {
                    "*" => PSeg::Any,
                    "**" => PSeg::AnyMany,
                    k => PSeg::Key(k.to_owned()),
                });
                key.clear();
            }
        };
        let mut chars = text.trim().chars();
        while let Some(c) = chars.next() {
            match c {
                '.' => flush(&mut key, &mut segs),
                '[' => {
                    flush(&mut key, &mut segs);
                    let mut inner = String::new();
                    loop {
                        match chars.next() {
                            Some(']') => break,
                            Some(c) => inner.push(c),
                            None => return Err(bad("缺少 ]")),
                        }
                    }
                    segs.push(match inner.trim() {
                        "*" => PSeg::Any,
                        n => PSeg::Index(n.parse().map_err(|_| bad("[] 里只能是下标或 *"))?),
                    });
                }
                ']' => return Err(bad("多余的 ]")),
                c => key.push(c),
            }
        }
        flush(&mut key, &mut segs);
        if segs.is_empty() {
            return Err(bad("为空"));
        }
        Ok(Pattern { text: text.trim().to_owned(), segs })
    }

    /// 模式匹配路径本身或其任一祖先。
    pub fn matches(&self, path: &[Seg]) -> bool {
        prefix_match(&self.segs, path)
    }
}

fn prefix_match(p: &[PSeg], s: &[Seg]) -> bool {
    let Some((head, rest)) = p.split_first() else { return true };
    if *head == PSeg::AnyMany {
        return (0..=s.len()).any(|k| prefix_match(rest, &s[k..]));
    }
    let Some((seg, srest)) = s.split_first() else { return false };
    let ok = match (head, seg) {
        (PSeg::Any, _) => true,
        (PSeg::Key(k), Seg::Key(x)) => k == x,
        (PSeg::Index(i), Seg::Index(x)) => i == x,
        _ => false,
    };
    ok && prefix_match(rest, srest)
}

pub fn parse_ignore_file(text: &str) -> Result<Vec<Pattern>, String> {
    text.lines()
        .map(str::trim)
        .filter(|l| !l.is_empty() && !l.starts_with('#'))
        .map(Pattern::parse)
        .collect()
}

pub struct Outcome {
    pub kept: Vec<Diff>,
    /// 每个模式忽略的处数（一处只记在第一个匹配的模式上）。
    pub ignored_by: Vec<usize>,
}

impl Outcome {
    pub fn ignored(&self) -> usize {
        self.ignored_by.iter().sum()
    }
}

pub fn apply_ignores(diffs: Vec<Diff>, pats: &[Pattern]) -> Outcome {
    let mut ignored_by = vec![0; pats.len()];
    let mut kept = Vec::new();
    for d in diffs {
        match pats.iter().position(|p| p.matches(&d.segs)) {
            Some(i) => ignored_by[i] += 1,
            None => kept.push(d),
        }
    }
    Outcome { kept, ignored_by }
}

// ---------- 显示 ----------

/// 牌柄/生物柄 → 名字，用于给 `*Handles` / `*Handle` 字段的整数值注名。
#[derive(Default)]
struct Names {
    cards: BTreeMap<i64, String>,
    creatures: BTreeMap<i64, String>,
}

impl Names {
    fn from(top: &Map<String, Value>) -> Names {
        let mut n = Names::default();
        let short = |s: &str| s.rsplit('.').next().unwrap_or(s).to_owned();
        for c in top.get("cards").and_then(Value::as_array).into_iter().flatten() {
            if let (Some(h), Some(id)) = (c["handle"].as_i64(), c["cardId"].as_str()) {
                let plus = if c["upgradeLevel"].as_i64().unwrap_or(0) > 0 { "+" } else { "" };
                n.cards.insert(h, format!("{}{plus}", short(id)));
            }
        }
        for c in top.get("creatures").and_then(Value::as_array).into_iter().flatten() {
            if let Some(h) = c["handle"].as_i64() {
                let name = c["monsterId"].as_str().map(short).unwrap_or_else(|| "玩家".to_owned());
                n.creatures.insert(h, name);
            }
        }
        n
    }
}

/// 按字段名判断整数是哪种柄。`handle` 本身是元素自己的标识，已在附注里，不注名。
fn handle_ref_kind(segs: &[Seg]) -> Option<bool> {
    let key = segs.iter().rev().find_map(|s| match s {
        Seg::Key(k) => Some(k.as_str()),
        Seg::Index(_) => None,
    })?;
    const CREATURE_LISTS: &[&str] =
        &["allyHandles", "enemyHandles", "escapedHandles", "removedHandles", "spawnedEnemyHandles", "petHandles"];
    if key.contains("Creature") || key.contains("Target") || CREATURE_LISTS.contains(&key) {
        Some(true)
    } else if key.ends_with("Handles") || (key.ends_with("Handle") && key != "handle") {
        Some(false)
    } else {
        None
    }
}

fn truncate(s: String) -> String {
    if s.chars().count() <= VALUE_WIDTH {
        return s;
    }
    let mut t: String = s.chars().take(VALUE_WIDTH - 1).collect();
    t.push('…');
    t
}

fn show_value(v: &Value, segs: &[Seg], names: &Names) -> String {
    let text = serde_json::to_string(v).unwrap_or_default();
    let named = match (v.as_i64(), handle_ref_kind(segs)) {
        (Some(h), Some(true)) => names.creatures.get(&h),
        (Some(h), Some(false)) => names.cards.get(&h),
        _ => None,
    };
    truncate(match named {
        Some(n) => format!("{text}({n})"),
        None => text,
    })
}

fn describe(d: &Diff, na: &Names, nb: &Names) -> String {
    match d.kind {
        Kind::Length => format!("{}: 长度 {} → {}", d.path, d.a, d.b),
        Kind::OnlyA => format!("{}: {} → (缺失)", d.path, show_value(&d.a, &d.segs, na)),
        Kind::OnlyB => format!("{}: (缺失) → {}", d.path, show_value(&d.b, &d.segs, nb)),
        Kind::Changed => {
            format!("{}: {} → {}", d.path, show_value(&d.a, &d.segs, na), show_value(&d.b, &d.segs, nb))
        }
    }
}

fn by_section(diffs: &[Diff]) -> Vec<(String, usize)> {
    let mut order: Vec<(String, usize)> = Vec::new();
    for d in diffs {
        let s = d.section();
        match order.iter_mut().find(|(k, _)| *k == s) {
            Some((_, n)) => *n += 1,
            None => order.push((s, 1)),
        }
    }
    order
}

fn input_desc(i: &Input) -> String {
    if i.is_step { format!("step 响应 outcome={}", i.outcome.as_deref().unwrap_or("?")) } else { "裸状态".to_owned() }
}

// ---------- 入口 ----------

struct Opts {
    paths: Vec<String>,
    patterns: Vec<Pattern>,
    max: usize,
    by_section: bool,
    json: bool,
    canonical: bool,
}

fn parse_args(args: &[String]) -> Result<Option<Opts>, String> {
    let mut o = Opts { paths: Vec::new(), patterns: Vec::new(), max: 50, by_section: false, json: false, canonical: false };
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => return Ok(None),
            "--ignore" => o.patterns.push(Pattern::parse(it.next().ok_or("--ignore 后面缺少模式")?)?),
            "--ignore-file" => {
                let path = it.next().ok_or("--ignore-file 后面缺少文件路径")?;
                let text = std::fs::read_to_string(path).map_err(|e| format!("读取 {path}: {e}"))?;
                o.patterns.extend(parse_ignore_file(&text).map_err(|e| format!("{path}: {e}"))?);
            }
            "--max" => {
                let v = it.next().ok_or("--max 后面缺少数值")?;
                o.max = v.parse().map_err(|_| format!("--max 的值不是合法数字: {v}"))?;
            }
            "--by-section" => o.by_section = true,
            "--json" => o.json = true,
            "--canonical" => o.canonical = true,
            s if s.starts_with('-') => return Err(format!("diff-state 不认识的参数: {s}\n\n{USAGE}")),
            s => o.paths.push(s.to_owned()),
        }
    }
    if o.paths.len() != 2 {
        return Err(format!("diff-state 需要且只需要两个状态文件\n\n{USAGE}"));
    }
    Ok(Some(o))
}

fn load(path: &str) -> Result<Input, String> {
    let bytes = std::fs::read(path).map_err(|e| format!("读取 {path}: {e}"))?;
    let v: Value = serde_json::from_slice(&bytes).map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    classify(v).map_err(|e| format!("{path}: {e}"))
}

/// 返回是否有差异。
fn run(args: &[String]) -> Result<bool, String> {
    let Some(o) = parse_args(args)? else {
        print!("{USAGE}");
        return Ok(false);
    };
    let (pa, pb) = (&o.paths[0], &o.paths[1]);
    let mut a = load(pa)?;
    let mut b = load(pb)?;
    for (p, i) in [(pa, &a), (pb, &b)] {
        if i.is_step && i.outcome.as_deref().is_some_and(|s| s == "Error" || s == "Unsupported") {
            eprintln!("警告: {p} 的 step 结果为 {}: {}", i.outcome.as_deref().unwrap_or(""), i.error.as_deref().unwrap_or(""));
        }
    }
    let meta = align_meta(&mut a, &mut b);
    if o.canonical {
        a.top = crate::canonical::canonicalize(&a.top);
        b.top = crate::canonical::canonicalize(&b.top);
    }
    let (va, vb) = (Value::Object(a.top.clone()), Value::Object(b.top.clone()));
    let res = apply_ignores(diff_values(&va, &vb), &o.patterns);
    let sections = by_section(&res.kept);

    if o.json {
        let diffs: Vec<Value> = res
            .kept
            .iter()
            .map(|d| {
                json!({
                    "path": d.path,
                    "plainPath": d.plain_path(),
                    "section": d.section(),
                    "kind": d.kind.as_str(),
                    "a": d.a,
                    "b": d.b,
                })
            })
            .collect();
        let ignored_by: Map<String, Value> =
            o.patterns.iter().zip(&res.ignored_by).map(|(p, n)| (p.text.clone(), json!(n))).collect();
        let out = json!({
            "a": {"path": pa, "kind": if a.is_step { "step" } else { "state" }},
            "b": {"path": pb, "kind": if b.is_step { "step" } else { "state" }},
            "stepFieldsCompared": meta,
            "canonical": o.canonical,
            "differences": res.kept.len(),
            "ignored": res.ignored(),
            "ignoredByPattern": ignored_by,
            "bySection": sections.iter().map(|(k, n)| (k.clone(), json!(n))).collect::<Map<_, _>>(),
            "diffs": diffs,
        });
        println!("{}", serde_json::to_string_pretty(&out).map_err(|e| format!("序列化失败: {e}"))?);
        return Ok(!res.kept.is_empty());
    }

    let detail: Vec<String> = o
        .patterns
        .iter()
        .zip(&res.ignored_by)
        .filter(|(_, n)| **n > 0)
        .map(|(p, n)| format!("{}: {n}", p.text))
        .collect();
    let detail = if detail.is_empty() { String::new() } else { format!("（{}）", detail.join("，")) };
    println!(
        "差异 {} 处，忽略 {} 处{detail}；a: {}，b: {}",
        res.kept.len(),
        res.ignored(),
        input_desc(&a),
        input_desc(&b)
    );
    let (na, nb) = (Names::from(&a.top), Names::from(&b.top));
    let shown = if o.max == 0 { res.kept.len() } else { o.max.min(res.kept.len()) };
    for d in &res.kept[..shown] {
        println!("{}", describe(d, &na, &nb));
    }
    if shown < res.kept.len() {
        println!("…… 还有 {} 处未显示（--max 调整，0 为不限）", res.kept.len() - shown);
    }
    if o.by_section && !sections.is_empty() {
        println!("按顶层字段:");
        let w = sections.iter().map(|(k, _)| k.chars().count()).max().unwrap_or(0);
        for (k, n) in &sections {
            println!("  {k:<w$}  {n}");
        }
    }
    if !meta && (a.is_step || b.is_step) {
        println!("注: 只有一边是 step 响应，未比较 {}", STEP_META_KEYS.join("/"));
    }
    Ok(!res.kept.is_empty())
}

pub fn main(args: &[String]) -> ExitCode {
    match run(args) {
        Ok(false) => ExitCode::SUCCESS,
        Ok(true) => ExitCode::from(1),
        Err(e) => {
            eprintln!("错误: {e}");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn paths(a: Value, b: Value) -> Vec<String> {
        diff_values(&a, &b).iter().map(|d| d.path.clone()).collect()
    }

    #[test]
    fn same_number_different_spelling_is_equal() {
        assert!(diff_values(&json!({"x": 1, "y": 2.50, "z": -0.0, "w": 1e2}), &json!({"x": 1.0, "y": 2.5, "z": 0, "w": 100}))
            .is_empty());
        assert!(scalar_eq(&json!(12.75), &json!("12.75")));
        assert!(scalar_eq(&json!("1.50"), &json!(1.5)));
        assert!(scalar_eq(&json!(18366190381405417729u64), &json!(18366190381405417729u64)));
    }

    #[test]
    fn real_numeric_difference_is_kept() {
        let d = diff_values(&json!({"x": 0.1, "y": 18366190381405417729u64}), &json!({"x": 0.1000001, "y": 18366190381405417728u64}));
        assert_eq!(d.len(), 2);
        assert!(!scalar_eq(&json!(1), &json!("1x")));
        assert!(!scalar_eq(&json!("1.0"), &json!("1")), "两边都是字符串时按字符串比");
        assert!(!scalar_eq(&json!(true), &json!(1)));
    }

    #[test]
    fn canon_decimal_forms() {
        assert_eq!(canon_decimal("100"), canon_decimal("1e2"));
        assert_eq!(canon_decimal("0.0"), canon_decimal("-0"));
        assert_eq!(canon_decimal("007.50"), Some((false, "75".to_owned(), -1)));
        assert_eq!(canon_decimal("."), None);
        assert_eq!(canon_decimal("abc"), None);
    }

    #[test]
    fn null_equals_missing() {
        assert!(diff_values(&json!({"a": null, "b": 1}), &json!({"b": 1})).is_empty());
        let d = diff_values(&json!({"a": 3}), &json!({"a": null}));
        assert_eq!(d.len(), 1);
        assert_eq!(d[0].kind, Kind::OnlyA);
    }

    #[test]
    fn array_length_difference() {
        let d = diff_values(&json!({"h": [1, 2, 3]}), &json!({"h": [1, 9]}));
        let got: Vec<(String, Kind)> = d.iter().map(|d| (d.path.clone(), d.kind)).collect();
        assert_eq!(
            got,
            vec![("h".to_owned(), Kind::Length), ("h[1]".to_owned(), Kind::Changed), ("h[2]".to_owned(), Kind::OnlyA)]
        );
        assert_eq!(d[0].a, json!(3));
        // 多出的 null 也报。
        let d = diff_values(&json!({"p": ["X"]}), &json!({"p": ["X", null]}));
        assert_eq!(d.iter().map(|d| d.kind).collect::<Vec<_>>(), vec![Kind::Length, Kind::OnlyB]);
    }

    #[test]
    fn nested_path_with_identity_notes() {
        let a = json!({"creatures": [
            {"handle": 1, "monsterId": null, "powers": []},
            {"handle": 3, "monsterId": "MONSTER.NIBBIT", "powers": [{"powerId": "POWER.WEAK_POWER", "amount": 1}]}
        ]});
        let mut b = a.clone();
        b["creatures"][1]["powers"][0]["amount"] = json!(2);
        let d = diff_values(&a, &b);
        assert_eq!(d.len(), 1);
        assert_eq!(d[0].path, "creatures[1]{handle=3,monsterId=MONSTER.NIBBIT}.powers[0]{powerId=POWER.WEAK_POWER}.amount");
        assert_eq!(d[0].plain_path(), "creatures[1].powers[0].amount");
        assert_eq!(d[0].section(), "creatures");
        // 标识不同时两边都附注。
        let p = paths(json!({"cards": [{"handle": 5, "cardId": "A"}]}), json!({"cards": [{"handle": 6, "cardId": "B"}]}));
        assert_eq!(p[0], "cards[0]{handle=5,cardId=A ≠ handle=6,cardId=B}.cardId");
    }

    #[test]
    fn ignore_patterns_with_wildcards() {
        let p = |s: &str| Pattern::parse(s).unwrap();
        let rng = vec![Seg::Key("rngStreams".into()), Seg::Key("shuffle".into()), Seg::Key("s0".into())];
        assert!(p("rngStreams.*").matches(&rng));
        assert!(p("rngStreams").matches(&rng));
        assert!(!p("rngStream").matches(&rng));
        let mrng = vec![Seg::Key("creatures".into()), Seg::Index(2), Seg::Key("monster".into()), Seg::Key("rng".into()), Seg::Key("s1".into())];
        assert!(p("creatures[*].monster.rng").matches(&mrng));
        assert!(p("creatures[2].monster").matches(&mrng));
        assert!(p("creatures.*.monster").matches(&mrng));
        assert!(!p("creatures[1].monster").matches(&mrng));
        let floor = vec![Seg::Key("cards".into()), Seg::Index(3), Seg::Key("floorAddedToDeck".into())];
        assert!(!p("*.floorAddedToDeck").matches(&floor), "* 只匹配一段");
        assert!(p("*.*.floorAddedToDeck").matches(&floor));
        assert!(p("**.floorAddedToDeck").matches(&floor));
        assert!(p("**").matches(&floor));
        assert!(Pattern::parse("a[x]").is_err());
        assert!(Pattern::parse("a[1").is_err());

        let pats = parse_ignore_file("# 注释\n\n  rngStreams.*  \n**.amount\n").unwrap();
        assert_eq!(pats.len(), 2);
        let a = json!({"rngStreams": {"shuffle": {"s0": 1, "s1": 2}}, "p": [{"amount": 1}], "e": 3});
        let b = json!({"rngStreams": {"shuffle": {"s0": 5, "s1": 6}}, "p": [{"amount": 2}], "e": 4});
        let r = apply_ignores(diff_values(&a, &b), &pats);
        assert_eq!(r.ignored_by, vec![2, 1]);
        assert_eq!(r.kept.len(), 1);
        assert_eq!(r.kept[0].path, "e");
    }

    #[test]
    fn step_response_is_unwrapped() {
        let raw = json!({"player": {"energy": 3}, "roundNumber": 1});
        let step = json!({
            "abiVersion": 1, "outcome": "Ok", "won": null,
            "state": {"player": {"energy": 2}, "roundNumber": 1},
            "rngStreams": {"shuffle": {"counter": 1}}, "pendingChoice": null, "errorCode": null, "error": null
        });
        let mut a = classify(raw).unwrap();
        let mut b = classify(step.clone()).unwrap();
        assert!(!a.is_step && b.is_step);
        assert!(!align_meta(&mut a, &mut b));
        let d = diff_values(&Value::Object(a.top), &Value::Object(b.top));
        assert_eq!(d.iter().map(|d| d.path.as_str()).collect::<Vec<_>>(), vec!["player.energy"]);

        // 两边都是 step 响应时比 rngStreams 等。
        let mut step2 = step.clone();
        step2["rngStreams"]["shuffle"]["counter"] = json!(2);
        step2["outcome"] = json!("Won");
        let mut a = classify(step).unwrap();
        let mut b = classify(step2).unwrap();
        assert!(align_meta(&mut a, &mut b));
        let mut p: Vec<String> = diff_values(&Value::Object(a.top), &Value::Object(b.top)).iter().map(|d| d.path.clone()).collect();
        p.sort();
        assert_eq!(p, vec!["outcome", "rngStreams.shuffle.counter"]);
    }

    #[test]
    fn handle_values_get_names() {
        let top = json!({"cards": [{"handle": 15, "cardId": "CARD.STRIKE_SILENT", "upgradeLevel": 1}],
                         "creatures": [{"handle": 3, "monsterId": "MONSTER.NIBBIT"}]});
        let names = Names::from(top.as_object().unwrap());
        let hand = vec![Seg::Key("player".into()), Seg::Key("handHandles".into()), Seg::Index(0)];
        assert_eq!(show_value(&json!(15), &hand, &names), "15(STRIKE_SILENT+)");
        let enemy = vec![Seg::Key("enemyHandles".into()), Seg::Index(0)];
        assert_eq!(show_value(&json!(3), &enemy, &names), "3(NIBBIT)");
        let own = vec![Seg::Key("cards".into()), Seg::Index(0), Seg::Key("handle".into())];
        assert_eq!(show_value(&json!(15), &own, &names), "15");
    }
}
