//! `sts2 bench` 报告的掉血与进程内回放同一口径（从根起掉的血），根状态本场已掉过血时也一致。
//!
//! 根与 `sts2-ffi/tests/resident.rs` 的 `hp_lost_counts_from_root_when_root_already_lost_hp` 共用
//! （储君打骑士精英，根的 `cumulativeHpLost` = 2）。修复前 bench 打印「掉血 19、终局 17」，
//! `replay.hpLost` 是 17 而 `matchesSearch` 仍为真：核对用的是先减掉根累计的声称值，报告时又加了回去。

use std::path::PathBuf;
use std::process::Command;

#[test]
fn bench_hp_lost_matches_replay_when_root_already_lost_hp() {
    let ws = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..");
    let out = std::env::temp_dir().join(format!("sts2-bench-hp-lost-{}.json", std::process::id()));
    let status = Command::new(env!("CARGO_BIN_EXE_sts2"))
        .current_dir(&ws)
        .args([
            "bench",
            "sts2-ffi/tests/data/hp-lost-regent-knights-elite.json",
            "--policy",
            "tools/policy-lab/policies/prod.json",
            "--boss-policy",
            "tools/policy-lab/policies/prod-boss.json",
            "--dop",
            "1",
            "-o",
        ])
        .arg(&out)
        .output()
        .expect("启动 sts2 bench");
    assert!(status.status.success(), "sts2 bench 失败: {}", String::from_utf8_lossy(&status.stderr));
    let v: serde_json::Value = serde_json::from_slice(&std::fs::read(&out).unwrap()).unwrap();
    let _ = std::fs::remove_file(&out);
    let r = &v["roots"][0];
    assert_eq!(r["won"], true);
    let hp_lost = r["hpLost"].as_i64().unwrap();
    assert_eq!(r["replay"]["matchesSearch"], true, "{}", r["replay"]);
    assert_eq!(r["replay"]["hpLost"].as_i64().unwrap(), hp_lost);
    assert_eq!(r["finalHp"].as_i64().unwrap(), r["startHp"].as_i64().unwrap() - hp_lost);
    assert_eq!(v["summary"]["hpLostTotal"].as_i64().unwrap(), hp_lost);
}
