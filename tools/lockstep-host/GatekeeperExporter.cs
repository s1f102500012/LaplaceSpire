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
/// 守门语料导出（--export-gatekeeper）：用与 --lockstep 相同的场景生成（种子、phase、场次切片），
/// 每场只开战到第 1 回合可操作，不执行任何动作，导出两种形式：
///   roots/&lt;名&gt;.json          LiveStateJson + 宿主元数据（与 --lockstep --export-roots 同一写法），另补 actIndex/mapCol/mapRow；sts2 solve / bench 读
///   host-requests/&lt;名&gt;.json  sts2 solve-host 的完整请求（同 --restore-bundle：生产配置策略、模组默认设置下的预算）
/// 每场一行写进 OUT/rows.jsonl（角色、遭遇、房间类型、进阶、怪物数、导出状态）。
/// 存档层同上游宿主（纯内存存档）；模组日志写到 OUT/logs。
/// </summary>
internal static class GatekeeperExporter
{
    public static int Run(string[] args)
    {
        int fights = 50, seed = 4026, maxTurns = 30, start = 0, count = -1, budget = 30, dop = 4;
        string phase = "all";
        string outDir = Path.GetFullPath("gatekeeper-out");
        for (int i = 0; i < args.Length; i++)
        {
            string key = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{key} 缺少参数");
            switch (key)
            {
                case "--fights": fights = int.Parse(Next()); break;
                case "--seed": seed = int.Parse(Next()); break;
                case "--phase": phase = Next().ToLowerInvariant(); break;
                case "--max-turns": maxTurns = int.Parse(Next()); break;
                case "--fight-start": start = int.Parse(Next()); break;
                case "--fight-count": count = int.Parse(Next()); break;
                case "--budget-s": budget = int.Parse(Next()); break;
                case "--dop": dop = int.Parse(Next()); break;
                case "--out": outDir = Path.GetFullPath(Next()); break;
                default: throw new ArgumentException($"--export-gatekeeper 未知选项：{key}");
            }
        }
        Directory.CreateDirectory(Path.Combine(outDir, "roots"));
        Directory.CreateDirectory(Path.Combine(outDir, "host-requests"));
        string tmp = Path.Combine(outDir, "work");
        Directory.CreateDirectory(tmp);

        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        RestoreRunner.InitModLogger(Path.Combine(outDir, "logs"));
        SolverSettings.ApplyForTesting(new SolverSettingsData
        {
            PerformanceMigrationVersion = SolverSettings.CurrentPerformanceMigrationVersion,
            MaxCombatSolveSeconds = budget,
            SearchMaxDegreeOfParallelism = dop,
            OnlineStatisticsEnabled = false,
            SearchCompletionNotificationsEnabled = false,
        });

        List<FuzzScenarioSpec> all = FuzzScenarioGenerator.Generate(fights, seed, phase, maxTurns);
        start = Math.Min(start, all.Count);
        count = count < 0 ? all.Count - start : Math.Min(count, all.Count - start);
        using StreamWriter rows = new(Path.Combine(outDir, "rows.jsonl"), append: true, new UTF8Encoding(false));
        int ok = 0;
        for (int f = start; f < start + count; f++)
        {
            FuzzScenarioSpec spec = all[f];
            string name = $"s{seed}-{phase}-f{f:D3}";
            JsonObject row = new()
            {
                ["file"] = name + ".json", ["seed"] = seed, ["phase"] = phase, ["fight"] = f, ["tag"] = spec.Tag,
                ["scenarioPhase"] = spec.Phase, ["character"] = spec.Setup.CharacterId, ["encounter"] = spec.Setup.EncounterId,
                ["gameMode"] = spec.Setup.GameMode.ToString(), ["dominion"] = spec.Setup.DominionId, ["ascension"] = spec.Setup.Ascension,
            };
            try
            {
                foreach (string p in Directory.GetFiles(tmp)) File.Delete(p);
                BattleDamageTracker.Reset();
                CombatState combat = RealCombatDriver.StartCombat(loop, spec.Setup);
                if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
                {
                    row["error"] = "开局即结束";
                }
                else
                {
                    InCombatRustHostMetadata meta = InCombatLiveStateCapturer.CaptureHostMetadata(combat);
                    row["actIndex"] = meta.ActIndex;
                    row["mapCol"] = meta.MapCol;
                    row["mapRow"] = meta.MapRow;
                    row["monsters"] = meta.InitialEncounterMonsterCount;
                    row["totalFloor"] = meta.TotalFloor;
                    RestoreRunner.ExportRoots(combat, name, tmp, row);
                    string rootTmp = Path.Combine(tmp, "root.json");
                    if (File.Exists(rootTmp))
                    {
                        JsonObject obj = JsonNode.Parse(File.ReadAllText(rootTmp))!.AsObject();
                        // LiveStateJson 的三个可选字段（snapshot.rs），sts2 solve / bench 导入时写进静态上下文
                        obj["actIndex"] = meta.ActIndex;
                        obj["mapCol"] = meta.MapCol;
                        obj["mapRow"] = meta.MapRow;
                        File.WriteAllText(Path.Combine(outDir, "roots", name + ".json"), obj.ToJsonString());
                    }
                    string reqTmp = Path.Combine(tmp, "host-request.json");
                    if (File.Exists(reqTmp))
                        File.Copy(reqTmp, Path.Combine(outDir, "host-requests", name + ".json"), overwrite: true);
                    if (row["rootExported"]?.GetValue<bool>() == true) ok++;
                }
            }
            catch (Exception ex)
            {
                Exception e = ex;
                while (e is System.Reflection.TargetInvocationException or AggregateException && e.InnerException != null)
                    e = e.InnerException;
                row["error"] = $"{e.GetType().Name}: {e.Message}";
            }
            finally
            {
                RealCombatDriver.CleanupActiveRun();
                BattleDamageTracker.Reset();
            }
            rows.WriteLine(row.ToJsonString());
            rows.Flush();
        }
        Console.WriteLine($"[gatekeeper] seed={seed} phase={phase} [{start},{start + count}) roots={ok}");
        return 0;
    }
}
