//! 常驻句柄入口：生命周期、终止状态、终局回放、panic 不越界、确定性、多句柄并发。
mod common;

use common::*;
use serde_json::{Value, json};
use std::time::Duration;
use sts2_combat_rs::resident::{
    RESIDENT_ABI_VERSION, sts2_rs_resident_abi_version, sts2_rs_resident_destroy,
    sts2_rs_resident_trim,
};
use sts2_combat_rs::{ABI_VERSION, sts2_rs_abi_version};

#[test]
fn versions_and_lifecycle() {
    // 已有入口的 ABI 版本不变（游戏内 C# 宿主逐字比对 1）。
    assert_eq!(sts2_rs_abi_version(), 1);
    assert_eq!(ABI_VERSION, 1);
    assert_eq!(sts2_rs_resident_abi_version(), RESIDENT_ABI_VERSION);

    let h = create(None);
    assert_ne!(h, 0);
    let i = info(h).unwrap();
    assert_eq!(i["config"]["maxPooledResourceSets"], 1);
    assert_eq!(i["pooledResourceSets"], 0);
    assert_eq!(sts2_rs_resident_destroy(h), 0);
    assert_eq!(sts2_rs_resident_destroy(h), -1, "second destroy reports unknown handle");
    assert!(info(h).is_none());
    assert_eq!(sts2_rs_resident_trim(h), -1);

    // 用销毁过的句柄求解：InvalidRequest / invalid_handle，而不是崩溃。
    let r = solve(h, &small_request(SMALL_NORMAL_ROOTS[0], 16, 2000));
    assert_eq!(r["status"], "InvalidRequest");
    assert_eq!(r["errorCode"], "invalid_handle");

    // 配置不合法 → 0。
    assert_eq!(create(Some(r#"{"maxPooled": 1}"#)), 0);
    let h2 = create(Some(r#"{"maxPooledResourceSets": 0, "retainNodeLimit": 100000}"#));
    assert_ne!(h2, 0);
    assert_eq!(sts2_rs_resident_destroy(h2), 0);
}

#[test]
fn invalid_and_unsupported_requests() {
    let h = create(None);
    let r = solve_bytes(h, b"{not json");
    assert_eq!(r["status"], "InvalidRequest");
    assert_eq!(r["errorCode"], "invalid_request_json");

    let mut req = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    req["policy"]["beamWidht"] = json!(3);
    let r = solve(h, &req);
    assert_eq!(r["status"], "InvalidRequest");
    assert_eq!(r["errorCode"], "invalid_policy");

    let mut req = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    req["unknownTopLevel"] = json!(true);
    assert_eq!(solve(h, &req)["status"], "InvalidRequest");

    let mut req = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    req["maxNodes"] = json!(0);
    assert_eq!(solve(h, &req)["errorCode"], "invalid_budget");

    let mut req = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    req["maxDegreeOfParallelism"] = json!(0);
    assert_eq!(solve(h, &req)["errorCode"], "invalid_budget");

    let mut req = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    req["liveState"]["cards"][0]["cardId"] = json!("CARD.NOT_A_REAL_CARD");
    let r = solve(h, &req);
    assert_eq!(r["status"], "Unsupported", "{r}");

    // routeAlternatives：大于 1 时照常求解，并写明未实现。
    let mut req = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    req["routeAlternatives"] = json!(3);
    let r = solve(h, &req);
    assert!(r["status"] == "Won" || r["status"] == "Lost", "{r}");
    assert_eq!(r["routeAlternatives"]["requested"], 3);
    assert_eq!(r["routeAlternatives"]["implemented"], false);
    assert_eq!(r["routeAlternatives"]["returned"], 1);
    req["routeAlternatives"] = json!(1);
    assert!(solve(h, &req)["routeAlternatives"].is_null());
    req["routeAlternatives"] = json!(0);
    assert_eq!(solve(h, &req)["status"], "InvalidRequest");
    sts2_rs_resident_destroy(h);
}

#[test]
fn node_budget_only_and_final_state_replay() {
    let h = create(None);
    for name in SMALL_NORMAL_ROOTS {
        let mut req = small_request(name, 24, 5000);
        req["returnFinalState"] = json!(true);
        let r = solve(h, &req);
        let status = r["status"].as_str().unwrap();
        assert!(status == "Won" || status == "Lost", "{name}: {r}");
        assert_eq!(r["effectiveBudget"]["timeBudgetMs"], 0, "node cap only, no time budget");
        assert_eq!(r["effectiveBudget"]["maxNodes"], 5000);
        assert_eq!(r["effectiveBudget"]["maxDegreeOfParallelism"], 1);
        assert!(r["solution"]["nodesExpanded"].as_u64().unwrap() <= 5000 * 4);
        let check = &r["finalStateCheck"];
        assert_eq!(check["consistent"], true, "{name}: {check}");
        let fs = &r["finalState"];
        assert!(fs["state"].is_object() && fs["rngStreams"].is_object(), "{name}");
        if status == "Won" {
            assert_eq!(fs["outcome"], "CombatEnded");
            assert_eq!(fs["won"], true);
            assert_eq!(
                fs["state"]["player"]["currentHp"].as_i64().unwrap(),
                check["finalHp"].as_i64().unwrap()
            );
        }
    }
    sts2_rs_resident_destroy(h);
}

#[test]
fn time_budget_is_honoured_when_given() {
    let h = create(None);
    let mut req = small_request(SMALL_NORMAL_ROOTS[1], 96, 50_000_000);
    req["timeBudgetMs"] = json!(30);
    let r = solve(h, &req);
    assert_eq!(r["effectiveBudget"]["timeBudgetMs"], 30);
    let s = r["status"].as_str().unwrap();
    assert!(matches!(s, "Timeout" | "Won" | "Lost"), "{r}");
    assert!(r["solution"]["actions"].is_array());
    sts2_rs_resident_destroy(h);
}

/// 同一句柄：同一请求先后两次、中间夹着别的局面再解一次，逐字相同；新句柄上也相同。并行度 2 同样。
#[test]
fn deterministic_on_same_handle_and_across_handles() {
    for dop in [1usize, 2] {
        let h = create(None);
        let mk = |name: &str| {
            let mut r = small_request(name, 24, 5000);
            r["maxDegreeOfParallelism"] = json!(dop);
            r["returnFinalState"] = json!(true);
            r
        };
        let a = mk(SMALL_NORMAL_ROOTS[0]);
        let first = canonical(&solve(h, &a));
        let second = canonical(&solve(h, &a));
        assert_eq!(first, second, "dop {dop}: back-to-back solves differ");
        for name in &SMALL_NORMAL_ROOTS[1..] {
            solve(h, &mk(name));
        }
        let third = canonical(&solve(h, &a));
        assert_eq!(first, third, "dop {dop}: solve after other roots differs");
        let fresh = create(None);
        let fourth = canonical(&solve(fresh, &a));
        assert_eq!(first, fourth, "dop {dop}: fresh handle differs");
        sts2_rs_resident_destroy(fresh);
        sts2_rs_resident_destroy(h);
        println!("dop {dop}: 4 solves identical ({} bytes canonical)", first.len());
    }
}

/// 多个句柄在不同线程上同时求解，结果与单线程顺序求解逐字相同。
#[test]
fn concurrent_handles_do_not_interfere() {
    let reqs: Vec<Value> = SMALL_NORMAL_ROOTS.iter().map(|n| small_request(n, 24, 5000)).collect();
    let h = create(None);
    let expected: Vec<String> = reqs.iter().map(|r| canonical(&solve(h, r))).collect();
    sts2_rs_resident_destroy(h);
    std::thread::scope(|s| {
        let joins: Vec<_> = (0..3)
            .map(|t| {
                let reqs = &reqs;
                s.spawn(move || {
                    let h = create(None);
                    let mut out = Vec::new();
                    for round in 0..3 {
                        for i in 0..reqs.len() {
                            let k = (i + t + round) % reqs.len();
                            out.push((k, canonical(&solve(h, &reqs[k]))));
                        }
                    }
                    sts2_rs_resident_destroy(h);
                    out
                })
            })
            .collect();
        for j in joins {
            for (k, got) in j.join().unwrap() {
                assert_eq!(got, expected[k], "root {k} differs under concurrency");
            }
        }
    });
}

/// panic 变成 InternalError；句柄之后照常可用，结果与新句柄逐字相同。
#[test]
fn panic_becomes_internal_error_and_handle_stays_usable() {
    let h = create(None);
    let req = small_request(SMALL_NORMAL_ROOTS[2], 24, 5000);
    let before = canonical(&solve(h, &req));
    assert_eq!(info(h).unwrap()["pooledResourceSets"], 1);

    let mut bad = req.clone();
    bad["debugInjectPanic"] = json!(true);
    let r = solve(h, &bad);
    assert_eq!(r["status"], "InternalError", "{r}");
    assert_eq!(r["errorCode"], "rust_kernel_panic");
    assert_eq!(r["requestId"], SMALL_NORMAL_ROOTS[2]);
    let i = info(h).unwrap();
    assert_eq!(i["panics"], 1);
    assert_eq!(i["pooledResourceSets"], 0, "pool is cleared after a panic");
    assert_eq!(i["busy"], false);

    let after = canonical(&solve(h, &req));
    assert_eq!(before, after);
    sts2_rs_resident_destroy(h);
}

/// 同一句柄不可重入：另一个线程正在用时，第二个调用立即得到 handle_busy。
#[test]
fn same_handle_is_not_reentrant() {
    let h = create(None);
    let big = small_request(SMALL_NORMAL_ROOTS[1], 96, 400_000);
    std::thread::scope(|s| {
        let t = s.spawn(|| solve(h, &big));
        let mut busy_seen = false;
        for _ in 0..2000 {
            if info(h).unwrap()["busy"] == true {
                busy_seen = true;
                break;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
        println!("busy observed: {busy_seen}");
        if busy_seen {
            let r = solve(h, &small_request(SMALL_NORMAL_ROOTS[0], 16, 2000));
            println!("second call: status {} errorCode {}", r["status"], r["errorCode"]);
            // 这一小段窗口里大求解可能刚好结束；只要不是 busy，就必须是正常结果。
            let s = r["status"].as_str().unwrap();
            assert!(r["errorCode"] == "handle_busy" || s == "Won" || s == "Lost", "{r}");
        }
        let big_r = t.join().unwrap();
        assert!(big_r["solution"].is_object());
    });
    sts2_rs_resident_destroy(h);
}

#[test]
fn trim_and_pool_limits() {
    let h = create(None);
    solve(h, &small_request(SMALL_NORMAL_ROOTS[0], 16, 2000));
    assert_eq!(info(h).unwrap()["pooledResourceSets"], 1);
    assert_eq!(sts2_rs_resident_trim(h), 1);
    assert_eq!(info(h).unwrap()["pooledResourceSets"], 0);
    assert_eq!(sts2_rs_resident_trim(h), 0);
    sts2_rs_resident_destroy(h);

    let h0 = create(Some(r#"{"maxPooledResourceSets": 0}"#));
    solve(h0, &small_request(SMALL_NORMAL_ROOTS[0], 16, 2000));
    assert_eq!(info(h0).unwrap()["pooledResourceSets"], 0);
    sts2_rs_resident_destroy(h0);

    let hl = create(Some(r#"{"retainNodeLimit": 10}"#));
    solve(hl, &small_request(SMALL_NORMAL_ROOTS[0], 16, 2000));
    let i = info(hl).unwrap();
    assert_eq!(i["pooledResourceSets"], 0, "solve above retainNodeLimit auto-trims");
    assert_eq!(i["autoTrims"], 1);
    sts2_rs_resident_destroy(hl);
}

/// 战斗状态里不认识的键：缺省只进 `importWarnings`（结果与不带这个键时相同）；`strict` 打开时 `InvalidRequest`。
/// 策略键新名 `allowRngPotions` 与旧名等价，两个同时写报错。
#[test]
fn unknown_state_keys_strict_mode_and_policy_alias() {
    let h = create(None);
    let base = small_request(SMALL_NORMAL_ROOTS[0], 16, 2000);
    let plain = solve(h, &base);
    assert!(plain.get("importWarnings").is_none(), "{plain}");

    let mut req = base.clone();
    req["liveState"]["capturedBy"] = json!("probe");
    req["liveState"]["creatures"][0]["debugTag"] = json!(7);
    let r = solve(h, &req);
    assert_eq!(r["status"], plain["status"]);
    assert_eq!(r["solution"]["actions"], plain["solution"]["actions"]);
    let w = r["importWarnings"].as_array().unwrap();
    assert_eq!(w.len(), 2, "{r}");
    assert_eq!(w[0]["kind"], "unknownKey");
    assert_eq!(w[0]["path"], "liveState");
    assert_eq!(w[0]["ids"][0], "capturedBy");
    assert_eq!(w[1]["path"], "liveState.creatures[]");
    assert_eq!(w[1]["ids"][0], "debugTag");

    req["strict"] = json!(true);
    let r = solve(h, &req);
    assert_eq!(r["status"], "InvalidRequest");
    assert_eq!(r["errorCode"], "unknown_key");
    let msg = r["error"].as_str().unwrap();
    assert!(msg.contains("liveState.capturedBy") && msg.contains("liveState.creatures[].debugTag"), "{msg}");

    // 严格模式下没有不认识的键：照常求解
    let mut ok = base.clone();
    ok["strict"] = json!(true);
    assert_eq!(solve(h, &ok)["solution"]["actions"], plain["solution"]["actions"]);

    // allowRngPotions（新名）
    let mut alias = base.clone();
    let p = alias["policy"].as_object_mut().unwrap();
    let v = p.remove("allowRandomCards").unwrap();
    p.insert("allowRngPotions".into(), v);
    let r = solve(h, &alias);
    assert_eq!(r["solution"]["actions"], plain["solution"]["actions"], "{r}");
    alias["policy"]["allowRandomCards"] = json!(true);
    let r = solve(h, &alias);
    assert_eq!(r["errorCode"], "invalid_policy");
    assert_eq!(sts2_rs_resident_destroy(h), 0);
}

/// 现有语料（恢复语料、守门员语料）的根在严格模式关着时照常导入，且没有不认识的键告警（抽 10 根）。
#[test]
fn corpus_roots_import_without_unknown_key_warnings() {
    let root = concat!(env!("CARGO_MANIFEST_DIR"), "/..");
    let mut files = Vec::new();
    for dir in ["corpus/restored/host-requests", "corpus/gatekeeper/host-requests"] {
        let mut fs: Vec<_> = std::fs::read_dir(format!("{root}/{dir}")).unwrap().flatten().map(|e| e.path()).collect();
        fs.sort();
        files.extend(fs.into_iter().filter(|f| f.extension().and_then(|e| e.to_str()) == Some("json")).step_by(9).take(5));
    }
    assert_eq!(files.len(), 10);
    let h = create(None);
    for f in files {
        let v: Value = serde_json::from_slice(&std::fs::read(&f).unwrap()).unwrap();
        let req = json!({"liveState": v["liveState"], "policy": {"beamWidth": 4}, "maxNodes": 50});
        let r = solve(h, &req);
        assert!(["Won", "Lost"].contains(&r["status"].as_str().unwrap()), "{}: {r}", f.display());
        assert!(r.get("importWarnings").is_none(), "{}: {}", f.display(), r["importWarnings"]);
    }
    assert_eq!(sts2_rs_resident_destroy(h), 0);
}

/// 胜利终局池：打开不改变主结果；条目带资源向量、成长与随机数流计数、按请求定价的目标值；有上限；
/// 池里最好的目标值不低于主结果的目标值（主结果本身就是一个胜利终局）。
#[test]
fn victory_pool_is_optional_and_does_not_change_main_result() {
    let h = create(None);
    let mut checked = 0;
    for name in SMALL_NORMAL_ROOTS {
        let mut base = small_request(name, 16, 4000);
        base["policy"]["pricing"] = json!({"goldCentiPerPoint": 7});
        let plain = solve(h, &base);
        assert!(plain.get("victoryPool").is_none());
        let mut req = base.clone();
        req["returnVictoryPool"] = json!(true);
        req["victoryPoolLimit"] = json!(5);
        let r = solve(h, &req);
        assert_eq!(r["solution"]["actions"], plain["solution"]["actions"], "{name}");
        assert_eq!(r["solution"]["nodesExpanded"], plain["solution"]["nodesExpanded"], "{name}");
        if plain["won"] != true {
            continue;
        }
        let pool = &r["victoryPool"];
        let entries = pool["entries"].as_array().unwrap();
        assert!(!entries.is_empty(), "{name}: {pool}");
        assert!(entries.len() <= 5);
        assert_eq!(pool["limit"], 5);
        let e = &entries[0];
        for k in ["finalHp", "potionSlotsUsed", "maxHpDelta", "goldDelta", "growthDelta", "runRngCounters", "objectiveCenti", "actions"] {
            assert!(e.get(k).is_some(), "{name}: missing {k}");
        }
        assert!(e["runRngCounters"]["Shuffle"].is_i64());
        let objs: Vec<i64> = entries.iter().map(|e| e["objectiveCenti"].as_i64().unwrap()).collect();
        assert!(objs.windows(2).all(|w| w[0] >= w[1]), "{name}: {objs:?}");
        let main_v = plain["solution"]["stats"]["solverObjectiveCenti"].as_i64().unwrap();
        assert!(objs[0] >= main_v, "{name}: pool best {} < main {main_v}", objs[0]);
        eprintln!("{name}: seen {} collected {} nonDominated {} best {} main {main_v}", pool["victoriesSeen"], pool["collected"], pool["nonDominated"], objs[0]);
        checked += 1;
    }
    assert!(checked >= 2, "too few won roots checked: {checked}");
    assert_eq!(sts2_rs_resident_destroy(h), 0);
}

/// 根状态本场已掉过血（`cumulativeHpLost` = 2，第 3 幕开战时就带着）时，搜索自称的掉血与重走一致。
///
/// 根是整局外壳验收小样里抓到的储君打骑士精英（KNIGHTS_ELITE，生产配置）：修复前搜索统计报告的是
/// 终局节点上的整场累计掉血 19（含根之前的 2），按路线重走得到的「终局累计减根累计」是 17，
/// 常驻句柄据此返回 `InternalError` / `route_replay_mismatch`。
#[test]
fn hp_lost_counts_from_root_when_root_already_lost_hp() {
    let path: std::path::PathBuf =
        [env!("CARGO_MANIFEST_DIR"), "tests", "data", "hp-lost-regent-knights-elite.json"].iter().collect();
    let live: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    let start_hp = live["player"]["currentHp"].as_i64().unwrap();
    let root_cum = live["player"]["cumulativeHpLost"].as_i64().unwrap();
    assert!(root_cum > 0, "这根要求根状态已掉过血");
    let prod: Value = serde_json::from_slice(
        &std::fs::read(concat!(env!("CARGO_MANIFEST_DIR"), "/../tools/policy-lab/policies/prod.json")).unwrap(),
    )
    .unwrap();
    let h = create(None);
    let r = solve(
        h,
        &json!({
            "requestId": "hp-lost-root",
            "liveState": live,
            "policy": prod,
            "maxDegreeOfParallelism": 1,
            "returnFinalState": true,
        }),
    );
    assert_eq!(r["status"], "Won", "{}", r["error"]);
    let check = &r["finalStateCheck"];
    assert_eq!(check["consistent"], true, "{check}");
    let claimed = r["solution"]["stats"]["hpLost"].as_i64().unwrap();
    assert_eq!(r["hpLost"].as_i64().unwrap(), claimed);
    assert_eq!(check["replayHpLost"].as_i64().unwrap(), claimed);
    let fs = &r["finalState"]["state"]["player"];
    let final_hp = fs["currentHp"].as_i64().unwrap();
    assert_eq!(check["finalHp"].as_i64().unwrap(), final_hp);
    // 这条路线战斗中不回血：终局生命 = 开战生命 − 自称掉血；终局累计 = 根累计 + 自称掉血
    assert_eq!(final_hp, start_hp - claimed);
    assert_eq!(fs["cumulativeHpLost"].as_i64().unwrap(), root_cum + claimed);
    assert_eq!(sts2_rs_resident_destroy(h), 0);
}
