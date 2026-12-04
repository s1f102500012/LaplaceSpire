using System.Reflection;
using System.Text;
using System.Text.Json;
using HarmonyLib;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.Metrics;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Validation;

namespace OfflineSearchHarness;

/// <summary>进程级：启动（离线宿主引导 + 各类补丁）、启动时的进度状态、游戏日志的 [ERROR] 计数、内核桥。</summary>
internal sealed class ShellHost
{
    public readonly MainLoopContext Loop;
    public readonly ErrorCounter Errors;
    public readonly Harmony H = new("laplace.shell");
    public RustKernelBridge? Bridge;
    public string Repo = "";
    static string _bootProgress = "";

    public ShellHost(ErrorCounter errors)
    {
        Errors = errors;
        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        Loop = new MainLoopContext();
        GameBootstrap.EnsureBootstrapped(Loop);
    }

    public void InstallPatches(string logDir)
    {
        RustLockstepFuzzer.ShellInitModLogger(logDir);
        ShellGodotGuard.Install(H);
        ShellFidelityPatches.Install(H);
        ShellScreens.Install(H);
        EventUiStub.Install(H);
        ShellWriteGuard.Install(H);
        ShellEntryCapture.Install(H);
        ShellWinCapture.Install(H);
        RustLockstepFuzzer.ShellInstallEndPatch();
        ShellHookActionThreadFix.Install(H, Loop);
        CardSelectorStackHolder.Scope = MegaCrit.Sts2.Core.CardSelection.CardSelectorStack.SetTestSelector(new ShellCardSelector());
        // 全解锁 = 全部幕已发现（ActModel.GetRandomList 的正式分支读 DiscoveredActs）
        foreach (var acts in ModelDb.ActsByIndex)
            foreach (ActModel a in acts)
                SaveManager.Instance.Progress.MarkActAsSeen(a.Id);
        _bootProgress = JsonSerializer.Serialize(SaveManager.Instance.Progress.ToSerializable(), JsonSerializationUtility.GetTypeInfo<SerializableProgress>());
    }

    /// <summary>每局从启动时的进度状态开始（「首次见到」只影响图鉴字段，但让每局结果与进程内次序无关）。</summary>
    public static void RestoreBootProgress()
    {
        SaveManager.Instance.Progress = ProgressState.FromSerializable(
            JsonSerializer.Deserialize(_bootProgress, JsonSerializationUtility.GetTypeInfo<SerializableProgress>())!, new DeserializationContext());
    }
}

internal static class CardSelectorStackHolder
{
    public static IDisposable? Scope;
}

/// <summary>
/// ActionQueueSynchronizer.GetHookActionForId 给每个新钩子动作挂了一个不指定调度器的 ContinueWith（动作开始执行时
/// 调 HookActionStarted 把它从私有列表 _hookActions 里删掉）。不指定调度器的续体落在线程池，于是线程池上的 List.Remove
/// 和主线程上的 Find / Add、以及别的线程池续体上的 Remove 并发改同一个 List：偶发 ArgumentOutOfRangeException
/// （PPO 试点约千分之零点三的局因此中止），也可能悄悄删错 / 漏删元素。
/// 这里把线程池上的调用投递回宿主主循环（与游戏其余续体同一线程）执行；主线程上的调用照常执行。
/// 删除推迟到下一次泵，不影响查找：钩子编号单调递增，已开始的动作不会再被按编号找到。
/// </summary>
internal static class ShellHookActionThreadFix
{
    static MainLoopContext? _loop;
    public static int Marshalled;

    public static void Install(Harmony h, MainLoopContext loop)
    {
        _loop = loop;
        MethodInfo m = AccessTools.Method(typeof(MegaCrit.Sts2.Core.GameActions.Multiplayer.ActionQueueSynchronizer), "HookActionStarted")
            ?? throw new MissingMethodException("ActionQueueSynchronizer.HookActionStarted");
        h.Patch(m, prefix: new HarmonyMethod(typeof(ShellHookActionThreadFix), nameof(Pre)) { priority = Priority.First });
    }

    static bool Pre(MegaCrit.Sts2.Core.GameActions.Multiplayer.ActionQueueSynchronizer __instance, MegaCrit.Sts2.Core.GameActions.GenericHookGameAction action)
    {
        MainLoopContext? loop = _loop;
        if (loop == null || loop.OnMainThread) return true;
        Interlocked.Increment(ref Marshalled);
        // 回到主线程再调一次（那时前缀放行原方法）
        loop.Post(_ => __instance.HookActionStarted(action), null);
        return false;
    }
}

/// <summary>把游戏日志里的 [ERROR] / [WARN] 行计数（GameBootstrap 把 Warn 以上打到标准错误）。</summary>
internal sealed class ErrorCounter(TextWriter inner) : TextWriter
{
    public int ErrorLines, WarnLines;
    public string? LastError;
    public override Encoding Encoding => inner.Encoding;
    public override void Write(char value) => inner.Write(value);
    public override void Write(string? value) => inner.Write(value);
    public override void WriteLine(string? value)
    {
        if (value != null)
        {
            if (value.StartsWith("[ERROR]", StringComparison.Ordinal)) { ErrorLines++; LastError = value.Length > 300 ? value[..300] : value; }
            else if (value.StartsWith("[WARN]", StringComparison.Ordinal)) WarnLines++;
        }
        inner.WriteLine(value);
    }
    public override void Flush() => inner.Flush();
}

/// <summary>
/// 整局结束（死亡、通关）路径上会写盘或联网的入口，兜底拦截（返回 false 跳过原方法；它们本来都在 RunManager.ShouldSave 之下，
/// 外壳的 ShouldSave 恒为假，正常不会走到）。拷自摸底 SmokeWriteGuard。不注入 __args。
/// </summary>
internal static class ShellWriteGuard
{
    public static int Hits;
    public static readonly List<string> HitNames = [];

    public static void Install(Harmony h)
    {
        MethodInfo pre = typeof(ShellWriteGuard).GetMethod(nameof(Block), BindingFlags.Static | BindingFlags.NonPublic)!;
        foreach ((Type t, string name) in new (Type, string)[]
        {
            (typeof(SaveManager), nameof(SaveManager.UpdateProgressWithRunData)),
            (typeof(SaveManager), nameof(SaveManager.SaveRunHistory)),
            (typeof(SaveManager), nameof(SaveManager.DeleteCurrentRun)),
            (typeof(SaveManager), nameof(SaveManager.SaveProgressFile)),
            (typeof(RunHistoryUtilities), nameof(RunHistoryUtilities.CreateRunHistoryEntry)),
            (typeof(MetricUtilities), nameof(MetricUtilities.UploadRunMetrics)),
            (typeof(MetricUtilities), nameof(MetricUtilities.UploadSettingsMetric)),
            (typeof(MetricUtilities), nameof(MetricUtilities.UploadEpochMetric)),
            (typeof(MegaCrit.Sts2.Core.Platform.StatsManager), nameof(MegaCrit.Sts2.Core.Platform.StatsManager.IncrementArchitectDamage)),
        })
        {
            List<MethodInfo> ms = AccessTools.GetDeclaredMethods(t).Where(m => m.Name == name && !m.IsAbstract && !m.ContainsGenericParameters).ToList();
            if (ms.Count == 0) throw new MissingMethodException($"ShellWriteGuard 目标方法不存在：{t.Name}.{name}");
            foreach (MethodInfo m in ms) h.Patch(m, prefix: new HarmonyMethod(pre) { priority = Priority.First });
        }
    }

    static bool Block(MethodBase __originalMethod)
    {
        Hits++;
        HitNames.Add($"{__originalMethod.DeclaringType?.Name}.{__originalMethod.Name}");
        Console.Error.WriteLine($"[write-guard] 拦截 {__originalMethod.DeclaringType?.Name}.{__originalMethod.Name}");
        return false;
    }
}

/// <summary>
/// 进房快照：官方自动存档点（EnterMapPointInternal 里旧房已退出、新房未建、未掷房型时调 SaveManager.SaveRun(null)）。
/// 外壳的 ShouldSave 恒为假，SaveRun 本身照常执行（写的是内存存档）；这里在它之前取一份快照，供 peek 恢复「进这一格之前」。
/// </summary>
internal static class ShellEntryCapture
{
    public static ShellDriver? Driver;

    public static void Install(Harmony h)
    {
        MethodInfo m = AccessTools.Method(typeof(SaveManager), nameof(SaveManager.SaveRun)) ?? throw new MissingMethodException("SaveManager.SaveRun");
        h.Patch(m, prefix: new HarmonyMethod(typeof(ShellEntryCapture), nameof(Pre)));
    }

    static void Pre(MegaCrit.Sts2.Core.Rooms.AbstractRoom? preFinishedRoom)
    {
        if (preFinishedRoom != null || !ShellDriver.CaptureEntry || Driver == null) return;
        if (!RunManager.Instance.IsChangingRooms) return;
        try { Driver.EntrySnapshot = RunSnapshot.TakeRaw(); }
        catch (Exception ex) { Console.Error.WriteLine($"[shell] 进房快照失败：{ex.Message}"); Driver.EntrySnapshot = null; }
    }
}

/// <summary>
/// 通关时的生命：RunManager.WinRun 先 OnEnded(true)、再 GuaranteeKillAllPlayers（剧情上把玩家全部杀死，生命变成 0），
/// 所以通关之后观测与尾记里读到的生命恒为 0。在 GuaranteeKillAllPlayers 入口记下这一刻之前的生命 / 最大生命 / 金币，
/// 外壳的整局结束信息与观测里用它（另记 hpAfterWinRun = 0）。只读，不改游戏行为。
/// </summary>
internal static class ShellWinCapture
{
    public static (int Hp, int MaxHp, int Gold)? BeforeKill;

    public static void Install(Harmony h)
    {
        MethodInfo m = AccessTools.Method(typeof(RunManager), "GuaranteeKillAllPlayers") ?? throw new MissingMethodException("RunManager.GuaranteeKillAllPlayers");
        h.Patch(m, prefix: new HarmonyMethod(typeof(ShellWinCapture), nameof(Pre)));
    }

    static void Pre()
    {
        try
        {
            var st = RunManager.Instance.DebugOnlyGetState();
            if (st == null || st.Players.Count == 0 || !RunManager.Instance.HasRunEnded) return;
            var p = st.Players[0];
            BeforeKill = (p.Creature.CurrentHp, p.Creature.MaxHp, p.Gold);
        }
        catch (Exception ex) { Console.Error.WriteLine($"[shell] 记录通关前生命失败：{ex.Message}"); }
    }
}
