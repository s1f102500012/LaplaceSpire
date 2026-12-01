using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using CombatSolver;
using CombatSolver.HotKernel;
using CombatSolver.HotSearch;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 真游戏为锚、Rust 内核旁路的锁步对拍器。
///
/// 主线（谁选动作、真游戏怎么走）照搬上游 <see cref="CombatDiffFuzzer"/> 的 RunSingleFight：
/// FuzzScenarioGenerator 生成场景，C# HotKernel 枚举合法动作并做覆盖引导随机选择与选牌，
/// RealCombatDriver 在真 sts2.dll 上执行同一动作（LockstepCardSelector 回填选牌）。
/// 上游的私有辅助方法无法从外部调用，这里逐字复制了动作选择和选牌相关的几段（见 "复制自上游" 注释）。
///
/// 旁路：每个步边界抓真游戏状态 S_k（InCombatLiveStateCapturer.Capture，并入 CaptureHostMetadata），
/// 把本步动作换成 Rust 的 OracleActionJson（柄号取自 S_k），子进程调 `sts2 step` 得 R_{k+1}；
/// 真游戏执行后再抓 S_{k+1}，用 `sts2 diff-state --canonical --json` 比较 R_{k+1} 与 S_{k+1}。
/// Rust 的结果不回灌主线，主线只认真游戏。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    // ---------------- 选项与统计 ----------------

    private sealed class Options
    {
        public int Fights = 5;
        public int Seed = 4026;
        public string Phase = "all";
        public int MaxTurns = 30;
        public string OutDir = Path.GetFullPath("lockstep-out");
        public string Sts2 = "";
        public string? IgnoreFile;
        public string Mode = "diff"; // capture | diff
        public string? ExportRootsDir;
        public int MaxReproPerClass = 1;
        public string Anchor = "step"; // step | turn | fight
        public string Chain = "replay"; // replay | reimport（连走时 Rust 怎么从自己的状态继续）
        public string StepCmd = "step-host";
        public string? SaveStatesDir; // 每步的 S_k 另存为 DIR/fNN-sNNN.json（取证用） // step-host（带 act/map 上下文）| step（旧入口，act/map 固定为 0）
        // ---- 覆盖统计与定向补漏 ----
        public int FightStart;          // 只跑生成的第 [FightStart, FightStart+FightCount) 场（分批续跑）
        public int FightCount = -1;
        public string? ScenarioSet;     // 本宿主自带的专项场景集（paels-eye，见 PaelsEyeScenarios.cs）
        public string? TargetedFile;    // 定向场景：按目标清单在本宿主里构造场景（TargetedScenarios.cs），代替上游生成器
        public string? CoverageOut;     // 覆盖统计 JSON，默认 OUT/coverage.json
        public string? GuidePrior;      // 预载已覆盖的牌/药水（coverage JSON），选动作时它们不再算「未见过」
        public bool GuideUpgrade;       // 选动作的「未见过」按 牌ID+升级 判断（默认只按牌 ID，与上游一致）
        // ---- 比较层 ----
        public bool Terminal = true;    // 终局比较（Hook.AfterCombatEnd 前缀；--no-terminal 不打补丁，核对补丁只读用）
        public bool Normalize = true;   // 比较前应用 CompareNormalizer 的规则（--no-normalize 关掉，用于前后对照）
        public int ProbeNorm;           // 每条规则、每种探针方式最多做几次扰动探针（0 = 不做）
        public bool ReproBook;          // 连走模式下记账层的差异类也存复现包（repro/book/，取证用）
        public bool DiffLog = true;     // 有差异的步把全部差异（路径、两边的值）写进 OUT/diffs.jsonl
    }

    private sealed class Stats
    {
        public int FightsRun;
        public int FightsEndedEarly;
        public long TotalSteps;
        public long CaptureOk;
        public long CaptureFail;
        public Dictionary<string, int> CaptureFailByType = new(StringComparer.Ordinal);
        public Dictionary<string, int> UpstreamCaptureUnsupported = new(StringComparer.Ordinal); // 上游抓取器抛「不支持」（含补充成功的）
        public long CaptureSupplemented;                                                          // 补充抓取成功的次数
        public Dictionary<string, int> RelicFieldsAugmented = new(StringComparer.Ordinal);       // 补上的遗物私有字段（键 → 次数）
        public Dictionary<string, int> CaptureSupplementApplied = new(StringComparer.Ordinal);    // 补充抓取各项改写的次数
        public string? LastSupplement;                                                            // 最近一次抓取用了补充时的说明（否则 null）
        public long ImportOk;
        public long ImportFail;
        public Dictionary<string, int> ImportFailByCode = new(StringComparer.Ordinal);
        public long RoundTripCompared;
        public long RoundTripWithDiff;
        public Dictionary<string, int> RoundTripClasses = new(StringComparer.Ordinal);
        public long Compared;           // 做了状态比较的步
        public long OutcomeOnlyCompared; // 战斗在本步结束，只比结局
        public long StepsWithDiff;      // 比较后（状态或结局）有差异的步
        public Dictionary<string, int> Skipped = new(StringComparer.Ordinal);
        public Dictionary<string, int> DiffClasses = new(StringComparer.Ordinal); // 类 → 出现处数
        public Dictionary<string, int> DiffClassSteps = new(StringComparer.Ordinal); // 类 → 出现步数
        public Dictionary<string, int> IgnoredByPattern = new(StringComparer.Ordinal);
        public long IgnoredTotal;
        public Dictionary<string, int> StepsByKind = new(StringComparer.Ordinal);
        public Dictionary<string, int> EarlyEndReasons = new(StringComparer.Ordinal);
        public long ChoiceStepsMapped;
        public long PotionSelfTargetFilled;
        public long RustCalls;
        public double RustMs;
        public Dictionary<string, int> ReproSaved = new(StringComparer.Ordinal);
        public int RootsExported;
        public List<string> FightMeta = [];

        // ---- 分层与连走 ----
        public long StepsSubstDiff;   // 实质层有差异的步
        public long StepsBookDiff;    // 记账层有差异的步
        public long StepsOtherDiff;   // 未分层字段有差异的步
        public Dictionary<string, int> SubstClassSteps = new(StringComparer.Ordinal);
        public Dictionary<string, int> BookClassSteps = new(StringComparer.Ordinal);
        public Dictionary<string, int> OtherClassSteps = new(StringComparer.Ordinal);
        public Dictionary<string, int> Anchors = new(StringComparer.Ordinal); // 对齐原因 → 次数
        public Dictionary<string, int> MapFailures = new(StringComparer.Ordinal);
        // ---- 选牌按身份映射（PickMapping.cs） ----
        public Dictionary<string, int> PickMapFailures = new(StringComparer.Ordinal);   // 类别 + 来源 → 次数
        public List<string> PickMapFailureDetails = [];                                  // 前 200 条明细
        public Dictionary<string, int> PickExtraRustWindows = new(StringComparer.Ordinal); // Rust 多问、真游戏没有的窗口
        public Dictionary<string, int> PickNotes = new(StringComparer.Ordinal);          // 不跳过的情形计数
        public long CostCompared;
        public long CostStepsWithDiff;
        public List<DivergenceEvent> Divergences = [];
        public List<FightResult> Fights = [];
        // ---- 归一化与扰动探针 ----
        public Dictionary<string, int> NormApplied = new(StringComparer.Ordinal); // 规则 → 改写处数
        public Dictionary<string, int> NormSteps = new(StringComparer.Ordinal);   // 规则 → 改写过的步数
        public Dictionary<string, int> ProbeOk = new(StringComparer.Ordinal);     // 规则/方式 → 两次输出相同的次数
        public Dictionary<string, int> ProbeFail = new(StringComparer.Ordinal);   // 规则/方式 → 不同的次数
        public Dictionary<string, int> ProbeSkip = new(StringComparer.Ordinal);   // 规则/方式 → 探针本身没跑成（Rust 报错等）
        public List<string> ProbeFailDetails = [];
        // ---- 战斗结束那一步的终局比较（LockstepTerminal.cs） ----
        public long TerminalCompared;
        public long TerminalSubstSteps;
        public int TerminalReproSaved;
        public Dictionary<string, int> TerminalClassSteps = new(StringComparer.Ordinal);
        public Dictionary<string, int> TerminalNotCompared = new(StringComparer.Ordinal);
        public Dictionary<string, int> TerminalSubstClasses = new(StringComparer.Ordinal); // 终局判据（实质层，扣除正在打出的牌）有差异时的类组合
    }

    internal sealed record DivergenceEvent(int Fight, string Tag, int Step, int Turn, int StepsSinceAnchor, string AnchorReason,
        string Kind, string Entity, List<string> Classes);

    internal sealed class FightResult
    {
        public int Fight { get; init; }
        public string Tag { get; init; } = "";
        public int Steps { get; set; }
        public int ComparedSteps { get; set; }
        public int? FirstDivergenceStep { get; set; }
        public int? FirstDivergenceTurn { get; set; }
        public string? FirstDivergenceKind { get; set; }
        public List<string> FirstDivergenceClasses { get; set; } = [];
        public int Divergences { get; set; }
        public int Reanchors { get; set; }
        public bool OutcomeMatched { get; set; } = true;
        public string? LiveOutcome { get; set; }
    }

    private static void Inc(Dictionary<string, int> d, string k, int by = 1)
        => d[k] = d.TryGetValue(k, out int v) ? v + by : by;

    private static readonly JsonSerializerOptions Pretty = new() { WriteIndented = true };

    public static int Run(string[] args)
    {
        Options o = new();
        for (int i = 0; i < args.Length; i++)
        {
            string key = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{key} 缺少参数");
            switch (key)
            {
                case "--fights": o.Fights = Math.Clamp(int.Parse(Next()), 1, 5000); break;
                case "--fight-start": o.FightStart = Math.Max(0, int.Parse(Next())); break;
                case "--fight-count": o.FightCount = Math.Max(1, int.Parse(Next())); break;
                case "--targeted": o.TargetedFile = Path.GetFullPath(Next()); break;
                case "--coverage-out": o.CoverageOut = Path.GetFullPath(Next()); break;
                case "--guide-prior": o.GuidePrior = Path.GetFullPath(Next()); break;
                case "--guide-upgrade": o.GuideUpgrade = true; break;
                case "--seed": o.Seed = int.Parse(Next()); break;
                case "--phase": o.Phase = Next().ToLowerInvariant(); break;
                case "--max-turns": o.MaxTurns = Math.Max(1, int.Parse(Next())); break;
                case "--out": o.OutDir = Path.GetFullPath(Next()); break;
                case "--sts2": o.Sts2 = Path.GetFullPath(Next()); break;
                case "--ignore-file": o.IgnoreFile = Path.GetFullPath(Next()); break;
                case "--mode": o.Mode = Next(); break;
                case "--export-roots": o.ExportRootsDir = Path.GetFullPath(Next()); break;
                case "--max-repro-per-class": o.MaxReproPerClass = Math.Max(0, int.Parse(Next())); break;
                case "--anchor": o.Anchor = Next().ToLowerInvariant(); break;
                case "--chain": o.Chain = Next().ToLowerInvariant(); break;
                case "--step-cmd": o.StepCmd = Next(); break;
                case "--save-states": o.SaveStatesDir = Path.GetFullPath(Next()); break;
                case "--no-normalize": o.Normalize = false; break;
                case "--no-terminal": o.Terminal = false; break;
                case "--scenario-set": o.ScenarioSet = Next().ToLowerInvariant(); break;
                case "--probe-norm": o.ProbeNorm = Math.Max(0, int.Parse(Next())); break;
                case "--no-diff-log": o.DiffLog = false; break;
                case "--repro-book": o.ReproBook = true; break;
                default: throw new ArgumentException($"--lockstep 未知选项：{key}");
            }
        }
        if (o.Mode is not ("capture" or "diff"))
            throw new ArgumentException("--mode 只支持 capture|diff");
        if (o.Anchor is not ("step" or "turn" or "fight"))
            throw new ArgumentException("--anchor 只支持 step|turn|fight");
        if (o.Chain is not ("replay" or "reimport"))
            throw new ArgumentException("--chain 只支持 replay|reimport");
        if (o.StepCmd is not ("step" or "step-host"))
            throw new ArgumentException("--step-cmd 只支持 step|step-host");
        if (o.Mode == "capture" && o.Anchor != "step")
            throw new ArgumentException("--mode capture 只能配 --anchor step");
        if (o.Sts2.Length == 0)
            throw new ArgumentException("必须用 --sts2 指定 sts2 可执行文件");
        if (!File.Exists(o.Sts2))
            throw new FileNotFoundException($"找不到 sts2：{o.Sts2}");
        if (o.IgnoreFile != null && !File.Exists(o.IgnoreFile))
            throw new FileNotFoundException($"找不到忽略名单：{o.IgnoreFile}");

        Directory.CreateDirectory(o.OutDir);
        string work = Path.Combine(o.OutDir, "work");
        Directory.CreateDirectory(work);
        if (o.ExportRootsDir != null)
            Directory.CreateDirectory(o.ExportRootsDir);

        Stopwatch sw = Stopwatch.StartNew();
        Console.WriteLine($"=== --lockstep (mode={o.Mode}, anchor={o.Anchor}, chain={o.Chain}, stepCmd={o.StepCmd}, fights={o.Fights}, seed={o.Seed}, phase={o.Phase}, maxTurns={o.MaxTurns}) ===");
        Console.WriteLine($"sts2={o.Sts2} ignore={o.IgnoreFile ?? "(无)"} out={o.OutDir}");

        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";

        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        HarmonyLib.Harmony? terminalPatch = o.Terminal ? PatchTerminal() : null;

        List<FuzzScenarioSpec> all = o.ScenarioSet switch
        {
            "paels-eye" => PaelsEyeScenarios.Build(o.Seed, o.MaxTurns),
            "relic-fields" => RelicFieldScenarios.Build(o.Seed, o.MaxTurns),
            null => o.TargetedFile != null
                ? TargetedScenarios.Build(o.TargetedFile, o.Seed, o.MaxTurns)
                : FuzzScenarioGenerator.Generate(o.Fights, o.Seed, o.Phase, o.MaxTurns),
            _ => throw new ArgumentException($"--scenario-set 只支持 paels-eye|relic-fields：{o.ScenarioSet}"),
        };
        int start = Math.Min(o.FightStart, all.Count);
        int count = o.FightCount < 0 ? all.Count - start : Math.Min(o.FightCount, all.Count - start);
        List<FuzzScenarioSpec> scenarios = all.GetRange(start, count);
        Console.WriteLine($"scenarios: generated={all.Count} running=[{start},{start + count})");
        Coverage coverage = new() { UpgradeAware = o.GuideUpgrade };
        if (o.GuidePrior != null)
            coverage.LoadPrior(o.GuidePrior);
        LockstepCoverage cov = new();
        cov.Attach();
        Stats stats = new();
        HotExecScratch scratch = new();
        HotAction[] legalBuf = new HotAction[128];
        HotChoiceSelection[] choiceOptBuf = new HotChoiceSelection[64];

        using StreamWriter stepLog = new(Path.Combine(o.OutDir, "steps.jsonl"), append: false, new UTF8Encoding(false));
        using StreamWriter? diffLog = o.DiffLog && o.Mode == "diff" ? new(Path.Combine(o.OutDir, "diffs.jsonl"), append: false, new UTF8Encoding(false)) : null;
        DiffLog = diffLog;
        try
        {
            for (int f = 0; f < scenarios.Count; f++)
            {
                stats.FightsRun++;
                RunFight(o, loop, scenarios[f], start + f, coverage, cov, stats, scratch, legalBuf, choiceOptBuf, work, stepLog);
                Console.WriteLine(
                    $"[lockstep] {f + 1}/{scenarios.Count} {scenarios[f].Tag} | steps={stats.TotalSteps} compared={stats.Compared} " +
                    $"outcomeOnly={stats.OutcomeOnlyCompared} withDiff={stats.StepsWithDiff} subst={stats.StepsSubstDiff} div={stats.Divergences.Count} skipped={stats.Skipped.Values.Sum()} | {sw.Elapsed.TotalSeconds:F1}s");
            }
        }
        finally
        {
            RealCombatDriver.CleanupActiveRun();
            cov.Detach();
            terminalPatch?.UnpatchAll(TerminalHarmonyId);
        }

        cov.Write(o.CoverageOut ?? Path.Combine(o.OutDir, "coverage.json"), new JsonObject
        {
            ["seed"] = o.Seed, ["phase"] = o.ScenarioSet ?? (o.TargetedFile != null ? "targeted" : o.Phase), ["fightsGenerated"] = all.Count,
            ["fightStart"] = start, ["fightCount"] = count, ["anchor"] = o.Anchor, ["maxTurns"] = o.MaxTurns,
            ["targeted"] = o.TargetedFile != null ? Path.GetFileName(o.TargetedFile) : null,
            ["guidePrior"] = o.GuidePrior != null, ["guideUpgrade"] = o.GuideUpgrade,
            ["totalSteps"] = stats.TotalSteps, ["memoryMbAtEnd"] = Environment.WorkingSet / (1024 * 1024),
        });
        WriteSummary(o, stats, sw.Elapsed);
        return 0;
    }

    // ---------------- 单场 ----------------

    private sealed record StepEnv(string SkPath, JsonObject Sk, int InitialMonsterCount);

    /// <summary>宿主静态上下文：sts2 step-host 的 actIndex/mapCol/mapRow。</summary>
    private sealed record HostCtx(int ActIndex, int MapCol, int MapRow);

    /// <summary>
    /// 连走链：最近一次对齐时的真游戏状态、对齐后已走过的动作（Rust 柄号，含已解析的 choices）、Rust 当前状态 R_k。
    /// replay：每步以 AnchorState + Prefix + 本步动作 一次请求，Rust 在内存里连续推进；
    /// reimport：每步以 RustCur（Rust 上一步导出的状态）+ 本步动作 请求。
    /// </summary>
    private sealed class Chain
    {
        public required JsonObject AnchorState;
        public required JsonObject RustCur;
        public List<JsonObject> Prefix = [];
        public int AnchorStep;
        public string AnchorReason = "";
        public bool NeedReanchor;
        public int LastTurn;
    }

    private static void RunFight(
        Options o,
        MainLoopContext loop,
        FuzzScenarioSpec spec,
        int fightIdx,
        Coverage coverage,
        LockstepCoverage cov,
        Stats stats,
        HotExecScratch scratch,
        HotAction[] legalBuf,
        HotChoiceSelection[] choiceOptBuf,
        string work,
        StreamWriter stepLog)
    {
        string fightTag = $"f{fightIdx:D2}";
        int fightSteps = 0;
        cov.BeginFight(fightIdx, spec.Tag, spec.Phase, o.Seed);
        try
        {
            CombatState combat = RealCombatDriver.StartCombat(loop, spec.Setup);
            coverage.ObserveCombat(combat);
            cov.ObservePresence(combat);
            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
            {
                Inc(stats.EarlyEndReasons, "开局即结束");
                return;
            }

            // 与 SolverController 一致：遭遇怪物数在开战时冻结一次，之后每步沿用。
            InCombatRustHostMetadata meta0 = InCombatLiveStateCapturer.CaptureHostMetadata(combat);
            int initialMonsterCount = meta0.InitialEncounterMonsterCount;
            // act_index/map_col/map_row 进不了 step（LiveStateJson 没有这三个字段，导入时固定为 0），只记录下来。
            stats.FightMeta.Add($"{fightTag} {spec.Tag} actIndex={meta0.ActIndex} mapCol={meta0.MapCol} mapRow={meta0.MapRow} " +
                $"char={meta0.CharacterId} asc={meta0.Ascension} mode={meta0.GameMode} dominion={meta0.DominionId ?? "-"} " +
                $"runModels=[{string.Join(",", meta0.RunModelIds)}] weak={meta0.EncounterIsWeak} monsters={meta0.InitialEncounterMonsterCount} floor={meta0.TotalFloor}");
            HostCtx hctx = new(meta0.ActIndex, meta0.MapCol, meta0.MapRow);
            CurrentHctx = hctx;
            FightResult fr = new() { Fight = fightIdx, Tag = spec.Tag };
            stats.Fights.Add(fr);
            Chain? chain = null;

            HotRootBundle bundle = HotRootBuilder.BuildFromLive(combat);
            CombatHotState hot = bundle.RootState;
            HotColdSidecar? hotCold = bundle.RootCold;
            HotRules rules = bundle.Rules;

            Random rng = new(spec.ActionRngSeed);
            int maxSteps = Math.Max(20, spec.MaxTurns * 20);
            int actionsThisTurn = 0;
            int lastTurnNumber = hot.PlayerTurnNumber;

            for (int step = 0; step < maxSteps; step++)
            {
                if (hot.TerminalOutcome != HotCombatOutcome.Ongoing)
                    break;
                if (hot.PlayerTurnNumber > spec.MaxTurns)
                    break;
                if (hot.PlayerTurnNumber != lastTurnNumber)
                {
                    lastTurnNumber = hot.PlayerTurnNumber;
                    actionsThisTurn = 0;
                }

                HotParallelExpander.AssignDeterministicCardUids(ref hot);
                int legalCount = HotCombatEngine.EnumerateLegalActions(in hot, hotCold, rules, legalBuf, includePotions: true);
                if (legalCount == 0)
                    break;

                HotAction chosen = PickCoverageGuidedAction(in hot, rules, legalBuf.AsSpan(0, legalCount), actionsThisTurn, coverage, rng);
                ResolveRandomChoices(in hot, hotCold, rules, scratch, ref chosen, choiceOptBuf, coverage, rng,
                    out CombatHotState nextHot, out HotColdSidecar? nextCold,
                    out RecordedFuzzChoice[] chosenSpecs, out bool[] autoSkippable);
                string entityId = DescribeActionEntity(in hot, rules, chosen);

                Player player = LocalContext.GetMe(combat)!;
                RealCombatAction liveAction = BindToLiveAction(combat, player, in hot, rules, chosen, entityId);
                stats.TotalSteps++;
                Inc(stats.StepsByKind, chosen.Kind.ToString());
                string stepTag = $"{fightTag}-s{step:D3}";

                // ---- 旁路 1：抓 S_k，喂 Rust ----
                StepRecord rec = new(fightIdx, spec.Tag, step, hot.PlayerTurnNumber, chosen.Kind.ToString(), entityId, chosenSpecs.Length);
                StepEnv? env = TryCaptureState(o, combat, initialMonsterCount, stats, Path.Combine(work, "sk.json"), rec);
                if (env != null && o.SaveStatesDir != null)
                {
                    Directory.CreateDirectory(o.SaveStatesDir);
                    File.Copy(env.SkPath, Path.Combine(o.SaveStatesDir, $"{stepTag}.json"), overwrite: true);
                }
                if (env != null && step == 0 && o.ExportRootsDir != null)
                {
                    File.Copy(env.SkPath, Path.Combine(o.ExportRootsDir, $"{fightTag}-{Sanitize(spec.Tag)}.json"), overwrite: true);
                    stats.RootsExported++;
                }

                JsonObject? rustResp = null;
                JsonObject? actionJson = null;
                fr.Steps++;
                if (env != null)
                {
                    if (o.Mode == "capture")
                    {
                        RunCaptureModeChecks(o, hctx, env, stats, work, rec);
                    }
                    else
                    {
                        string? anchorWhy = chain == null ? "开战"
                            : chain.NeedReanchor ? "对齐恢复"
                            : o.Anchor == "step" ? "每步"
                            : o.Anchor == "turn" && rec.Turn != chain.LastTurn ? "回合开始"
                            : null;
                        if (anchorWhy != null)
                        {
                            chain = NewChain(env.Sk, step, anchorWhy, stats);
                            if (anchorWhy == "对齐恢复") fr.Reanchors++;
                        }
                        chain!.LastTurn = rec.Turn;
                        rec.Anchor = anchorWhy;
                        rec.StepsSinceAnchor = step - chain.AnchorStep;
                        actionJson = BuildRustAction(env.Sk, chain.RustCur, chosen, liveAction, out string? whyNot, out bool mapFail);
                        if (actionJson == null && mapFail && anchorWhy == null)
                        {
                            // 连走中映射不上：两边牌堆/生物/药水已不一致。记为发散，就地用 S_k 重新对齐后照常走这一步。
                            Inc(stats.MapFailures, whyNot ?? "?");
                            RecordDivergence(stats, fr, rec, chain, "映射", [$"(映射) {whyNot}"]);
                            chain = NewChain(env.Sk, step, "对齐恢复", stats);
                            fr.Reanchors++;
                            chain.LastTurn = rec.Turn;
                            rec.Anchor = "对齐恢复";
                            rec.StepsSinceAnchor = 0;
                            actionJson = BuildRustAction(env.Sk, chain.RustCur, chosen, liveAction, out whyNot, out _);
                        }
                        if (actionJson == null)
                        {
                            rec.Status = "skipped";
                            rec.Reason = whyNot;
                        }
                    }
                }

                // ---- 主线：真游戏执行同一动作 ----
                // 选法仍是 HotKernel 的选牌（LockstepCardSelector），外面包一层只记下真游戏实际选中的牌，供 Rust 侧按身份映射。
                HotCombatOutcome liveOutcome;
                LockstepCoverage.PreStep preStep = LockstepCoverage.Snapshot(combat);
                fightSteps++;
                LockstepCardSelector lockstepSelector = new(chosenSpecs, autoSkippable);
                RecordingCardSelector recordingSelector = new(lockstepSelector, player);
                ArmTerminal(combat, initialMonsterCount);
                cov.BeginAction();
                try
                {
                    using (RunManager.Instance.CardSelectorStack.PushSelector(player, recordingSelector))
                    {
                        liveOutcome = RealCombatDriver.RunRealCombatAction(
                            loop, combat, liveAction, externalErrorProbe: () => lockstepSelector.LastError);
                    }
                }
                finally
                {
                    DisarmTerminal();
                    cov.EndAction();
                }

                // ---- 旁路 1（续）：真游戏走完再调 Rust，选牌按真游戏实际选中的牌映射。Rust 只读 S_k / 连走状态，不受真游戏执行影响。 ----
                if (actionJson != null && chain != null && o.Mode != "capture")
                    rustResp = RunRustWithChoices(o, hctx, chain, actionJson, recordingSelector.Windows, stats, work, rec);

                hot = nextHot;
                hotCold = nextCold;
                actionsThisTurn++;
                if (chosen.Kind == HotActionKind.PlayCard)
                {
                    coverage.ExecutedCards.Add(entityId);
                    coverage.ExecutedCardKeys.Add(Coverage.Key(entityId, liveAction.Card?.CurrentUpgradeLevel ?? 0));
                }
                else if (chosen.Kind == HotActionKind.UsePotion)
                    coverage.ExecutedPotions.Add(entityId);
                coverage.ObserveCombat(combat);
                cov.ObservePresence(combat);
                cov.ObserveStepEdges(combat, preStep, liveOutcome switch
                {
                    HotCombatOutcome.Ongoing => LockstepCoverage.CombatHotOutcomeLike.Ongoing,
                    HotCombatOutcome.Victory => LockstepCoverage.CombatHotOutcomeLike.Victory,
                    HotCombatOutcome.Defeat => LockstepCoverage.CombatHotOutcomeLike.Defeat,
                    _ => LockstepCoverage.CombatHotOutcomeLike.Other,
                });

                // ---- 旁路 2：抓 S_{k+1}，与 R_{k+1} 比 ----
                List<string>? subst = null;
                if (rustResp != null && env != null && actionJson != null)
                    subst = CompareStep(o, combat, player, initialMonsterCount, liveOutcome, env, chain!, actionJson, rustResp, stats, work, rec, stepTag);
                if (o.Mode == "diff" && chain != null)
                {
                    if (rec.Status is "compared" or "outcomeOnly")
                        fr.ComparedSteps++;
                    if (subst == null)
                    {
                        // 没比成（跳过）：Rust 这一步的结果不可信，下一步重新对齐。
                        chain.NeedReanchor = true;
                    }
                    else if (subst.Count > 0)
                    {
                        RecordDivergence(stats, fr, rec, chain, "实质", subst);
                        chain.NeedReanchor = true;
                    }
                    else if (rustResp?["state"] is JsonObject rk1)
                    {
                        chain.Prefix.Add((JsonObject)actionJson!.DeepClone());
                        chain.RustCur = (JsonObject)rk1.DeepClone();
                    }
                }

                rec.LiveOutcome = liveOutcome.ToString();
                fr.LiveOutcome = rec.LiveOutcome;
                if (rec.Classes.Any(static c => c.StartsWith("(结局)", StringComparison.Ordinal)) && liveOutcome != HotCombatOutcome.Ongoing)
                    fr.OutcomeMatched = false;
                if (rec.Status == "pending")
                {
                    rec.Status = "skipped";
                    rec.Reason ??= "未知";
                }
                if (rec.Status == "skipped")
                    Inc(stats.Skipped, rec.Reason ?? "未知");
                cov.Commit(rec.Status is "compared" or "outcomeOnly");
                stepLog.WriteLine(JsonSerializer.Serialize(rec));

                // ---- 主线自检：HotKernel 与真游戏若分叉，后续选动作失去意义，提前结束本场 ----
                if (hot.TerminalOutcome != liveOutcome)
                {
                    stats.FightsEndedEarly++;
                    Inc(stats.EarlyEndReasons, "HotKernel 与真游戏结局不一致");
                    return;
                }
                if (liveOutcome == HotCombatOutcome.Ongoing)
                {
                    string hotStamp = HotContinuationStamp.CaptureFromHot(in hot, hotCold, rules);
                    string liveStamp = HotContinuationStamp.StripModStampSections(ContinuationStamp.CaptureLive(combat).StateText);
                    if (!string.Equals(hotStamp, liveStamp, StringComparison.Ordinal))
                    {
                        stats.FightsEndedEarly++;
                        Inc(stats.EarlyEndReasons, "HotKernel 与真游戏状态戳不一致");
                        return;
                    }
                }
            }
        }
        catch (Exception ex)
        {
            Exception root = ex;
            while (root is System.Reflection.TargetInvocationException or AggregateException && root.InnerException != null)
                root = root.InnerException;
            stats.FightsEndedEarly++;
            Inc(stats.EarlyEndReasons, $"异常 {root.GetType().Name}");
            Console.WriteLine($"[lockstep] {fightTag} 异常结束：{root.GetType().Name}: {root.Message}");
        }
        finally
        {
            cov.EndFight(fightSteps);
            RealCombatDriver.CleanupActiveRun();
        }
    }

    private sealed class StepRecord(int fight, string tag, int step, int turn, string kind, string entity, int choiceSpecs)
    {
        public int Fight { get; } = fight;
        public string Tag { get; } = tag;
        public int Step { get; } = step;
        public int Turn { get; } = turn;
        public string Kind { get; } = kind;
        public string Entity { get; } = entity;
        public int ChoiceSpecs { get; } = choiceSpecs;
        public string Status { get; set; } = "pending"; // compared | outcomeOnly | skipped | capture
        public string? Reason { get; set; }
        public string? RustOutcome { get; set; }
        public string? LiveOutcome { get; set; }
        public int Diffs { get; set; }
        public int Ignored { get; set; }
        public List<string> Classes { get; } = [];
        public string? Anchor { get; set; }
        public int StepsSinceAnchor { get; set; }
        public List<string> SubstClasses { get; } = [];
        public List<string> BookClasses { get; } = [];
        public List<string> OtherClasses { get; } = [];
        public List<string> CostDetails { get; } = [];
        public string? PickNote { get; set; }
        public List<string> CaptureNotes { get; } = [];
        public List<string> NormApplied { get; } = [];
        public bool TerminalCompared { get; set; }
        public List<string> TerminalClasses { get; } = [];
    }

    private static Chain NewChain(JsonObject sk, int step, string why, Stats stats)
    {
        Inc(stats.Anchors, why);
        return new Chain { AnchorState = sk, RustCur = sk, AnchorStep = step, AnchorReason = why };
    }

    private static void RecordDivergence(Stats stats, FightResult fr, StepRecord rec, Chain chain, string kind, List<string> classes)
    {
        stats.Divergences.Add(new DivergenceEvent(rec.Fight, rec.Tag, rec.Step, rec.Turn, rec.Step - chain.AnchorStep, chain.AnchorReason, kind, rec.Entity, classes));
        fr.Divergences++;
        if (fr.FirstDivergenceStep == null)
        {
            fr.FirstDivergenceStep = rec.Step;
            fr.FirstDivergenceTurn = rec.Turn;
            fr.FirstDivergenceKind = kind;
            fr.FirstDivergenceClasses = classes;
        }
    }

    // ---------------- 抓取 ----------------

    private static StepEnv? TryCaptureState(Options o, CombatState combat, int initialMonsterCount, Stats stats, string path, StepRecord rec)
    {
        JsonObject? sk = TryCaptureJson(combat, initialMonsterCount, stats, out string? fail);
        if (sk == null)
        {
            rec.Status = "skipped";
            rec.Reason = $"S_k 抓取失败:{fail}";
            return null;
        }
        if (stats.LastSupplement != null) rec.CaptureNotes.Add($"S_k 补充:{stats.LastSupplement}");
        File.WriteAllText(path, sk.ToJsonString());
        return new StepEnv(path, sk, initialMonsterCount);
    }

    /// <summary>抓一次真游戏状态并并入宿主元数据。失败返回 null 并计数。</summary>
    private static JsonObject? TryCaptureJson(CombatState combat, int initialMonsterCount, Stats stats, out string? fail)
    {
        fail = null;
        stats.LastSupplement = null;
        try
        {
            (RustKernelLiveStateDto dto, _) = InCombatLiveStateCapturer.Capture(combat, new BattleDamageSnapshot(0, 0, 0, Array.Empty<string>()));
            InCombatRustHostMetadata meta = InCombatLiveStateCapturer.CaptureHostMetadata(combat, initialMonsterCount);
            JsonObject obj = JsonSerializer.SerializeToNode(dto, RustKernelAbi.JsonOptions)!.AsObject();
            MergeHostMetadata(obj, meta);
            CaptureSupplement.AugmentRelicFields(combat, obj, stats.RelicFieldsAugmented);
            stats.CaptureOk++;
            return obj;
        }
        catch (InCombatLiveCaptureUnsupportedException ex)
        {
            string upstreamFail = $"{ex.FailureCode}@{ex.FieldPath ?? "-"}";
            Inc(stats.UpstreamCaptureUnsupported, upstreamFail);
            // 补充抓取（CaptureSupplement.cs）：只补已核实的两类，补不了照原样记为抓取失败。
            CaptureSupplement.Result? sup = CaptureSupplement.TryCapture(combat, out string? why);
            if (sup != null)
            {
                MergeHostMetadata(sup.State, InCombatLiveStateCapturer.CaptureHostMetadata(combat, initialMonsterCount));
                CaptureSupplement.AugmentRelicFields(combat, sup.State, stats.RelicFieldsAugmented);
                stats.CaptureOk++;
                stats.CaptureSupplemented++;
                foreach (string a in sup.Applied) Inc(stats.CaptureSupplementApplied, a);
                stats.LastSupplement = string.Join(";", sup.Applied);
                return sup.State;
            }
            stats.CaptureFail++;
            fail = $"{upstreamFail}（补充:{why}）";
            Inc(stats.CaptureFailByType, $"InCombatLiveCaptureUnsupportedException:{fail} | {Trim(ex.Message, 120)}");
            return null;
        }
        catch (Exception ex)
        {
            stats.CaptureFail++;
            fail = ex.GetType().Name;
            Inc(stats.CaptureFailByType, $"{ex.GetType().Name}: {Trim(ex.Message, 120)}");
            return null;
        }
    }

    /// <summary>
    /// 照 sts2-ffi/src/host_wire.rs 的 solve_in_combat_host_v1_json（1580-1599 行）把宿主元数据抄进 liveState；
    /// run model 过滤掉 MULTIPLAYER_SCALING。act_index/map_col/map_row 没有对应的 LiveStateJson 字段，step 入口传不进去。
    /// </summary>
    internal static void MergeHostMetadata(JsonObject obj, InCombatRustHostMetadata meta)
    {
        obj["characterId"] = meta.CharacterId;
        obj["ascension"] = meta.Ascension;
        obj["gameMode"] = meta.GameMode;
        obj["dominionId"] = meta.DominionId;
        JsonArray runModels = [];
        foreach (string id in meta.RunModelIds)
        {
            string entry = id.StartsWith("RUN.", StringComparison.Ordinal) ? id[4..]
                : id.StartsWith("RUN_MODEL.", StringComparison.Ordinal) ? id[10..] : id;
            if (entry is "MULTIPLAYER_SCALING_MODEL" or "MULTIPLAYER_SCALING")
                continue;
            runModels.Add(id);
        }
        obj["runModelIds"] = runModels;
        obj["encounterIsWeak"] = meta.EncounterIsWeak;
        obj["initialEncounterMonsterCount"] = meta.InitialEncounterMonsterCount;
        obj["totalFloor"] = meta.TotalFloor;
        obj["hasMurderousModifier"] = meta.HasMurderousModifier;
    }

    // ---------------- M1：只抓取 + 导入 + 往返 ----------------

    private static void RunCaptureModeChecks(Options o, HostCtx hctx, StepEnv env, Stats stats, string work, StepRecord rec)
    {
        JsonObject req = new() { ["state"] = env.Sk.DeepClone(), ["actions"] = new JsonArray() };
        JsonObject? resp = CallStep(o, hctx, req, Path.Combine(work, "req.json"), Path.Combine(work, "resp.json"), stats);
        string outcome = resp?["outcome"]?.GetValue<string>() ?? "NoResponse";
        rec.RustOutcome = outcome;
        rec.Status = "capture";
        if (outcome != "Ok")
        {
            stats.ImportFail++;
            string code = resp?["errorCode"]?.GetValue<string>() ?? "NoResponse";
            string msg = resp?["error"]?.GetValue<string>() ?? "";
            Inc(stats.ImportFailByCode, $"{code}: {Trim(msg, 140)}");
            rec.Reason = $"{code}: {Trim(msg, 140)}";
            return;
        }
        stats.ImportOk++;
        // 往返：S_k 导入后不做动作直接导出，与 S_k 本身比，摸清天生不可往返的字段。
        DiffResult? d = RunDiff(o, Path.Combine(work, "resp.json"), env.SkPath, stats);
        if (d == null)
            return;
        stats.RoundTripCompared++;
        if (d.Diffs.Count > 0)
            stats.RoundTripWithDiff++;
        foreach (string cls in d.Diffs.Select(static x => ClassOf(x.PlainPath)).Distinct())
            Inc(stats.RoundTripClasses, cls);
        rec.Diffs = d.Diffs.Count;
        rec.Ignored = d.Ignored;
    }

    // ---------------- M2：动作映射 ----------------

    /// <summary>
    /// 本步动作 → OracleActionJson，柄号取自 Rust 当前状态 <paramref name="rc"/>（锚定步里 rc 就是 S_k）。
    /// 按规范身份映射：牌 = 手牌位置 + 牌 ID + 升级（真游戏执行用的下标，在 S_k 与 rc 的 handHandles 同位置取）；
    /// 目标 = combatId；药水 = 槽位 + 药水 ID。S_k 自身与真游戏不符时 mapFail=false（抓取问题，跳过）；
    /// S_k 与 rc 不符时 mapFail=true（连走已发散）。
    /// </summary>
    private static JsonObject? BuildRustAction(JsonObject sk, JsonObject rc, HotAction chosen, RealCombatAction live, out string? whyNot, out bool mapFail)
    {
        whyNot = null;
        mapFail = false;
        int? targetHandle = null;
        if (live.Target is { } target)
        {
            if (target.CombatId is not uint cid)
            {
                whyNot = "目标无 CombatId";
                return null;
            }
            targetHandle = FindCreatureHandle(rc, cid);
            if (targetHandle == null)
            {
                mapFail = FindCreatureHandle(sk, cid) != null;
                whyNot = mapFail ? "Rust 状态中找不到目标生物" : "S_k 中找不到目标生物";
                return null;
            }
        }

        switch (live.Kind)
        {
            case RealCombatActionKind.EndTurn:
                return new JsonObject { ["kind"] = "EndTurn" };
            case RealCombatActionKind.UsePotion:
            {
                int slot = chosen.SlotOrHandIdx;
                string? skP = PotionAt(sk, slot), rcP = PotionAt(rc, slot);
                if (skP != rcP)
                {
                    mapFail = true;
                    whyNot = "药水槽不一致";
                    return null;
                }
                JsonObject a = new() { ["kind"] = "UsePotion", ["potionSlot"] = slot };
                if (targetHandle != null) a["targetHandle"] = targetHandle;
                return a;
            }
            case RealCombatActionKind.PlayCard:
            {
                int idx = chosen.SlotOrHandIdx;
                (string Id, int Upg)? skCard = HandCardAt(sk, idx);
                if (skCard == null)
                {
                    whyNot = "S_k 手牌数不足";
                    return null;
                }
                if (skCard.Value.Id != live.Card!.Id.ToString())
                {
                    whyNot = "S_k 手牌与真游戏手牌不一致";
                    return null;
                }
                (string Id, int Upg)? rcCard = HandCardAt(rc, idx);
                if (rcCard == null || rcCard.Value != skCard.Value)
                {
                    mapFail = true;
                    whyNot = rcCard == null ? "Rust 手牌数不足" : "Rust 手牌同位置的牌不同";
                    return null;
                }
                // 同 ID 同升级的副本可能附魔、苦痛、关键词不同（这些是未分层字段，不触发重新对齐）：同位置身份也要相同，
                // 否则会打出另一张副本（例如被 Ringing 锁住的那张）。不相同按连走已发散处理，不改用别的位置。
                if (JsonPlayIdentity(sk, idx) != JsonPlayIdentity(rc, idx))
                {
                    mapFail = true;
                    whyNot = "Rust 手牌同位置的牌身份不同（附魔/苦痛/关键词等）";
                    return null;
                }
                int h = rc["player"]!["handHandles"]!.AsArray()[idx]!.GetValue<int>();
                JsonObject a = new() { ["kind"] = "PlayCard", ["cardHandle"] = h };
                if (targetHandle != null) a["targetHandle"] = targetHandle;
                return a;
            }
        }
        whyNot = "未知动作类型";
        return null;
    }

    private static int? FindCreatureHandle(JsonObject st, uint cid)
    {
        foreach (JsonNode? c in st["creatures"]!.AsArray())
        {
            if (c?["combatId"] is JsonNode n && n.GetValue<uint>() == cid)
                return c["handle"]!.GetValue<int>();
        }
        return null;
    }

    private static string? PotionAt(JsonObject st, int slot)
    {
        JsonArray? slots = st["player"]?["potionSlots"]?.AsArray();
        return slots != null && slot < slots.Count ? slots[slot]?.ToJsonString() : null;
    }

    private static (string Id, int Upg)? HandCardAt(JsonObject st, int idx)
    {
        JsonArray hand = st["player"]!["handHandles"]!.AsArray();
        if (idx >= hand.Count)
            return null;
        int h = hand[idx]!.GetValue<int>();
        JsonNode? c = st["cards"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == h);
        if (c == null)
            return null;
        return (c["cardId"]!.GetValue<string>(), c["upgradeLevel"]!.GetValue<int>());
    }

    /// <summary>
    /// 调 Rust step（在真游戏执行完本步之后）。没有选牌的步直接一次调用。真游戏记下了选牌窗口（<paramref name="live"/>）的步：逐窗口试——
    /// 每次 Rust 回 NeedsChoice，就把真游戏下一个窗口实际选中的牌按身份键（见 PickMapping.cs）在 Rust 候选里找下标，
    /// 并入 choices 重跑整步。找不到记为跳过「选牌映射失败」；Rust 多问的窗口记为跳过「真游戏没有对应的选择窗口」。
    /// </summary>
    private static JsonObject? RunRustWithChoices(Options o, HostCtx hctx, Chain chain, JsonObject action, List<LiveChoiceWindow> live, Stats stats, string work, StepRecord rec)
    {
        bool replay = o.Chain == "replay";
        JsonObject baseState = replay ? chain.AnchorState : chain.RustCur;
        List<List<int>> windows = [];
        int cursor = 0;
        for (int attempt = 0; attempt < 12; attempt++)
        {
            JsonObject a = (JsonObject)action.DeepClone();
            if (windows.Count > 0)
            {
                JsonArray ch = [];
                foreach (List<int> w in windows)
                    ch.Add(new JsonArray(w.Select(static i => (JsonNode?)JsonValue.Create(i)).ToArray()));
                a["choices"] = ch;
            }
            JsonArray acts = [];
            if (replay)
                foreach (JsonObject p in chain.Prefix) acts.Add(p.DeepClone());
            acts.Add(a);
            JsonObject req = new() { ["state"] = baseState.DeepClone(), ["actions"] = acts };
            JsonObject? resp = CallStep(o, hctx, req, Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
            string outcome = resp?["outcome"]?.GetValue<string>() ?? "NoResponse";
            rec.RustOutcome = outcome;
            if (outcome is "Error" or "Unsupported" or "NoResponse")
            {
                string code = resp?["errorCode"]?.GetValue<string>() ?? "NoResponse";
                string msg = resp?["error"]?.GetValue<string>() ?? "";
                // 真游戏对自用药水调 EnqueueManualUse(null)，由游戏自己落到使用者身上；Rust 要求显式给玩家柄。
                // 这里把目标补成 S_k 里的玩家柄再试一次（只在这条报错时，计数 potionSelfTargetFilled）。
                if (msg.Contains("requires a player target", StringComparison.Ordinal)
                    && action["kind"]?.GetValue<string>() == "UsePotion" && action["targetHandle"] is null)
                {
                    JsonNode? pl = chain.RustCur["creatures"]!.AsArray().FirstOrDefault(c => c?["isPlayer"]?.GetValue<bool>() == true);
                    if (pl != null)
                    {
                        action["targetHandle"] = pl["handle"]!.GetValue<int>();
                        stats.PotionSelfTargetFilled++;
                        attempt--;
                        continue;
                    }
                }
                if (code is "SnapshotImport" or "Unsupported" or "InvalidRequestJson" && attempt == 0)
                {
                    stats.ImportFail++;
                    Inc(stats.ImportFailByCode, $"{code}: {Trim(msg, 140)}");
                }
                rec.Status = "skipped";
                rec.Reason = $"Rust {outcome} {code}: {Trim(msg, 100)}";
                return null;
            }
            if (attempt == 0)
                stats.ImportOk++;
            if (outcome != "NeedsChoice")
            {
                // 真游戏还有没被 Rust 用掉的非强制窗口：Rust 少问了选择（或窗口合并方式不同），比较照常做，只记数。
                int unused = live.Skip(cursor).Count(static w => w.OptionCount > w.Min);
                if (unused > 0)
                {
                    Inc(stats.PickNotes, "真游戏有窗口 Rust 未问（比较照常）");
                    rec.PickNote = $"真游戏另有 {unused} 个非强制选择窗口 Rust 未问";
                }
                if (windows.Count > 0)
                {
                    stats.ChoiceStepsMapped++;
                    action["choices"] = a["choices"]!.DeepClone(); // 让复现包里的 action.json 带上实际用的 choices
                }
                return resp;
            }

            // NeedsChoice：按真游戏实际选中的牌（身份键 + 牌堆 + 同键名次）映射下一窗口
            JsonObject pc = resp!["pendingChoice"]!.AsObject();
            JsonArray cands = pc["candidates"]!.AsArray();
            int min = pc["minCount"]!.GetValue<int>();
            int max = pc["maxCount"]!.GetValue<int>();
            bool canSkip = pc["canSkip"]?.GetValue<bool>() ?? false;
            string src = $"{pc["sourceId"]?.GetValue<string>() ?? "?"}@{pc["sourcePile"]?.GetValue<string>() ?? "?"}";
            Dictionary<int, RustCardIdentity> ids = IndexRustCards(resp["state"]!.AsObject(), resp["derived"]?["costs"] as JsonObject);
            bool rustForced = cands.Count <= min; // 原版此时自动全选、不调选择器
            List<int>? sel = null;
            string? why = null;
            while (sel == null && cursor < live.Count)
            {
                LiveChoiceWindow w = live[cursor];
                sel = MapLiveWindow(w, cands, ids, out why);
                if (sel != null && (sel.Count < min || sel.Count > max))
                {
                    why = $"真游戏选了 {sel.Count} 张，Rust 窗口要求 {min}–{max} 张";
                    sel = null;
                }
                if (sel != null)
                {
                    cursor++;
                    break;
                }
                // 真游戏的强制窗口（候选 ≤ 最少选数，只因要求手动确认才调了选择器）Rust 可能直接自动处理了：跳过它再试下一个。
                if (w.OptionCount <= w.Min && !rustForced)
                {
                    Inc(stats.PickNotes, "真游戏强制窗口 Rust 未问，已跳过");
                    cursor++;
                    continue;
                }
                break;
            }
            if (sel == null && rustForced)
            {
                // Rust 这一窗口是强制的（候选数 ≤ 最少选数）：真游戏同一处自动全选、没有记录，照原版全选，不消耗真游戏窗口。
                sel = Enumerable.Range(0, Math.Min(cands.Count, max)).ToList();
                Inc(stats.PickNotes, "Rust 强制窗口按原版自动全选");
            }
            if (sel == null)
            {
                rec.Status = "skipped";
                if (cursor >= live.Count)
                {
                    // 真游戏这一步再没有选择窗口，Rust 却还在问（且不是强制窗口）。
                    rec.Reason = $"选牌未支持:真游戏没有对应的选择窗口 {src}";
                    Inc(stats.PickExtraRustWindows, $"{src} min={min} max={max} canSkip={canSkip} cands={cands.Count} 真游戏窗口={live.Count}");
                }
                else
                {
                    rec.Reason = $"选牌映射失败:{MissCategory(why ?? "")}";
                    Inc(stats.PickMapFailures, $"{MissCategory(why ?? "")} {src}");
                    if (stats.PickMapFailureDetails.Count < 200)
                        stats.PickMapFailureDetails.Add($"f{rec.Fight:D2} s{rec.Step} {rec.Entity} 窗口{windows.Count} {src}: {why}");
                }
                SavePickRepro(o, stats, rec, work, live, windows, why);
                return null;
            }
            windows.Add(sel);
        }
        rec.Status = "skipped";
        rec.Reason = "选牌未支持:窗口过多";
        return null;
    }

    // ---------------- M2：比较 ----------------

    /// <summary>
    /// 比较 R_{k+1} 与 S_{k+1}，按层统计。返回实质层差异类（未比成返回 null）。
    /// </summary>
    private static List<string>? CompareStep(
        Options o,
        CombatState combat,
        Player player,
        int initialMonsterCount,
        HotCombatOutcome liveOutcome,
        StepEnv env,
        Chain chain,
        JsonObject action,
        JsonObject rustResp,
        Stats stats,
        string work,
        StepRecord rec,
        string stepTag)
    {
        string rOutcome = rustResp["outcome"]!.GetValue<string>();
        bool? won = rustResp["won"] is JsonNode w ? w.GetValue<bool>() : null;
        string rPath = Path.Combine(work, "rk1.json");

        if (liveOutcome != HotCombatOutcome.Ongoing)
        {
            // 战斗已在本步结束：真游戏已清场，不再抓状态，只比结局。
            rec.Status = "outcomeOnly";
            stats.OutcomeOnlyCompared++;
            bool liveWon = liveOutcome == HotCombatOutcome.Victory;
            if (rOutcome != "CombatEnded" || won != liveWon)
            {
                string cls = $"(结局) live={liveOutcome} rust={rOutcome}/{won?.ToString() ?? "-"}";
                stats.StepsWithDiff++;
                stats.StepsSubstDiff++;
                Inc(stats.DiffClasses, cls);
                Inc(stats.DiffClassSteps, cls);
                Inc(stats.SubstClassSteps, cls);
                rec.Classes.Add(cls);
                rec.SubstClasses.Add(cls);
                rec.Diffs = 1;
                SaveRepro(o, stats, "subst/" + cls, stepTag, env, chain, action, rPath, null, null, rec);
                return [cls];
            }
            if (liveWon && o.Mode == "diff")
                CompareTerminal(o, rustResp, rPath, work, rec, stats);
            else
                Inc(stats.TerminalNotCompared, $"结局 {liveOutcome}（只在胜利时有终局抓取）");
            return [];
        }

        JsonObject? sk1 = TryCaptureJson(combat, initialMonsterCount, stats, out string? fail);
        if (sk1 == null)
        {
            rec.Status = "skipped";
            rec.Reason = $"S_k+1 抓取失败:{fail}";
            return null;
        }
        if (stats.LastSupplement != null) rec.CaptureNotes.Add($"S_k+1 补充:{stats.LastSupplement}");
        string sk1Path = Path.Combine(work, "sk1.json");
        File.WriteAllText(sk1Path, sk1.ToJsonString());

        rec.Status = "compared";
        stats.Compared++;
        List<string> classes = [];
        int diffCount = 0;
        if (rOutcome != "Ok")
        {
            string cls = $"(结局) live=Ongoing rust={rOutcome}/{won?.ToString() ?? "-"}";
            classes.Add(cls);
            Inc(stats.DiffClasses, cls);
            diffCount++;
        }
        // 归一化与针对性忽略（CompareNormalizer.cs）：只改比较用的副本。
        string rCmp = rPath, lCmp = sk1Path;
        if (o.Normalize && rustResp["state"] is JsonObject)
        {
            JsonObject rn = (JsonObject)rustResp.DeepClone();
            JsonObject ln = (JsonObject)sk1.DeepClone();
            Dictionary<string, int> applied = CompareNormalizer.Apply((JsonObject)rn["state"]!, ln);
            foreach ((string rule, int n) in applied)
            {
                Inc(stats.NormApplied, rule, n);
                Inc(stats.NormSteps, rule);
                rec.NormApplied.Add($"{rule}x{n}");
            }
            rCmp = Path.Combine(work, "rk1n.json");
            lCmp = Path.Combine(work, "sk1n.json");
            File.WriteAllText(rCmp, rn.ToJsonString());
            File.WriteAllText(lCmp, ln.ToJsonString());
        }
        DiffResult? d = RunDiff(o, rCmp, lCmp, stats);
        if (d == null)
        {
            rec.Status = "skipped";
            rec.Reason = "diff-state 调用失败";
            stats.Compared--;
            return null;
        }
        rec.Ignored = d.Ignored;
        if (d.Diffs.Count > 0 && DiffLog != null)
            WriteDiffLog(rec, d.RawJson);
        if (o.ProbeNorm > 0 && o.Normalize)
            ProbeNormRules(o, chain, rustResp, sk1, work, rec, stats);
        diffCount += d.Diffs.Count;
        foreach (DiffItem x in d.Diffs)
        {
            string cls = ClassOf(x.PlainPath);
            Inc(stats.DiffClasses, cls);
            if (!classes.Contains(cls))
                classes.Add(cls);
        }

        // 实际费用：Rust 侧取 step-host 的 derived.costs，真游戏侧现算 GetWithModifiers(All) / GetStarCostWithModifiers()。
        // 只比两边同位置牌 ID 相同的牌（牌不同已由牌堆差异报出）。
        if (rustResp["derived"]?["costs"] is JsonObject rcosts)
        {
            stats.CostCompared++;
            List<string> costCls = CompareCosts(player, rcosts, rustResp["state"] as JsonObject, rec.CostDetails);
            if (costCls.Count > 0)
                stats.CostStepsWithDiff++;
            foreach (string cls in costCls)
            {
                Inc(stats.DiffClasses, cls);
                diffCount++;
                if (!classes.Contains(cls))
                    classes.Add(cls);
            }
        }

        foreach (string cls in classes)
        {
            Inc(stats.DiffClassSteps, cls);
            rec.Classes.Add(cls);
            switch (LayerOf(cls))
            {
                case Layer.Subst: rec.SubstClasses.Add(cls); Inc(stats.SubstClassSteps, cls); break;
                case Layer.Book: rec.BookClasses.Add(cls); Inc(stats.BookClassSteps, cls); break;
                default: rec.OtherClasses.Add(cls); Inc(stats.OtherClassSteps, cls); break;
            }
        }
        rec.Diffs = diffCount;
        if (rec.SubstClasses.Count > 0) stats.StepsSubstDiff++;
        if (rec.BookClasses.Count > 0) stats.StepsBookDiff++;
        if (rec.OtherClasses.Count > 0) stats.StepsOtherDiff++;
        if (diffCount > 0)
        {
            stats.StepsWithDiff++;
            foreach (string cls in classes)
            {
                // 锚定模式沿用旧的复现包目录；连走模式只为实质层与未分层的差异存包（记账层每步都有，存了也没信息量）。
                Layer layer = LayerOf(cls);
                if (o.Anchor == "step")
                    SaveRepro(o, stats, cls, stepTag, env, chain, action, rPath, sk1Path, d.RawJson, rec);
                else if (layer == Layer.Subst)
                    SaveRepro(o, stats, "subst/" + cls, stepTag, env, chain, action, rPath, sk1Path, d.RawJson, rec);
                else if (layer == Layer.Other)
                    SaveRepro(o, stats, "other/" + cls, stepTag, env, chain, action, rPath, sk1Path, d.RawJson, rec);
                else if (o.ReproBook)
                    SaveRepro(o, stats, "book/" + cls, stepTag, env, chain, action, rPath, sk1Path, d.RawJson, rec);
            }
        }
        return rec.SubstClasses.ToList();
    }

    private static readonly (string Name, Func<PlayerCombatState, CardPile> Pile)[] CostPiles =
    [
        ("hand", static p => p.Hand), ("draw", static p => p.DrawPile), ("discard", static p => p.DiscardPile),
        ("exhaust", static p => p.ExhaustPile), ("play", static p => p.PlayPile),
    ];

    private static string LiveCost(CardModel c)
    {
        string e = c.EnergyCost.CostsX ? "EX" : $"E{c.EnergyCost.GetWithModifiers(CostModifiers.All)}";
        return $"{e}/S{c.GetStarCostWithModifiers()}";
    }

    private static List<string> CompareCosts(Player player, JsonObject rcosts, JsonObject? rState, List<string> details)
    {
        List<string> outCls = [];
        PlayerCombatState pcs = player.PlayerCombatState!;
        foreach ((string name, Func<PlayerCombatState, CardPile> pileOf) in CostPiles)
        {
            IReadOnlyList<CardModel> live = pileOf(pcs).Cards;
            JsonArray? rc = rcosts[name] as JsonArray;
            JsonArray? rh = rState?["player"]?[$"{name}Handles"] as JsonArray;
            if (rc == null || rh == null)
                continue;
            int n = Math.Min(live.Count, Math.Min(rc.Count, rh.Count));
            for (int i = 0; i < n; i++)
            {
                int h = rh[i]!.GetValue<int>();
                string? rid = rState!["cards"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == h)?["cardId"]?.GetValue<string>();
                if (rid != live[i].Id.ToString())
                    continue;
                string lc = LiveCost(live[i]);
                if (rc[i]!.GetValue<string>() != lc)
                {
                    details.Add($"{name}[{i}] {rid}+{live[i].CurrentUpgradeLevel} rust={rc[i]!.GetValue<string>()} live={lc}");
                    string cls = $"player.{name}[*].(实际费用)";
                    if (!outCls.Contains(cls))
                        outCls.Add(cls);
                }
            }
        }
        return outCls;
    }

    // ---------------- 分层 ----------------

    internal enum Layer { Subst, Book, Other }

    private static readonly Regex SubstRe = new(
        @"^(\(结局\).*" +
        @"|creatures\.(\*|player)(\.(currentHp|maxHp|block|isDetached))?" +
        @"|creatures\.(\*|player)\.powers(\[\*\](\.(powerId|amount))?)?" +
        @"|creatures\.\*\.monster(\.(nextMoveId|currentStateId|rng(\..*)?))?" +
        @"|player\.(currentHp|maxHp|block|energy|stars|maxEnergy)" +
        @"|player\.potionSlots(\[\*\])?" +
        @"|player\.orbs(\[\*\](\.orbId)?)?|player\.orbCapacity" +
        @"|player\.(hand|draw|discard|exhaust|play|deck)(\[\*\](\.(cardId|upgradeLevel|\(实际费用\)))?)?" +
        @"|(rngStreams|runRngs|playerRngs)(\..*)?|outcome|won)$",
        RegexOptions.Compiled);

    private static readonly Regex BookRe = new(
        @"^(semanticHistory(\..*)?|damageHistory(\[\*\].*)?" +
        @"|player\.counters\.first\w*PlayOrdinalThisTurn" +
        @"|player\.(hand|draw|discard|exhaust|play|deck)\[\*\]\.(temporaryCostOverride\w*|localEnergyModifiers(\[\*\].*)?|temporaryFree\w*|temporaryStarCostOverrideThisTurn" +
        @"|floorAddedToDeck|keywordsAddedFromOutside(\[\*\])?|keywordsRemovedFromOutside(\[\*\])?|cloneOfHandle|deckCardHandle))$",
        RegexOptions.Compiled);

    /// <summary>
    /// 实质层：生命/最大生命/格挡、能量/星、牌堆内容与顺序（牌 ID、升级、实际费用）、能力及层数、怪物下一招与 RNG、
    /// 药水、充能球、随机数各流、结局。记账层：A/B/C 及同类历史/序号/费用表示字段。其余为未分层，单独报。
    /// </summary>
    internal static Layer LayerOf(string cls)
        => SubstRe.IsMatch(cls) ? Layer.Subst : BookRe.IsMatch(cls) ? Layer.Book : Layer.Other;

    private static void SaveRepro(Options o, Stats stats, string cls, string stepTag, StepEnv env, Chain chain, JsonObject action,
        string rPath, string? sk1Path, string? diffJson, StepRecord rec)
    {
        stats.ReproSaved.TryGetValue(cls, out int n);
        if (n >= o.MaxReproPerClass)
            return;
        stats.ReproSaved[cls] = n + 1;
        string dir = Path.Combine(o.OutDir, "repro", string.Join("/", cls.Split('/').Select(Sanitize)), stepTag);
        Directory.CreateDirectory(dir);
        File.Copy(env.SkPath, Path.Combine(dir, "s_k.json"), true);
        File.WriteAllText(Path.Combine(dir, "action.json"), action.ToJsonString(Pretty));
        // 实际发给 Rust 的请求（work/req.json 是最后一次调用，即本步）；连走时它含对齐状态与对齐后的全部动作。
        File.Copy(Path.Combine(Path.GetDirectoryName(rPath)!, "req.json"), Path.Combine(dir, "step-request.json"), true);
        File.WriteAllText(Path.Combine(dir, "r_k.json"), chain.RustCur.ToJsonString());
        File.Copy(rPath, Path.Combine(dir, "r_k1.json"), true);
        if (sk1Path != null)
            File.Copy(sk1Path, Path.Combine(dir, "s_k1.json"), true);
        if (diffJson != null)
            File.WriteAllText(Path.Combine(dir, "diff.json"), diffJson);
        // 归一化后的比较副本（diff.json 就是它们的差异）
        string work = Path.GetDirectoryName(rPath)!;
        if (sk1Path != null && File.Exists(Path.Combine(work, "rk1n.json")))
        {
            File.Copy(Path.Combine(work, "rk1n.json"), Path.Combine(dir, "r_k1.norm.json"), true);
            File.Copy(Path.Combine(work, "sk1n.json"), Path.Combine(dir, "s_k1.norm.json"), true);
        }
        File.WriteAllText(Path.Combine(dir, "meta.json"), JsonSerializer.Serialize(rec, Pretty));
    }

    // ---------------- 子进程 ----------------

    private static JsonObject? CallStep(Options o, HostCtx hctx, JsonObject req, string reqPath, string respPath, Stats stats)
    {
        if (o.StepCmd == "step-host")
        {
            req["actIndex"] = hctx.ActIndex;
            req["mapCol"] = hctx.MapCol;
            req["mapRow"] = hctx.MapRow;
        }
        File.WriteAllText(reqPath, req.ToJsonString());
        (int rc, string stdout, string stderr) = Exec(o.Sts2, [o.StepCmd, reqPath], stats);
        if (stdout.Length == 0)
        {
            File.WriteAllText(respPath, "{}");
            Console.WriteLine($"[lockstep] sts2 step 无输出 rc={rc} stderr={Trim(stderr, 200)}");
            return null;
        }
        File.WriteAllText(respPath, stdout);
        try
        {
            return JsonNode.Parse(stdout)?.AsObject();
        }
        catch (JsonException)
        {
            return null;
        }
    }

    private sealed record DiffItem(string PlainPath, string Path, string Kind);
    private sealed record DiffResult(List<DiffItem> Diffs, int Ignored, string RawJson);

    private static DiffResult? RunDiff(Options o, string a, string b, Stats stats)
    {
        List<string> args = ["diff-state", a, b, "--canonical", "--json"];
        if (o.IgnoreFile != null)
        {
            args.Add("--ignore-file");
            args.Add(o.IgnoreFile);
        }
        (int rc, string stdout, string stderr) = Exec(o.Sts2, args, stats);
        if (rc is not (0 or 1))
        {
            Console.WriteLine($"[lockstep] diff-state rc={rc} stderr={Trim(stderr, 300)}");
            return null;
        }
        JsonObject res = JsonNode.Parse(stdout)!.AsObject();
        List<DiffItem> diffs = res["diffs"]!.AsArray()
            .Select(static x => new DiffItem(x!["plainPath"]!.GetValue<string>(), x["path"]!.GetValue<string>(), x["kind"]!.GetValue<string>()))
            .ToList();
        int ignored = res["ignored"]!.GetValue<int>();
        stats.IgnoredTotal += ignored;
        foreach ((string pat, JsonNode? n) in res["ignoredByPattern"]!.AsObject())
            Inc(stats.IgnoredByPattern, pat, n!.GetValue<int>());
        return new DiffResult(diffs, ignored, stdout);
    }

    private static (int, string, string) Exec(string exe, IEnumerable<string> args, Stats stats)
    {
        Stopwatch sw = Stopwatch.StartNew();
        ProcessStartInfo psi = new(exe)
        {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
        };
        foreach (string a in args)
            psi.ArgumentList.Add(a);
        using Process p = Process.Start(psi)!;
        Task<string> err = p.StandardError.ReadToEndAsync();
        string stdout = p.StandardOutput.ReadToEnd();
        p.WaitForExit();
        stats.RustCalls++;
        stats.RustMs += sw.Elapsed.TotalMilliseconds;
        return (p.ExitCode, stdout, err.Result);
    }

    // ---------------- 归类与汇总 ----------------

    private static readonly Regex IndexRe = new(@"\[\d+\]", RegexOptions.Compiled);
    private static readonly Regex CreatureKeyRe = new(@"(^|\.)creatures\.c\d+", RegexOptions.Compiled);

    /// <summary>差异类：纯路径里数组下标换成 [*]，规范化后的怪物键 creatures.c&lt;combatId&gt; 换成 creatures.*（玩家键 player 保留）。</summary>
    internal static string ClassOf(string plainPath)
        => CreatureKeyRe.Replace(IndexRe.Replace(plainPath, "[*]"), "$1creatures.*");

    private static void WriteSummary(Options o, Stats s, TimeSpan elapsed)
    {
        static IEnumerable<KeyValuePair<string, int>> Top(Dictionary<string, int> d, int n = 1000)
            => d.OrderByDescending(static kv => kv.Value).ThenBy(static kv => kv.Key, StringComparer.Ordinal).Take(n);

        StringBuilder sb = new();
        sb.AppendLine();
        sb.AppendLine("=== --lockstep SUMMARY ===");
        sb.AppendLine($"mode={o.Mode} anchor={o.Anchor} chain={o.Chain} step_cmd={o.StepCmd} fights_run={s.FightsRun} fights_ended_early={s.FightsEndedEarly} total_steps={s.TotalSteps} elapsed={elapsed.TotalSeconds:F1}s rust_calls={s.RustCalls} rust_ms={s.RustMs:F0}");
        sb.AppendLine($"steps_by_kind: {string.Join(", ", Top(s.StepsByKind).Select(static kv => $"{kv.Key}={kv.Value}"))}");
        sb.AppendLine($"capture_ok={s.CaptureOk} capture_fail={s.CaptureFail} capture_supplemented={s.CaptureSupplemented}");
        foreach (var kv in Top(s.CaptureFailByType)) sb.AppendLine($"  capture_fail x{kv.Value} {kv.Key}");
        foreach (var kv in Top(s.UpstreamCaptureUnsupported)) sb.AppendLine($"  upstream_unsupported x{kv.Value} {kv.Key}");
        foreach (var kv in Top(s.CaptureSupplementApplied)) sb.AppendLine($"  capture_supplement x{kv.Value} {kv.Key}");
        foreach (var kv in Top(s.RelicFieldsAugmented)) sb.AppendLine($"  relic_field_augmented x{kv.Value} {kv.Key}");
        sb.AppendLine($"rust_import_ok={s.ImportOk} rust_import_fail={s.ImportFail}");
        foreach (var kv in Top(s.ImportFailByCode)) sb.AppendLine($"  import_fail x{kv.Value} {kv.Key}");
        if (o.Mode == "capture")
        {
            sb.AppendLine($"roundtrip_compared={s.RoundTripCompared} roundtrip_with_diff={s.RoundTripWithDiff}");
            foreach (var kv in Top(s.RoundTripClasses, 40)) sb.AppendLine($"  roundtrip x{kv.Value} steps  {kv.Key}");
        }
        else
        {
            long skipped = s.Skipped.Values.Sum();
            sb.AppendLine($"compared_state={s.Compared} compared_outcome_only={s.OutcomeOnlyCompared} skipped={skipped} steps_with_diff={s.StepsWithDiff} choice_steps_mapped={s.ChoiceStepsMapped} potion_self_target_filled={s.PotionSelfTargetFilled}");
            foreach (var kv in Top(s.Skipped)) sb.AppendLine($"  skipped x{kv.Value} {kv.Key}");
            sb.AppendLine($"terminal: compared={s.TerminalCompared} result_mismatch={s.TerminalSubstSteps} (判据：玩家生命/最大生命/金币/药水；战斗在本步结束、真游戏胜利时，在 Hook.AfterCombatEnd 入口抓的终局状态 vs Rust CombatEnded 状态)");
            foreach (var kv in Top(s.TerminalNotCompared)) sb.AppendLine($"  terminal_not_compared x{kv.Value} {kv.Key}");
            foreach (var kv in Top(s.TerminalSubstClasses)) sb.AppendLine($"  terminal_subst x{kv.Value} {kv.Key}");
            foreach (var kv in Top(s.TerminalClassSteps, 60)) sb.AppendLine($"  terminal_class x{kv.Value} {kv.Key}");
            sb.AppendLine($"normalize={o.Normalize} norm_rules (rule: occurrences / steps):");
            foreach (var kv in Top(s.NormApplied)) sb.AppendLine($"  norm {kv.Key}: {kv.Value} / {s.NormSteps[kv.Key]}");
            if (o.ProbeNorm > 0)
            {
                sb.AppendLine($"probe_norm (cap {o.ProbeNorm}): ok={s.ProbeOk.Values.Sum()} fail={s.ProbeFail.Values.Sum()} skip={s.ProbeSkip.Values.Sum()}");
                foreach (string k in s.ProbeOk.Keys.Union(s.ProbeFail.Keys).OrderBy(static k => k, StringComparer.Ordinal))
                    sb.AppendLine($"  probe {k}: ok={s.ProbeOk.GetValueOrDefault(k)} fail={s.ProbeFail.GetValueOrDefault(k)}");
                foreach (var kv in Top(s.ProbeSkip)) sb.AppendLine($"  probe_skip x{kv.Value} {kv.Key}");
                foreach (string d in s.ProbeFailDetails) sb.AppendLine($"  probe_fail_detail {d}");
            }
            sb.AppendLine($"ignored_total={s.IgnoredTotal}");
            foreach (var kv in Top(s.IgnoredByPattern)) sb.AppendLine($"  ignored x{kv.Value} {kv.Key}");
            sb.AppendLine("diff_classes (steps / occurrences):");
            foreach (var kv in Top(s.DiffClassSteps, 60))
                sb.AppendLine($"  {kv.Value,5} / {s.DiffClasses[kv.Key],5}  [{LayerOf(kv.Key)}] {kv.Key}");
            sb.AppendLine($"layers: steps_subst_diff={s.StepsSubstDiff} steps_book_diff={s.StepsBookDiff} steps_other_diff={s.StepsOtherDiff} cost_compared={s.CostCompared} cost_steps_with_diff={s.CostStepsWithDiff}");
            sb.AppendLine($"anchors: {string.Join(", ", Top(s.Anchors).Select(static kv => $"{kv.Key}={kv.Value}"))}");
            foreach (var kv in Top(s.MapFailures)) sb.AppendLine($"  map_fail x{kv.Value} {kv.Key}");
            sb.AppendLine($"pick_map_fail={s.PickMapFailures.Values.Sum()} pick_extra_rust_windows={s.PickExtraRustWindows.Values.Sum()}");
            foreach (var kv in Top(s.PickMapFailures, 40)) sb.AppendLine($"  pick_map_fail x{kv.Value} {kv.Key}");
            foreach (var kv in Top(s.PickExtraRustWindows, 40)) sb.AppendLine($"  pick_extra_rust_window x{kv.Value} {kv.Key}");
            foreach (var kv in Top(s.PickNotes)) sb.AppendLine($"  pick_note x{kv.Value} {kv.Key}");
            foreach (string d in s.PickMapFailureDetails) sb.AppendLine($"  pick_map_fail_detail {d}");
            int fightsDiverged = s.Fights.Count(static f => f.FirstDivergenceStep != null);
            sb.AppendLine($"divergences={s.Divergences.Count} fights_diverged={fightsDiverged}/{s.Fights.Count} fights_outcome_mismatch={s.Fights.Count(static f => !f.OutcomeMatched)}");
            sb.AppendLine("fights (first divergence step/turn, kind, classes | divergences, reanchors, compared/steps):");
            foreach (FightResult f in s.Fights)
                sb.AppendLine($"  f{f.Fight:D2} {f.Tag}: " + (f.FirstDivergenceStep is int fs
                    ? $"s{fs} t{f.FirstDivergenceTurn} {f.FirstDivergenceKind} [{string.Join("; ", f.FirstDivergenceClasses.Take(4))}]"
                    : "全程一致") + $" | div={f.Divergences} reanchor={f.Reanchors} {f.ComparedSteps}/{f.Steps} live={f.LiveOutcome}");
            if (o.Anchor != "step")
            {
                sb.AppendLine("divergence_events (fight step turn sinceAnchor anchorReason kind entity classes):");
                foreach (DivergenceEvent e in s.Divergences)
                    sb.AppendLine($"  f{e.Fight:D2} s{e.Step} t{e.Turn} +{e.StepsSinceAnchor} {e.AnchorReason} {e.Kind} {e.Entity} [{string.Join("; ", e.Classes)}]");
            }
        }
        foreach (var kv in Top(s.EarlyEndReasons)) sb.AppendLine($"  fight_end x{kv.Value} {kv.Key}");
        sb.AppendLine("fight_meta:");
        foreach (string m in s.FightMeta) sb.AppendLine($"  {m}");
        if (o.ExportRootsDir != null) sb.AppendLine($"roots_exported={s.RootsExported} -> {o.ExportRootsDir}");
        Console.Write(sb.ToString());
        File.WriteAllText(Path.Combine(o.OutDir, "summary.txt"), sb.ToString());
        File.WriteAllText(Path.Combine(o.OutDir, "summary.json"), JsonSerializer.Serialize(new
        {
            o.Mode, o.Fights, o.Seed, o.Phase, o.MaxTurns, o.IgnoreFile,
            s.FightsRun, s.FightsEndedEarly, s.TotalSteps, s.StepsByKind,
            s.CaptureOk, s.CaptureFail, s.CaptureFailByType,
            s.ImportOk, s.ImportFail, s.ImportFailByCode,
            s.RoundTripCompared, s.RoundTripWithDiff, s.RoundTripClasses,
            s.Compared, s.OutcomeOnlyCompared, Skipped = s.Skipped, s.StepsWithDiff, s.ChoiceStepsMapped, s.PotionSelfTargetFilled,
            s.IgnoredTotal, s.IgnoredByPattern, s.DiffClassSteps, s.DiffClasses, s.EarlyEndReasons,
            s.RootsExported, s.FightMeta, s.RustCalls, RustMs = Math.Round(s.RustMs),
            o.Anchor, o.Chain, o.StepCmd,
            s.StepsSubstDiff, s.StepsBookDiff, s.StepsOtherDiff, s.SubstClassSteps, s.BookClassSteps, s.OtherClassSteps,
            s.CostCompared, s.CostStepsWithDiff, s.Anchors, s.MapFailures, s.Divergences, FightResults = s.Fights,
            s.PickMapFailures, s.PickMapFailureDetails, s.PickExtraRustWindows, s.PickNotes,
            s.UpstreamCaptureUnsupported, s.CaptureSupplemented, s.CaptureSupplementApplied, s.RelicFieldsAugmented,
            s.TerminalCompared, s.TerminalSubstSteps, s.TerminalSubstClasses, s.TerminalClassSteps, s.TerminalNotCompared,
            o.Normalize, s.NormApplied, s.NormSteps, o.ProbeNorm, s.ProbeOk, s.ProbeFail, s.ProbeSkip, s.ProbeFailDetails,
            ElapsedSeconds = Math.Round(elapsed.TotalSeconds, 1),
        }, Pretty));
    }

    private static string Trim(string s, int n) => s.Length <= n ? s : s[..n] + "…";

    private static string Sanitize(string raw)
    {
        StringBuilder sb = new();
        foreach (char c in raw)
            sb.Append(char.IsLetterOrDigit(c) || c is '-' or '_' or '.' ? c : '_');
        string r = sb.ToString();
        return r.Length > 120 ? r[..120] : r;
    }

    // =====================================================================
    // 以下复制自上游 CombatDiffFuzzer.cs（b3398d8e，私有成员无法外部调用），只改了类型名 Coverage。
    // =====================================================================

    private sealed class Coverage
    {
        public HashSet<string> ExecutedCards { get; } = new(StringComparer.Ordinal);
        public HashSet<string> ExecutedPotions { get; } = new(StringComparer.Ordinal);

        // ---- 以下为本宿主新增（默认关闭，不改变上游的动作序列）----
        public HashSet<string> ExecutedCardKeys { get; } = new(StringComparer.Ordinal); // ENTRY+升级
        public bool UpgradeAware;
        public static string Key(string entry, int upg) => $"{entry}+{upg}";

        /// <summary>选动作时判断「未见过」的键：默认牌 ID（上游口径），--guide-upgrade 时牌 ID+升级。</summary>
        public bool SeenCard(string entry, int upg)
            => UpgradeAware ? ExecutedCardKeys.Contains(Key(entry, upg)) : ExecutedCards.Contains(entry);

        /// <summary>从 coverage JSON（单次或合并）预载已执行过的牌与药水。</summary>
        public void LoadPrior(string path)
        {
            JsonObject root = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
            JsonObject cats = root["categories"]!.AsObject();
            if (cats["card"] is JsonObject cards)
                foreach ((string k, _) in cards)
                {
                    ExecutedCardKeys.Add(k);
                    int plus = k.LastIndexOf('+');
                    ExecutedCards.Add(plus > 0 ? k[..plus] : k);
                }
            if (cats["potion"] is JsonObject pots)
                foreach ((string k, _) in pots)
                    ExecutedPotions.Add(k);
            Console.WriteLine($"guide-prior: cards={ExecutedCardKeys.Count} potions={ExecutedPotions.Count} upgradeAware={UpgradeAware}");
        }

        // 上游 CoverageTracker.ObserveCombat 只收集统计集合，不影响动作选择（选择只读 ExecutedCards/ExecutedPotions）。
        public void ObserveCombat(CombatState combat) { }
    }

    // 复制自上游 CombatDiffFuzzer.PickCoverageGuidedAction（701-762 行）
    private static HotAction PickCoverageGuidedAction(
        in CombatHotState hot, HotRules rules, ReadOnlySpan<HotAction> legal, int actionsThisTurn, Coverage coverage, Random rng)
    {
        if (actionsThisTurn >= 14)
        {
            for (int i = 0; i < legal.Length; i++)
            {
                if (legal[i].Kind == HotActionKind.EndTurn)
                    return legal[i];
            }
        }

        List<int> unseenPotionIdx = [];
        List<int> unseenCardIdx = [];
        List<int> potionIdx = [];
        List<int> cardIdx = [];
        int endTurnIdx = -1;

        for (int i = 0; i < legal.Length; i++)
        {
            HotAction a = legal[i];
            switch (a.Kind)
            {
                case HotActionKind.UsePotion:
                    potionIdx.Add(i);
                    if (!coverage.ExecutedPotions.Contains(DescribeActionEntity(in hot, rules, a)))
                        unseenPotionIdx.Add(i);
                    break;
                case HotActionKind.PlayCard:
                    cardIdx.Add(i);
                    if (!coverage.SeenCard(DescribeActionEntity(in hot, rules, a),
                            a.SlotOrHandIdx < hot.HandCount ? hot.Cards[a.SlotOrHandIdx].UpgradeLevel : 0))
                        unseenCardIdx.Add(i);
                    break;
                case HotActionKind.EndTurn:
                    endTurnIdx = i;
                    break;
            }
        }

        if (unseenPotionIdx.Count > 0 && rng.NextDouble() < 0.65)
            return legal[unseenPotionIdx[rng.Next(unseenPotionIdx.Count)]];
        if (unseenCardIdx.Count > 0 && rng.NextDouble() < 0.75)
            return legal[unseenCardIdx[rng.Next(unseenCardIdx.Count)]];

        double roll = rng.NextDouble();
        if (potionIdx.Count > 0 && roll < 0.28)
            return legal[potionIdx[rng.Next(potionIdx.Count)]];
        if (cardIdx.Count > 0 && (endTurnIdx < 0 || roll < 0.88))
            return legal[cardIdx[rng.Next(cardIdx.Count)]];
        if (endTurnIdx >= 0)
            return legal[endTurnIdx];
        return legal[rng.Next(legal.Length)];
    }

    private readonly record struct ChoiceWindowMeta(ushort GroupSeq, bool IsOptional, bool IsGenerated, int RawEligibleCount);

    private static int ComputeRawEligibleChoiceCount(HotChoiceSelection[] choiceOptBuf, ReadOnlySpan<byte> classMultBuf, int optCount)
    {
        int rawEligible = HotCombatEngine.GetPendingExcludedChoiceUids().Length;
        for (int i = 0; i < optCount; i++)
        {
            if (choiceOptBuf[i].Kind != HotChoiceKind.None)
                rawEligible += classMultBuf[i];
        }
        return rawEligible;
    }

    private static ChoiceWindowMeta CaptureChoiceWindowMeta(HotExecScratch scratch, HotChoiceSelection[] choiceOptBuf, ReadOnlySpan<byte> classMultBuf, int optCount)
    {
        bool isOptional = scratch.PendingChoiceMin == 0
            || (scratch.PendingChoiceGroupFlags & HotChoiceGroupFlags.Optional) != 0;
        bool isGenerated = scratch.PendingChoiceKind is HotChoiceKind.GeneratedCard or HotChoiceKind.None;
        int rawEligible = isGenerated ? 0 : ComputeRawEligibleChoiceCount(choiceOptBuf, classMultBuf, optCount);
        return new ChoiceWindowMeta(scratch.PendingChoiceGroupSeq, isOptional, isGenerated, rawEligible);
    }

    private static bool[] BuildAutoSkippableFlags(IReadOnlyList<RecordedFuzzChoice> specs, IReadOnlyList<ChoiceWindowMeta> metas)
    {
        bool[] flags = new bool[specs.Count];
        int i = 0;
        while (i < specs.Count)
        {
            ChoiceWindowMeta first = metas[i];
            int j = i + 1;
            while (j < specs.Count && first.GroupSeq != 0 && metas[j].GroupSeq == first.GroupSeq)
                j++;
            int pickedNonNone = 0;
            for (int k = i; k < j; k++)
            {
                if (specs[k].Kind != HotChoiceKind.None)
                    pickedNonNone++;
            }
            if (!first.IsOptional && !first.IsGenerated && pickedNonNone > 0
                && first.RawEligibleCount > 0 && first.RawEligibleCount <= pickedNonNone)
            {
                for (int k = i; k < j; k++)
                    flags[k] = true;
            }
            i = j;
        }
        return flags;
    }

    // 复制自上游 CombatDiffFuzzer.ResolveRandomChoices（836-951 行）
    private static void ResolveRandomChoices(
        in CombatHotState state, HotColdSidecar? cold, HotRules rules, HotExecScratch scratch, ref HotAction action,
        HotChoiceSelection[] choiceOptBuf, Coverage coverage, Random rng,
        out CombatHotState nextHot, out HotColdSidecar? nextCold, out RecordedFuzzChoice[] recordedChoices, out bool[] autoSkippableChoices)
    {
        List<HotChoiceSelection> selections = [];
        List<RecordedFuzzChoice> specs = [];
        List<ChoiceWindowMeta> windowMetas = [];
        HashSet<(HotChoiceKind Kind, ushort Uid)> pickedInAction = [];
        byte[] classMultBuf = new byte[choiceOptBuf.Length];

        while (true)
        {
            CombatHotState probe = state;
            HotColdSidecar? probeCold = cold;
            HotStepResult res = HotCombatEngine.Step(ref probe, ref probeCold, rules, scratch, action, CollectionsMarshal.AsSpan(selections));

            if (!res.NeedsChoice)
            {
                if (!res.Executed)
                    throw new InvalidOperationException($"HotCombatEngine.Step returned Executed=false for {action.Kind} slot={action.SlotOrHandIdx} target={action.TargetEnemySlot}.");
                nextHot = probe;
                nextCold = probeCold;
                recordedChoices = specs.ToArray();
                autoSkippableChoices = BuildAutoSkippableFlags(specs, windowMetas);
                return;
            }

            if (selections.Count >= HotLimits.MaxChoicesPerAction)
            {
                action = HotAction.EndTurn();
                selections.Clear(); specs.Clear(); windowMetas.Clear(); pickedInAction.Clear();
                continue;
            }

            int optCount = HotCombatEngine.EnumerateChoiceOptionsWithClasses(in probe, probeCold, rules, scratch, choiceOptBuf, classMultBuf);
            if (optCount == 0)
            {
                if (scratch.PendingChoiceMin == 0)
                {
                    selections.Add(new HotChoiceSelection(HotChoiceKind.None, 0, 0));
                    specs.Add(new RecordedFuzzChoice(HotChoiceKind.None, string.Empty, 0, string.Empty, -1, 0));
                    windowMetas.Add(new ChoiceWindowMeta(scratch.PendingChoiceGroupSeq, IsOptional: true, IsGenerated: true, RawEligibleCount: 0));
                    continue;
                }
                action = HotAction.EndTurn();
                selections.Clear(); specs.Clear(); windowMetas.Clear(); pickedInAction.Clear();
                continue;
            }

            ChoiceWindowMeta windowMeta = CaptureChoiceWindowMeta(scratch, choiceOptBuf, classMultBuf, optCount);
            List<int> validIndices = new(optCount);
            List<int> unseenIndices = [];
            for (int i = 0; i < optCount; i++)
            {
                HotChoiceSelection opt = choiceOptBuf[i];
                if (opt.Kind != HotChoiceKind.None && opt.Kind != HotChoiceKind.GeneratedCard
                    && pickedInAction.Contains((opt.Kind, opt.CardUidOrIndex)))
                    continue;
                validIndices.Add(i);
                if (opt.CardDefId > 0 && opt.CardDefId < rules.Cards.Length
                    && !coverage.ExecutedCards.Contains(rules.Cards[opt.CardDefId].Entry))
                    unseenIndices.Add(i);
            }

            int pickIdx;
            if (validIndices.Count == 0)
                pickIdx = 0;
            else if (unseenIndices.Count > 0 && rng.NextDouble() < 0.6)
                pickIdx = unseenIndices[rng.Next(unseenIndices.Count)];
            else
                pickIdx = validIndices[rng.Next(validIndices.Count)];

            HotChoiceSelection chosenOpt = choiceOptBuf[pickIdx];
            selections.Add(chosenOpt);
            if (chosenOpt.Kind != HotChoiceKind.None && chosenOpt.Kind != HotChoiceKind.GeneratedCard)
                pickedInAction.Add((chosenOpt.Kind, chosenOpt.CardUidOrIndex));
            specs.Add(CaptureChoiceSpec(in probe, probeCold, rules, scratch, chosenOpt));
            windowMetas.Add(windowMeta);
        }
    }

    // 复制自上游 CombatDiffFuzzer.CaptureChoiceSpec（1075-1109 行）
    private static RecordedFuzzChoice CaptureChoiceSpec(in CombatHotState probe, HotColdSidecar? probeCold, HotRules rules, HotExecScratch scratch, HotChoiceSelection opt)
    {
        if (opt.Kind == HotChoiceKind.None)
            return new RecordedFuzzChoice(HotChoiceKind.None, string.Empty, 0, string.Empty, -1, 0);
        string entry = opt.CardDefId < rules.Cards.Length ? rules.Cards[opt.CardDefId].Entry : string.Empty;
        if (opt.Kind == HotChoiceKind.GeneratedCard)
            return new RecordedFuzzChoice(HotChoiceKind.GeneratedCard, entry, 0, string.Empty, opt.CardUidOrIndex, 0);
        HotPileKind pile = opt.Kind switch
        {
            HotChoiceKind.HandCard => HotPileKind.Hand,
            HotChoiceKind.DrawPile => HotPileKind.Draw,
            HotChoiceKind.DiscardPile => HotPileKind.Discard,
            HotChoiceKind.ExhaustPile => HotPileKind.Exhaust,
            _ => HotPileKind.Hand,
        };
        int idx = HotCombatEngine.FindCardIndexByUid(in probe, pile, opt.CardUidOrIndex);
        if (idx < 0)
            idx = HotCombatEngine.FindCardIndexByUidAnyPile(in probe, opt.CardUidOrIndex);
        if (idx >= 0)
        {
            ref readonly HotCard hc = ref probe.Cards[idx];
            string key = HotContinuationStamp.FormatChoiceCardKey(in hc, probeCold, rules);
            int optionOccurrence = ComputeStateKeyOptionOccurrence(in probe, probeCold, rules, scratch, pile, idx, key);
            return new RecordedFuzzChoice(opt.Kind, entry, hc.UpgradeLevel, key, -1, optionOccurrence);
        }
        return new RecordedFuzzChoice(opt.Kind, entry, 0, string.Empty, -1, 0);
    }

    // 复制自上游 CombatDiffFuzzer.ComputeStateKeyOptionOccurrence（1117-1162 行）
    private static int ComputeStateKeyOptionOccurrence(in CombatHotState probe, HotColdSidecar? probeCold, HotRules rules, HotExecScratch scratch, HotPileKind pile, int targetIdx, string targetKey)
    {
        int zoneStart = HotPiles.ZoneStart(in probe, pile);
        int zoneCount = HotPiles.ZoneCount(in probe, pile);
        if (targetIdx < zoneStart || targetIdx >= zoneStart + zoneCount)
            return 0;
        ushort sourceDefId = scratch.PendingChoiceSourceCardDefId;
        HotCustomCardId sourceCardId = sourceDefId > 0 && sourceDefId < rules.Cards.Length ? rules.Cards[sourceDefId].CardId : HotCustomCardId.None;
        if (sourceCardId == HotCustomCardId.KiChant && pile == HotPileKind.Draw)
        {
            int topLimit = scratch.PendingChoiceMax > 0 ? scratch.PendingChoiceMax : 3;
            if (targetIdx < zoneStart + topLimit && zoneCount > topLimit)
                zoneCount = topLimit;
        }
        if (targetIdx >= zoneStart + zoneCount)
            return 0;
        ReadOnlySpan<ushort> allowedUids = HotCombatEngine.GetPendingFilteredChoiceUids();
        ushort targetDefId = probe.Cards[targetIdx].CardDefId;
        byte targetUpgrade = probe.Cards[targetIdx].UpgradeLevel;
        int occurrence = 0;
        for (int i = zoneStart; i < targetIdx; i++)
        {
            ref readonly HotCard prior = ref probe.Cards[i];
            if (prior.CardDefId != targetDefId || prior.UpgradeLevel != targetUpgrade)
                continue;
            if (!allowedUids.IsEmpty && !ContainsUid(allowedUids, prior.CardUid))
                continue;
            if (string.Equals(HotContinuationStamp.FormatChoiceCardKey(in prior, probeCold, rules), targetKey, StringComparison.Ordinal))
                occurrence++;
        }
        return occurrence;
    }

    private static bool ContainsUid(ReadOnlySpan<ushort> uids, ushort uid)
    {
        for (int i = 0; i < uids.Length; i++)
        {
            if (uids[i] == uid)
                return true;
        }
        return false;
    }

    // 复制自上游 CombatDiffFuzzer.BindToLiveAction（1174-1218 行）
    private static RealCombatAction BindToLiveAction(CombatState combat, Player player, in CombatHotState hot, HotRules rules, HotAction action, string entityId)
    {
        Creature? target = null;
        if (action.TargetEnemySlot >= 0)
        {
            uint targetCid = hot.Enemies[action.TargetEnemySlot].Vital.CombatId;
            target = combat.GetCreature(targetCid)
                ?? throw new InvalidOperationException($"实机找不到目标敌人 CombatId={targetCid} (slot={action.TargetEnemySlot})。");
        }
        if (action.Kind == HotActionKind.EndTurn)
            return RealCombatAction.EndTurn();
        if (action.Kind == HotActionKind.UsePotion)
        {
            PotionModel potion = player.GetPotionAtSlotIndex(action.SlotOrHandIdx)
                ?? throw new InvalidOperationException($"实机药水槽 {action.SlotOrHandIdx} 为空，预期 {entityId}。");
            if (!string.Equals(potion.Id.Entry, entityId, StringComparison.Ordinal))
                throw new InvalidOperationException($"实机药水槽 {action.SlotOrHandIdx} 为 {potion.Id.Entry}，与 HotKernel 预期 {entityId} 不一致。");
            return RealCombatAction.UsePotion(potion, target);
        }
        IReadOnlyList<CardModel> hand = player.PlayerCombatState!.Hand.Cards;
        if (action.SlotOrHandIdx >= hand.Count)
            throw new InvalidOperationException($"实机手牌数量 {hand.Count} 小于 HotKernel 手牌下标 {action.SlotOrHandIdx}（预期 {entityId}）。");
        CardModel card = hand[action.SlotOrHandIdx];
        if (!string.Equals(card.Id.Entry, entityId, StringComparison.Ordinal))
            throw new InvalidOperationException($"实机手牌[{action.SlotOrHandIdx}] 为 {card.Id.Entry}，与 HotKernel 预期 {entityId} 不一致。");
        return RealCombatAction.PlayCard(card, target);
    }

    // 复制自上游 CombatDiffFuzzer.DescribeActionEntity（1220-1233 行）
    private static string DescribeActionEntity(in CombatHotState hot, HotRules rules, HotAction action)
    {
        return action.Kind switch
        {
            HotActionKind.PlayCard when action.SlotOrHandIdx < hot.HandCount && hot.Cards[action.SlotOrHandIdx].CardDefId < rules.Cards.Length
                => rules.Cards[hot.Cards[action.SlotOrHandIdx].CardDefId].Entry,
            HotActionKind.UsePotion when action.SlotOrHandIdx < hot.PotionSlotCount && hot.Potions[action.SlotOrHandIdx] < rules.Potions.Length
                => rules.Potions[hot.Potions[action.SlotOrHandIdx]].Entry,
            HotActionKind.EndTurn => "END_TURN",
            _ => action.Kind.ToString(),
        };
    }
}
