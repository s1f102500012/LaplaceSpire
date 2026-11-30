# 来源声明

本工程的战斗模拟内核与搜索源自开源模组 CombatSolver 的 `rust/` 目录：

- 上游地址：https://github.com/Torch1230/CombatSolver
- 提交：`b3398d8e`（2026-11-29）
- 许可：MIT

以下目录为上游原样拷贝，未做任何改动：

- `sts2-types`
- `sts2-kernel`
- `sts2-content`
- `sts2-search`
- `sts2-ffi`
- `tools/gen_metadata`

`sts2-cli`（命令行入口与场景建局）、`scenarios/`、`tools/check_card_numbers.py`（对照游戏反编译源码检查卡牌数值）为本工程新增。工作区 `Cargo.toml` 在上游基础上加入了 `sts2-cli` 成员。

上游许可全文见 [`LICENSE`](LICENSE)，第三方声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
