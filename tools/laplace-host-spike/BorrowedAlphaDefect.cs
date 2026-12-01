// 本文件改编自开源项目 AlphaDefect（MIT 许可，Copyright (c) 2026 Qiyue Chen）的
// engine/Sts2Headless/FidelityPatches.cs、GodotShim.cs（原生调用陷阱表 InstallNativeGuard、StringName/NodePath 构造置空）、Engine/UiFlows.cs（OnCombatWon / OnRelicsAwarded）、
// Engine/RunSession.cs（RunSessionMap.Travelable）。
// 原许可声明：
//
//   Permission is hereby granted, free of charge, to any person obtaining a copy
//   of this software and associated documentation files (the "Software"), to deal
//   in the Software without restriction, including without limitation the rights
//   to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
//   copies of the Software, and to permit persons to whom the Software is
//   furnished to do so, subject to the following conditions:
//
//   The above copyright notice and this permission notice shall be included in all
//   copies or substantial portions of the Software.
//
//   THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
//   IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
//   FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
//   AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
//   LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
//   OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
//   SOFTWARE.
//
// 改动：去掉了它的 GameCompat 包装（改用 Harmony AccessTools 直接取方法），挂到本宿主自己的 Harmony 实例上；
// 其余判断与原文相同。

using System.Reflection;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.TreasureRelicPicking;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models.Relics;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.TestSupport;

namespace OfflineSearchHarness;

/// <summary>
/// 测试模式里少数分支会改变游戏内容（不只是跳过动画）。这些方法执行期间临时关掉 TestMode，走正式游戏的分支。
/// 判断都在方法开头、第一个 await 之前同步执行，所以前缀关、终结器开是准确的（AlphaDefect 的说明，未在 v0.114.0 上重新审计全部 TestMode 分支）。
/// </summary>
internal static class SpikeFidelityPatches
{
    public static readonly List<string> Patched = new();

    public static void Install(Harmony h)
    {
        // 大锅：测试模式给固定的 5 瓶药水，正式游戏随机
        RealMode(h, AccessTools.Method(typeof(Cauldron), "GenerateRewards"));
        // 召唤铃：测试模式给固定的 3 个遗物，正式游戏按稀有度随机
        RealMode(h, AccessTools.Method(typeof(CallingBell), "GenerateRewards"));
        // 商店离开：测试模式不写本层历史（未买的卡和遗物）
        RealMode(h, AccessTools.Method(typeof(MerchantRoom), nameof(MerchantRoom.Exit)));
        // 三选一卡包：测试模式永远选第一个；正式分支弹出界面（本摸底没有接管它的假界面，见文档「坑」）
        // RealMode(h, AccessTools.Method(typeof(CardSelectCmd), nameof(CardSelectCmd.FromChooseABundleScreen)));
        // 商店药水定价：测试模式价格固定，正式游戏乘 0.95–1.05 的随机系数；少抽这一次随机数，之后所有商店内容与价格都会与原版同种子不一致
        RealMode(h, AccessTools.Method(typeof(MerchantPotionEntry), nameof(MerchantPotionEntry.CalcCost)));
    }

    static void RealMode(Harmony h, MethodInfo? m)
    {
        if (m == null)
        {
            Patched.Add("（缺目标方法，游戏可能已更新）");
            return;
        }
        h.Patch(m, prefix: new HarmonyMethod(typeof(SpikeFidelityPatches), nameof(Off)),
            finalizer: new HarmonyMethod(typeof(SpikeFidelityPatches), nameof(On)));
        Patched.Add($"{m.DeclaringType!.Name}.{m.Name}");
    }

    static void Off() => TestMode.IsOn = false;
    static Exception? On(Exception? __exception) { TestMode.IsOn = true; return __exception; }
}

/// <summary>正式游戏里由界面节点完成、但会改变游戏状态的两段流程（AlphaDefect UiFlows）。</summary>
internal sealed class SpikeUiFlows : IDisposable
{
    public static int CombatsWon;

    public SpikeUiFlows()
    {
        CombatManager.Instance.CombatWon += OnCombatWon;
        RunManager.Instance.TreasureRoomRelicSynchronizer.RelicsAwarded += OnRelicsAwarded;
    }

    public void Dispose()
    {
        CombatManager.Instance.CombatWon -= OnCombatWon;
        RunManager.Instance.TreasureRoomRelicSynchronizer.RelicsAwarded -= OnRelicsAwarded;
    }

    /// <summary>NCombatUi.OnCombatWon：发战斗奖励；不给奖励的战斗直接「继续」（原有 1 秒等待省略）。</summary>
    static void OnCombatWon(CombatRoom room)
    {
        CombatsWon++;
        RunShell.T($"combat won {room.Encounter.Id.Entry} rewards={room.Encounter.ShouldGiveRewards}");
        if (room.Encounter.ShouldGiveRewards) TaskHelper.RunSafely(room.OfferRoomEndRewards());
        else TaskHelper.RunSafely(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync());
    }

    /// <summary>NTreasureRoomRelicCollection.AnimateRelicAwards 的逻辑部分：按结果类型排序后发放遗物，其余玩家的抓取袋移到备用池。</summary>
    static void OnRelicsAwarded(List<RelicPickingResult> results, bool isFinished)
    {
        var state = RunManager.Instance.DebugOnlyGetState()!;
        results.Sort((a, b) => a.type.CompareTo(b.type));
        foreach (var r in results)
        {
            var relic = r.relic.ToMutable();
            if (r.type != RelicPickingResultType.Skipped)
                TaskHelper.RunSafely(RelicCmd.Obtain(relic, r.player));
            foreach (var p in state.Players)
                if (p != r.player) p.RelicGrabBag.MoveToFallback(r.relic);
        }
    }
}

/// <summary>
/// AlphaDefect GodotShim 的两段：
/// 1) 原生调用陷阱：把 GodotSharp 的原生回调表整张填成一个托管陷阱，误调 Godot 原生接口时打印托管调用栈、以退出码 97 结束，
///    而不是跳到地址 0 段错误（139）后什么都看不到。
/// 2) StringName(string) / NodePath(string) 构造置空：界面类（如 MegaInput）的静态字段大量创建它们，无头下只做空占位；
///    空 StringName 转 string 得到空串，不走原生。
/// </summary>
internal static class SpikeGodotGuard
{
    public static unsafe void Install(Harmony h)
    {
        Type nf = typeof(Godot.GodotObject).Assembly.GetType("Godot.NativeInterop.NativeFuncs")!;
        Type cb = nf.GetNestedType("UnmanagedCallbacks", BindingFlags.NonPublic)!;
        int size = (int)typeof(System.Runtime.CompilerServices.Unsafe).GetMethod("SizeOf")!.MakeGenericMethod(cb).Invoke(null, null)!;
        nint table = System.Runtime.InteropServices.Marshal.AllocHGlobal(size);
        delegate* unmanaged<void> trap = &Trap;
        for (int i = 0; i < size / sizeof(nint); i++) ((nint*)table)[i] = (nint)trap;
        nf.GetMethod("Initialize")!.Invoke(null, new object[] { table, size });
        var skipCtor = new HarmonyMethod(typeof(SpikeGodotGuard).GetMethod(nameof(SkipCtor), BindingFlags.NonPublic | BindingFlags.Static));
        h.Patch(AccessTools.Constructor(typeof(Godot.StringName), new[] { typeof(string) }), prefix: skipCtor);
        h.Patch(AccessTools.Constructor(typeof(Godot.NodePath), new[] { typeof(string) }), prefix: skipCtor);
    }

    static bool SkipCtor() => false;

    [System.Runtime.InteropServices.UnmanagedCallersOnly]
    static void Trap()
    {
        Console.Out.Flush();
        Console.Error.WriteLine("[native-trap] 调用了 Godot 原生接口，调用栈：");
        Console.Error.WriteLine(new System.Diagnostics.StackTrace(1, true).ToString());
        Console.Error.Flush();
        System.Environment.Exit(97);
    }
}

internal static class SpikeMap
{
    /// <summary>当前可走的地图点（AlphaDefect RunSessionMap.Travelable）。</summary>
    public static IEnumerable<MapPoint> Travelable(RunState s)
    {
        var map = s.Map;
        if (s.VisitedMapCoords.Count == 0) return new[] { map.StartingMapPoint };
        MapCoord last = s.VisitedMapCoords[^1];
        if (map.SecondBossMapPoint != null && last == map.BossMapPoint.coord) return new[] { map.SecondBossMapPoint };
        if (last.row == map.GetRowCount() - 1) return new[] { map.BossMapPoint };
        var point = map.GetPoint(last);
        return point == null ? new[] { map.StartingMapPoint } : MapTravel.GetTravelablePointsFrom(s, point);
    }
}
