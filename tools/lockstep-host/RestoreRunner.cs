using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Players;

namespace OfflineSearchHarness;

/// <summary>
/// --restore-bundle：把一批已解开的社区对局包恢复成原局第 1 回合可操作的真游戏战斗（见 <see cref="BundleRestorer"/>），
/// 逐场输出：恢复报告、恢复后的 replay-state（模组自己的抓取器）、续用戳，以及两种根：
///   root.json          LiveStateJson + 宿主元数据（与 --lockstep --export-roots 同一写法，sts2 solve / bench 读）
///   host-request.json  sts2 solve-host 的完整请求（生产配置策略、模组默认设置下的预算）
/// 逐字段核对交给 tools/restore_bundles.py compare（Python 比 C# 好改口径）。
/// </summary>
internal static class RestoreRunner
{
    private sealed class Options
    {
        public List<string> Inputs = [];
        public string OutDir = Path.GetFullPath("restore-out");
        public bool FixOrder = true;
        public bool Stage2 = true;
        public int BudgetSeconds = SolverSettings.DefaultMaxCombatSolveSeconds;
        public int Dop = 4;
        public HashSet<string>? OnlyTags;
    }

    public static int Run(string[] args)
    {
        Options o = new();
        for (int i = 0; i < args.Length; i++)
        {
            string key = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{key} 缺少参数");
            switch (key)
            {
                case "--out": o.OutDir = Path.GetFullPath(Next()); break;
                case "--no-fix": o.FixOrder = false; o.Stage2 = false; break;
                case "--no-stage2": o.Stage2 = false; break;
                case "--budget-s": o.BudgetSeconds = int.Parse(Next()); break;
                case "--dop": o.Dop = int.Parse(Next()); break;
                case "--only": o.OnlyTags = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                default:
                    if (key.StartsWith("--", StringComparison.Ordinal))
                        throw new ArgumentException($"--restore-bundle 未知选项：{key}");
                    o.Inputs.Add(Path.GetFullPath(key));
                    break;
            }
        }
        List<string> bundles = ExpandInputs(o.Inputs, o.OnlyTags);
        if (bundles.Count == 0)
            throw new ArgumentException("没有找到对局包目录（目录下要有 replay/checkpoint.json；只接受已解开的目录，不接受 zip）");
        Directory.CreateDirectory(o.OutDir);
        Console.WriteLine($"=== --restore-bundle ({bundles.Count} 个包, fix={o.FixOrder}, stage2={o.Stage2}, budget={o.BudgetSeconds}s, dop={o.Dop}) ===");

        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        InitModLogger(Path.Combine(o.OutDir, "logs"));
        SolverSettings.ApplyForTesting(new SolverSettingsData
        {
            PerformanceMigrationVersion = SolverSettings.CurrentPerformanceMigrationVersion,
            MaxCombatSolveSeconds = o.BudgetSeconds,
            SearchMaxDegreeOfParallelism = o.Dop,
            OnlineStatisticsEnabled = false,
            SearchCompletionNotificationsEnabled = false,
        });

        int ok = 0;
        using StreamWriter summary = new(Path.Combine(o.OutDir, "results.jsonl"), append: false, new UTF8Encoding(false));
        foreach (string dir in bundles)
        {
            string tag = Path.GetFileName(dir.TrimEnd(Path.DirectorySeparatorChar));
            string outDir = Path.Combine(o.OutDir, tag);
            Directory.CreateDirectory(outDir);
            JsonObject row = RunOne(o, loop, dir, tag, outDir);
            File.WriteAllText(Path.Combine(outDir, "result.json"), row.ToJsonString(new JsonSerializerOptions { WriteIndented = true }));
            summary.WriteLine(row.ToJsonString());
            summary.Flush();
            if (row["restored"]?.GetValue<bool>() == true)
                ok++;
            Console.WriteLine($"[restore] {tag} restored={row["restored"]} turn1Piles={row["turn1PilesMatch"]} root={row["rootExported"]} req={row["hostRequestExported"]} {row["error"]}");
        }
        Console.WriteLine($"done: {ok}/{bundles.Count} restored");
        return 0;
    }

    private static List<string> ExpandInputs(List<string> inputs, HashSet<string>? only)
    {
        var list = new List<string>();
        foreach (string p in inputs)
        {
            if (File.Exists(Path.Combine(p, "replay", "checkpoint.json")))
                list.Add(p);
            else if (Directory.Exists(p))
                list.AddRange(Directory.GetDirectories(p).Where(d => File.Exists(Path.Combine(d, "replay", "checkpoint.json"))).OrderBy(d => d, StringComparer.Ordinal));
        }
        return list.Where(d => only == null || only.Contains(Path.GetFileName(d))).ToList();
    }

    private static JsonObject RunOne(Options o, MainLoopContext loop, string dir, string tag, string outDir)
    {
        var row = new JsonObject { ["tag"] = tag, ["restored"] = false, ["rootExported"] = false, ["hostRequestExported"] = false };
        BundleRestorer.Restored? r = null;
        try
        {
            r = BundleRestorer.Restore(loop, dir, o.FixOrder, outDir);
            CombatState combat = r.Combat;
            row["restored"] = true;
            row["character"] = r.CharacterId;
            row["encounter"] = r.EncounterId;
            row["report"] = r.Report.DeepClone();
            row["outcome"] = RealCombatDriver.GetLiveOutcome(combat).ToString();
            Player? me = LocalContext.GetMe(combat);
            row["phase"] = me?.PlayerCombatState?.Phase.ToString();
            row["turn"] = me?.PlayerCombatState?.TurnNumber;
            row["hasReadyTurn1"] = r.ReadyReplayStatePath != null;
            if (r.ReadyReplayStatePath != null)
            {
                bool match = BundleRestorer.Turn1PilesMatch(combat, r.ReadyReplayStatePath, out JsonObject d1);
                row["turn1PilesAfterStage1"] = d1;
                if (!match && o.Stage2)
                    row["stage2"] = BundleRestorer.FixTurn1Order(combat, r.ReadyReplayStatePath, r.ReadyRunStatePath);
                row["turn1PilesMatch"] = BundleRestorer.Turn1PilesMatch(combat, r.ReadyReplayStatePath, out JsonObject d2);
                row["turn1Piles"] = d2;
                row["recordedReplayState"] = Path.GetRelativePath(dir, r.ReadyReplayStatePath);
            }
            File.WriteAllBytes(Path.Combine(outDir, "restored-replay-state.json"), BundleRestorer.CaptureReplayStateJson(combat));
            if (r.CombatStartCapture != null && r.CombatStartReplayStatePath != null)
            {
                File.WriteAllBytes(Path.Combine(outDir, "restored-combat-start.json"), r.CombatStartCapture);
                row["recordedCombatStart"] = Path.GetRelativePath(dir, r.CombatStartReplayStatePath);
            }
            File.WriteAllText(Path.Combine(outDir, "restored-stamp.txt"), ContinuationStamp.CaptureLive(combat).StateText);

            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
            {
                row["error"] = "恢复后战斗已结束";
                return row;
            }
            ExportRoots(combat, tag, outDir, row);
        }
        catch (Exception ex)
        {
            Exception e = ex;
            while (e is TargetInvocationException or AggregateException && e.InnerException != null)
                e = e.InnerException;
            row["error"] = $"{e.GetType().Name}: {e.Message}";
        }
        finally
        {
            r?.Dispose();
            RealCombatDriver.CleanupActiveRun();
            BattleDamageTracker.Reset();
        }
        return row;
    }

    internal static void ExportRoots(CombatState combat, string tag, string outDir, JsonObject row)
    {
        Player player = LocalContext.GetMe(combat)!;
        BattleDamageSnapshot damage = BattleDamageTracker.Observe(combat);
        SolverSettingsSnapshot settings = SolverSettings.Capture();
        SolverTheftPolicy? theft = SolverController.ResolveTheftPolicy(combat);
        SearchPolicySnapshot policy = SolverController.CaptureSearchPolicy(settings, combat, includeTurnSetup: false, theftPolicy: theft);
        CombatRootSnapshot root0 = CombatRootSnapshot.Capture(combat, settings.PredictPotionReward, settings.PotionThresholds);
        int initialMonsters = root0.HotRoot.Rules.InitialEncounterMonsterCount;
        row["startHp"] = root0.HotRoot.RootState.Player.CurrentHp;
        row["startMaxHp"] = root0.HotRoot.RootState.Player.MaxHp;
        row["roomType"] = root0.EncounterRoomType?.ToString();
        row["damagePriorLoss"] = damage.HpLostSoFar;
        row["damagePotionsUsed"] = damage.PotionsUsedSoFar;
        try
        {
            (RustKernelLiveStateDto dto, _) = InCombatLiveStateCapturer.Capture(combat, damage);
            InCombatRustHostMetadata meta = InCombatLiveStateCapturer.CaptureHostMetadata(combat, initialMonsters);
            JsonObject obj = JsonSerializer.SerializeToNode(dto, RustKernelAbi.JsonOptions)!.AsObject();
            RustLockstepFuzzer.MergeHostMetadata(obj, meta);
            // 补充：DEPRECATED_RELIC（存档里认不出的遗物被原版换成的占位，无任何效果）内核没有对应 ID，导出时去掉（CaptureSupplement.cs）。
            CaptureSupplement.AugmentRelicFields(combat, obj);
            int stripped = CaptureSupplement.StripDeprecatedRelics(obj);
            if (stripped > 0) row["deprecatedRelicsStripped"] = stripped;
            File.WriteAllText(Path.Combine(outDir, "root.json"), obj.ToJsonString());
            row["rootExported"] = true;
        }
        catch (InCombatLiveCaptureUnsupportedException ex)
        {
            row["captureError"] = $"{ex.FailureCode}@{ex.FieldPath ?? "-"}";
            return;
        }
        RustKernelRequestDto? req = VersusRunner.BuildProdRequest(combat, player, damage, settings, policy, root0,
            $"restored-{tag}", out int budgetMs, out string? unsupported);
        if (req is null)
        {
            row["hostRequestError"] = $"policy_unsupported: {unsupported}";
            return;
        }
        JsonObject reqObj = JsonSerializer.SerializeToNode(req, RustKernelAbi.JsonOptions)!.AsObject();
        if (reqObj["liveState"] is JsonObject reqLive)
        {
            CaptureSupplement.AugmentRelicFields(combat, reqLive);
            CaptureSupplement.StripDeprecatedRelics(reqLive);
        }
        File.WriteAllText(Path.Combine(outDir, "host-request.json"), reqObj.ToJsonString());
        row["hostRequestExported"] = true;
        row["hostBudgetMs"] = budgetMs;
    }

    internal static void InitModLogger(string dir)
    {
        Directory.CreateDirectory(dir);
        PropertyInfo prop = typeof(Entry).GetProperty("Logger", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic)!;
        prop.GetSetMethod(nonPublic: true)!.Invoke(null, [new CombatSolverLog(dir)]);
    }
}
