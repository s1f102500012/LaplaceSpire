# 来源声明

本工程的战斗模拟内核与搜索源自开源模组 CombatSolver 的 `rust/` 目录：

- 上游地址：https://github.com/Torch1230/CombatSolver
- 提交：`b3398d8e`（2026-11-29）
- 许可：MIT

以下目录最初为上游原样拷贝。自 2026-11-30 起本工程正式分叉，开始在这些目录里修改；
分叉点由 git 标签 `upstream-pristine` 标记（该标签及之前，这些目录与上游提交 `b3398d8e` 逐字相同），
之后的改动见提交历史与 `docs/KNOWN-ISSUES.md`：

- `sts2-types`
- `sts2-kernel`
- `sts2-content`
- `sts2-search`
- `sts2-ffi`
- `tools/gen_metadata`

`sts2-cli`（命令行入口与场景建局）、`scenarios/`、`tools/check_card_numbers.py`（对照游戏反编译源码检查卡牌数值）为本工程新增。工作区 `Cargo.toml` 在上游基础上加入了 `sts2-cli` 成员。

上游许可全文见 [`LICENSE`](LICENSE)，第三方声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
