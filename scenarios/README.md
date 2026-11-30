# 场景

这些都是合成场景，不是真实对局记录。`bench-mawler.json`、`bench-queen.json` 照抄自上游 `sts2-search/tests/bench_throughput.rs` 中 `build_custom_bench_combat(...)` 的两处调用（角色、牌组、遗物、药水、怪物与血量、种子、站位、`encounterId`、金币 99 均与上游一致，生命用角色初始值）；`silent-two-enemies.json` 是本工程自写的示例。

`bench-queen.json` 是吞吐压力场景，不能用来衡量搜索质量：12 张起始级别的牌对 599 点总生命的首领组合。2026-11-30 用发布版实测，束宽 60 / 120 / 240 / 480（节点上限最高 60 万）全部在第 9 回合落败，展开节点数随束宽线性增长（4254 → 32377）且远低于上限，说明是前沿耗尽而不是预算不够。
