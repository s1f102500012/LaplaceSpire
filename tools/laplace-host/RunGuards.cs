using System.Reflection;
using HarmonyLib;
using MegaCrit.Sts2.Core.Models;

namespace OfflineSearchHarness;

/// <summary>
/// 不让一局走到死亡（死亡分支的写盘路径另有任务在核对）。摸底的局外策略在事件里永远选第一个未锁选项，
/// 有的事件会反复扣生命直到死（实测：两局在事件里连选 12 次后死亡）。这里给 RunShell.DoEventOption 加前缀：
/// 将要选的不是「继续」类选项，且（这个事件已经选过 3 次，或当前生命低于最大生命的 40%）时，抛异常中止这一局。
/// 只读判断、不改选项，也不改摸底文件；中止由 LaplaceHostProgram.RunOne 接住，照常清掉这一局。
/// </summary>
internal static class RunGuards
{
    public static int MaxOptionsPerEvent = 3;
    public static double MinHpFraction = 0.4;
    public static int Aborts;
    private static readonly Dictionary<EventModel, int> Picks = new(ReferenceEqualityComparer.Instance);

    public static void Install(Harmony h)
    {
        MethodInfo target = typeof(RunShell).GetMethod("DoEventOption", BindingFlags.Instance | BindingFlags.NonPublic)
            ?? throw new MissingMethodException("RunShell.DoEventOption");
        h.Patch(target, prefix: new HarmonyMethod(typeof(RunGuards).GetMethod(nameof(EventPrefix), BindingFlags.Static | BindingFlags.NonPublic)));
    }

    public static void ResetForNewRun() => Picks.Clear();

    private static void EventPrefix(EventModel ev)
    {
        var opts = ev.CurrentOptions;
        int k = -1;
        for (int i = 0; i < opts.Count; i++)
            if (!opts[i].IsLocked) { k = i; break; }
        if (k < 0 || opts[k].IsProceed) return;
        int n = Picks.TryGetValue(ev, out int c) ? c + 1 : 1;
        Picks[ev] = n;
        var me = RunShell.Me.Creature;
        bool low = me.CurrentHp < me.MaxHp * MinHpFraction;
        if (n > MaxOptionsPerEvent || low)
        {
            Aborts++;
            throw new InvalidOperationException(
                $"防止走到死亡：事件 {ev.Id.Entry} 第 {n} 次选项「{opts[k].TextKey}」，生命 {me.CurrentHp}/{me.MaxHp}，中止这一局");
        }
    }
}
