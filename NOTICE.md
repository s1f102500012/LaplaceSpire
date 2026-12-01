# 来源声明

本项目（**LaplaceSpire**）的底层 Rust 战斗模拟内核与搜索最初源自开源模组 **CombatSolver** 的 `rust/` 目录：

- 上游地址：https://github.com/Torch1230/CombatSolver
- 分叉基准提交：`b3398d8e`（2026-11-29）
- 许可：MIT

以下目录最初为上游原样拷贝。自 2026-11-30 起本仓库正式分叉，并在这些目录中持续进行了规则修复、多线程确定性修复、可注入资源定价与进程内常驻句柄等改造；分叉点由 git 标签 `upstream-pristine` 标记（该标签及之前与上游 `b3398d8e` 逐字相同），之后的改动见提交历史与 [`docs/KNOWN-ISSUES.md`](docs/KNOWN-ISSUES.md)：

- `sts2-types`
- `sts2-kernel`
- `sts2-content`
- `sts2-search`
- `sts2-ffi`
- `tools/gen_metadata`

其余目录（包括 `sts2-cli/`、`scenarios/`、`corpus/`、`docs/` 以及 `tools/` 下的锁步对拍、整局外壳摸底、源码指纹、转译审计与实验脚本）均为本仓库新增或改编内容。其中 `tools/laplace-host-spike/BorrowedAlphaDefect.cs` 改编自 [AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)（MIT）的若干片段。

完整许可条款见 [`LICENSE`](LICENSE)，第三方归属与声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
