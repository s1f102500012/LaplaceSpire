"""批量采数据驱动器（租用的 Linux 机器与本机 macOS 通用）。

    plan.py        计划 → 全局唯一的种子名与分片清单（python3 -m laplace.collect.plan PLAN.json --out PLANDIR）
    shard.py       按分片运行（调用 host_client.runner.run_batch），断点续跑、失败重试、写分片清单
    verify.py      合并 / 校验：查重复种子、缺局、清单与文件不符；可写总索引
    throughput.py  从分片清单算吞吐（每进程每小时多少局 / 多少场）与总机时估算

结果目录结构与用法见 docs/host/cloud-collect.md。所有命令在仓库的 python/ 目录下运行，只用标准库。
"""
