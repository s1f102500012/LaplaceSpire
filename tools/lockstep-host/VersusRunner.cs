using System.Diagnostics;
using System.Globalization;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using CombatSolver.HotSearch;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Players;

namespace OfflineSearchHarness;

/// <summary>
/// 原版 C# 求解器 vs Rust 求解器：同一批真游戏根状态、同一时间预算与并行度，各自求解，再用同一个裁判打分。
///
/// - 根：<see cref="FuzzScenarioGenerator"/> + <see cref="RealCombatDriver.StartCombat"/>（与 --lockstep 同一批场景），
///   开战后第一个玩家回合可操作时取根。真游戏不执行任何动作，三方面对的是同一个真实局面。
///   给 <c>--bundles</c> 时改用 <see cref="BundleRestorer"/> 恢复出的社区原局（第 1 回合可操作时取根）。
/// - 设置：模组默认设置（<c>new SolverSettingsData()</c>，只改「最长求解秒数」= T 与并行度），不开无人测试会话，
///   所以 <c>FixedSearchBudget=false</c>、无预算覆盖，与游戏内一致。
/// - C#：照 <c>SolverController</c> 的做法 CaptureSearchPolicy → CombatRootSnapshot.Capture → HotSearchCoordinator.Solve。
/// - Rust：照 <c>SolverController.PrepareInCombatRustKernel / TrySolveWithRustKernel</c> 的做法用
///   <c>InCombatRustKernelPolicyMapper.TryBuildPolicy</c> 与抓取器构造 <c>RustKernelRequestDto</c>，
///   用 <c>RustKernelAbi.JsonOptions</c> 序列化（同 Bridge），子进程 <c>sts2 solve-host</c> 调同一个求解入口，
///   响应用 <c>RustKernelWireValidator.DeserializeAndValidateResponse</c> 解析，
///   再用 <c>InCombatRustKernelResultMaterializer.TryMaterialize</c> 在 C# HotKernel 上回放验证（游戏内同一流程）。
///   另外自己在 HotKernel 上逐动作回放一遍（不做终局一致性检查），给被拒绝的路线也拿到裁判结局。
/// </summary>
internal static class VersusRunner
{
    private sealed class Options
    {
        public int Fights = 50;
        public int Seed = 4026;
        public string Phase = "all";
        public int MaxTurns = 30;
        public int BudgetSeconds = 5;
        public int Dop = 4;
        public string Sts2 = "";
        public string OutDir = Path.GetFullPath("versus-out");
        public int BestBeam = 90;
        public int BestNodes = 2_000_000;
        public string Configs = "cs,rust-prod,rust-best";
        public int? OnlyFight;
        /// <summary>给出时改用恢复出的原局（目录下每个子目录是一个已解开的对局包），不再随机生成场景。</summary>
        public string? BundlesDir;
        public HashSet<string>? OnlyTags;
        /// <summary>给出时改用上游「生成场景规格」文件建局（同 <c>--bench-corpora</c>），不再随机生成场景。</summary>
        public string? Specs;
        /// <summary>偷窃遭遇也构造 Rust 请求（绕过上游「TheftPolicy 一律交给 HotKernel」的准入规则，见 <see cref="BuildTheftRequest"/>）。</summary>
        public bool ForceTheft;
    }

    /// <summary><c>--specs</c> 最多场数。</summary>
    private const int MaxSpecFights = 200;

    private static readonly JsonSerializerOptions LineJson = new() { WriteIndented = false };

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
                case "--budget-s": o.BudgetSeconds = int.Parse(Next()); break;
                case "--dop": o.Dop = int.Parse(Next()); break;
                case "--sts2": o.Sts2 = Path.GetFullPath(Next()); break;
                case "--out": o.OutDir = Path.GetFullPath(Next()); break;
                case "--best-beam": o.BestBeam = int.Parse(Next()); break;
                case "--best-nodes": o.BestNodes = int.Parse(Next()); break;
                case "--configs": o.Configs = Next(); break;
                case "--only-fight": o.OnlyFight = int.Parse(Next()); break;
                case "--bundles": o.BundlesDir = Path.GetFullPath(Next()); break;
                case "--specs": o.Specs = Next(); break;
                case "--force-theft": o.ForceTheft = true; break;
                case "--only": o.OnlyTags = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                default: throw new ArgumentException($"--versus 未知选项：{key}");
            }
        }
        if (o.BudgetSeconds is < SolverSettings.MinimumMaxCombatSolveSeconds or > SolverSettings.MaximumMaxCombatSolveSeconds)
            throw new ArgumentException("--budget-s 必须在 1..600（模组设置「最长求解秒数」的范围）");
        if (!File.Exists(o.Sts2))
            throw new FileNotFoundException($"找不到 sts2：{o.Sts2}（用 --sts2 指定）");
        string[] configs = o.Configs.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        foreach (string c in configs)
        {
            if (c is not ("cs" or "rust-prod" or "rust-best"))
                throw new ArgumentException($"--configs 只认 cs,rust-prod,rust-best：{c}");
        }

        Directory.CreateDirectory(o.OutDir);
        string work = Path.Combine(o.OutDir, "work");
        Directory.CreateDirectory(work);

        Console.WriteLine($"=== --versus (budget={o.BudgetSeconds}s, dop={o.Dop}, fights={o.Fights}, seed={o.Seed}, phase={o.Phase}, configs={o.Configs}, best=beam{o.BestBeam}/nodes{o.BestNodes}, bundles={o.BundlesDir ?? "-"}, specs={o.Specs ?? "-"}, forceTheft={o.ForceTheft}) ===");
        Console.WriteLine($"sts2={o.Sts2} out={o.OutDir}");

        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";

        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        InitModLogger(Path.Combine(o.OutDir, "logs"));
        // 模组默认设置：只改「最长求解秒数」与并行度（玩家在设置面板里能改的两项）。
        SolverSettings.ApplyForTesting(new SolverSettingsData
        {
            PerformanceMigrationVersion = SolverSettings.CurrentPerformanceMigrationVersion,
            MaxCombatSolveSeconds = o.BudgetSeconds,
            SearchMaxDegreeOfParallelism = o.Dop,
            OnlineStatisticsEnabled = false,
            SearchCompletionNotificationsEnabled = false,
        });
        SolverSettingsSnapshot s0 = SolverSettings.Capture();
        Console.WriteLine($"settings: profile={s0.Profile} potion={s0.PotionPolicy} maxSolveS={s0.MaxCombatSolveSeconds} dop={s0.SearchMaxDegreeOfParallelism} adaptive={s0.AdaptiveEscalationEnabled} rust={s0.UseRustCombatKernel} acceptableLoss={s0.AcceptableBattleHpLoss} stopAtAcceptable={s0.StopAtAcceptableBattleHpLoss} fixedBudget={UnattendedTestRunner.FixedSearchBudget} budgetOverride={UnattendedTestRunner.SearchBudgetOverrideMilliseconds?.ToString() ?? "-"}");

        if (o.BundlesDir != null && o.Specs != null)
            throw new ArgumentException("--bundles 与 --specs 不能同时给");
        List<FightSource> sources = o.BundlesDir != null ? BundleSources(o) : o.Specs != null ? SpecSources(o) : ScenarioSources(o);
        Stopwatch total = Stopwatch.StartNew();
        using StreamWriter results = new(Path.Combine(o.OutDir, "results.jsonl"), append: false, new UTF8Encoding(false));
        try
        {
            for (int f = 0; f < sources.Count; f++)
            {
                if (o.OnlyFight is { } only && only != f)
                    continue;
                Dictionary<string, object?> row = RunFight(o, loop, sources[f], f, configs, work);
                results.WriteLine(JsonSerializer.Serialize(row, LineJson));
                results.Flush();
                Console.WriteLine($"[versus] {f + 1}/{sources.Count} {sources[f].Tag} | {Brief(row)} | {total.Elapsed.TotalSeconds:F1}s");
            }
        }
        finally
        {
            RealCombatDriver.CleanupActiveRun();
        }
        Console.WriteLine($"done in {total.Elapsed.TotalSeconds:F1}s");
        return 0;
    }

    private static string Brief(Dictionary<string, object?> row)
    {
        var parts = new List<string>();
        foreach (string k in new[] { "cs", "rust-prod", "rust-best" })
        {
            if (row.TryGetValue(k, out object? v) && v is Dictionary<string, object?> d)
                parts.Add($"{k}:{d.GetValueOrDefault("judgeWon")}/{d.GetValueOrDefault("judgeHp")}/p{d.GetValueOrDefault("judgePotions")}/{d.GetValueOrDefault("status")}/{d.GetValueOrDefault("searchMs")}ms");
        }
        if (row.TryGetValue("error", out object? e) && e != null)
            parts.Add($"error={e}");
        return string.Join(" ", parts);
    }

    private static void Trace(string what)
    {
        if (Environment.GetEnvironmentVariable("VERSUS_TRACE") == "1")
            Console.Error.WriteLine($"[trace] {what}");
    }

    private static void InitModLogger(string dir)
    {
        Directory.CreateDirectory(dir);
        PropertyInfo prop = typeof(Entry).GetProperty("Logger", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic)!;
        prop.GetSetMethod(nonPublic: true)!.Invoke(null, [new CombatSolverLog(dir)]);
    }

    // ---------------- 根的来源 ----------------

    /// <summary>一场对比的根：随机生成的场景，或恢复出的原局。Start 返回第 1 回合可操作的真游戏战斗，Cleanup 在收尾时调用。</summary>
    private sealed record FightSource(string Tag, string Character, string Encounter, Func<MainLoopContext, Dictionary<string, object?>, CombatState> Start);

    private static List<FightSource> ScenarioSources(Options o)
        => FuzzScenarioGenerator.Generate(o.Fights, o.Seed, o.Phase, o.MaxTurns)
            .Select(spec => new FightSource(spec.Tag, spec.Setup.CharacterId, spec.Setup.EncounterId,
                (loop, _) =>
                {
                    BattleDamageTracker.Reset();
                    return RealCombatDriver.StartCombat(loop, spec.Setup);
                }))
            .ToList();

    private static List<FightSource> BundleSources(Options o)
    {
        var list = new List<FightSource>();
        foreach (string dir in Directory.GetDirectories(o.BundlesDir!).OrderBy(d => d, StringComparer.Ordinal))
        {
            string tag = Path.GetFileName(dir);
            if (o.OnlyTags != null && !o.OnlyTags.Contains(tag))
                continue;
            if (!File.Exists(Path.Combine(dir, "replay", "checkpoint.json")))
                continue;
            list.Add(new FightSource(tag, "?", "?", (loop, row) =>
            {
                BundleRestorer.Restored r = BundleRestorer.Restore(loop, dir, fixOrder: true, Path.Combine(o.OutDir, "work", tag));
                row["character"] = r.CharacterId;
                row["encounter"] = r.EncounterId;
                row["restoreStage1"] = r.Report["stage1"]?.ToJsonString();
                if (r.ReadyReplayStatePath != null && !BundleRestorer.Turn1PilesMatch(r.Combat, r.ReadyReplayStatePath, out _))
                {
                    JsonObject s2 = BundleRestorer.FixTurn1Order(r.Combat, r.ReadyReplayStatePath, r.ReadyRunStatePath);
                    row["restoreStage2"] = s2.ToJsonString();
                }
                row["turn1PilesMatch"] = r.ReadyReplayStatePath != null && BundleRestorer.Turn1PilesMatch(r.Combat, r.ReadyReplayStatePath, out _);
                r.Dispose(); // 只删可能的临时目录；目录输入时什么都不做。战斗状态留在 RunManager 里，收尾由 CleanupActiveRun 处理。
                return r.Combat;
            }));
        }
        return list;
    }

    /// <summary>
    /// <c>--specs</c>：逗号分隔的规格文件、目录（取其中 *.json，按文件名排序）或 .txt 清单（每行一个路径，# 开头为注释）。
    /// 每个规格照上游 <c>QualityBenchRunner.RunSingleFight</c> 建局：包成只带 <c>generatedScenarioPath</c> 的
    /// <c>UnattendedTestRequest</c>（同其 <c>WrapGeneratedSpec</c>），<c>GeneratedScenarioSetup.Prepare</c> →
    /// <c>EnterCombatRoomAsync</c> → <c>WaitForPlayableCombat</c> → <c>CaptureOpening</c> → <c>InjectInitialStateAsync</c>，
    /// 第一个玩家回合可操作时取根。只建局，不开无人测试会话（<c>Prepare</c> 不改全局的固定预算 / 预算覆盖，
    /// 每场在结果行里记 <c>fixedBudget</c> / <c>budgetOverrideMs</c> 核对）。tag = 规格文件名（不含扩展名）。
    /// </summary>
    private static List<FightSource> SpecSources(Options o)
    {
        var files = new List<string>();
        foreach (string item in o.Specs!.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
        {
            string full = Path.GetFullPath(item);
            if (Directory.Exists(full))
                files.AddRange(Directory.GetFiles(full, "*.json").OrderBy(static p => Path.GetFileName(p), StringComparer.Ordinal));
            else if (full.EndsWith(".txt", StringComparison.OrdinalIgnoreCase))
                files.AddRange(File.ReadAllLines(full).Select(static l => l.Trim()).Where(static l => l.Length > 0 && !l.StartsWith('#'))
                    .Select(l => Path.GetFullPath(l, Path.GetDirectoryName(full)!)));
            else
                files.Add(full);
        }
        foreach (string f in files)
        {
            if (!File.Exists(f))
                throw new FileNotFoundException($"找不到规格文件：{f}");
        }
        if (files.Count > MaxSpecFights)
            throw new ArgumentException($"--specs 最多 {MaxSpecFights} 场，实际 {files.Count}");
        return files.Select(path =>
        {
            string tag = Path.GetFileNameWithoutExtension(path);
            return new FightSource(tag, "?", "?", (loop, row) => StartSpecCombat(loop, path, tag, Path.Combine(o.OutDir, "work", "evidence"), row));
        }).ToList();
    }

    /// <summary>按上游 --bench-corpora 的方式用一个规格文件在真游戏里建局，返回第一个玩家回合可操作的战斗（--replay-scenario-routes 也用）。
    /// 进房返回的选择作用域存在 <see cref="SpecChoiceScope"/>，收尾时先调 <see cref="DisposeSpecScope"/> 再 CleanupActiveRun。</summary>
    internal static CombatState StartSpecCombat(MainLoopContext loop, string path, string tag, string evidenceRoot, Dictionary<string, object?> row)
    {
        RealCombatDriver.CleanupActiveRun();
        BattleDamageTracker.Reset();
        string evidence = Path.Combine(evidenceRoot, tag);
        Directory.CreateDirectory(evidence);
        UnattendedTestRequest req = JsonSerializer.Deserialize<UnattendedTestRequest>(
            JsonSerializer.Serialize(new
            {
                schemaVersion = 1,
                scenarioId = tag,
                cards = Array.Empty<object>(),
                generatedScenarioPath = path,
            }),
            UnattendedTestFiles.JsonOptions)!;
        GeneratedScenarioSetup setup = GeneratedScenarioSetup.Prepare(req, evidence);
        row["character"] = setup.Request.CharacterId;
        row["encounter"] = setup.Request.EncounterId;
        row["specPath"] = Path.GetFileName(path);
        Task<IDisposable?> enter = setup.EnterCombatRoomAsync();
        loop.RunUntilCompleted(enter, TimeSpan.FromSeconds(120), $"Versus Enter {tag}");
        SpecChoiceScope = enter.GetAwaiter().GetResult();
        CombatState combat = OfflineCombat.WaitForPlayableCombat(loop);
        setup.CaptureOpening(combat);
        if (!setup.Request.PreserveNativeCombatStateForTest)
        {
            loop.RunUntilCompleted(setup.Session.InjectInitialStateAsync(combat, LocalContext.GetMe(combat)!),
                TimeSpan.FromSeconds(30), $"Versus Inject {tag}");
        }
        row["fixedBudget"] = UnattendedTestRunner.FixedSearchBudget;
        row["budgetOverrideMs"] = UnattendedTestRunner.SearchBudgetOverrideMilliseconds;
        return combat;
    }

    internal static void DisposeSpecScope()
    {
        SpecChoiceScope?.Dispose();
        SpecChoiceScope = null;
    }

    /// <summary>规格建局时进房返回的选择作用域，整场期间不能释放；收尾时先于 CleanupActiveRun 释放（同上游）。</summary>
    private static IDisposable? SpecChoiceScope;

    // ---------------- 单场 ----------------

    private static Dictionary<string, object?> RunFight(Options o, MainLoopContext loop, FightSource src, int fightIdx, string[] configs, string work)
    {
        var row = new Dictionary<string, object?>
        {
            ["fight"] = fightIdx,
            ["tag"] = src.Tag,
            ["character"] = src.Character,
            ["encounter"] = src.Encounter,
            ["budgetS"] = o.BudgetSeconds,
            ["dop"] = o.Dop,
        };
        try
        {
            CombatState combat = src.Start(loop, row);
            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
            {
                row["error"] = "开局即结束";
                return row;
            }
            Trace("started");
            Player player = LocalContext.GetMe(combat)!;
            BattleDamageSnapshot damage = BattleDamageTracker.Observe(combat);
            Trace("damage");
            SolverSettingsSnapshot settings = SolverSettings.Capture();
            SolverTheftPolicy? theft = SolverController.ResolveTheftPolicy(combat);
            SearchPolicySnapshot policy = SolverController.CaptureSearchPolicy(settings, combat, includeTurnSetup: false, theftPolicy: theft);
            Trace("policy");
            CombatRootSnapshot root0 = CombatRootSnapshot.Capture(combat, settings.PredictPotionReward, settings.PotionThresholds);
            Trace("root");
            CombatHotState rs = root0.HotRoot.RootState;
            row["startHp"] = rs.Player.CurrentHp;
            row["startMaxHp"] = rs.Player.MaxHp;
            row["startPotions"] = CountPotions(in rs);
            row["roomType"] = root0.EncounterRoomType?.ToString();
            row["theftPolicy"] = theft?.ToString();

            // ---- Rust 请求：照 SolverController.PrepareInCombatRustKernel / TrySolveWithRustKernel ----
            // 游戏内在建请求前先做 InCombatRustKernelEligibility.AssessHostEligibility。离线宿主里调它会段错误
            // （实测退出码 139，推断是 RitsuLib 的 GetMaxHandSize 或 ReleaseInfoManager 走到了 Godot 原生调用），
            // 所以这里跳过准入检查：本该被排除、在游戏里直接用 C# 的场次，这里照样交给 Rust。
            row["rustEligibilityChecked"] = false;
            Trace("eligibility");
            RustKernelRequestDto? reqProd = BuildProdRequest(combat, player, damage, settings, policy, root0,
                $"versus-f{fightIdx:D2}-{Guid.NewGuid():N}", out int budgetMs, out string? unsupported);
            if (reqProd is null && o.ForceTheft && theft is not null)
            {
                row["rustPolicyUnsupportedUpstream"] = unsupported;
                reqProd = BuildTheftRequest(combat, player, damage, settings, policy, root0, theft.Value,
                    $"versus-f{fightIdx:D2}-{Guid.NewGuid():N}", out budgetMs, out unsupported);
                row["forcedTheft"] = reqProd is not null;
            }
            if (reqProd is not null)
            {
                row["rustBudgetMs"] = budgetMs;
                if (fightIdx == 0 || o.OnlyFight != null)
                    File.WriteAllText(Path.Combine(o.OutDir, $"policy-prod-f{fightIdx:D2}.json"), JsonSerializer.Serialize(reqProd.Policy, RustKernelAbi.JsonOptions));
            }
            else
            {
                row["rustPolicyUnsupported"] = unsupported;
            }

            Trace("rustreq");
            // 交替先后：偶数场按 configs 顺序，奇数场倒序。
            IEnumerable<string> order = fightIdx % 2 == 0 ? configs : configs.Reverse();
            row["order"] = string.Join(",", order);
            foreach (string cfg in order)
            {
                GC.Collect();
                GC.WaitForPendingFinalizers();
                GC.Collect();
                CurrentTag = src.Tag;
                row[cfg] = cfg switch
                {
                    "cs" => SolveCSharp(o, combat, settings, theft, damage),
                    "rust-prod" => reqProd is null ? new Dictionary<string, object?> { ["status"] = "no_request" }
                        : SolveRust(o, combat, settings, theft, damage, reqProd, work, cfg),
                    "rust-best" => reqProd is null ? new Dictionary<string, object?> { ["status"] = "no_request" }
                        : SolveRust(o, combat, settings, theft, damage,
                            reqProd with { Policy = reqProd.Policy with { BeamWidth = o.BestBeam, MaxExpandedNodes = o.BestNodes } },
                            work, cfg),
                    _ => throw new InvalidOperationException(cfg),
                };
            }
        }
        catch (Exception ex)
        {
            Exception r = ex;
            while (r is TargetInvocationException or AggregateException && r.InnerException != null)
                r = r.InnerException;
            row["error"] = $"{r.GetType().Name}: {r.Message}";
        }
        finally
        {
            DisposeSpecScope();
            RealCombatDriver.CleanupActiveRun();
            BattleDamageTracker.Reset();
        }
        return row;
    }

    /// <summary>
    /// 照 SolverController.PrepareInCombatRustKernel / TrySolveWithRustKernel 构造生产配置的 Rust 请求
    /// （<c>InCombatRustKernelPolicyMapper.TryBuildPolicy</c> + 抓取器）。策略不支持时返回 null。
    /// </summary>
    internal static RustKernelRequestDto? BuildProdRequest(CombatState combat, Player player, BattleDamageSnapshot damage,
        SolverSettingsSnapshot settings, SearchPolicySnapshot policy, CombatRootSnapshot root0, string requestId,
        out int budgetMs, out string? unsupported)
    {
        var effectivePotions = InCombatRustKernelPolicyMapper.CaptureEffectivePotions(player);
        if (!InCombatRustKernelPolicyMapper.TryBuildPolicy(
                SolverSettings.Current, settings, policy, effectivePotions, damage.PotionsUsedSoFar,
                out RustKernelPolicyDto? policyDto, out budgetMs, out unsupported)
            || policyDto is null)
            return null;
        (RustKernelLiveStateDto live, int priorLoss) = InCombatLiveStateCapturer.Capture(combat, damage);
        InCombatRustHostMetadata meta = InCombatLiveStateCapturer.CaptureHostMetadata(combat, root0.HotRoot.Rules.InitialEncounterMonsterCount);
        int overallTimeoutMs = Math.Clamp(budgetMs + 5_000, 5_000, 620_000);
        return new RustKernelRequestDto(
            AbiVersion: RustKernelAbi.Version,
            RequestId: requestId,
            LiveState: live,
            CharacterId: meta.CharacterId,
            Ascension: meta.Ascension,
            GameMode: meta.GameMode,
            DominionId: meta.DominionId,
            RunModelIds: meta.RunModelIds,
            EncounterIsWeak: meta.EncounterIsWeak,
            InitialEncounterMonsterCount: meta.InitialEncounterMonsterCount,
            TotalFloor: meta.TotalFloor,
            ActIndex: meta.ActIndex,
            MapCol: meta.MapCol,
            MapRow: meta.MapRow,
            PriorBattleHpLost: priorLoss,
            SearchBudgetMilliseconds: budgetMs,
            OverallTimeoutMilliseconds: overallTimeoutMs,
            MaxDegreeOfParallelism: policy.MaxDegreeOfParallelism,
            Policy: policyDto,
            PotionRewardReplacementHpCredit: policy.PredictPotionReward ? root0.PotionRewardOutlook.ReplacementHpCredit : 0,
            IsNonFinalAct3Boss: root0.EncounterRoomType == MegaCrit.Sts2.Core.Rooms.RoomType.Boss
                && meta.ActIndex >= 2
                && root0.BossHpRelief == BossHpRelief.None,
            InitialBrightestFlameMaxHpSpent: root0.InitialBrightestFlameMaxHpSpent,
            HasMurderousModifier: meta.HasMurderousModifier);
    }

    /// <summary>
    /// <c>--force-theft</c>：上游 <c>InCombatRustKernelEligibility.AssessSearchPolicy</c> 对任何非空 TheftPolicy 都判不支持
    /// （<c>TryBuildPolicy</c> 因此返回 false）。这里用去掉 TheftPolicy 的策略快照调同一个 <c>TryBuildPolicy</c>，
    /// 再把结果的 <c>TheftPolicy</c> 改回真实设置，<c>PotionPolicy</c> 按 <c>TryBuildPolicy</c> 自己的规则
    /// （PreserveResources 时强制 Smart）改写；其余字段都只依赖 TheftPolicy 以外的输入，与上游构造的相同。
    /// 求解、裁判（Materializer 用带 TheftPolicy 的真实策略回放）照旧。
    /// </summary>
    internal static RustKernelRequestDto? BuildTheftRequest(CombatState combat, Player player, BattleDamageSnapshot damage,
        SolverSettingsSnapshot settings, SearchPolicySnapshot policy, CombatRootSnapshot root0, SolverTheftPolicy theft, string requestId,
        out int budgetMs, out string? unsupported)
    {
        RustKernelRequestDto? req = BuildProdRequest(combat, player, damage, settings, policy with { TheftPolicy = null }, root0, requestId,
            out budgetMs, out unsupported);
        if (req is null)
            return null;
        RustKernelPolicyDto p = req.Policy with { TheftPolicy = theft.ToString() };
        if (theft == SolverTheftPolicy.PreserveResources)
            p = p with { PotionPolicy = SolverPotionPolicy.Smart.ToString() };
        RustKernelWireValidator.ValidatePolicy(p);
        return req with { Policy = p };
    }

    /// <summary>每个求解各自重新抓根（真游戏没动过，局面相同），避免求解器改动共享的根对象。</summary>
    internal static (CombatRootSnapshot Root, SolverDisplayNames Names, SearchPolicySnapshot Policy) FreshRoot(
        CombatState combat, SolverSettingsSnapshot settings, SolverTheftPolicy? theft)
    {
        SearchPolicySnapshot policy = SolverController.CaptureSearchPolicy(settings, combat, includeTurnSetup: false, theftPolicy: theft);
        CombatRootSnapshot root = CombatRootSnapshot.Capture(combat, settings.PredictPotionReward, settings.PotionThresholds);
        return (root, SolverDisplayNames.Capture(combat), policy);
    }

    private static Dictionary<string, object?> SolveCSharp(Options o, CombatState combat, SolverSettingsSnapshot settings, SolverTheftPolicy? theft, BattleDamageSnapshot damage)
    {
        var d = new Dictionary<string, object?>();
        (CombatRootSnapshot root, SolverDisplayNames names, SearchPolicySnapshot policy) = FreshRoot(combat, settings, theft);
        Stopwatch sw = Stopwatch.StartNew();
        SolverResult res;
        try
        {
            res = HotSearchCoordinator.Solve(root, names, damage, policy, CancellationToken.None, null);
        }
        catch (Exception ex)
        {
            d["status"] = "error";
            d["error"] = $"{ex.GetType().Name}: {ex.Message}";
            d["wallMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 1);
            return d;
        }
        sw.Stop();
        d["status"] = "ok";
        d["wallMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 1);
        d["searchMs"] = Math.Round(res.TotalSearchElapsed > TimeSpan.Zero ? res.TotalSearchElapsed.TotalMilliseconds : res.Elapsed.TotalMilliseconds, 1);
        d["elapsedMs"] = Math.Round(res.Elapsed.TotalMilliseconds, 1);
        d["nodes"] = res.TotalExpandedNodes > 0 ? res.TotalExpandedNodes : res.ExpandedNodes;
        d["escalationStage"] = res.EscalationStage;
        d["limitReason"] = res.RequestBudget?.LimitReason.ToString();
        d["budgetLimitMs"] = res.RequestBudget?.TimeLimitMilliseconds;
        d["budgetElapsedMs"] = res.RequestBudget?.ElapsedMilliseconds;
        d["nodeLimit"] = res.RequestBudget?.NodeLimit;
        FillJudgeFromResult(d, res);
        ExportTeacher(o, combat, settings, theft, res, d);
        return d;
    }

    /// <summary>当前这一场的标签（写每场的老师路线/Rust 路线文件用）。</summary>
    private static string CurrentTag = "";

    /// <summary>
    /// 老师路线：把 C# 求解器的整条路线（<c>SolverResult.BestNode.Actions</c>）转成与 Rust 响应同形的动作轨迹
    /// （<see cref="RustKernelActionTraceDto"/>：牌按「手牌里第几张同 ID 牌」+ 升级 + 附魔，目标按 combatId，
    /// 药水按栏位 + ID，选择按牌堆 + 同键出现次序），再用 Materializer 的解析在 HotKernel 上逐动作回放一遍，
    /// 核对结局与 C# 裁判一致（只有一致的轨迹才能当老师）。轨迹不含柄号，Rust 侧由 <c>sts2 teacher-convert</c>
    /// 在自己的状态上解析成 <c>PlannedAction</c>。写到 <c>--out/teacher/&lt;场&gt;.json</c>。
    /// </summary>
    private static void ExportTeacher(Options o, CombatState combat, SolverSettingsSnapshot settings, SolverTheftPolicy? theft, SolverResult res, Dictionary<string, object?> d)
    {
        string dir = Path.Combine(o.OutDir, "teacher");
        Directory.CreateDirectory(dir);
        var file = new Dictionary<string, object?> { ["tag"] = CurrentTag };
        List<RustKernelActionTraceDto>? traces = TracesFromPlan(res, out string? convErr);
        if (traces is null)
        {
            d["teacherStatus"] = "convert_failed";
            d["teacherError"] = convErr;
            file["error"] = convErr;
        }
        else
        {
            (CombatRootSnapshot root, _, _) = FreshRoot(combat, settings, theft);
            var steps = new List<Dictionary<string, object?>>();
            ReplayOutcome rep = JudgeReplay(root, traces, steps);
            bool same = rep.Ok && rep.Won == (bool)d["judgeWon"]! && rep.Hp == (int)d["judgeHp"]! && rep.Potions == (int)d["judgePotions"]!;
            d["teacherStatus"] = same ? "ok" : (rep.Ok ? "outcome_mismatch" : "replay_failed");
            d["teacherActions"] = traces.Count;
            d["teacherReplayWon"] = rep.Won;
            d["teacherReplayHp"] = rep.Hp;
            d["teacherReplayPotions"] = rep.Potions;
            d["teacherReplayFail"] = rep.Fail;
            file["traces"] = traces;
            file["hotSteps"] = steps;
        }
        file["cs"] = d.Where(kv => kv.Key.StartsWith("judge", StringComparison.Ordinal) || kv.Key is "searchMs" or "nodes" or "escalationStage" or "limitReason" or "budgetLimitMs" or "teacherStatus")
            .ToDictionary(kv => kv.Key, kv => kv.Value);
        File.WriteAllText(Path.Combine(dir, $"{CurrentTag}.json"), JsonSerializer.Serialize(file, RustKernelAbi.JsonOptions));
    }

    private static string PileName(PileType p) => p switch
    {
        PileType.Hand => "Hand",
        PileType.Draw => "Draw",
        PileType.Discard => "Discard",
        PileType.Exhaust => "Exhaust",
        _ => "None",
    };

    private static RustKernelChoiceTraceDto ChoiceTrace(PlanCardChoice c)
        => new(c.Timing.ToString(), c.SourceId, PileName(c.SourcePile),
            c.Cards.Select(t => new RustKernelChoiceCardTokenDto(t.CardId, t.UpgradeLevel, t.OptionOccurrence, t.SourceOccurrence)).ToList());

    /// <summary>
    /// <c>PlanAction</c> → 轨迹。选择的执行顺序：动作内的（主选择、嵌套选择，即
    /// <c>GetActionChoicesInExecutionOrder</c>）在前，回合交替时的（<c>TurnStartChoices</c>，含敌人回合）在后，
    /// 与 <c>HotPlanMaterializer.BuildPlanAction</c> 拆分前的顺序相同（动作内选择总在本动作引起的回合交替之前）。
    /// </summary>
    internal static List<RustKernelActionTraceDto>? TracesFromPlan(SolverResult res, out string? error)
    {
        error = null;
        if (res.TurnSetupChoices.Count > 0)
        {
            error = $"根上有 {res.TurnSetupChoices.Count} 个回合开始选择（TurnSetup），未支持";
            return null;
        }
        var list = new List<RustKernelActionTraceDto>(res.BestNode.Actions.Count);
        foreach (PlanAction a in res.BestNode.Actions)
        {
            IEnumerable<PlanCardChoice> ordered = a.Kind == PlanActionKind.EndTurn
                ? (a.TurnStartChoices ?? [])
                : a.GetActionChoicesInExecutionOrder().Concat(a.TurnStartChoices ?? []);
            List<RustKernelChoiceTraceDto> choices = ordered.Select(ChoiceTrace).ToList();
            list.Add(a.Kind switch
            {
                PlanActionKind.EndTurn => new RustKernelActionTraceDto(a.Turn, "EndTurn", "", 0, 0, "", -1, null, "", -1, choices, [], []),
                PlanActionKind.UsePotion => new RustKernelActionTraceDto(a.Turn, "UsePotion", "", 0, 0, "", a.TargetIndex, a.TargetCombatId, a.PotionId, a.PotionSlot, choices, [], []),
                _ => new RustKernelActionTraceDto(a.Turn, "PlayCard", a.CardId, a.CardOccurrence, a.CardUpgradeLevel, a.CardEnchantmentId ?? "", a.TargetIndex, a.TargetCombatId, "", -1, choices, [], []),
            });
        }
        return list;
    }

    /// <summary>HotKernel 一步之后的局面摘要（与 <c>sts2 teacher-convert</c> 的 <c>steps</c> 同形，供逐步比较找第一处分歧）。</summary>
    private static Dictionary<string, object?> HotStepSummary(in CombatHotState s, HotRules rules)
    {
        var hand = new List<string>(s.HandCount);
        for (int i = 0; i < s.HandCount; i++)
        {
            ref readonly HotCard c = ref s.Cards[i];
            hand.Add(rules.Cards[c.CardDefId].Entry + (c.UpgradeLevel > 0 ? "+" + c.UpgradeLevel : ""));
        }
        var enemies = new List<string>();
        for (int r = 0; r < s.RosterCount; r++)
        {
            ref readonly HotEnemy e = ref s.Enemies[s.ActiveEnemyRoster[r]];
            bool alive = (e.Vital.Flags & HotCreatureFlags.Alive) != 0;
            enemies.Add($"{e.Vital.CombatId}:{(alive ? e.Vital.CurrentHp : 0)}/{e.Vital.Block}");
        }
        var potions = new List<string>();
        for (int i = 0; i < Math.Min((int)s.PotionSlotCount, HotLimits.MaxPotions); i++)
            potions.Add(s.Potions[i] == 0 ? "" : rules.Potions[s.Potions[i]].Entry);
        return new Dictionary<string, object?>
        {
            ["turn"] = s.PlayerTurnNumber,
            ["hp"] = s.Player.CurrentHp,
            ["maxHp"] = s.Player.MaxHp,
            ["block"] = s.Player.Block,
            ["energy"] = s.Energy,
            ["stars"] = s.Stars,
            ["hand"] = hand,
            ["draw"] = (int)s.DrawCount,
            ["discard"] = (int)s.DiscardCount,
            ["exhaust"] = (int)s.ExhaustCount,
            ["enemies"] = enemies,
            ["potions"] = potions,
            ["ended"] = s.TerminalOutcome != HotCombatOutcome.Ongoing,
        };
    }

    internal static void FillJudgeFromResult(Dictionary<string, object?> d, SolverResult res)
    {
        SolverSnapshot s = res.Snapshot;
        d["judgeWon"] = s.AllEnemiesDead && !s.PlayerDead;
        d["judgeDead"] = s.PlayerDead;
        d["judgeHp"] = s.PlayerHp;
        d["judgePotions"] = res.PotionCount;
        d["judgeActions"] = res.BestNode.Actions.Count;
        d["judgeTurn"] = s.Turn;
        // 与包里记录（旧求解器 searchResults）同一口径的预测战损：已发生 + 路线预计累计（毛战损，被治疗回来的不抵扣）。
        d["projectedBattleHpLost"] = res.ProjectedBattleHpLost;
        d["battleHpLostSoFar"] = res.BattleHpLostSoFar;
        d["combatEndedTurn"] = res.CombatEndedTurn;
        d["boundary"] = s.BoundaryReason.ToString();
        d["searchedTurns"] = res.SearchedTurns;
    }

    private static Dictionary<string, object?> SolveRust(Options o, CombatState combat, SolverSettingsSnapshot settings, SolverTheftPolicy? theft,
        BattleDamageSnapshot damage, RustKernelRequestDto request, string work, string cfg)
    {
        var d = new Dictionary<string, object?>();
        (CombatRootSnapshot root, SolverDisplayNames names, SearchPolicySnapshot policy) = FreshRoot(combat, settings, theft);
        RustKernelWireValidator.ValidatePolicy(request.Policy);
        string reqPath = Path.Combine(work, $"req-{cfg}.json");
        string respPath = Path.Combine(work, $"resp-{cfg}.json");
        File.WriteAllBytes(reqPath, JsonSerializer.SerializeToUtf8Bytes(request, RustKernelAbi.JsonOptions));
        string qdir = Path.Combine(o.OutDir, "requests", cfg);
        Directory.CreateDirectory(qdir);
        File.Copy(reqPath, Path.Combine(qdir, $"{CurrentTag}.json"), overwrite: true);
        if (File.Exists(respPath))
            File.Delete(respPath);

        var psi = new ProcessStartInfo(o.Sts2)
        {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
        };
        psi.ArgumentList.Add("solve-host");
        psi.ArgumentList.Add(reqPath);
        psi.ArgumentList.Add("-o");
        psi.ArgumentList.Add(respPath);
        Stopwatch sw = Stopwatch.StartNew();
        using Process p = Process.Start(psi)!;
        Task<string> so = p.StandardOutput.ReadToEndAsync();
        Task<string> se = p.StandardError.ReadToEndAsync();
        // 游戏内桥接按请求的 OverallTimeoutMilliseconds 放弃 Rust、回退 C#。这里多给 10 秒余量，超了就杀掉子进程记 host_timeout
        // （实测 Q010-O041 的 30 秒档 solve-host 跑了 4 分多钟没有退出）。
        int hardMs = request.OverallTimeoutMilliseconds + 10_000;
        if (!p.WaitForExit(hardMs))
        {
            try { p.Kill(entireProcessTree: true); } catch (InvalidOperationException) { }
            p.WaitForExit();
            sw.Stop();
            d["processWallMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 1);
            d["status"] = "host_timeout";
            d["error"] = $"solve-host 超过 {hardMs} ms 未退出（请求整体超时 {request.OverallTimeoutMilliseconds} ms + 10 s），已杀掉";
            File.Copy(reqPath, Path.Combine(work, $"timeout-{cfg}-{DateTime.UtcNow:HHmmssfff}.json"), overwrite: true);
            return d;
        }
        p.WaitForExit();
        sw.Stop();
        string stderr = se.Result;
        _ = so.Result;
        d["processWallMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 1);
        var m = System.Text.RegularExpressions.Regex.Match(stderr, @"solve_wall_ms=([0-9.]+)");
        d["solveWallMs"] = m.Success ? double.Parse(m.Groups[1].Value, CultureInfo.InvariantCulture) : null;
        if (p.ExitCode != 0 || !File.Exists(respPath))
        {
            d["status"] = "process_error";
            d["error"] = $"exit={p.ExitCode} {stderr.Trim()}";
            return d;
        }

        RustKernelResponseDto resp;
        try
        {
            resp = RustKernelWireValidator.DeserializeAndValidateResponse(File.ReadAllBytes(respPath));
        }
        catch (Exception ex)
        {
            d["status"] = "bridge_error";
            d["error"] = $"{ex.GetType().Name}: {ex.Message}";
            return d;
        }
        d["outcome"] = resp.Outcome;
        d["totalElapsedMs"] = Math.Round(resp.TotalElapsedMilliseconds, 1);
        d["dopEffective"] = resp.EffectiveDegreeOfParallelism;
        if (resp.Outcome != "Succeeded" || resp.Result is null)
        {
            d["status"] = "rust_failed";
            d["failureCode"] = resp.FailureCode ?? $"rust_kernel_{resp.Outcome.ToLowerInvariant()}";
            d["error"] = resp.Error;
            return d;
        }
        RustKernelResultDto r = resp.Result;
        d["searchMs"] = Math.Round(r.SearchElapsedMilliseconds, 1);
        d["nodes"] = r.ExpandedNodes;
        d["claimWon"] = r.Terminal.AllEnemiesDead && !r.Terminal.PlayerDead;
        d["claimDead"] = r.Terminal.PlayerDead;
        d["claimHp"] = r.Terminal.PlayerHp;
        d["claimPotions"] = r.PotionUses.Count;
        d["claimActions"] = r.Actions.Count;
        d["claimTurn"] = r.Terminal.Turn;
        d["claimBoundary"] = r.Terminal.SearchBoundary;
        d["claimConfidence"] = r.Terminal.Confidence;

        // 裁判 1：游戏内同一流程，Materializer 回放验证并物化。
        bool ok;
        SolverResult? mat = null;
        string? failCode = null, failDetail = null;
        try
        {
            ok = InCombatRustKernelResultMaterializer.TryMaterialize(
                root, names, damage, policy, r, resp.EffectiveDegreeOfParallelism,
                TimeSpan.FromMilliseconds(resp.TotalElapsedMilliseconds), out mat, out failCode, out failDetail);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            ok = false;
            failCode = "rust_kernel_materialize_error";
            failDetail = ex.GetBaseException().Message;
        }
        if (ok && mat is not null)
        {
            d["status"] = "ok";
            FillJudgeFromResult(d, mat);
        }
        else
        {
            d["status"] = "rejected";
            d["rejectCode"] = failCode ?? "rust_kernel_replay_mismatch";
            d["rejectDetail"] = failDetail;
        }

        // 裁判 2：自己逐动作回放（与 Materializer 前半段同一套动作/选牌解析，但不做终局一致性检查）。
        (CombatRootSnapshot root2, _, _) = FreshRoot(combat, settings, theft);
        var hotSteps = new List<Dictionary<string, object?>>();
        ReplayOutcome rep = JudgeReplay(root2, r.Actions, hotSteps);
        // 每场的 Rust 路线（轨迹 + HotKernel 逐步摘要 + Rust 自称终局），供逐步找第一处状态分歧。
        string rdir = Path.Combine(o.OutDir, "rustroute", cfg);
        Directory.CreateDirectory(rdir);
        File.WriteAllText(Path.Combine(rdir, $"{CurrentTag}.json"), JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["tag"] = CurrentTag,
            ["traces"] = r.Actions,
            ["terminal"] = r.Terminal,
            ["hotSteps"] = hotSteps,
        }, RustKernelAbi.JsonOptions));
        d["replayOk"] = rep.Ok;
        d["replayFail"] = rep.Fail;
        d["replayStep"] = rep.FailStep;
        d["replayWon"] = rep.Won;
        d["replayDead"] = rep.Dead;
        d["replayHp"] = rep.Hp;
        d["replayPotions"] = rep.Potions;
        d["replayTurn"] = rep.Turn;
        return d;
    }

    private sealed record ReplayOutcome(bool Ok, string? Fail, int? FailStep, bool Won, bool Dead, int Hp, int Potions, int Turn);

    private static readonly MethodInfo ResolveActionMi = typeof(InCombatRustKernelResultMaterializer)
        .GetMethod("TryResolveHotAction", BindingFlags.Static | BindingFlags.NonPublic)
        ?? throw new MissingMethodException("InCombatRustKernelResultMaterializer.TryResolveHotAction");
    private static readonly MethodInfo ResolveChoicesMi = typeof(InCombatRustKernelResultMaterializer)
        .GetMethod("TryResolveStepChoices", BindingFlags.Static | BindingFlags.NonPublic)
        ?? throw new MissingMethodException("InCombatRustKernelResultMaterializer.TryResolveStepChoices");

    /// <summary>
    /// 在 C# HotKernel 上逐动作回放 Rust 路线，拿到裁判自己的结局。动作与选牌的解析借用 Materializer 的私有方法（反射），
    /// 规范化与执行步骤与 Materializer 的回放循环相同；不做逐步击杀核对和终局一致性检查，也不检查药水策略。
    /// 用药瓶数 = max(UsePotion 条数, 开战与终局药水栏的净减少数)（REFERENCE 文档口径）。
    /// </summary>
    private static ReplayOutcome JudgeReplay(CombatRootSnapshot root, IReadOnlyList<RustKernelActionTraceDto> actions, List<Dictionary<string, object?>>? steps = null)
    {
        HotRootBundle bundle = root.HotRoot;
        HotRules rules = bundle.Rules;
        CombatHotState state = bundle.RootState;
        HotColdSidecar? cold = bundle.RootCold;
        HotExecScratch scratch = new();
        HotExecScratch probe = new();
        int startPotions = CountPotions(in state);
        int usePotion = 0;
        for (int i = 0; i < actions.Count; i++)
        {
            RustKernelActionTraceDto trace = actions[i];
            HotStatePacker.CanonicalizeForPack(ref state, ref cold);
            HotParallelExpander.AssignDeterministicCardUids(ref state);
            if (state.TerminalOutcome != HotCombatOutcome.Ongoing)
                return Done(false, "replay_after_terminal", i);
            object?[] a1 = [state, cold, rules, trace, i, null, null];
            if (!(bool)ResolveActionMi.Invoke(null, a1)!)
                return Done(false, $"replay_action_illegal: {a1[6]}", i);
            HotAction act = (HotAction)a1[5]!;
            object?[] a2 = [state, cold, rules, probe, act, trace.Choices, i, null, null];
            if (!(bool)ResolveChoicesMi.Invoke(null, a2)!)
                return Done(false, $"replay_choice_mismatch: {a2[8]}", i);
            HotChoiceSelection[] choices = (HotChoiceSelection[])a2[7]!;
            if (act.Kind == HotActionKind.UsePotion)
                usePotion++;
            HotStepResult step = HotCombatEngine.Step(ref state, ref cold, rules, scratch, act, choices);
            if (!step.Executed || step.NeedsChoice)
                return Done(false, $"replay_step_failed executed={step.Executed} needsChoice={step.NeedsChoice}", i);
            steps?.Add(HotStepSummary(in state, rules));
        }
        return Done(true, null, null);

        ReplayOutcome Done(bool ok, string? fail, int? at)
        {
            bool dead = state.TerminalOutcome is HotCombatOutcome.Defeat or HotCombatOutcome.EventDefeat || state.Player.CurrentHp <= 0;
            bool won = state.TerminalOutcome == HotCombatOutcome.Victory && !dead;
            int potions = Math.Max(usePotion, startPotions - CountPotions(in state));
            return new ReplayOutcome(ok, fail, at, won, dead, state.Player.CurrentHp, potions, state.PlayerTurnNumber);
        }
    }

    internal static int CountPotions(in CombatHotState s)
    {
        int n = 0;
        int slots = Math.Min((int)s.PotionSlotCount, HotLimits.MaxPotions);
        for (int i = 0; i < slots; i++)
        {
            if (s.Potions[i] != 0)
                n++;
        }
        return n;
    }
}
