//! `sts2 solve-host`：用子进程方式调用模组在游戏里用的求解入口。
//!
//! 上游模组在游戏里经 C ABI `sts2_rs_solve_in_combat_host_v1` 调
//! `sts2_combat_rs::host_wire::solve_in_combat_host_v1_json`（`sts2-ffi/src/host_wire.rs`）。
//! 这里原样调同一个函数：请求是 C# `InCombatRustKernelBridge` 序列化出的 `RustKernelRequestDto`
//! JSON，响应是 `HostSolveResponse` JSON，字段不增不减，C# 侧可直接用
//! `RustKernelWireValidator.DeserializeAndValidateResponse` 反序列化。
//!
//! 与游戏内的差别只在传输方式：不传取消令牌（不会被取消）、不传进度回调。
//! 求解本身的墙钟（不含读写文件与进程启动）打到标准错误：`solve_wall_ms=<毫秒>`。
//!
//! 用法：`sts2 solve-host <请求.json> [-o <响应.json>]`，不给 `-o` 时响应写到标准输出。

use std::sync::atomic::AtomicBool;
use std::time::Instant;
use sts2_combat_rs::host_wire::{HostSolveResponse, solve_in_combat_host_v1_json};

/// 解析参数：返回（请求路径，输出路径）。
fn parse_args(args: &[String]) -> Result<(String, Option<String>), String> {
    let mut input = None;
    let mut output = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-o" => output = Some(it.next().ok_or("-o 缺少参数")?.clone()),
            s if s.starts_with('-') => return Err(format!("solve-host 未知选项: {s}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("solve-host 多余参数: {s}")),
        }
    }
    Ok((input.ok_or("solve-host 需要一个请求文件路径")?, output))
}

/// 调求解入口，返回响应与求解墙钟（毫秒）。
fn solve(bytes: &[u8]) -> (HostSolveResponse, f64) {
    let cancel = AtomicBool::new(false);
    let started = Instant::now();
    let resp = solve_in_combat_host_v1_json(bytes, &cancel, None);
    (resp, started.elapsed().as_secs_f64() * 1000.0)
}

pub fn cmd_solve_host(args: &[String]) -> Result<(), String> {
    let (input, output) = parse_args(args)?;
    let bytes = std::fs::read(&input).map_err(|e| format!("读取 {input}: {e}"))?;
    let (resp, wall_ms) = solve(&bytes);
    let text = serde_json::to_string(&resp).map_err(|e| format!("序列化失败: {e}"))?;
    match &output {
        Some(p) => std::fs::write(p, text).map_err(|e| format!("写入 {p}: {e}"))?,
        None => println!("{text}"),
    }
    eprintln!("solve_wall_ms={wall_ms:.3} outcome={}", resp.outcome);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| (*x).to_owned()).collect()
    }

    #[test]
    fn args() {
        assert_eq!(parse_args(&s(&["a.json"])).unwrap(), ("a.json".to_owned(), None));
        assert_eq!(
            parse_args(&s(&["a.json", "-o", "b.json"])).unwrap(),
            ("a.json".to_owned(), Some("b.json".to_owned()))
        );
        assert!(parse_args(&s(&[])).is_err());
        assert!(parse_args(&s(&["a", "b"])).is_err());
        assert!(parse_args(&s(&["a", "--x"])).is_err());
        assert!(parse_args(&s(&["a", "-o"])).is_err());
    }

    /// 坏请求走入口自己的失败响应，不崩溃，响应仍能序列化成 C# 认得的形状。
    #[test]
    fn invalid_request_is_failed_response() {
        let (resp, _) = solve(b"{not json");
        assert_eq!(resp.outcome, "Failed");
        assert!(resp.result.is_none());
        let v = serde_json::to_value(&resp).unwrap();
        for k in ["abiVersion", "outcome", "error", "result", "bestSoFar", "effectiveDegreeOfParallelism", "totalElapsedMilliseconds"] {
            assert!(v.get(k).is_some(), "缺 {k}");
        }
    }
}
