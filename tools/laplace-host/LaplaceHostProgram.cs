using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using HarmonyLib;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 整局外壳的第一块（docs/LAPLACE-HOST-INPROCESS-2026-12-01.md）：进程内调 Rust 常驻句柄求解 + 进程内取内核步回放。
/// 局外流程照摸底（RunShell：从种子开局、先古之民、地图、各类房间、战后奖励），每局最多 --rooms 个房间，
/// 多局在同一进程里串起来跑；每场战斗走 LaplaceCombat 的闭环。
///
/// 参数：
///   --runs C:S,C:S,...      要跑的局（角色:种子），按顺序
///   --min-combats N         跑完 --runs 后战斗数不到 N 就再轮一遍（种子加后缀 -r2、-r3 …），直到够数
///   --rooms N               每局最多走几个房间（先古之民之后计；缺省 12，不让一局跑到首领、死亡或通关）
///   --ascension A           缺省 10
///   --solve inproc|sub      求解：常驻句柄 / 子进程 sts2 bench（缺省 inproc）
///   --replay inproc|sub     回放的内核步：sts2_rs_route_trace / 每步子进程 sts2 step-host（缺省 inproc）
///   --lib PATH              libsts2_combat_rs.dylib 的路径（inproc 必需）
///   --sts2 PATH             sts2 可执行文件（sub 必需）
///   --repo DIR              仓库根（读 tools/policy-lab/policies/prod*.json）
///   --dop N                 单场搜索并行度（缺省 1）
///   --trim-every N          每 N 场战斗后 trim 一次句柄（缺省 0 = 不 trim）
///   --gc-every N            每 N 场战斗强制全量 GC 后记一次托管堆（缺省 10）
///   --fault-test            第一场战斗时做 panic / 不支持 / 请求不合法注入
///   --keep-files            子进程模式以外也保留每场的根状态与路线
///   --static-census         第 3 局后与最后各数一次静态集合的元素个数，列出涨得最多的（排查托管堆增长）
///   --trace-full            sts2_rs_route_trace 要全量响应（缺省 compact 瘦身）
///   --out DIR
/// 必须经 tools/laplace-host/run.sh 运行（存档目录比对、游戏本体在跑就不启动）。
/// </summary>
internal static class LaplaceHostProgram
{
    static readonly JsonSerializerOptions Pretty = new() { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    static readonly JsonSerializerOptions Line = new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    static bool GcPerRun;

    public static int Main(string[] args)
    {
        List<(string ch, string seed)> runs = [];
        int minCombats = 0, rooms = 12, ascension = 10, trimEvery = 0, gcEvery = 10;
        bool census = false;
        Dictionary<string, long>? census0 = null;
        string lib = "", outDir = Path.GetFullPath("laplace-host-out"), handleConfig = "";
        for (int i = 0; i < args.Length; i++)
        {
            string k = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{k} 缺少参数");
            switch (k)
            {
                case "--runs":
                    foreach (string r in Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                    {
                        string[] p = r.Split(':');
                        runs.Add((p[0].ToUpperInvariant(), p[1]));
                    }
                    break;
                case "--min-combats": minCombats = int.Parse(Next()); break;
                case "--rooms": rooms = int.Parse(Next()); break;
                case "--ascension": ascension = int.Parse(Next()); break;
                case "--solve": LaplaceHost.Solve = Next(); break;
                case "--replay": LaplaceHost.Replay = Next(); break;
                case "--lib": lib = Path.GetFullPath(Next()); break;
                case "--sts2": LaplaceHost.Sts2 = Path.GetFullPath(Next()); break;
                case "--repo": LaplaceHost.Repo = Path.GetFullPath(Next()); break;
                case "--dop": LaplaceHost.Dop = int.Parse(Next()); break;
                case "--trim-every": trimEvery = int.Parse(Next()); break;
                case "--gc-every": gcEvery = Math.Max(1, int.Parse(Next())); break;
                case "--handle-config": handleConfig = Next(); break;
                case "--fault-test": LaplaceHost.FaultTest = true; break;
                case "--keep-files": LaplaceHost.KeepFiles = true; break;
                case "--trace-full": LaplaceHost.TraceFull = true; break;
                case "--static-census": census = true; break;
                case "--gc-per-run": GcPerRun = true; break;
                case "--out": outDir = Path.GetFullPath(Next()); break;
                default: throw new ArgumentException($"未知参数 {k}");
            }
        }
        if (runs.Count == 0) throw new ArgumentException("要给 --runs");
        if (LaplaceHost.Solve is not ("inproc" or "sub") || LaplaceHost.Replay is not ("inproc" or "sub")) throw new ArgumentException("--solve / --replay 只能是 inproc 或 sub");
        bool needLib = LaplaceHost.Solve == "inproc" || LaplaceHost.Replay == "inproc";
        if (needLib && !File.Exists(lib)) throw new ArgumentException($"找不到动态库 {lib}（--lib）");
        if (!needLib || LaplaceHost.Solve == "sub" || LaplaceHost.Replay == "sub")
            if (!File.Exists(LaplaceHost.Sts2) && (LaplaceHost.Solve == "sub" || LaplaceHost.Replay == "sub")) throw new ArgumentException($"找不到 sts2（--sts2）");
        string pol = Path.Combine(LaplaceHost.Repo, "tools/policy-lab/policies");
        LaplaceHost.PolicyNormal = File.ReadAllText(Path.Combine(pol, "prod.json")).Trim();
        LaplaceHost.PolicyBoss = File.ReadAllText(Path.Combine(pol, "prod-boss.json")).Trim();
        Directory.CreateDirectory(outDir);

        ErrorCounter err = new(Console.Error);
        Console.SetError(err);
        Process self = Process.GetCurrentProcess();
        Stopwatch boot = Stopwatch.StartNew();
        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        RustLockstepFuzzer.LaplaceInitModLogger(Path.Combine(outDir, "logs"));
        Harmony h = new("laplace.host");
        SpikeGodotGuard.Install(h);
        SpikeFidelityPatches.Install(h);
        TraceProbe.Install(h);
        RustLockstepFuzzer.InstallLaplaceCombat(h);
        RunGuards.Install(h);
        double bootMs = boot.Elapsed.TotalMilliseconds;
        Console.WriteLine($"[boot] {bootMs:F0} ms；保真补丁：{string.Join(",", SpikeFidelityPatches.Patched)}；solve={LaplaceHost.Solve} replay={LaplaceHost.Replay} dop={LaplaceHost.Dop}");

        JsonObject summary = new()
        {
            ["solve"] = LaplaceHost.Solve, ["replay"] = LaplaceHost.Replay, ["dop"] = LaplaceHost.Dop, ["rooms"] = rooms, ["ascension"] = ascension,
            ["trimEvery"] = trimEvery, ["bootMs"] = Math.Round(bootMs),
        };
        if (needLib)
        {
            Stopwatch bw = Stopwatch.StartNew();
            LaplaceHost.Bridge = new RustKernelBridge(lib, handleConfig.Length == 0 ? null : handleConfig);
            RustKernelBridge b = LaplaceHost.Bridge;
            summary["library"] = new JsonObject
            {
                ["path"] = b.LibraryPath, ["stamp"] = b.LibraryStamp(), ["abi"] = b.AbiVersion, ["residentAbi"] = b.ResidentAbiVersion,
                ["routeTraceVersion"] = b.RouteTraceVersion, ["handle"] = b.Handle, ["loadMs"] = Math.Round(bw.Elapsed.TotalMilliseconds, 2),
            };
            Console.WriteLine($"[kernel] 已加载 {b.LibraryPath}（{b.LibraryStamp()}）ABI={b.AbiVersion} residentAbi={b.ResidentAbiVersion} routeTrace={b.RouteTraceVersion} handle={b.Handle}");
        }

        // ---- 内存采样 ----
        using StreamWriter memLog = new(Path.Combine(outDir, "memory.jsonl"), false, new UTF8Encoding(false));
        using StreamWriter combatLog = new(Path.Combine(outDir, "combats.jsonl"), false, new UTF8Encoding(false));
        JsonArray trims = [];
        long rss0 = RssBytes(self);
        summary["rssAfterBootMB"] = Mb(rss0);
        LaplaceHost.AfterCombat = res =>
        {
            int n = LaplaceHost.GlobalCombats;
            combatLog.WriteLine(res.ToJsonString(Line));
            combatLog.Flush();
            JsonObject m = new() { ["combat"] = n, ["managedMB"] = Mb(GC.GetTotalMemory(false)), ["rssMB"] = Mb(RssBytes(self)) };
            if (n % gcEvery == 0)
                m["managedAfterGcMB"] = Mb(GC.GetTotalMemory(forceFullCollection: true));
            if (trimEvery > 0 && n % trimEvery == 0 && LaplaceHost.Bridge != null)
            {
                int freed = LaplaceHost.Bridge.Trim();
                m["trimFreed"] = freed;
                m["rssAfterTrimMB"] = Mb(RssBytes(self));
            }
            memLog.WriteLine(m.ToJsonString(Line));
            memLog.Flush();
            Console.WriteLine($"[combat] #{n} {res["run"]} f{res["fight"]} {res["encounter"]} {res["status"]} {res["claim"]} live={res["live"]} sum={res["summaryOk"]} " +
                $"solve={res["t"]?["solve"]}ms replay={res["t"]?["replay"]}ms(live {res["t"]?["replayLive"]} kernel {res["t"]?["replayKernel"]}) rss={m["rssMB"]}MB");
        };

        // ---- 跑局 ----
        using StreamWriter runLog = new(Path.Combine(outDir, "runs.jsonl"), false, new UTF8Encoding(false));
        int rc = 0, round = 1, runNo = 0;
        Stopwatch total = Stopwatch.StartNew();
        try
        {
            while (true)
            {
                foreach ((string ch, string seed0) in runs)
                {
                    string seed = round == 1 ? seed0 : $"{seed0}-r{round}";
                    JsonObject row = RunOne(loop, outDir, runNo++, ch, seed, ascension, rooms);
                    if (census && runNo == 3) census0 = StaticCensus.Take();
                    runLog.WriteLine(row.ToJsonString(Line));
                    runLog.Flush();
                    Console.WriteLine($"[run] {row.ToJsonString(Line)}");
                    if (minCombats > 0 && LaplaceHost.GlobalCombats >= minCombats) break;
                }
                if (minCombats <= 0 || LaplaceHost.GlobalCombats >= minCombats) break;
                round++;
            }
        }
        catch (Exception ex)
        {
            rc = 1;
            summary["fatal"] = $"{ex.GetType().Name}: {ex.Message}";
            Console.WriteLine($"[fatal] {ex}");
        }
        finally
        {
            summary["totalMs"] = Math.Round(total.Elapsed.TotalMilliseconds);
            summary["combats"] = LaplaceHost.GlobalCombats;
            summary["runs"] = runNo;
            summary["gameErrorLines"] = err.ErrorLines;
            summary["gameWarnLines"] = err.WarnLines;
            summary["fault"] = LaplaceHost.FaultResult?.DeepClone();
            summary["deathGuardAborts"] = RunGuards.Aborts;
            if (census0 != null)
            {
                List<string> grown = StaticCensus.Diff(census0, StaticCensus.Take());
                summary["staticCensusGrowth"] = new JsonArray(grown.Select(x => (JsonNode)x).ToArray());
                foreach (string g in grown) Console.WriteLine($"[census] {g}");
            }
            if (LaplaceHost.Bridge != null) summary["handleInfo"] = LaplaceHost.Bridge.Info();
            summary["rssEndMB"] = Mb(RssBytes(self));
            summary["managedEndAfterGcMB"] = Mb(GC.GetTotalMemory(forceFullCollection: true));
            File.WriteAllText(Path.Combine(outDir, "summary.json"), summary.ToJsonString(Pretty));
            try { if (RunManager.Instance.IsInProgress) RunManager.Instance.CleanUp(graceful: false); } catch { }
            LaplaceHost.Bridge?.Dispose();
            RustLockstepFuzzer.UninstallLaplaceCombat();
            h.UnpatchAll("laplace.host");
        }
        Console.WriteLine(summary.ToJsonString(Pretty));
        return rc;
    }

    /// <summary>一局：开局 → 先古之民 → 最多 rooms 个房间（照摸底 Walk，不换幕）→ 清掉这一局。</summary>
    static JsonObject RunOne(MainLoopContext loop, string outDir, int runNo, string ch, string seed, int ascension, int rooms)
    {
        string label = $"r{runNo:D3}-{ch}-{seed}";
        LaplaceHost.RunLabel = label;
        LaplaceHost.RunSolveMs = 0;
        RunGuards.ResetForNewRun();
        int combats0 = LaplaceHost.GlobalCombats;
        SpikeCombat sc = new(LaplaceHost.Sts2, LaplaceHost.Repo, Path.Combine(outDir, "work", label));
        JsonObject row = new() { ["run"] = label, ["character"] = ch, ["seed"] = seed };
        Stopwatch sw = Stopwatch.StartNew();
        RunShell shell = new(loop, sc);
        string end = "房间数到上限";
        try
        {
            shell.StartNew(ch, ascension, seed);
            if (!shell.FinishRoom()) end = "先古之民后整局结束";
            else
            {
                while (shell.RoomsEntered < rooms)
                {
                    if (RunShell.S.CurrentActIndex != 0) { end = "换幕（不应出现）"; break; }
                    shell.MoveNext();
                    if (!shell.FinishRoom()) { end = "整局结束（死亡）"; break; }
                }
            }
        }
        catch (Exception ex)
        {
            end = $"中止：{ex.GetType().Name}: {Trim(ex.Message, 200)}";
        }
        double wall = sw.Elapsed.TotalMilliseconds;
        row["end"] = end;
        row["rooms"] = shell.RoomsEntered;
        row["floor"] = SafeFloor();
        row["hp"] = SafeHp();
        row["combats"] = LaplaceHost.GlobalCombats - combats0;
        row["wallMs"] = Math.Round(wall, 1);
        row["solveMs"] = Math.Round(LaplaceHost.RunSolveMs, 1);
        row["nonSolveMs"] = Math.Round(wall - LaplaceHost.RunSolveMs, 1);
        row["nonSolveShare"] = wall > 0 ? Math.Round((wall - LaplaceHost.RunSolveMs) / wall, 4) : null;
        row["timings"] = TimingSummary(shell.Timings);
        Stopwatch cw = Stopwatch.StartNew();
        try { if (RunManager.Instance.IsInProgress) RunManager.Instance.CleanUp(graceful: false); } catch (Exception ex) { row["cleanupError"] = ex.Message; }
        shell.Dispose();
        row["cleanupMs"] = Math.Round(cw.Elapsed.TotalMilliseconds, 1);
        if (GcPerRun) row["managedAfterGcMB"] = Mb(GC.GetTotalMemory(forceFullCollection: true));
        return row;
    }

    static string SafeHp()
    {
        try { return $"{RunShell.Me.Creature.CurrentHp}/{RunShell.Me.Creature.MaxHp}"; } catch { return "?"; }
    }

    static int SafeFloor()
    {
        try { return RunShell.S.TotalFloor; } catch { return -1; }
    }

    static string Trim(string s, int n) => s.Length <= n ? s : s[..n] + "…";

    static double Mb(long b) => Math.Round(b / 1048576.0, 1);

    static long RssBytes(Process p)
    {
        p.Refresh();
        return p.WorkingSet64;
    }

    static JsonObject TimingSummary(Dictionary<string, List<double>> t)
    {
        JsonObject o = new();
        foreach ((string k, List<double> v) in t.OrderBy(kv => kv.Key, StringComparer.Ordinal))
        {
            List<double> s = v.OrderBy(x => x).ToList();
            o[k] = new JsonObject { ["n"] = s.Count, ["median"] = Math.Round(s[s.Count / 2], 2), ["total"] = Math.Round(s.Sum(), 1) };
        }
        return o;
    }

    /// <summary>把游戏日志里的 [ERROR] / [WARN] 行计数（GameBootstrap 把 Warn 以上打到标准错误）。</summary>
    sealed class ErrorCounter(TextWriter inner) : TextWriter
    {
        public int ErrorLines, WarnLines;
        public override Encoding Encoding => inner.Encoding;
        public override void Write(char value) => inner.Write(value);
        public override void WriteLine(string? value)
        {
            if (value != null)
            {
                if (value.StartsWith("[ERROR]", StringComparison.Ordinal)) ErrorLines++;
                else if (value.StartsWith("[WARN]", StringComparison.Ordinal)) WarnLines++;
            }
            inner.WriteLine(value);
        }
        public override void Flush() => inner.Flush();
    }
}
