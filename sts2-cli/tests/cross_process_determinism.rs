//! 跨进程确定性：同一个根分别起几个 `sts2 bench` 进程求解，展开节点数、转移数、动作序列逐字相同。
//!
//! 根是整局对照里抓到的「骷髅虫巢」精英战（铁甲战士，生产配置约 8.8 万节点）。修复前（规范哈希混进了
//! 待选项来源编号字符串的**地址**，地址随进程的地址空间随机化变化）这根在 5 个进程里节点数是
//! 87561 / 87561 / 87561 / 87562 / 87562，转移数 5 个各不相同（`docs/DOP-DETERMINISM-2026-12-01.md`「跨进程」）。

use std::path::PathBuf;
use std::process::Command;

fn workspace() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..")
}

fn solve_in_new_process(out: &std::path::Path) -> (u64, u64, String) {
    let ws = workspace();
    let status = Command::new(env!("CARGO_BIN_EXE_sts2"))
        .current_dir(&ws)
        .args([
            "bench",
            "sts2-cli/tests/data/xproc-skulking-colony-elite.json",
            "--policy",
            "tools/policy-lab/policies/prod.json",
            "--boss-policy",
            "tools/policy-lab/policies/prod-boss.json",
            "--dop",
            "1",
            "-o",
        ])
        .arg(out)
        .output()
        .expect("启动 sts2 bench");
    assert!(status.status.success(), "sts2 bench 失败: {}", String::from_utf8_lossy(&status.stderr));
    let v: serde_json::Value = serde_json::from_slice(&std::fs::read(out).unwrap()).unwrap();
    let r = &v["roots"][0];
    (
        r["nodesExpanded"].as_u64().unwrap(),
        r["transitionCount"].as_u64().unwrap(),
        serde_json::to_string(&r["actions"]).unwrap(),
    )
}

#[test]
fn bench_identical_across_processes() {
    let dir = std::env::temp_dir().join(format!("sts2-xproc-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let runs: Vec<_> = (0..3).map(|i| solve_in_new_process(&dir.join(format!("r{i}.json")))).collect();
    let _ = std::fs::remove_dir_all(&dir);
    for (i, r) in runs.iter().enumerate().skip(1) {
        assert_eq!(
            (r.0, r.1),
            (runs[0].0, runs[0].1),
            "第 {i} 个进程的节点数 / 转移数与第 0 个不同"
        );
        assert_eq!(r.2, runs[0].2, "第 {i} 个进程的动作序列与第 0 个不同");
    }
}
