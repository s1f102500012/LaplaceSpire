# Third-Party Notices

Last updated: 2026-09-16

## Random Foreseer

Combat Solver 的内置战斗模拟核心使用并改造了 Random Foreseer 的部分实现，现已获得原作者的许可。

Combat Solver's built-in combat simulation core uses and modifies portions of the Random Foreseer implementation with permission from its original author.

- Project: Random Foreseer
- Author and copyright holder: hotwords123
- GitHub: https://github.com/hotwords123/StS2.RandomForeseer
- Steam Workshop: https://steamcommunity.com/sharedfiles/filedetails/?id=3747531952

### Upstream License

Random Foreseer is published under the MIT License. Its copyright notice is retained in Combat Solver's root `LICENSE` file:

Copyright (c) 2026 hotwords123

### Permission Grant

On 2026-08-28, hotwords123 granted Combat Solver a non-exclusive, royalty-free, perpetual permission covering the Random Foreseer code for which hotwords123 owns the copyright. The permission allows Combat Solver to use, copy, modify, and redistribute that code, subject to all of the following conditions:

1. Retain attribution to hotwords123.
2. Retain a link to Random Foreseer.
3. Accurately describe the source relationship between Combat Solver and Random Foreseer.
4. Include a LICENSE or NOTICE file containing the above information with every binary distribution.

This file records that permission and is the NOTICE required by its conditions. It must be retained in source distributions and included with every Combat Solver binary distribution.

## Scope and Ownership

Random Foreseer code and the portions of Combat Solver derived from it remain subject to hotwords123's copyright and are distributed under the MIT License. Combat Solver's modifications, search system, deployment system, user interface, diagnostics, tests, documentation, and other original work are copyright Torch and their respective contributors and are also distributed under the MIT License.

Combat Solver does not load or distribute the Random Foreseer assembly as a runtime dependency. This runtime separation does not alter the source relationship described above.

At the time the permission above was granted, the Random Foreseer repository did not contain a public software license. Random Foreseer now publishes its repository under the MIT License. The earlier permission record remains here to preserve the attribution and source history under which the integration began.

## AlphaDefect

`tools/laplace-host-spike/BorrowedAlphaDefect.cs` 改编自 AlphaDefect 的若干片段（测试模式分支的修正、原生调用陷阱与 `StringName` / `NodePath` 构造置空、发战斗奖励与宝箱遗物的流程、可走地图点的计算）。该文件头保留了原许可声明全文。

正式外壳里的两份：`tools/laplace-host/Core/BorrowedAlphaDefect.cs`（由上面的摸底版拷来，另加开局选幕与首领替换的正式分支、战斗奖励推迟发放）、`tools/laplace-host/Core/ShellScreens.cs`（卡牌奖励、三选一卡包、Crystal Sphere 的假界面接管方式改编自 AlphaDefect 的 `FakeScreens.cs`）。前者文件头保留原许可声明全文，后者文件头注明出处并指向前者。

`tools/laplace-host-spike/BorrowedAlphaDefect.cs` adapts portions of AlphaDefect. The original permission notice is retained in full in that file's header. `tools/laplace-host/Core/BorrowedAlphaDefect.cs` and `tools/laplace-host/Core/ShellScreens.cs` (adapted from AlphaDefect's `FakeScreens.cs`) also adapt portions of AlphaDefect.

- Project: AlphaDefect
- Author and copyright holder: Qiyue Chen
- GitHub: https://github.com/hmty-CHEN/AlphaDefect-Public
- License: MIT License — Copyright (c) 2026 Qiyue Chen
