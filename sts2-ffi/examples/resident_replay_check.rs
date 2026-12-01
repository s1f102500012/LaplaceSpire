//! 经常驻句柄的 C ABI 逐根求解并回放路线（`returnFinalState`），每根打印一行 JSON：
//! 终止状态、胜负、掉血、节点数、回放核对结果、终局生命。用来抽查某个预设给出的路线是否真实可执行。
//!
//! ```bash
//! cargo run --release -p sts2-ffi --example resident_replay_check -- \
//!     --policy tools/policy-lab/policies/fast-normal.json target/gk/hostroots/s4026-high-risk-f002.json ...
//! ```
//!
//! 根文件是根状态 JSON（`LiveStateJson`，宿主元数据平铺在旁边也可以，如 `batch_bench.py prepare-host` 的产物）。

use serde_json::{Value, json};
use std::ptr;
use std::slice;
use sts2_combat_rs::resident::{
    sts2_rs_resident_create, sts2_rs_resident_destroy, sts2_rs_resident_solve,
};
use sts2_combat_rs::sts2_rs_free_buffer;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut policy: Option<Value> = None;
    let mut roots = Vec::new();
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if a == "--policy" {
            let p = it.next().expect("--policy needs a path");
            policy = Some(serde_json::from_slice(&std::fs::read(p).expect("read policy")).expect("policy json"));
        } else {
            roots.push(a.clone());
        }
    }
    let handle = unsafe { sts2_rs_resident_create(ptr::null(), 0) };
    assert_ne!(handle, 0);
    for path in &roots {
        let live: Value = serde_json::from_slice(&std::fs::read(path).expect("read root")).expect("root json");
        let name = std::path::Path::new(path).file_stem().unwrap().to_string_lossy().into_owned();
        let mut req = json!({"requestId": name, "liveState": live, "returnFinalState": true});
        if let Some(p) = &policy {
            req["policy"] = p.clone();
        }
        let bytes = serde_json::to_vec(&req).unwrap();
        let (mut out, mut len) = (ptr::null_mut::<u8>(), 0usize);
        let rc = unsafe { sts2_rs_resident_solve(handle, bytes.as_ptr(), bytes.len(), &mut out, &mut len) };
        assert_eq!(rc, 0);
        let resp: Value = serde_json::from_slice(unsafe { slice::from_raw_parts(out, len) }).unwrap();
        unsafe { sts2_rs_free_buffer(out, len) };
        let line = json!({
            "name": name,
            "status": resp["status"],
            "errorCode": resp["errorCode"],
            "won": resp["won"],
            "hpLost": resp["hpLost"],
            "nodesExpanded": resp["solution"]["nodesExpanded"],
            "actions": resp["solution"]["actions"].as_array().map(|a| a.len()),
            "replayConsistent": resp["finalStateCheck"]["consistent"],
            "replayWon": resp["finalStateCheck"]["replayWon"],
            "replayHpLost": resp["finalStateCheck"]["replayHpLost"],
            "finalHp": resp["finalStateCheck"]["finalHp"],
            "finalStateOutcome": resp["finalState"]["outcome"],
            "finalStateHp": resp["finalState"]["state"]["player"]["currentHp"],
            "hasRngStreams": resp["finalState"]["rngStreams"].is_object(),
            "elapsedMs": resp["elapsedMs"],
        });
        println!("{line}");
    }
    sts2_rs_resident_destroy(handle);
}
