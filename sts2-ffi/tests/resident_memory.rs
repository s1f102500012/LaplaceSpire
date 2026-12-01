//! 常驻内存不随求解次数线性增长。单独一个测试文件 = 单独一个进程，常驻集不被别的测试干扰。
//! 看数字：`cargo test --release -p sts2-ffi --test resident_memory -- --nocapture`
mod common;

use common::*;
use sts2_combat_rs::resident::{sts2_rs_resident_destroy, sts2_rs_resident_trim};

/// 当前进程的常驻集（字节）。macOS 用 `mach_task_basic_info.resident_size`，Linux 读 `/proc/self/statm`。
#[cfg(target_os = "macos")]
fn resident_bytes() -> u64 {
    #[repr(C, packed(4))]
    #[derive(Default)]
    struct MachTaskBasicInfo {
        virtual_size: u64,
        resident_size: u64,
        resident_size_max: u64,
        user_time: [i32; 2],
        system_time: [i32; 2],
        policy: i32,
        suspend_count: i32,
    }
    unsafe extern "C" {
        static mach_task_self_: u32;
        fn task_info(task: u32, flavor: u32, info: *mut i32, count: *mut u32) -> i32;
    }
    const MACH_TASK_BASIC_INFO: u32 = 20;
    let mut info = MachTaskBasicInfo::default();
    let mut count = (std::mem::size_of::<MachTaskBasicInfo>() / 4) as u32;
    let kr = unsafe {
        task_info(mach_task_self_, MACH_TASK_BASIC_INFO, &mut info as *mut _ as *mut i32, &mut count)
    };
    assert_eq!(kr, 0, "task_info failed");
    info.resident_size
}

#[cfg(target_os = "linux")]
fn resident_bytes() -> u64 {
    let s = std::fs::read_to_string("/proc/self/statm").unwrap();
    let pages: u64 = s.split_whitespace().nth(1).unwrap().parse().unwrap();
    pages * 4096
}

fn mean(xs: &[u64]) -> f64 {
    xs.iter().sum::<u64>() as f64 / xs.len() as f64
}

fn mb(x: f64) -> f64 {
    x / (1024.0 * 1024.0)
}

/// 最小二乘斜率（字节 / 次）。
fn slope(xs: &[u64]) -> f64 {
    let n = xs.len() as f64;
    let mx = (n - 1.0) / 2.0;
    let my = mean(xs);
    let (mut num, mut den) = (0.0, 0.0);
    for (i, &y) in xs.iter().enumerate() {
        let dx = i as f64 - mx;
        num += dx * (y as f64 - my);
        den += dx * dx;
    }
    num / den
}

#[test]
fn resident_memory_does_not_grow_with_solve_count() {
    const SOLVES: usize = 400;
    let reqs: Vec<Vec<u8>> = SMALL_NORMAL_ROOTS
        .iter()
        .map(|n| serde_json::to_vec(&small_request(n, 24, 5000)).unwrap())
        .collect();
    let rss_before = resident_bytes();
    let h = create(None);
    let mut samples = Vec::with_capacity(SOLVES);
    for i in 0..SOLVES {
        let r = solve_bytes(h, &reqs[i % reqs.len()]);
        let s = r["status"].as_str().unwrap();
        assert!(s == "Won" || s == "Lost", "{r}");
        samples.push(resident_bytes());
    }
    let first = &samples[..50];
    let last = &samples[SOLVES - 50..];
    let first_mean = mean(first);
    let last_mean = mean(last);
    let first_max = *first.iter().max().unwrap();
    let last_max = *last.iter().max().unwrap();
    let tail_slope = slope(&samples[50..]);
    let trimmed = sts2_rs_resident_trim(h);
    let rss_after_trim = resident_bytes();
    sts2_rs_resident_destroy(h);
    let rss_after_destroy = resident_bytes();
    println!(
        "常驻集（MB）：开始 {:.1}；前 50 次 均值 {:.1} 最大 {:.1}；后 50 次 均值 {:.1} 最大 {:.1}；\
         第 51–{SOLVES} 次斜率 {:.2} KB/次；trim 释放 {trimmed} 套后 {:.1}；destroy 后 {:.1}",
        mb(rss_before as f64),
        mb(first_mean),
        mb(first_max as f64),
        mb(last_mean),
        mb(last_max as f64),
        tail_slope / 1024.0,
        mb(rss_after_trim as f64),
        mb(rss_after_destroy as f64),
    );
    // 线性增长的判据：后 50 次比前 50 次多出的常驻集不超过 16 MB，且第 51 次之后的斜率不超过 16 KB / 次
    // （若每次泄漏 16 KB，350 次就是 5.6 MB；资源块本身是几 MB 量级，复用后不应再长）。
    assert!(
        last_mean - first_mean < 16.0 * 1024.0 * 1024.0,
        "resident set grew {:.1} MB between first and last 50 solves",
        mb(last_mean - first_mean)
    );
    assert!(tail_slope < 16.0 * 1024.0, "resident set slope {:.2} KB/solve", tail_slope / 1024.0);
}
