using System.Reflection;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Hooks;
using MegaCrit.Sts2.Core.Models;

namespace OfflineSearchHarness;

/// <summary>
/// 遗物「效果确实发生了」的判定（只观察真游戏，不改变任何返回值或状态）。用 Harmony 给真游戏挂只读的前后缀：
///
///   relic_mod     被动修正确实改了数值：
///                   (a) 原版在数值真正结算后调用 Hook.AfterModifying*（伤害、格挡、抽牌数、能量获得、能力层数、
///                       掉血、出牌次数、充能球被动次数、金币）与 Hook.AfterPreventing*（阻止清格挡、阻止死亡、阻止抽牌），
///                       把「实际改动了数值的模型」作为参数传入——参数里出现的遗物记一次；
///                   (b) 没有 AfterModifying 回调的修正钩子（费用、星费、X 值、最大能量、充能球数值、攻击段数、
///                       伤害上限、召唤量、出牌去向、受击目标、关键词、Should*/TryModify*），在遗物自己的覆写上比
///                       返回值与「不修正」的恒等值（Additive→0、Multiplicative→1、其余→同类型的入参；Should* 取基类默认、
///                       TryModify*→false；改列表的 void 钩子比前后列表）。
///   relic_effect  遗物的异步事件钩子（After*/Before*，返回 Task）执行前后，战斗可观测状态的指纹变了
///                 （生物生命/最大生命/格挡/能力与层数、能量/星、各牌堆的牌与费用、药水、充能球、怪物下一招）。
///                 钩子里触发的连锁效果也算在这件遗物上。
///   relic_hook    钩子被调用（不论有没有效果，只作诊断）。
/// 只在宿主执行动作期间（InAction）或开战期间（InSetup，键加 _setup 后缀）记，避开抓取状态、HotKernel 推演等旁路调用。
/// 计数器类另由 <see cref="LockstepCoverage"/> 订阅 DisplayAmountChanged / StatusChanged 并逐步比对遗物私有字段。
/// </summary>
internal static class RelicTriggerProbe
{
    public static Action<string, string>? Sink;
    public static bool InAction;
    public static bool InSetup;
    [ThreadStatic] private static int _fpDepth;

    private static Harmony? _harmony;
    public static int PatchedOverrides, PatchedHooks;
    public static readonly List<string> PatchErrors = [];

    // 有 AfterModifying* 回调的修正钩子：由 (a) 判定，不在覆写上重复比
    private static readonly HashSet<string> ViaAfterModifying = new(StringComparer.Ordinal)
    {
        "ModifyDamageAdditive", "ModifyDamageMultiplicative", "ModifyDamageMultiplicativeLate",
        "ModifyBlockAdditive", "ModifyBlockMultiplicative", "ModifyHandDraw", "ModifyHandDrawLate",
        "ModifyEnergyGain", "ModifyPowerAmountGivenAdditive", "ModifyPowerAmountGivenMultiplicative",
        "TryModifyPowerAmountReceived", "ModifyHpLostBeforeOsty", "ModifyHpLostBeforeOstyLate",
        "ModifyHpLostAfterOsty", "ModifyHpLostAfterOstyLate", "ModifyCardPlayCount",
        "ModifyOrbPassiveTriggerCounts", "ModifyGoldGained",
        "ShouldClearBlock", "ShouldDie", "ShouldDieLate", "ShouldDraw",
    };

    private static readonly HashSet<string> ShouldDefaultFalse = new(StringComparer.Ordinal)
    {
        "ShouldAllowSelectingMoreCardRewards", "ShouldPayExcessEnergyCostWithStars", "ShouldRefillMerchantEntry",
        "ShouldStopCombatFromEnding", "ShouldTakeExtraTurnEarly", "ShouldTakeExtraTurn", "ShouldForcePotionReward",
        "ShouldAllowFreeTravel",
    };

    private static readonly HashSet<string> Boilerplate = new(StringComparer.Ordinal)
    {
        "CompareTo", "AfterTargetingBlockedVfx", "AfterCloned", "Equals", "GetHashCode", "ToString",
    };

    public static void Install()
    {
        if (_harmony != null)
            return;
        _harmony = new Harmony("lockstep.relic-trigger-probe");
        // (a) Hook.AfterModifying* / AfterPreventing*
        MethodInfo modsPrefix = AccessTools.Method(typeof(RelicTriggerProbe), nameof(ModifiersPrefix));
        foreach (MethodInfo m in typeof(Hook).GetMethods(BindingFlags.Public | BindingFlags.Static))
        {
            if (!(m.Name.StartsWith("AfterModifying", StringComparison.Ordinal) || m.Name.StartsWith("AfterPreventing", StringComparison.Ordinal)))
                continue;
            try { _harmony.Patch(m, prefix: new HarmonyMethod(modsPrefix)); PatchedHooks++; }
            catch (Exception ex) { PatchErrors.Add($"Hook.{m.Name}: {ex.GetType().Name}"); }
        }
        // (b)/(effect) 遗物覆写
        MethodInfo asyncPre = AccessTools.Method(typeof(RelicTriggerProbe), nameof(AsyncPrefix));
        MethodInfo asyncPost = AccessTools.Method(typeof(RelicTriggerProbe), nameof(AsyncPostfix));
        MethodInfo syncPre = AccessTools.Method(typeof(RelicTriggerProbe), nameof(SyncPrefix));
        MethodInfo syncPost = AccessTools.Method(typeof(RelicTriggerProbe), nameof(SyncPostfix));
        MethodInfo syncVoidPost = AccessTools.Method(typeof(RelicTriggerProbe), nameof(SyncVoidPostfix));
        MethodInfo byRefPost = AccessTools.Method(typeof(RelicTriggerProbe), nameof(ByRefPostfix));
        MethodInfo byRefVoidPost = AccessTools.Method(typeof(RelicTriggerProbe), nameof(ByRefVoidPostfix));
        foreach (Type t in typeof(RelicModel).Assembly.GetTypes())
        {
            if (t.IsAbstract || !t.IsSubclassOf(typeof(RelicModel)))
                continue;
            foreach (MethodInfo m in t.GetMethods(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
            {
                if (m.IsAbstract || m.ContainsGenericParameters || Boilerplate.Contains(m.Name))
                    continue;
                MethodInfo bd = m.GetBaseDefinition();
                // 非覆写的 Modify* 公开方法：别处（能力）按类型查到遗物后直接调用（PaperKrane.ModifyWeakMultiplier、
                // PaperPhrog.ModifyVulnerableMultiplier），同样按恒等值判定
                bool directModify = bd.DeclaringType == t && m.IsPublic && m.Name.StartsWith("Modify", StringComparison.Ordinal);
                if (bd.DeclaringType != typeof(AbstractModel) && bd.DeclaringType != typeof(RelicModel) && !directModify)
                    continue;
                string n = m.Name;
                bool isHook = n.StartsWith("After", StringComparison.Ordinal) || n.StartsWith("Before", StringComparison.Ordinal)
                    || n.StartsWith("Modify", StringComparison.Ordinal) || n.StartsWith("Should", StringComparison.Ordinal)
                    || n.StartsWith("Try", StringComparison.Ordinal);
                if (!isHook || n is "AfterObtained" or "AfterRemoved")
                    continue;
                try
                {
                    if (typeof(Task).IsAssignableFrom(m.ReturnType))
                        _harmony.Patch(m, prefix: new HarmonyMethod(asyncPre), postfix: new HarmonyMethod(asyncPost));
                    else if (m.GetParameters().Any(static p => p.ParameterType.IsByRef))
                        // 有 ref/out 参数的钩子（TryModify* 等）不能注入 __args：Harmony 会把参数数组写回 ref/out 参数，
                        // 覆盖原方法写出的值（实测 RuinedHelmet 翻倍后的力量被写回成 0）。这类钩子只比返回值。
                        _harmony.Patch(m, postfix: new HarmonyMethod(m.ReturnType == typeof(void) ? byRefVoidPost : byRefPost));
                    else
                        _harmony.Patch(m, prefix: new HarmonyMethod(syncPre),
                            postfix: new HarmonyMethod(m.ReturnType == typeof(void) ? syncVoidPost : syncPost));
                    PatchedOverrides++;
                }
                catch (Exception ex) { PatchErrors.Add($"{t.Name}.{n}: {ex.GetType().Name}"); }
            }
        }
        Console.WriteLine($"[relic-probe] hooks={PatchedHooks} overrides={PatchedOverrides} errors={PatchErrors.Count}");
        foreach (string e in PatchErrors.Take(10))
            Console.WriteLine($"[relic-probe]   {e}");
    }

    private static bool Active => Sink != null && (InAction || InSetup);

    private static void Emit(string cat, RelicModel r)
    {
        try { Sink?.Invoke(InSetup ? cat + "_setup" : cat, r.Id.Entry); }
        catch { }
    }

    // ---------------- (a) ----------------

    private static void ModifiersPrefix(object[] __args)
    {
        if (!Active)
            return;
        foreach (object? a in __args)
        {
            switch (a)
            {
                case RelicModel r:
                    Emit("relic_mod", r);
                    break;
                case IEnumerable<AbstractModel> list:
                    foreach (AbstractModel m in list)
                        if (m is RelicModel r2) Emit("relic_mod", r2);
                    break;
            }
        }
    }

    // ---------------- (b) 同步修正钩子 ----------------

    private static void SyncPrefix(RelicModel __instance, MethodBase __originalMethod, object[] __args, out object? __state)
    {
        __state = null;
        if (!Active)
            return;
        if (((MethodInfo)__originalMethod).ReturnType == typeof(void))
        {
            // 改列表的 void 钩子（ModifyShuffleOrder 等）：记下列表内容
            foreach (object? a in __args)
                if (a is System.Collections.IList l) { __state = l.Cast<object?>().ToArray(); break; }
        }
    }

    private static void ByRefVoidPostfix(RelicModel __instance)
    {
        if (Active) Emit("relic_hook", __instance);
    }

    private static void ByRefPostfix(RelicModel __instance, MethodBase __originalMethod, object? __result)
    {
        if (!Active)
            return;
        Emit("relic_hook", __instance);
        string n = __originalMethod.Name;
        if (ViaAfterModifying.Contains(n) || __result is not bool b)
            return;
        bool identity = n.StartsWith("Try", StringComparison.Ordinal) ? false
            : n.StartsWith("Should", StringComparison.Ordinal) ? !ShouldDefaultFalse.Contains(n) : b;
        if (b != identity)
            Emit("relic_mod", __instance);
    }

    private static void SyncVoidPostfix(RelicModel __instance, MethodBase __originalMethod, object[] __args, object? __state)
        => SyncPostfix(__instance, __originalMethod, __args, __state, null);

    private static void SyncPostfix(RelicModel __instance, MethodBase __originalMethod, object[] __args, object? __state, object? __result)
    {
        if (!Active)
            return;
        Emit("relic_hook", __instance);
        string n = __originalMethod.Name;
        if (ViaAfterModifying.Contains(n))
            return;
        MethodInfo mi = (MethodInfo)__originalMethod;
        bool changed;
        try
        {
            if (mi.ReturnType == typeof(void))
            {
                changed = false;
                if (__state is object?[] before)
                    foreach (object? a in __args)
                        if (a is System.Collections.IList l) { changed = !before.SequenceEqual(l.Cast<object?>()); break; }
            }
            else if (mi.ReturnType == typeof(bool))
            {
                bool identity = n.StartsWith("Try", StringComparison.Ordinal) ? false
                    : n.StartsWith("Should", StringComparison.Ordinal) ? !ShouldDefaultFalse.Contains(n)
                    : (bool)__result!;
                changed = (bool)__result! != identity;
            }
            else
            {
                object? identity = null;
                bool have = true;
                if (n.Contains("Additive", StringComparison.Ordinal)) identity = Convert.ChangeType(0, mi.ReturnType);
                else if (n.Contains("Multiplicative", StringComparison.Ordinal)) identity = Convert.ChangeType(1, mi.ReturnType);
                else
                {
                    ParameterInfo[] ps = mi.GetParameters();
                    int idx = Array.FindLastIndex(ps, p => p.ParameterType == mi.ReturnType);
                    if (idx >= 0) identity = __args[idx];
                    else have = false;
                }
                changed = have && !Equals(__result, identity);
            }
        }
        catch { changed = false; }
        if (changed)
            Emit("relic_mod", __instance);
    }

    // ---------------- 异步事件钩子 ----------------

    private static void AsyncPrefix(RelicModel __instance, out long __state)
    {
        __state = 0;
        if (!Active)
            return;
        __state = Fingerprint(__instance);
    }

    private static void AsyncPostfix(RelicModel __instance, Task __result, long __state)
    {
        if (!Active)
            return;
        Emit("relic_hook", __instance);
        long before = __state;
        bool setup = InSetup;
        void Check()
        {
            long after = Fingerprint(__instance);
            if (after != before && after != 0 && before != 0)
            {
                try { Sink?.Invoke(setup ? "relic_effect_setup" : "relic_effect", __instance.Id.Entry); }
                catch { }
            }
        }
        if (__result.IsCompleted)
            Check();
        else
            __result.ContinueWith(_ => { if (Sink != null && (InAction || InSetup)) Check(); }, TaskContinuationOptions.ExecuteSynchronously);
    }

    /// <summary>战斗可观测状态的指纹。不调用任何钩子（读原始字段），避免递归进入被挂的修正钩子。</summary>
    internal static long Fingerprint(RelicModel r)
    {
        if (_fpDepth > 0)
            return 0;
        _fpDepth++;
        try
        {
            ICombatState? cs = r.Owner?.Creature?.CombatState;
            if (cs == null)
                return 0;
            HashCode h = new();
            foreach (Creature c in cs.Creatures)
            {
                h.Add(c.CurrentHp); h.Add(c.MaxHp); h.Add(c.Block); h.Add(c.IsAlive);
                foreach (PowerModel p in c.Powers) { h.Add(p.Id.Entry); h.Add(p.Amount); }
                if (c.Monster is { } mon) h.Add(mon.NextMove?.Id);
                h.Add(-1);
            }
            Player? pl = r.Owner;
            if (pl?.PlayerCombatState is { } pcs)
            {
                h.Add(pcs.Energy); h.Add(pcs.Stars);
                foreach (CardPile pile in new[] { pcs.Hand, pcs.DrawPile, pcs.DiscardPile, pcs.ExhaustPile, pcs.PlayPile })
                {
                    h.Add(pile.Cards.Count);
                    foreach (CardModel c in pile.Cards)
                    {
                        h.Add(c.Id.Entry); h.Add(c.CurrentUpgradeLevel);
                        h.Add(c.EnergyCost._base); h.Add(c.EnergyCost._localModifiers.Count);
                    }
                }
                foreach (OrbModel o in pcs.OrbQueue.Orbs) h.Add(o.Id.Entry);
                h.Add(pcs.OrbQueue.Orbs.Count);
            }
            if (pl != null)
            {
                foreach (PotionModel? p in pl.PotionSlots) h.Add(p?.Id.Entry);
                h.Add(pl.Gold);
            }
            long v = h.ToHashCode();
            return v == 0 ? 1 : v;
        }
        catch
        {
            return 0;
        }
        finally
        {
            _fpDepth--;
        }
    }
}
