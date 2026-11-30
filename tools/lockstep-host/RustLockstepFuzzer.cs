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
internal static class RustLockstepFuzzer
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
    }

    private sealed class Stats
    {
        public int FightsRun;
        public int FightsEndedEarly;
        public long TotalSteps;
        public long CaptureOk;
        public long CaptureFail;
        public Dictionary<string, int> CaptureFailByType = new(StringComparer.Ordinal);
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
                case "--fights": o.Fights = Math.Clamp(int.Parse(Next()), 1, 50); break;
                case "--seed": o.Seed = int.Parse(Next()); break;
                case "--phase": o.Phase = Next().ToLowerInvariant(); break;
                case "--max-turns": o.MaxTurns = Math.Max(1, int.Parse(Next())); break;
                case "--out": o.OutDir = Path.GetFullPath(Next()); break;
                case "--sts2": o.Sts2 = Path.GetFullPath(Next()); break;
                case "--ignore-file": o.IgnoreFile = Path.GetFullPath(Next()); break;
                case "--mode": o.Mode = Next(); break;
                case "--export-roots": o.ExportRootsDir = Path.GetFullPath(Next()); break;
                case "--max-repro-per-class": o.MaxReproPerClass = Math.Max(0, int.Parse(Next())); break;
                default: throw new ArgumentException($"--lockstep 未知选项：{key}");
            }
        }
        if (o.Mode is not ("capture" or "diff"))
            throw new ArgumentException("--mode 只支持 capture|diff");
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
        Console.WriteLine($"=== --lockstep (mode={o.Mode}, fights={o.Fights}, seed={o.Seed}, phase={o.Phase}, maxTurns={o.MaxTurns}) ===");
        Console.WriteLine($"sts2={o.Sts2} ignore={o.IgnoreFile ?? "(无)"} out={o.OutDir}");

        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";

        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);

        List<FuzzScenarioSpec> scenarios = FuzzScenarioGenerator.Generate(o.Fights, o.Seed, o.Phase, o.MaxTurns);
        Coverage coverage = new();
        Stats stats = new();
        HotExecScratch scratch = new();
        HotAction[] legalBuf = new HotAction[128];
        HotChoiceSelection[] choiceOptBuf = new HotChoiceSelection[64];

        using StreamWriter stepLog = new(Path.Combine(o.OutDir, "steps.jsonl"), append: false, new UTF8Encoding(false));
        try
        {
            for (int f = 0; f < scenarios.Count; f++)
            {
                stats.FightsRun++;
                RunFight(o, loop, scenarios[f], f, coverage, stats, scratch, legalBuf, choiceOptBuf, work, stepLog);
                Console.WriteLine(
                    $"[lockstep] {f + 1}/{scenarios.Count} {scenarios[f].Tag} | steps={stats.TotalSteps} compared={stats.Compared} " +
                    $"outcomeOnly={stats.OutcomeOnlyCompared} withDiff={stats.StepsWithDiff} skipped={stats.Skipped.Values.Sum()} | {sw.Elapsed.TotalSeconds:F1}s");
            }
        }
        finally
        {
            RealCombatDriver.CleanupActiveRun();
        }

        WriteSummary(o, stats, sw.Elapsed);
        return 0;
    }

    // ---------------- 单场 ----------------

    private sealed record StepEnv(string SkPath, JsonObject Sk, int InitialMonsterCount);

    private static void RunFight(
        Options o,
        MainLoopContext loop,
        FuzzScenarioSpec spec,
        int fightIdx,
        Coverage coverage,
        Stats stats,
        HotExecScratch scratch,
        HotAction[] legalBuf,
        HotChoiceSelection[] choiceOptBuf,
        string work,
        StreamWriter stepLog)
    {
        string fightTag = $"f{fightIdx:D2}";
        try
        {
            CombatState combat = RealCombatDriver.StartCombat(loop, spec.Setup);
            coverage.ObserveCombat(combat);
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
                if (env != null && step == 0 && o.ExportRootsDir != null)
                {
                    File.Copy(env.SkPath, Path.Combine(o.ExportRootsDir, $"{fightTag}-{Sanitize(spec.Tag)}.json"), overwrite: true);
                    stats.RootsExported++;
                }

                JsonObject? rustResp = null;
                JsonObject? actionJson = null;
                if (env != null)
                {
                    if (o.Mode == "capture")
                    {
                        RunCaptureModeChecks(o, env, stats, work, rec);
                    }
                    else
                    {
                        actionJson = BuildRustAction(env.Sk, chosen, liveAction, player, out string? whyNot);
                        if (actionJson == null)
                        {
                            rec.Status = "skipped";
                            rec.Reason = whyNot;
                        }
                        else
                        {
                            rustResp = RunRustWithChoices(o, env, actionJson, chosenSpecs, stats, work, rec);
                        }
                    }
                }

                // ---- 主线：真游戏执行同一动作 ----
                HotCombatOutcome liveOutcome;
                LockstepCardSelector lockstepSelector = new(chosenSpecs, autoSkippable);
                using (RunManager.Instance.CardSelectorStack.PushSelector(player, lockstepSelector))
                {
                    liveOutcome = RealCombatDriver.RunRealCombatAction(
                        loop, combat, liveAction, externalErrorProbe: () => lockstepSelector.LastError);
                }

                hot = nextHot;
                hotCold = nextCold;
                actionsThisTurn++;
                if (chosen.Kind == HotActionKind.PlayCard)
                    coverage.ExecutedCards.Add(entityId);
                else if (chosen.Kind == HotActionKind.UsePotion)
                    coverage.ExecutedPotions.Add(entityId);
                coverage.ObserveCombat(combat);

                // ---- 旁路 2：抓 S_{k+1}，与 R_{k+1} 比 ----
                if (rustResp != null && env != null && actionJson != null)
                    CompareStep(o, combat, initialMonsterCount, liveOutcome, env, actionJson, rustResp, stats, work, rec, stepTag);

                rec.LiveOutcome = liveOutcome.ToString();
                if (rec.Status == "pending")
                {
                    rec.Status = "skipped";
                    rec.Reason ??= "未知";
                }
                if (rec.Status == "skipped")
                    Inc(stats.Skipped, rec.Reason ?? "未知");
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
        File.WriteAllText(path, sk.ToJsonString());
        return new StepEnv(path, sk, initialMonsterCount);
    }

    /// <summary>抓一次真游戏状态并并入宿主元数据。失败返回 null 并计数。</summary>
    private static JsonObject? TryCaptureJson(CombatState combat, int initialMonsterCount, Stats stats, out string? fail)
    {
        fail = null;
        try
        {
            (RustKernelLiveStateDto dto, _) = InCombatLiveStateCapturer.Capture(combat, new BattleDamageSnapshot(0, 0, 0, Array.Empty<string>()));
            InCombatRustHostMetadata meta = InCombatLiveStateCapturer.CaptureHostMetadata(combat, initialMonsterCount);
            JsonObject obj = JsonSerializer.SerializeToNode(dto, RustKernelAbi.JsonOptions)!.AsObject();
            MergeHostMetadata(obj, meta);
            stats.CaptureOk++;
            return obj;
        }
        catch (InCombatLiveCaptureUnsupportedException ex)
        {
            stats.CaptureFail++;
            fail = $"{ex.FailureCode}@{ex.FieldPath ?? "-"}";
            Inc(stats.CaptureFailByType, $"InCombatLiveCaptureUnsupportedException:{fail}");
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
    private static void MergeHostMetadata(JsonObject obj, InCombatRustHostMetadata meta)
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

    private static void RunCaptureModeChecks(Options o, StepEnv env, Stats stats, string work, StepRecord rec)
    {
        JsonObject req = new() { ["state"] = env.Sk.DeepClone(), ["actions"] = new JsonArray() };
        JsonObject? resp = CallStep(o, req, Path.Combine(work, "req.json"), Path.Combine(work, "resp.json"), stats);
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
    /// 本步动作 → OracleActionJson。牌柄取自 S_k 的 player.handHandles[手牌下标]（抓取器按 pcs.Hand.Cards 顺序列出，
    /// 与 BindToLiveAction 用的下标同源）；目标柄按 combatId 在 S_k 的 creatures 里查。
    /// </summary>
    private static JsonObject? BuildRustAction(JsonObject sk, HotAction chosen, RealCombatAction live, Player player, out string? whyNot)
    {
        whyNot = null;
        int? targetHandle = null;
        if (live.Target is { } target)
        {
            if (target.CombatId is not uint cid)
            {
                whyNot = "目标无 CombatId";
                return null;
            }
            foreach (JsonNode? c in sk["creatures"]!.AsArray())
            {
                if (c?["combatId"] is JsonNode n && n.GetValue<uint>() == cid)
                {
                    targetHandle = c["handle"]!.GetValue<int>();
                    break;
                }
            }
            if (targetHandle == null)
            {
                whyNot = "S_k 中找不到目标生物";
                return null;
            }
        }

        switch (live.Kind)
        {
            case RealCombatActionKind.EndTurn:
                return new JsonObject { ["kind"] = "EndTurn" };
            case RealCombatActionKind.UsePotion:
            {
                JsonObject a = new() { ["kind"] = "UsePotion", ["potionSlot"] = (int)chosen.SlotOrHandIdx };
                if (targetHandle != null) a["targetHandle"] = targetHandle;
                return a;
            }
            case RealCombatActionKind.PlayCard:
            {
                JsonArray hand = sk["player"]!["handHandles"]!.AsArray();
                int idx = chosen.SlotOrHandIdx;
                if (idx >= hand.Count)
                {
                    whyNot = "S_k 手牌数不足";
                    return null;
                }
                int h = hand[idx]!.GetValue<int>();
                string? capturedId = sk["cards"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == h)?["cardId"]?.GetValue<string>();
                if (capturedId != live.Card!.Id.ToString())
                {
                    whyNot = "S_k 手牌与真游戏手牌不一致";
                    return null;
                }
                JsonObject a = new() { ["kind"] = "PlayCard", ["cardHandle"] = h };
                if (targetHandle != null) a["targetHandle"] = targetHandle;
                return a;
            }
        }
        whyNot = "未知动作类型";
        return null;
    }

    /// <summary>
    /// 调 Rust step。没有选牌的步直接一次调用。HotKernel 给出了选牌（chosenSpecs）的步：逐窗口试——
    /// 每次 Rust 回 NeedsChoice，就按 HotKernel 选牌的（牌 ID、升级、同键出现次序）在 Rust 候选里找下标，
    /// 并入 choices 重跑整步；映射不上的记为跳过「选牌未支持」。
    /// </summary>
    private static JsonObject? RunRustWithChoices(Options o, StepEnv env, JsonObject action, RecordedFuzzChoice[] specs, Stats stats, string work, StepRecord rec)
    {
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
            JsonObject req = new() { ["state"] = env.Sk.DeepClone(), ["actions"] = new JsonArray(a) };
            JsonObject? resp = CallStep(o, req, Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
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
                    JsonNode? pl = env.Sk["creatures"]!.AsArray().FirstOrDefault(c => c?["isPlayer"]?.GetValue<bool>() == true);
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
                if (windows.Count > 0)
                {
                    stats.ChoiceStepsMapped++;
                    action["choices"] = a["choices"]!.DeepClone(); // 让复现包里的 action.json 带上实际用的 choices
                }
                return resp;
            }

            // NeedsChoice：映射下一窗口
            JsonObject pc = resp!["pendingChoice"]!.AsObject();
            JsonArray cands = pc["candidates"]!.AsArray();
            int min = pc["minCount"]!.GetValue<int>();
            int max = pc["maxCount"]!.GetValue<int>();
            Dictionary<int, (string Id, int Upg)> cardById = [];
            foreach (JsonNode? c in resp["state"]!["cards"]!.AsArray())
                cardById[c!["handle"]!.GetValue<int>()] = (c["cardId"]!.GetValue<string>(), c["upgradeLevel"]!.GetValue<int>());
            List<int> sel = [];
            while (sel.Count < max && cursor < specs.Length)
            {
                RecordedFuzzChoice s = specs[cursor];
                if (s.Kind == HotChoiceKind.None)
                {
                    cursor++;
                    break;
                }
                int found = -1;
                int seen = 0;
                for (int i = 0; i < cands.Count; i++)
                {
                    if (sel.Contains(i))
                        continue;
                    if (!cardById.TryGetValue(cands[i]!.GetValue<int>(), out var card))
                        continue;
                    string entry = card.Id[(card.Id.LastIndexOf('.') + 1)..];
                    if (entry != s.CardEntry || (s.Kind != HotChoiceKind.GeneratedCard && card.Upg != s.UpgradeLevel))
                        continue;
                    if (found < 0)
                        found = i;
                    if (s.Kind != HotChoiceKind.GeneratedCard && seen == s.OptionOccurrence)
                    {
                        found = i;
                        break;
                    }
                    seen++;
                }
                if (found < 0)
                    break;
                sel.Add(found);
                cursor++;
            }
            if (sel.Count < min || (sel.Count == 0 && cursor >= specs.Length && min > 0))
            {
                rec.Status = "skipped";
                rec.Reason = specs.Length == 0 ? "选牌未支持:Rust 要求选牌但 HotKernel 未选" : "选牌未支持:候选映射失败";
                return null;
            }
            if (sel.Count == 0 && !pc["canSkip"]!.GetValue<bool>() && min == 0 && cursor >= specs.Length)
            {
                rec.Status = "skipped";
                rec.Reason = "选牌未支持:HotKernel 选牌已用完";
                return null;
            }
            windows.Add(sel);
        }
        rec.Status = "skipped";
        rec.Reason = "选牌未支持:窗口过多";
        return null;
    }

    // ---------------- M2：比较 ----------------

    private static void CompareStep(
        Options o,
        CombatState combat,
        int initialMonsterCount,
        HotCombatOutcome liveOutcome,
        StepEnv env,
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
                Inc(stats.DiffClasses, cls);
                Inc(stats.DiffClassSteps, cls);
                rec.Classes.Add(cls);
                rec.Diffs = 1;
                SaveRepro(o, stats, cls, stepTag, env, action, rPath, null, null, rec);
            }
            return;
        }

        JsonObject? sk1 = TryCaptureJson(combat, initialMonsterCount, stats, out string? fail);
        if (sk1 == null)
        {
            rec.Status = "skipped";
            rec.Reason = $"S_k+1 抓取失败:{fail}";
            return;
        }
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
        DiffResult? d = RunDiff(o, rPath, sk1Path, stats);
        if (d == null)
        {
            rec.Status = "skipped";
            rec.Reason = "diff-state 调用失败";
            stats.Compared--;
            return;
        }
        rec.Ignored = d.Ignored;
        diffCount += d.Diffs.Count;
        foreach (DiffItem x in d.Diffs)
        {
            string cls = ClassOf(x.PlainPath);
            Inc(stats.DiffClasses, cls);
            if (!classes.Contains(cls))
                classes.Add(cls);
        }
        foreach (string cls in classes)
        {
            Inc(stats.DiffClassSteps, cls);
            rec.Classes.Add(cls);
        }
        rec.Diffs = diffCount;
        if (diffCount > 0)
        {
            stats.StepsWithDiff++;
            foreach (string cls in classes)
                SaveRepro(o, stats, cls, stepTag, env, action, rPath, sk1Path, d.RawJson, rec);
        }
    }

    private static void SaveRepro(Options o, Stats stats, string cls, string stepTag, StepEnv env, JsonObject action,
        string rPath, string? sk1Path, string? diffJson, StepRecord rec)
    {
        stats.ReproSaved.TryGetValue(cls, out int n);
        if (n >= o.MaxReproPerClass)
            return;
        stats.ReproSaved[cls] = n + 1;
        string dir = Path.Combine(o.OutDir, "repro", Sanitize(cls), stepTag);
        Directory.CreateDirectory(dir);
        File.Copy(env.SkPath, Path.Combine(dir, "s_k.json"), true);
        File.WriteAllText(Path.Combine(dir, "action.json"), action.ToJsonString(Pretty));
        JsonObject req = new() { ["state"] = env.Sk.DeepClone(), ["actions"] = new JsonArray(action.DeepClone()) };
        File.WriteAllText(Path.Combine(dir, "step-request.json"), req.ToJsonString());
        File.Copy(rPath, Path.Combine(dir, "r_k1.json"), true);
        if (sk1Path != null)
            File.Copy(sk1Path, Path.Combine(dir, "s_k1.json"), true);
        if (diffJson != null)
            File.WriteAllText(Path.Combine(dir, "diff.json"), diffJson);
        File.WriteAllText(Path.Combine(dir, "meta.json"), JsonSerializer.Serialize(rec, Pretty));
    }

    // ---------------- 子进程 ----------------

    private static JsonObject? CallStep(Options o, JsonObject req, string reqPath, string respPath, Stats stats)
    {
        File.WriteAllText(reqPath, req.ToJsonString());
        (int rc, string stdout, string stderr) = Exec(o.Sts2, ["step", reqPath], stats);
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
        sb.AppendLine($"mode={o.Mode} fights_run={s.FightsRun} fights_ended_early={s.FightsEndedEarly} total_steps={s.TotalSteps} elapsed={elapsed.TotalSeconds:F1}s rust_calls={s.RustCalls} rust_ms={s.RustMs:F0}");
        sb.AppendLine($"steps_by_kind: {string.Join(", ", Top(s.StepsByKind).Select(static kv => $"{kv.Key}={kv.Value}"))}");
        sb.AppendLine($"capture_ok={s.CaptureOk} capture_fail={s.CaptureFail}");
        foreach (var kv in Top(s.CaptureFailByType)) sb.AppendLine($"  capture_fail x{kv.Value} {kv.Key}");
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
            sb.AppendLine($"ignored_total={s.IgnoredTotal}");
            foreach (var kv in Top(s.IgnoredByPattern)) sb.AppendLine($"  ignored x{kv.Value} {kv.Key}");
            sb.AppendLine("diff_classes (steps / occurrences):");
            foreach (var kv in Top(s.DiffClassSteps, 40))
                sb.AppendLine($"  {kv.Value,5} / {s.DiffClasses[kv.Key],5}  {kv.Key}");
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
                    if (!coverage.ExecutedCards.Contains(DescribeActionEntity(in hot, rules, a)))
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
