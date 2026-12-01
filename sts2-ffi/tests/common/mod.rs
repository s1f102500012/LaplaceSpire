//! 常驻句柄测试共用：从守门语料的宿主请求取真实根状态，经 C ABI 调用。
#![allow(dead_code)]

use serde_json::{Value, json};
use std::path::PathBuf;
use std::ptr;
use std::slice;
use sts2_combat_rs::resident::{
    sts2_rs_resident_create, sts2_rs_resident_info, sts2_rs_resident_solve,
};
use sts2_combat_rs::sts2_rs_free_buffer;

/// 几根小的普通战（守门语料，房间类型 Monster）。
pub const SMALL_NORMAL_ROOTS: &[&str] = &[
    "s4026-high-risk-f002",
    "s4026-high-risk-f012",
    "s4026-high-risk-f025",
    "s4026-high-risk-f028",
];

/// 宿主请求的 `liveState`，并把顶层的 actIndex / mapCol / mapRow 写进去（同 `batch_bench.py prepare-host`）。
pub fn live_state(name: &str) -> Value {
    let path: PathBuf = [
        env!("CARGO_MANIFEST_DIR"),
        "..",
        "corpus",
        "gatekeeper",
        "host-requests",
        &format!("{name}.json"),
    ]
    .iter()
    .collect();
    let req: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    let mut ls = req["liveState"].clone();
    for k in ["actIndex", "mapCol", "mapRow"] {
        if let Some(v) = req.get(k) {
            ls[k] = v.clone();
        }
    }
    ls
}

/// 极速档量级的小预算请求。
pub fn small_request(name: &str, beam: usize, nodes: usize) -> Value {
    json!({
        "requestId": name,
        "liveState": live_state(name),
        "policy": {"useBeamWidthPortfolio": true, "beamWidth": beam, "maxCardBranchesPerNode": 64,
                   "allowRandomCards": true, "maxTurns": 28},
        "maxNodes": nodes,
    })
}

pub fn create(config: Option<&str>) -> u64 {
    match config {
        None => unsafe { sts2_rs_resident_create(ptr::null(), 0) },
        Some(c) => unsafe { sts2_rs_resident_create(c.as_ptr(), c.len()) },
    }
}

pub fn solve_bytes(handle: u64, req: &[u8]) -> Value {
    let mut out: *mut u8 = ptr::null_mut();
    let mut len = 0usize;
    let rc = unsafe { sts2_rs_resident_solve(handle, req.as_ptr(), req.len(), &mut out, &mut len) };
    assert_eq!(rc, 0, "resident_solve rc");
    let v: Value = serde_json::from_slice(unsafe { slice::from_raw_parts(out, len) }).unwrap();
    unsafe { sts2_rs_free_buffer(out, len) };
    v
}

pub fn solve(handle: u64, req: &Value) -> Value {
    solve_bytes(handle, &serde_json::to_vec(req).unwrap())
}

pub fn info(handle: u64) -> Option<Value> {
    let mut out: *mut u8 = ptr::null_mut();
    let mut len = 0usize;
    let rc = unsafe { sts2_rs_resident_info(handle, &mut out, &mut len) };
    if rc != 0 {
        return None;
    }
    let v: Value = serde_json::from_slice(unsafe { slice::from_raw_parts(out, len) }).unwrap();
    unsafe { sts2_rs_free_buffer(out, len) };
    Some(v)
}

/// 去掉计时字段（`elapsedMs`、`solution.stats.elapsedMs`）后的规范字节串，用来逐字比较。
pub fn canonical(resp: &Value) -> String {
    let mut v = resp.clone();
    if let Some(o) = v.as_object_mut() {
        o.remove("elapsedMs");
    }
    if let Some(stats) = v.pointer_mut("/solution/stats").and_then(Value::as_object_mut) {
        stats.remove("elapsedMs");
    }
    serde_json::to_string(&v).unwrap()
}
