//! `sts2_rs_route_trace`：一次调用取回整条路线的逐步信息，与「每步从根重放一次 `step_oracle_json`」
//! （回放工具原来每步起 `sts2 step-host` 子进程的做法）逐项相同。

mod common;

use serde_json::{Value, json};
use std::ptr;
use std::slice;
use sts2_combat_rs::route_trace::{ROUTE_TRACE_VERSION, compact_response, sts2_rs_route_trace, sts2_rs_route_trace_version};
use sts2_combat_rs::{step_oracle_json, sts2_rs_free_buffer};

fn trace(req: &Value) -> Value {
    let bytes = serde_json::to_vec(req).unwrap();
    let mut out: *mut u8 = ptr::null_mut();
    let mut len = 0usize;
    let rc = unsafe { sts2_rs_route_trace(bytes.as_ptr(), bytes.len(), &mut out, &mut len) };
    assert_eq!(rc, 0, "route_trace rc");
    let v: Value = serde_json::from_slice(unsafe { slice::from_raw_parts(out, len) }).unwrap();
    unsafe { sts2_rs_free_buffer(out, len) };
    v
}

/// 去掉只有一方带的键（`step_oracle_json` 每个响应都带导入告警；探测响应另带 `derived`）。
fn strip(mut v: Value) -> Value {
    if let Some(o) = v.as_object_mut() {
        o.remove("importWarnings");
        o.remove("derived");
    }
    v
}

fn old_step(root: &Value, prefix: &[Value], act: Value) -> Value {
    let mut acts = prefix.to_vec();
    acts.push(act);
    let req = json!({ "state": root, "actions": acts });
    serde_json::to_value(step_oracle_json(&serde_json::to_vec(&req).unwrap())).unwrap()
}

fn without_choices(act: &Value, keep: usize) -> Value {
    let mut a = act.clone();
    let o = a.as_object_mut().unwrap();
    if keep == 0 {
        o.remove("choices");
    } else {
        let cs: Vec<Value> = o["choices"].as_array().unwrap().iter().take(keep).cloned().collect();
        o.insert("choices".to_owned(), Value::Array(cs));
    }
    a
}

/// 求解一根，拿路线；逐步把 trace 与旧做法比。返回（步数，探测数）。
fn check_root(handle: u64, name: &str, beam: usize, nodes: usize) -> (usize, usize) {
    let mut req = common::small_request(name, beam, nodes);
    req["returnFinalState"] = json!(true);
    let resp = common::solve(handle, &req);
    let status = resp["status"].as_str().unwrap();
    assert!(status == "Won" || status == "Lost", "{name}: {status} {:?}", resp["error"]);
    let root = req["liveState"].clone();
    let actions = resp["solution"]["actions"].as_array().unwrap().clone();
    let t = trace(&json!({ "state": root, "actions": actions }));
    assert_eq!(t["outcome"], "Ok", "{name}: {t:?}");
    assert_eq!(t["traceVersion"], json!(ROUTE_TRACE_VERSION));
    let init_old = json!({ "state": root, "actions": [] });
    let init_old = strip(serde_json::to_value(step_oracle_json(&serde_json::to_vec(&init_old).unwrap())).unwrap());
    assert_eq!(strip(t["initial"].clone()), init_old, "{name}: initial");

    let steps = t["steps"].as_array().unwrap();
    assert_eq!(steps.len(), actions.len(), "{name}: 求解给出的路线应能走完");
    let mut probes_seen = 0;
    for (k, step) in steps.iter().enumerate() {
        let act = &actions[k];
        let n = act.get("choices").and_then(Value::as_array).map_or(0, Vec::len);
        let probes = step["probes"].as_array().unwrap();
        assert_eq!(probes.len(), n, "{name} s{k}");
        for (w, p) in probes.iter().enumerate() {
            assert_eq!(p["outcome"], "NeedsChoice", "{name} s{k} w{w}");
            assert!(p["derived"]["costs"]["hand"].is_array());
            let old = old_step(&root, &actions[..k], without_choices(act, w));
            assert_eq!(strip(p.clone()), strip(old), "{name} s{k} 探测 w{w} 与旧做法不同");
            probes_seen += 1;
        }
        let old = old_step(&root, &actions[..k], act.clone());
        assert_eq!(strip(step["response"].clone()), strip(old), "{name} s{k} 与旧做法不同");
    }
    // 终局摘要与常驻句柄 returnFinalState 的相同（同一根、同一路线）。
    let last = &steps.last().unwrap()["response"];
    assert_eq!(last["terminalSummary"], resp["finalState"]["terminalSummary"], "{name}");
    assert_eq!(strip(last.clone()), strip(resp["finalState"].clone()), "{name}");
    // 瘦身版：每个响应 = 全量版瘦身后的结果。
    let tc = trace(&json!({ "state": root, "actions": actions, "compact": true }));
    let full_bytes = serde_json::to_vec(&t).unwrap().len();
    let compact_bytes = serde_json::to_vec(&tc).unwrap().len();
    assert!(compact_bytes < full_bytes, "{name}: 瘦身后 {compact_bytes} ≥ 全量 {full_bytes}");
    let shrink = |mut v: Value| {
        compact_response(&mut v);
        v
    };
    assert_eq!(tc["initial"], shrink(t["initial"].clone()));
    for (k, (a, b)) in tc["steps"].as_array().unwrap().iter().zip(steps).enumerate() {
        assert_eq!(a["response"], shrink(b["response"].clone()), "{name} s{k} 瘦身");
        for (w, (pa, pb)) in a["probes"].as_array().unwrap().iter().zip(b["probes"].as_array().unwrap()).enumerate() {
            assert_eq!(*pa, shrink(pb.clone()), "{name} s{k} w{w} 瘦身");
            // 候选牌都留着。
            let keep: Vec<i64> = pa["state"]["cards"].as_array().unwrap().iter().map(|c| c["handle"].as_i64().unwrap()).collect();
            for c in pa["pendingChoice"]["candidates"].as_array().unwrap() {
                assert!(keep.contains(&c.as_i64().unwrap()), "{name} s{k} w{w} 候选牌被瘦掉");
            }
        }
    }
    (steps.len(), probes_seen)
}

#[test]
fn trace_matches_per_step_replay_from_root() {
    assert_eq!(sts2_rs_route_trace_version(), ROUTE_TRACE_VERSION);
    let h = common::create(None);
    let mut total_steps = 0;
    let mut total_probes = 0;
    // 小普通战 4 根 + 守门语料里另几根（凑出带选择的路线）。
    let mut names: Vec<String> = common::SMALL_NORMAL_ROOTS.iter().map(|s| (*s).to_owned()).collect();
    // f040 不放：这个小预算下求解器自称与回放掉血不同（route_replay_mismatch，与本入口无关，见文档）。
    for i in [0, 1, 3, 5, 8, 13, 21, 30, 55, 70] {
        names.push(format!("s4026-high-risk-f{i:03}"));
    }
    for name in &names {
        let path = format!("{}/../corpus/gatekeeper/host-requests/{name}.json", env!("CARGO_MANIFEST_DIR"));
        if !std::path::Path::new(&path).exists() {
            continue;
        }
        let (s, p) = check_root(h, name, 24, 5000);
        total_steps += s;
        total_probes += p;
    }
    eprintln!("route_trace: {} 根，{total_steps} 步，{total_probes} 个选择探测", names.len());
    assert!(total_steps > 20);
    assert!(total_probes > 0, "没有一条路线带选择，探测没被测到");
}

#[test]
fn trace_stops_at_bad_action_and_reports_import_errors() {
    let root = common::live_state(common::SMALL_NORMAL_ROOTS[0]);
    // 不认识的动作类型（TurnSetup 在 step-host 里也不认识）：第一步就停，响应 Error/InvalidRequestJson。
    let t = trace(&json!({ "state": root, "actions": [{ "kind": "TurnSetup", "choices": null }, { "kind": "EndTurn" }] }));
    assert_eq!(t["outcome"], "Ok");
    let steps = t["steps"].as_array().unwrap();
    assert_eq!(steps.len(), 1);
    assert_eq!(steps[0]["response"]["outcome"], "Error");
    assert_eq!(steps[0]["response"]["errorCode"], "InvalidRequestJson");
    // 出一张不存在的牌：执行失败，停在那一步。
    let t = trace(&json!({ "state": root, "actions": [{ "kind": "EndTurn" }, { "kind": "PlayCard", "cardHandle": 99999 }, { "kind": "EndTurn" }] }));
    let steps = t["steps"].as_array().unwrap();
    assert!(steps.len() <= 2);
    if steps.len() == 2 {
        assert_ne!(steps[1]["response"]["outcome"], "Ok");
    }
    // 根里有不认识的遗物：整次失败，同单步出口的 UnknownId。
    let mut bad = root.clone();
    bad["relics"].as_array_mut().unwrap().push(json!({ "relicId": "RELIC.NOT_A_RELIC", "isWax": false, "isMelted": false,
        "stackCount": 1, "floorAddedToDeck": 1, "privateFields": {} }));
    let t = trace(&json!({ "state": bad, "actions": [] }));
    assert_eq!(t["outcome"], "Unsupported", "{t:?}");
    assert_eq!(t["errorCode"], "UnknownId");
    // 请求不合法。
    let t = trace(&json!({ "state": root, "actions": [], "bogus": 1 }));
    assert_eq!(t["errorCode"], "InvalidRequestJson");
    // 空指针。
    let mut out: *mut u8 = ptr::null_mut();
    let mut len = 0usize;
    assert_eq!(unsafe { sts2_rs_route_trace(ptr::null(), 0, &mut out, &mut len) }, -1);
}
