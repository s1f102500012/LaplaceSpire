// 本文件的「假界面」部分（卡牌奖励界面、三选一卡包界面、Crystal Sphere 界面的接管方式）改编自开源项目 AlphaDefect
// （MIT 许可，Copyright (c) 2026 Qiyue Chen）的 engine/Sts2Headless/FakeScreens.cs，许可全文见 BorrowedAlphaDefect.cs 文件头
// 与仓库根的 THIRD_PARTY_NOTICES.md。改动：挂起状态改成外壳的决策点（ShellDecisions），不用它的 GameCompat 包装；
// 选牌上下文（CardSelectorPrefs / canSkip）的记录、事件里界面调用的置空（EventUiStub）是本外壳自己写的。

using System.Reflection;
using System.Reflection.Emit;
using System.Runtime.CompilerServices;
using HarmonyLib;
using MegaCrit.Sts2.Core.CardSelection;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Events.Custom.CrystalSphereEvent;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.Events.Custom.CrystalSphere;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.TestSupport;

namespace OfflineSearchHarness;

/// <summary>卡牌奖励界面上的一次选择：选一张牌（下标 &lt; 牌数），或选一个替代项（跳过、重抽、遗物加的选项）。</summary>
internal sealed class PendingCardReward(IReadOnlyList<CardCreationResult> cards, IReadOnlyList<CardRewardAlternative> alternatives)
{
    public readonly IReadOnlyList<CardCreationResult> Cards = cards;
    public readonly IReadOnlyList<CardRewardAlternative> Alternatives = alternatives;
    public readonly TaskCompletionSource<int?> Tcs = new();
}

/// <summary>三选一卡包。</summary>
internal sealed class PendingBundle(IReadOnlyList<IReadOnlyList<CardModel>> bundles, bool canSkip)
{
    public readonly IReadOnlyList<IReadOnlyList<CardModel>> Bundles = bundles;
    public readonly bool CanSkip = canSkip;
    public readonly TaskCompletionSource<IEnumerable<IReadOnlyList<CardModel>>> Tcs = new();
}

/// <summary>经选牌器（ICardSelector.GetSelectedCards）来的选牌：升级、删除、变化、附魔、事件里的各种选牌、开战遗物挑牌等。</summary>
internal sealed class PendingCardSelect(List<CardModel> options, int min, int max, SelectContext ctx)
{
    public readonly List<CardModel> Options = options;
    public readonly int Min = min;
    public readonly int Max = max;
    public readonly SelectContext Ctx = ctx;
    public readonly TaskCompletionSource<IEnumerable<CardModel>> Tcs = new();
}

/// <summary>最近一次进入 CardSelectCmd.FromXxx 时记下的上下文（选牌器接口本身只有 min / max）。</summary>
internal sealed record SelectContext(string Kind, bool Cancelable, bool CanSkip, string? Prompt, bool RequireManualConfirmation)
{
    /// <summary>发起选择的模型 ID（FromXxx 的 source 参数，或选择上下文里最近涉及的模型 / 钩子的来源，如遗物、能力、牌）；拿不到为 null。</summary>
    public string? Source { get; init; }
}

/// <summary>外壳的挂起决策点：游戏代码在这些地方 await 外壳给的任务，外壳把它们作为界面暴露给调用方。</summary>
internal static class ShellDecisions
{
    public static PendingCardReward? CardReward;
    public static PendingBundle? Bundle;
    public static PendingCardSelect? CardSelect;
    public static CrystalSphereMinigame? Crystal;
    public static SelectContext? LastSelectContext;

    public static void Reset()
    {
        CardReward = null;
        Bundle = null;
        CardSelect = null;
        Crystal = null;
        LastSelectContext = null;
    }

    public static bool AnyPending => CardReward != null || Bundle != null || CardSelect != null || (Crystal != null && !Crystal.IsFinished);
}

/// <summary>
/// 外壳的局外选牌器（装成静态测试选牌器，玩家栈为空时生效；战斗回放时 RouteCardSelector 压在它上面）。
/// 每次被调用都挂起成一个决策点，等调用方用 step 给出选择。
/// </summary>
internal sealed class ShellCardSelector : ICardSelector
{
    public Task<IEnumerable<CardModel>> GetSelectedCards(IEnumerable<CardModel> options, int minSelect, int maxSelect)
    {
        SelectContext ctx = ShellDecisions.LastSelectContext ?? new SelectContext("Unknown", false, false, null, false);
        ShellDecisions.LastSelectContext = null;
        PendingCardSelect p = new(options.ToList(), minSelect, maxSelect, ctx);
        ShellDecisions.CardSelect = p;
        return Clear(p.Tcs.Task, () => { if (ShellDecisions.CardSelect == p) ShellDecisions.CardSelect = null; });
    }

    public CardRewardSelection GetSelectedCardReward(IReadOnlyList<CardCreationResult> options, IReadOnlyList<CardRewardAlternative> alternatives)
        => throw new InvalidOperationException("外壳的卡牌奖励走假界面（ShellScreens），不应走到同步选牌器接口");

    static async Task<T> Clear<T>(Task<T> t, Action clear)
    {
        try { return await t; }
        finally { clear(); }
    }
}

internal static class ShellScreens
{
    public static readonly List<string> Installed = [];

    static T Uninitialized<T>()
    {
        T o = (T)RuntimeHelpers.GetUninitializedObject(typeof(T));
        GC.SuppressFinalize(o!);
        return o;
    }

    static readonly NCardRewardSelectionScreen RewardScreen = Uninitialized<NCardRewardSelectionScreen>();
    static readonly NChooseABundleSelectionScreen BundleScreen = Uninitialized<NChooseABundleSelectionScreen>();
    static readonly NCrystalSphereScreen CrystalScreen = Uninitialized<NCrystalSphereScreen>();
    static IReadOnlyList<CardCreationResult> _rewardCards = [];
    static IReadOnlyList<CardRewardAlternative> _rewardAlternatives = [];
    static IReadOnlyList<IReadOnlyList<CardModel>> _bundles = [];
    static bool _bundleCanSkip;

    /// <summary>
    /// 放掉上一次奖励 / 选包界面留下的选项引用（这几个静态字段只在下一次打开界面时才被覆盖，期间会把旧局的
    /// CardModel → RunState 整张对象图钉在托管堆里）。在拆掉旧局面时调用（CleanUpRun、恢复快照）。
    /// </summary>
    public static void ForgetOptions()
    {
        _rewardCards = [];
        _rewardAlternatives = [];
        _bundles = [];
    }

    public static void Install(Harmony h)
    {
        Pre(h, typeof(NCardRewardSelectionScreen), nameof(NCardRewardSelectionScreen.ShowScreen), nameof(ShowRewardScreen));
        Pre(h, typeof(NCardRewardSelectionScreen), nameof(NCardRewardSelectionScreen.RefreshOptions), nameof(RefreshRewardOptions));
        Pre(h, typeof(NCardRewardSelectionScreen), nameof(NCardRewardSelectionScreen.OptionSelected), nameof(RewardOptionSelected));
        Pre(h, typeof(NCardRewardSelectionScreen), nameof(NCardRewardSelectionScreen.GetCardHolder), nameof(NoCardHolder));
        Pre(h, typeof(NChooseABundleSelectionScreen), nameof(NChooseABundleSelectionScreen.ShowScreen), nameof(ShowBundleScreen));
        Pre(h, typeof(NChooseABundleSelectionScreen), nameof(NChooseABundleSelectionScreen.CardsSelected), nameof(BundleSelected));
        Pre(h, typeof(NCrystalSphereScreen), nameof(NCrystalSphereScreen.ShowScreen), nameof(ShowCrystalSphere));
        // 三选一卡包（约定第 5 节）：执行期间关测试模式，走正式分支（弹界面 → 我们的假界面 → 决策点）。
        // 方法里读 TestMode 的判断在第一个 await 之前同步执行，前缀关、终结器开是准确的。
        MethodInfo bundle = AccessTools.Method(typeof(CardSelectCmd), nameof(CardSelectCmd.FromChooseABundleScreen));
        h.Patch(bundle, prefix: new HarmonyMethod(typeof(ShellScreens), nameof(BundlePrefix)), finalizer: new HarmonyMethod(typeof(ShellScreens), nameof(TestModeOn)));
        Installed.Add("CardSelectCmd.FromChooseABundleScreen（正式分支）");
        InstallSelectContexts(h);
    }

    static void Pre(Harmony h, Type t, string name, string prefix)
    {
        MethodInfo m = AccessTools.Method(t, name) ?? throw new MissingMethodException($"{t.Name}.{name}");
        h.Patch(m, prefix: new HarmonyMethod(typeof(ShellScreens), prefix));
        Installed.Add($"{t.Name}.{name}");
    }

    static void BundlePrefix(bool canSkip)
    {
        _bundleCanSkip = canSkip;
        TestMode.IsOn = false;
    }

    static Exception? TestModeOn(Exception? __exception)
    {
        TestMode.IsOn = true;
        return __exception;
    }

    static bool ShowRewardScreen(IReadOnlyList<CardCreationResult> options, IReadOnlyList<CardRewardAlternative> extraOptions, ref NCardRewardSelectionScreen? __result)
    {
        _rewardCards = options;
        _rewardAlternatives = extraOptions;
        __result = RewardScreen;
        return false;
    }

    static bool RefreshRewardOptions(IReadOnlyList<CardCreationResult> options, IReadOnlyList<CardRewardAlternative> extraOptions)
    {
        _rewardCards = options;
        _rewardAlternatives = extraOptions;
        return false;
    }

    static bool RewardOptionSelected(ref Task<int?> __result)
    {
        PendingCardReward p = new(_rewardCards.ToList(), _rewardAlternatives.ToList());
        ShellDecisions.CardReward = p;
        __result = Clear(p.Tcs.Task, () => { if (ShellDecisions.CardReward == p) ShellDecisions.CardReward = null; });
        return false;
    }

    static bool NoCardHolder(ref NCardHolder? __result)
    {
        __result = null;
        return false;
    }

    static bool ShowBundleScreen(IReadOnlyList<IReadOnlyList<CardModel>> bundles, ref NChooseABundleSelectionScreen __result)
    {
        _bundles = bundles;
        __result = BundleScreen;
        return false;
    }

    static bool BundleSelected(ref Task<IEnumerable<IReadOnlyList<CardModel>>> __result)
    {
        PendingBundle p = new(_bundles, _bundleCanSkip);
        ShellDecisions.Bundle = p;
        __result = Clear(p.Tcs.Task, () => { if (ShellDecisions.Bundle == p) ShellDecisions.Bundle = null; });
        return false;
    }

    static bool ShowCrystalSphere(CrystalSphereMinigame grid, ref NCrystalSphereScreen __result)
    {
        ShellDecisions.Crystal = grid;
        grid.Finished += () => { if (ShellDecisions.Crystal == grid) ShellDecisions.Crystal = null; };
        __result = CrystalScreen;
        return false;
    }

    static async Task<T> Clear<T>(Task<T> t, Action clear)
    {
        try { return await t; }
        finally { clear(); }
    }

    // ---------------- 选牌上下文 ----------------

    /// <summary>
    /// 选牌器接口只有 (options, min, max)，正式界面另有「可取消」（CardSelectorPrefs.Cancelable）与三选一的「能否跳过」（canSkip）。
    /// 在每个 CardSelectCmd.FromXxx 入口记下上下文，选牌器被调时取用。外层方法转调内层方法（FromDeckForRemoval → FromDeckGeneric）时
    /// 内层不覆盖外层还没被用掉的上下文。
    /// </summary>
    static void InstallSelectContexts(Harmony h)
    {
        foreach (MethodInfo m in typeof(CardSelectCmd).GetMethods(BindingFlags.Public | BindingFlags.Static))
        {
            if (!m.Name.StartsWith("From", StringComparison.Ordinal) || m.Name == nameof(CardSelectCmd.FromChooseABundleScreen)) continue;
            if (m.ContainsGenericParameters) continue;
            // 按参数名挑前缀（不用 __args）：有 prefs 的读 prefs，有 canSkip 的读 canSkip，其余只记方法名
            string[] names = m.GetParameters().Select(p => p.Name ?? "").ToArray();
            bool hasCtx = m.GetParameters().Any(p => p.Name == "context" && typeof(PlayerChoiceContext).IsAssignableFrom(p.ParameterType));
            bool hasSrc = m.GetParameters().Any(p => p.Name == "source" && typeof(AbstractModel).IsAssignableFrom(p.ParameterType));
            string pre = names.Contains("prefs")
                ? (hasCtx && hasSrc ? nameof(CtxPrefsCtxSrc) : hasCtx ? nameof(CtxPrefsCtx) : nameof(CtxPrefs))
                : names.Contains("canSkip") ? (hasCtx ? nameof(CtxCanSkipCtx) : nameof(CtxCanSkip))
                : hasCtx && hasSrc ? nameof(CtxCtxSrc) : hasCtx ? nameof(CtxCtx) : nameof(CtxBare);
            h.Patch(m, prefix: new HarmonyMethod(typeof(ShellScreens), pre) { priority = Priority.First });
        }
        Installed.Add("CardSelectCmd.From*（记选牌上下文）");
    }

    static void CtxPrefs(MethodBase __originalMethod, CardSelectorPrefs prefs) => SetCtx(__originalMethod.Name, prefs.Cancelable, false, SafePrompt(prefs), prefs.RequireManualConfirmation, null);
    static void CtxPrefsCtx(MethodBase __originalMethod, CardSelectorPrefs prefs, PlayerChoiceContext context) => SetCtx(__originalMethod.Name, prefs.Cancelable, false, SafePrompt(prefs), prefs.RequireManualConfirmation, Src(context, null));
    static void CtxPrefsCtxSrc(MethodBase __originalMethod, CardSelectorPrefs prefs, PlayerChoiceContext context, AbstractModel source) => SetCtx(__originalMethod.Name, prefs.Cancelable, false, SafePrompt(prefs), prefs.RequireManualConfirmation, Src(context, source));
    static void CtxCanSkip(MethodBase __originalMethod, bool canSkip) => SetCtx(__originalMethod.Name, false, canSkip, null, false, null);
    static void CtxCanSkipCtx(MethodBase __originalMethod, bool canSkip, PlayerChoiceContext context) => SetCtx(__originalMethod.Name, false, canSkip, null, false, Src(context, null));
    static void CtxCtxSrc(MethodBase __originalMethod, PlayerChoiceContext context, AbstractModel source) => SetCtx(__originalMethod.Name, false, false, null, false, Src(context, source));
    static void CtxCtx(MethodBase __originalMethod, PlayerChoiceContext context) => SetCtx(__originalMethod.Name, false, false, null, false, Src(context, null));
    static void CtxBare(MethodBase __originalMethod) => SetCtx(__originalMethod.Name, false, false, null, false, null);

    static string? Src(PlayerChoiceContext? context, AbstractModel? source)
    {
        try
        {
            AbstractModel? m = source ?? context?.LastInvolvedModel ?? (context as HookPlayerChoiceContext)?.Source;
            return m?.Id.Entry;
        }
        catch { return null; }
    }

    static void SetCtx(string kind, bool cancelable, bool canSkip, string? prompt, bool manual, string? source)
    {
        SelectContext? prev = ShellDecisions.LastSelectContext;
        // 外层转调内层（FromDeckForRemoval → FromDeckGeneric 等）：内层不覆盖外层还没被用掉的上下文
        if (prev != null && prev.Kind != kind && kind is "FromDeckGeneric" or "FromCombatPile" or "FromDeckForEnchantment" or "FromHand")
        {
            if (prev.Source == null && source != null) ShellDecisions.LastSelectContext = prev with { Source = source };
            return;
        }
        ShellDecisions.LastSelectContext = new SelectContext(kind, cancelable, canSkip, prompt, manual) { Source = source };
    }

    static string? SafePrompt(CardSelectorPrefs p)
    {
        try { return p.Prompt?.LocEntryKey; } catch { return null; }
    }
}

/// <summary>
/// 事件逻辑里不判空访问界面单例（NGame.Instance.ScreenShakeTrauma、NEventRoom.Instance.SetPortrait / .Layout…）与真实时间等待
/// （Amalgamator 的 Task.Delay(300)）。正式游戏里这些只是表现；离线时界面单例为空，抛空引用后事件效果被截断
/// （冒烟文档第 4 节第 2 条：CRYSTAL_SPHERE 之外的 4 个事件）。
/// 做法：对这些事件类型（含编译器生成的状态机、闭包）的全部方法打转写补丁，把「调用界面层方法」（命名空间 MegaCrit.Sts2.Core.Nodes*，
/// 以及 Godot 的引用类型，如 PackedScene.Instantiate、Node2D.Position 的设置器）改成「弹出参数、压入返回类型的缺省值」，
/// 把 Task.Delay(int) 改成已完成的任务。只改这些事件，不影响别的路径。
/// </summary>
internal static class EventUiStub
{
    public static readonly List<string> Stubbed = [];
    // DenseVegetation（REST → 战斗前 NDebugAudioManager）、JungleMazeAdventure（JOIN_FORCES）2026-12-01 补，见 docs/host/event-sweep.md 第 3.1 / 3.2 节
    static readonly string[] Targets = ["Amalgamator", "Trial", "WaterfallOfObviousSecrets", "PunchOff", "DenseVegetation", "JungleMazeAdventure"];

    public static void Install(Harmony h)
    {
        Assembly game = typeof(EventModel).Assembly;
        MethodInfo transpiler = typeof(EventUiStub).GetMethod(nameof(Transpile), BindingFlags.Static | BindingFlags.NonPublic)!;
        foreach (string name in Targets)
        {
            Type t = game.GetType($"MegaCrit.Sts2.Core.Models.Events.{name}") ?? throw new TypeLoadException($"事件类型 {name} 不存在");
            foreach (Type tt in new[] { t }.Concat(AllNested(t)))
            {
                foreach (MethodInfo m in tt.GetMethods(BindingFlags.Instance | BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
                {
                    if (m.IsAbstract || m.ContainsGenericParameters || m.GetMethodBody() == null) continue;
                    if (!CallsUi(m)) continue;
                    h.Patch(m, transpiler: new HarmonyMethod(transpiler));
                }
            }
        }
    }

    static IEnumerable<Type> AllNested(Type t)
    {
        foreach (Type n in t.GetNestedTypes(BindingFlags.Public | BindingFlags.NonPublic))
        {
            yield return n;
            foreach (Type nn in AllNested(n)) yield return nn;
        }
    }

    static bool IsUiType(Type? t)
    {
        for (Type? x = t; x != null; x = x.DeclaringType)
        {
            string ns = x.Namespace ?? "";
            if (ns.StartsWith("MegaCrit.Sts2.Core.Nodes", StringComparison.Ordinal) || ns.StartsWith("MegaCrit.sts2.Core.Nodes", StringComparison.Ordinal)) return true;
            // 音频（NDebugAudioManager 等）：离线宿主没有音频节点，Play / Stop 只有表现
            if (ns.StartsWith("MegaCrit.Sts2.Core.Audio", StringComparison.Ordinal)) return true;
            if ((ns == "Godot" || ns.StartsWith("Godot.", StringComparison.Ordinal)) && !x.IsValueType && x != typeof(Godot.GD)) return true;
        }
        return false;
    }

    static bool IsDelay(MethodBase m) => m.DeclaringType == typeof(Task) && m.Name == nameof(Task.Delay);

    static bool CallsUi(MethodInfo m)
    {
        try
        {
            foreach (var ins in PatchProcessor.GetOriginalInstructions(m))
                if ((ins.opcode == OpCodes.Call || ins.opcode == OpCodes.Callvirt) && ins.operand is MethodBase mb && (IsUiType(mb.DeclaringType) || IsDelay(mb)))
                    return true;
        }
        catch { }
        return false;
    }

    static IEnumerable<CodeInstruction> Transpile(IEnumerable<CodeInstruction> instructions, ILGenerator gen, MethodBase __originalMethod)
    {
        foreach (CodeInstruction ins in instructions)
        {
            if ((ins.opcode == OpCodes.Call || ins.opcode == OpCodes.Callvirt) && ins.operand is MethodInfo mb && (IsUiType(mb.DeclaringType) || IsDelay(mb)))
            {
                int pops = mb.GetParameters().Length + (mb.IsStatic ? 0 : 1);
                List<CodeInstruction> rep = [];
                for (int i = 0; i < pops; i++) rep.Add(new CodeInstruction(OpCodes.Pop));
                Type ret = mb.ReturnType;
                if (IsDelay(mb))
                    rep.Add(new CodeInstruction(OpCodes.Call, AccessTools.PropertyGetter(typeof(Task), nameof(Task.CompletedTask))));
                else if (ret != typeof(void))
                {
                    if (ret.IsValueType)
                    {
                        LocalBuilder lb = gen.DeclareLocal(ret);
                        rep.Add(new CodeInstruction(OpCodes.Ldloca, lb));
                        rep.Add(new CodeInstruction(OpCodes.Initobj, ret));
                        rep.Add(new CodeInstruction(OpCodes.Ldloc, lb));
                    }
                    else if (ret == typeof(Task)) rep.Add(new CodeInstruction(OpCodes.Call, AccessTools.PropertyGetter(typeof(Task), nameof(Task.CompletedTask))));
                    else rep.Add(new CodeInstruction(OpCodes.Ldnull));
                }
                if (rep.Count == 0) rep.Add(new CodeInstruction(OpCodes.Nop));
                // 保留原指令上的标签与异常块，挂到替换序列的第一条上
                rep[0].labels.AddRange(ins.labels);
                rep[0].blocks.AddRange(ins.blocks);
                // callvirt 之前可能有 constrained. 前缀（值类型接收者）：界面类型都是引用类型，这里不会遇到
                string tag = $"{__originalMethod.DeclaringType?.Name}.{__originalMethod.Name} → {mb.DeclaringType?.Name}.{mb.Name}";
                lock (Stubbed) if (!Stubbed.Contains(tag)) Stubbed.Add(tag);
                foreach (CodeInstruction r in rep) yield return r;
                continue;
            }
            yield return ins;
        }
    }
}
