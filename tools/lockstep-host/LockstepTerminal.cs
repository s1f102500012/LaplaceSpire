using System.Reflection;
using System.Text.Json.Nodes;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Hooks;

namespace OfflineSearchHarness;

/// <summary>
/// 战斗在本步结束时的状态比较（原来只比结局）。
///
/// 真游戏胜利时，<c>CombatManager.EndCombatInternal</c> 先把「进行中」置假、复活检查，然后调 <c>Hook.AfterCombatEnd</c>
/// （燃烧之血回血等战后结算），之后清空历史、离开战斗，回到宿主时已经抓不到战斗状态。这里在 <c>Hook.AfterCombatEnd</c>
/// 入口（Harmony 前缀，只在对拍器执行本步动作期间生效）抓一次状态，作为「战斗结束那一刻」的 S_{k+1}，
/// 与 Rust 的 CombatEnded 状态按同一套归一化与三层比较；差异类单独计入 <c>terminal_*</c>，不混进逐步的分层统计。
/// 失败（Defeat、抓取失败、Rust 没给状态）时照旧只比结局。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    private const string TerminalHarmonyId = "OfflineSearchHarness.Lockstep.TerminalCapture";
    private static CombatState? _termCombat;
    private static int _termInitialMonsters;
    private static JsonObject? _termCapture;
    private static string? _termFail;
    private static string? _termSupplement;

    private static void TerminalPrefix()
    {
        if (_termCombat == null || _termCapture != null || _termFail != null) return;
        Stats scratch = new();
        _termCapture = TryCaptureJson(_termCombat, _termInitialMonsters, scratch, out string? fail);
        _termFail = _termCapture == null ? fail ?? "?" : null;
        _termSupplement = scratch.LastSupplement;
    }

    private static Harmony PatchTerminal()
    {
        MethodInfo target = typeof(Hook).GetMethod("AfterCombatEnd", BindingFlags.Static | BindingFlags.Public)
            ?? throw new MissingMethodException("Hook.AfterCombatEnd");
        MethodInfo prefix = typeof(RustLockstepFuzzer).GetMethod(nameof(TerminalPrefix), BindingFlags.Static | BindingFlags.NonPublic)!;
        Harmony h = new(TerminalHarmonyId);
        h.Patch(target, prefix: new HarmonyMethod(prefix) { priority = Priority.First });
        return h;
    }

    private static void ArmTerminal(CombatState combat, int initialMonsters)
    {
        _termCombat = combat;
        _termInitialMonsters = initialMonsters;
        _termCapture = null;
        _termFail = null;
        _termSupplement = null;
    }

    private static void DisarmTerminal() => _termCombat = null;

    /// <summary>本步战斗结束且两边都胜利时，用终局抓取与 Rust 的 CombatEnded 状态做一次完整比较。</summary>
    private static void CompareTerminal(Options o, JsonObject rustResp, string rPath, string work, StepRecord rec, Stats stats)
    {
        if (_termCapture == null)
        {
            Inc(stats.TerminalNotCompared, _termFail != null ? $"终局抓取失败:{_termFail}" : "没有终局抓取（非胜利或未进 AfterCombatEnd）");
            return;
        }
        if (rustResp["state"] is not JsonObject)
        {
            Inc(stats.TerminalNotCompared, "Rust 没有终局状态");
            return;
        }
        if (_termSupplement != null) rec.CaptureNotes.Add($"终局补充:{_termSupplement}");
        JsonObject rn = (JsonObject)rustResp.DeepClone();
        JsonObject ln = (JsonObject)_termCapture.DeepClone();
        if (o.Normalize)
            foreach ((string rule, int n) in CompareNormalizer.Apply((JsonObject)rn["state"]!, ln))
            {
                Inc(stats.NormApplied, rule, n);
                Inc(stats.NormSteps, rule);
                rec.NormApplied.Add($"{rule}x{n}");
            }
        string rp = Path.Combine(work, "rk1-term.json"), lp = Path.Combine(work, "sk1-term.json");
        File.WriteAllText(rp, rn.ToJsonString());
        File.WriteAllText(lp, ln.ToJsonString());
        DiffResult? d = RunDiff(o, rp, lp, new Stats());
        if (d == null)
        {
            Inc(stats.TerminalNotCompared, "diff-state 调用失败");
            return;
        }
        stats.TerminalCompared++;
        rec.TerminalCompared = true;
        foreach (string cls in d.Diffs.Select(static x => ClassOf(x.PlainPath)).Distinct())
        {
            rec.TerminalClasses.Add(cls);
            Inc(stats.TerminalClassSteps, $"[{LayerOf(cls)}] {cls}");
        }
        // 终局抓取发生在致死那个动作的收尾途中：那张牌可能还在打出区（Rust 已放进弃牌堆 / 抽牌堆顶）、致死那一下的伤害记录与
        // 累计失血还没记、阶段已置 None、死去怪物给的苦痛已清；Rust 的 CombatEnded 状态则停在胜负判定那一刻（之后的效果不做，
        // 见已知问题「内核在出牌中途就把 is_in_progress 置假」）。这些都是战斗已经结束之后的中间态，不影响战斗结果。
        // 所以终局只以「战斗结果」为判据：玩家生命、最大生命、金币、药水栏（两边都在战后结算之前）；其余差异类只计数（terminal_class）。
        List<string> verdict = rec.TerminalClasses.Where(static c =>
            c is "creatures.player.currentHp" or "creatures.player.maxHp" or "player.currentHp" or "player.maxHp" or "player.gold"
            || c.StartsWith("player.potionSlots", StringComparison.Ordinal)).ToList();
        if (verdict.Count > 0)
        {
            stats.TerminalSubstSteps++;
            Inc(stats.TerminalSubstClasses, string.Join("; ", verdict));
        }
        if (d.Diffs.Count > 0 && DiffLog != null)
            WriteDiffLog(rec, d.RawJson, terminal: true);
        if (d.Diffs.Count > 0)
        {
            string dir = Path.Combine(o.OutDir, "repro", "terminal", $"f{rec.Fight:D2}-s{rec.Step:D3}");
            if (stats.TerminalReproSaved++ < 20)
            {
                Directory.CreateDirectory(dir);
                File.Copy(rp, Path.Combine(dir, "r_k1.norm.json"), true);
                File.Copy(lp, Path.Combine(dir, "s_k1.norm.json"), true);
                File.Copy(Path.Combine(work, "req.json"), Path.Combine(dir, "step-request.json"), true);
                File.WriteAllText(Path.Combine(dir, "diff.json"), d.RawJson);
            }
        }
    }
}
