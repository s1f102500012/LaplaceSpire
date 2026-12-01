using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 整局外壳可行性摸底的入口。子命令：
///   --probe-start            只开局（建局 + 进第一幕先古之民），打印状态后退出（第一次运行用，核对写盘）
///   --walk                   从开局一路走 --rooms N 个房间（先古之民 + 地图 + 战斗求解回放 + 奖励 + 其他房间）
///   --smoke                  整局冒烟：--characters A,B,.. --seeds N [--seed-start K] [--max-rooms N] [--dop N] [--only RUNID,..]，见 SmokeRunner
///   --branch                 B/C/D：在第 --snap-after-combats 场战斗后的地图边界存快照，验证恢复后同走法逐项相同、两条分叉互不污染、连续恢复 20 次
/// 公共参数：--seed S --character C --ascension A --sts2 PATH --repo DIR --out DIR
/// 必须经 tools/laplace-host-spike/run.sh 运行（存档目录比对）。
/// </summary>
internal static class LaplaceSpikeProgram
{
    sealed class Opt
    {
        public string Mode = "";
        public string Seed = "LAPLACE1";
        public string Character = "IRONCLAD";
        public int Ascension = 10;
        public string Sts2 = "";
        public string Repo = "";
        public string Out = Path.GetFullPath("spike-out");
        public int Rooms = 12;
        public int SnapAfterCombats = 1;
        public int SnapAfterRooms;
        public int ContinueRooms = 3;
        public int Restores = 20;
        public SmokeRunner.Opt Smoke = new();
    }

    static readonly JsonSerializerOptions Pretty = new() { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    static readonly JsonSerializerOptions Line = new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    public static int Main(string[] args)
    {
        Opt o = new();
        for (int i = 0; i < args.Length; i++)
        {
            string k = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{k} 缺少参数");
            switch (k)
            {
                case "--probe-start": case "--walk": case "--branch": case "--smoke": case "--probe-victory": o.Mode = k[2..]; break;
                case "--characters": o.Smoke.Characters = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).Select(x => x.ToUpperInvariant()).ToList(); break;
                case "--seeds": o.Smoke.SeedsPerCharacter = int.Parse(Next()); break;
                case "--seed-start": o.Smoke.SeedStart = int.Parse(Next()); break;
                case "--max-rooms": o.Smoke.MaxRooms = int.Parse(Next()); break;
                case "--dop": o.Smoke.Dop = int.Parse(Next()); break;
                case "--only": o.Smoke.Only = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                case "--seed": o.Seed = Next(); break;
                case "--character": o.Character = Next().ToUpperInvariant(); break;
                case "--ascension": o.Ascension = int.Parse(Next()); break;
                case "--sts2": o.Sts2 = Path.GetFullPath(Next()); break;
                case "--repo": o.Repo = Path.GetFullPath(Next()); break;
                case "--out": o.Out = Path.GetFullPath(Next()); break;
                case "--rooms": o.Rooms = int.Parse(Next()); break;
                case "--snap-after-combats": o.SnapAfterCombats = int.Parse(Next()); break;
                case "--snap-after-rooms": o.SnapAfterRooms = int.Parse(Next()); break;
                case "--continue-rooms": o.ContinueRooms = int.Parse(Next()); break;
                case "--restores": o.Restores = int.Parse(Next()); break;
                case "--no-fix-can-modify": RunSnapshot.FixCanModify = false; break;
                case "--no-restore-progress": RunSnapshot.RestoreProgress = false; break;
                case "--no-fast-forward-ids": RunSnapshot.FastForwardIds = false; break;
                default: throw new ArgumentException($"未知参数 {k}");
            }
        }
        if (o.Mode == "") throw new ArgumentException("要给 --probe-start / --walk / --branch 之一");
        Directory.CreateDirectory(o.Out);

        ErrorCounter err = new(Console.Error);
        Console.SetError(err);
        Stopwatch boot = Stopwatch.StartNew();
        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        RustLockstepFuzzer.SpikeInitModLogger(Path.Combine(o.Out, "logs"));
        Harmony h = new("laplace.host.spike");
        SpikeGodotGuard.Install(h);
        SpikeFidelityPatches.Install(h);
        TraceProbe.Install(h);
        Console.WriteLine($"[boot] {boot.Elapsed.TotalMilliseconds:F0} ms；保真补丁：{string.Join(",", SpikeFidelityPatches.Patched)}");
        if (o.Mode is "smoke" or "probe-victory")
        {
            o.Smoke.Sts2 = o.Sts2;
            o.Smoke.Repo = o.Repo;
            o.Smoke.Out = o.Out;
            o.Smoke.Ascension = o.Ascension;
            int src = 1;
            try { src = o.Mode == "smoke" ? SmokeRunner.Run(o.Smoke, loop, h) : SmokeRunner.ProbeVictory(o.Smoke, loop, h, o.Character, o.Seed); }
            catch (Exception ex) { Console.WriteLine($"[fatal] {ex}"); }
            finally
            {
                try { if (RunManager.Instance.IsInProgress) RunManager.Instance.CleanUp(graceful: false); } catch { }
                h.UnpatchAll("laplace.host.spike");
                Console.WriteLine($"[smoke] 游戏日志 [ERROR] {err.ErrorLines} 行、[WARN] {err.WarnLines} 行");
            }
            return src;
        }

        SpikeCombat combat = new(o.Sts2, o.Repo, Path.Combine(o.Out, "work"));
        using RunShell shell = new(loop, combat);
        JsonObject summary = new() { ["mode"] = o.Mode, ["seed"] = o.Seed, ["character"] = o.Character, ["ascension"] = o.Ascension, ["bootMs"] = Math.Round(boot.Elapsed.TotalMilliseconds) };
        int rc = 0;
        try
        {
            switch (o.Mode)
            {
                case "probe-start": ProbeStart(o, shell, summary); break;
                case "walk": Walk(o, shell, summary); break;
                case "branch": Branch(o, shell, summary); break;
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
            summary["gameErrorLines"] = err.ErrorLines;
            summary["gameWarnLines"] = err.WarnLines;
            summary["timings"] = TimingSummary(shell.Timings);
            File.WriteAllText(Path.Combine(o.Out, "summary.json"), summary.ToJsonString(Pretty));
            using (StreamWriter w = new(Path.Combine(o.Out, "trace.jsonl"), false, new UTF8Encoding(false)))
                foreach (JsonObject t in shell.Trace) w.WriteLine(t.ToJsonString(Line));
            try { if (RunManager.Instance.IsInProgress) RunManager.Instance.CleanUp(graceful: false); } catch { }
            h.UnpatchAll("laplace.host.spike");
        }
        Console.WriteLine(summary.ToJsonString(Pretty));
        return rc;
    }

    // ---------------- A1 ----------------

    static void ProbeStart(Opt o, RunShell shell, JsonObject summary)
    {
        shell.StartNew(o.Character, o.Ascension, o.Seed);
        var s = RunShell.S;
        var ev = s.CurrentRoom is EventRoom ? RunManager.Instance.EventSynchronizer.GetLocalEvent() : null;
        summary["room"] = s.CurrentRoom?.GetType().Name;
        summary["event"] = ev?.Id.Entry;
        summary["eventOptions"] = ev == null ? null : new JsonArray(ev.CurrentOptions.Select(x => (JsonNode)x.TextKey).ToArray());
        summary["hp"] = $"{RunShell.Me.Creature.CurrentHp}/{RunShell.Me.Creature.MaxHp}";
        summary["deck"] = RunShell.DeckBrief();
        summary["relics"] = string.Join(",", RunShell.Me.Relics.Select(r => r.Id.Entry));
        summary["mapRows"] = s.Map.GetRowCount();
        summary["rng"] = RunShell.RngCounters();
        summary["shouldSave"] = RunManager.Instance.ShouldSave;
    }

    // ---------------- A ----------------

    static void Walk(Opt o, RunShell shell, JsonObject summary)
    {
        shell.StartNew(o.Character, o.Ascension, o.Seed);
        JsonArray rooms = [];
        bool alive = Step(shell, rooms, "Neow", () => shell.FinishRoom());
        int act = 0;
        while (alive && shell.RoomsEntered < o.Rooms)
        {
            if (RunShell.S.CurrentActIndex != act)
            {
                // 换幕后新一幕的开场先古之民房（EnterAct 自动进入）
                act = RunShell.S.CurrentActIndex;
                alive = Step(shell, rooms, $"第{act + 1}幕开场", () => shell.FinishRoom());
                continue;
            }
            alive = Step(shell, rooms, null, () =>
            {
                shell.MoveNext();
                return shell.FinishRoom();
            });
        }
        summary["rooms"] = rooms;
        summary["final"] = new JsonObject
        {
            ["hp"] = $"{RunShell.Me.Creature.CurrentHp}/{RunShell.Me.Creature.MaxHp}", ["gold"] = RunShell.Me.Gold,
            ["floor"] = RunShell.S.TotalFloor, ["deck"] = RunShell.DeckBrief(),
            ["relics"] = string.Join(",", RunShell.Me.Relics.Select(r => r.Id.Entry)),
            ["potions"] = string.Join(",", RunShell.Me.Potions.Select(p => p.Id.Entry)),
            ["gameOver"] = RunShell.S.IsGameOver, ["combatsWon"] = SpikeUiFlows.CombatsWon,
        };
    }

    static bool Step(RunShell shell, JsonArray rooms, string? label, Func<bool> f)
    {
        int traceStart = shell.Trace.Count;
        Stopwatch sw = Stopwatch.StartNew();
        JsonObject row = new();
        bool ok;
        try
        {
            ok = f();
            row["result"] = ok ? "过" : "整局结束";
        }
        catch (Exception ex)
        {
            ok = false;
            row["result"] = "不能过";
            row["error"] = $"{ex.GetType().Name}: {ex.Message}";
            Console.WriteLine($"[room-error] {ex}");
        }
        var enter = shell.Trace.Skip(traceStart).FirstOrDefault(t => t["kind"]?.GetValue<string>() == "enter");
        row["label"] = label ?? $"{enter?["pointType"]}→{enter?["roomType"]}";
        row["encounter"] = enter?["encounter"]?.DeepClone();
        row["event"] = enter?["event"]?.DeepClone() ?? shell.Trace.Skip(traceStart).FirstOrDefault(t => t["kind"]?.GetValue<string>() == "event_option")?["event"]?.DeepClone();
        row["ms"] = Math.Round(sw.Elapsed.TotalMilliseconds);
        row["hp"] = SafeHp();
        row["combat"] = shell.Trace.Skip(traceStart).FirstOrDefault(t => t["kind"]?.GetValue<string>() == "combat")?.DeepClone();
        rooms.Add(row);
        Console.WriteLine($"[room] {row.ToJsonString(Line)}");
        return ok;
    }

    static string SafeHp()
    {
        try { return $"{RunShell.Me.Creature.CurrentHp}/{RunShell.Me.Creature.MaxHp}"; } catch { return "?"; }
    }

    // ---------------- B / C / D ----------------

    static readonly HashSet<string> TraceIgnore = ["seq", "solve", "nodes", "claim", "stepHostCalls"];

    static List<string> TraceKeys(IEnumerable<JsonObject> t) => t.Select(x =>
    {
        JsonObject c = (JsonObject)x.DeepClone();
        foreach (string k in TraceIgnore) c.Remove(k);
        return c.ToJsonString(Line);
    }).ToList();

    /// <summary>从当前地图边界继续走 n 个房间，返回这段的轨迹与每个房间结束时的指纹。</summary>
    static (List<JsonObject> trace, List<string> fps, bool alive) Continue(RunShell shell, int n)
    {
        int start = shell.Trace.Count;
        List<string> fps = [];
        bool alive = true;
        for (int i = 0; i < n && alive; i++)
        {
            shell.MoveNext();
            alive = shell.FinishRoom();
            fps.Add(alive ? RunSnapshot.Fingerprint() : "dead");
        }
        return (shell.Trace.Skip(start).Select(x => (JsonObject)x.DeepClone()).ToList(), fps, alive);
    }

    static JsonObject CompareLines(string name, (List<JsonObject> trace, List<string> fps, bool alive) a, (List<JsonObject> trace, List<string> fps, bool alive) b)
    {
        List<string> ka = TraceKeys(a.trace), kb = TraceKeys(b.trace);
        int firstDiff = -1;
        for (int i = 0; i < Math.Max(ka.Count, kb.Count); i++)
            if (i >= ka.Count || i >= kb.Count || ka[i] != kb[i]) { firstDiff = i; break; }
        JsonObject r = new()
        {
            ["name"] = name, ["traceEntries"] = $"{ka.Count} vs {kb.Count}", ["traceIdentical"] = firstDiff < 0,
            ["fingerprintsIdentical"] = a.fps.SequenceEqual(b.fps), ["rooms"] = a.fps.Count,
        };
        if (firstDiff >= 0)
        {
            r["firstDiffIndex"] = firstDiff;
            r["a"] = firstDiff < ka.Count ? ka[firstDiff] : null;
            r["b"] = firstDiff < kb.Count ? kb[firstDiff] : null;
        }
        for (int i = 0; i < Math.Min(a.fps.Count, b.fps.Count); i++)
            if (a.fps[i] != b.fps[i])
            {
                r["fingerprintDiffRoom"] = i;
                r["fingerprintDiff"] = DiffSummary(RunSnapshot.DiffFingerprints(a.fps[i], b.fps[i]));
                break;
            }
        return r;
    }

    static void Branch(Opt o, RunShell shell, JsonObject summary)
    {
        shell.StartNew(o.Character, o.Ascension, o.Seed);
        if (!shell.FinishRoom()) throw new InvalidOperationException("先古之民后整局结束");
        // 走到第 SnapAfterCombats 场战斗打完、奖励领完、回到地图
        int guard = 0;
        while (o.SnapAfterRooms > 0 ? shell.RoomsEntered < o.SnapAfterRooms : SpikeUiFlows.CombatsWon < o.SnapAfterCombats)
        {
            if (++guard > 20) throw new InvalidOperationException("20 个房间内没打够战斗");
            shell.MoveNext();
            if (!shell.FinishRoom()) throw new InvalidOperationException("快照前整局结束");
        }
        RunSnapshot snap = shell.Time("快照保存", () => RunSnapshot.Take(shell));
        string fpS = RunSnapshot.Fingerprint();
        File.WriteAllText(Path.Combine(o.Out, "snapshot.save.json"), snap.SaveJson);
        summary["snapshot"] = new JsonObject
        {
            ["floor"] = RunShell.S.TotalFloor, ["room"] = RunShell.S.CurrentRoom?.GetType().Name, ["bytes"] = snap.SaveJson.Length,
            ["mapDecisions"] = snap.MapDecisions, ["cardRewards"] = snap.CardRewards, ["rng"] = RunShell.RngCounters(),
            ["ids"] = $"action={snap.NextActionId} hook={snap.NextHookId} choice=[{string.Join(",", snap.ChoiceIds)}] reward=[{string.Join(",", snap.RewardIds)}] mapGen={snap.MapGenerationCount}",
        };
        SpikePolicy basePolicy = shell.Policy.Clone();

        // ---- B：L0 不经存取直接走；L1 恢复后同样走 ----
        var l0 = Continue(shell, o.ContinueRooms);
        var mapPickL0 = l0.trace.FirstOrDefault(t => t["kind"]?.GetValue<string>() == "enter");
        shell.Time("快照恢复", () => snap.Restore(shell));
        string fpRestored = RunSnapshot.Fingerprint();
        List<string> restoreDiff = RunSnapshot.DiffFingerprints(fpS, fpRestored);
        shell.Policy = basePolicy.Clone();
        var l1 = Continue(shell, o.ContinueRooms);
        JsonObject b = CompareLines("B: L0(不存取) vs L1(恢复后同走法)", l0, l1);
        b["restoredFingerprintEqualsSnapshot"] = restoreDiff.Count == 0;
        if (restoreDiff.Count > 0) b["restoreDiff"] = DiffSummary(restoreDiff);
        summary["B"] = b;

        // ---- C：分叉 b（改地图选择与卡牌奖励），再走一次 a，看 a 是否与 L0 相同 ----
        int d0 = snap.MapDecisions;
        int optCount = mapPickL0?["options"]?.AsArray().Count ?? 1;
        int pick0 = mapPickL0?["pick"]?.GetValue<int>() ?? 0;
        shell.Time("快照恢复", () => snap.Restore(shell));
        shell.Policy = basePolicy.Clone();
        if (optCount > 1) shell.Policy.MapPickAt[d0] = (pick0 + 1) % optCount;
        shell.Policy.CardPickAt[snap.CardRewards] = 1;
        var lb = Continue(shell, o.ContinueRooms);
        shell.Time("快照恢复", () => snap.Restore(shell));
        shell.Policy = basePolicy.Clone();
        var la2 = Continue(shell, o.ContinueRooms);
        JsonObject c = new()
        {
            ["branchB_mapPick"] = optCount > 1 ? (pick0 + 1) % optCount : null,
            ["branchB_cardPick"] = 1,
            ["A_vs_B"] = CompareLines("分叉 a(L0) vs 分叉 b", l0, lb),
            ["A_after_B_vs_L0"] = CompareLines("b 之后再走 a vs L0", l0, la2),
            ["branchB_enter"] = lb.trace.FirstOrDefault(t => t["kind"]?.GetValue<string>() == "enter")?.DeepClone(),
        };

        // ---- C：同一进程连续恢复 N 次 ----
        JsonArray mem = [];
        int fpOk = 0;
        Process self = Process.GetCurrentProcess();
        for (int i = 0; i < o.Restores; i++)
        {
            shell.Time("快照恢复", () => snap.Restore(shell));
            shell.Time("快照保存", () => RunSnapshot.Take(shell));
            shell.Time("指纹（ToSave+JSON）", () => RunSnapshot.Fingerprint());
            string fpi = RunSnapshot.Fingerprint();
            if (fpi == fpS) fpOk++;
            else if (i == 0) summary["restoreLoopFirstDiff"] = DiffSummary(RunSnapshot.DiffFingerprints(fpS, fpi));
            if (i % 5 == 4 || i == 0)
            {
                long managed = GC.GetTotalMemory(forceFullCollection: true);
                self.Refresh();
                mem.Add($"#{i + 1} managed={managed / 1048576.0:F1}MB ws={self.WorkingSet64 / 1048576.0:F1}MB");
            }
        }
        // 最后一次恢复后再走同样的房间，看是否仍与 L0 相同
        shell.Policy = basePolicy.Clone();
        var laN = Continue(shell, o.ContinueRooms);
        c["repeatedRestores"] = new JsonObject
        {
            ["count"] = o.Restores, ["fingerprintEqualsSnapshot"] = fpOk, ["memory"] = mem,
            ["after_vs_L0"] = CompareLines($"连续恢复 {o.Restores} 次后再走 vs L0", l0, laN),
        };
        summary["C"] = c;

        // ---- E 的实测对照：同一场战斗用两种求解档打（过程不同），比较战后奖励 ----
        if (optCount > 1)
        {
            JsonObject e = new();
            List<JsonObject> one;
            foreach ((string tag, List<string> extra) in new[] { ("prod", new List<string>()), ("weak", new List<string> { "--beam", "2", "--nodes", "300" }) })
            {
                shell.Time("快照恢复", () => snap.Restore(shell));
                shell.Policy = basePolicy.Clone();
                shell.Policy.MapPickAt[d0] = (pick0 + 1) % optCount;
                shell.Combat.ExtraBenchArgs = extra;
                one = Continue(shell, 1).trace;
                shell.Combat.ExtraBenchArgs = [];
                JsonObject? cb = one.FirstOrDefault(t => t["kind"]?.GetValue<string>() == "combat");
                JsonObject? rw = one.FirstOrDefault(t => t["kind"]?.GetValue<string>() == "rewards");
                JsonObject? cr = one.FirstOrDefault(t => t["kind"]?.GetValue<string>() == "card_reward");
                e[tag] = new JsonObject
                {
                    ["encounter"] = cb?["encounter"]?.DeepClone(), ["routeSteps"] = cb?["routeSteps"]?.DeepClone(), ["endHp"] = cb?["endHp"]?.DeepClone(),
                    ["rewardsOffered"] = rw?["offered"]?.DeepClone(), ["cardReward"] = cr?["cards"]?.DeepClone(), ["rngAfterRewards"] = rw?["rng"]?.DeepClone(),
                };
            }
            e["sameRewards"] = e["prod"]!["rewardsOffered"]!.ToJsonString() == e["weak"]!["rewardsOffered"]!.ToJsonString()
                && e["prod"]!["cardReward"]?.ToJsonString() == e["weak"]!["cardReward"]?.ToJsonString();
            summary["E_rewardsVsCombatPlay"] = e;
        }
        summary["fightsSolved"] = combatSolved(shell);
    }

    /// <summary>差异按路径类归并（数组下标换成 [*]），每类给次数和第一条样例。</summary>
    static JsonObject DiffSummary(List<string> diffs)
    {
        JsonObject o = new() { ["total"] = diffs.Count };
        foreach (var g in diffs.GroupBy(d => System.Text.RegularExpressions.Regex.Replace(d.Split(':')[0].Split(' ')[0], @"\[\d+\]", "[*]")))
            o[g.Key] = $"{g.Count()} 处；例 {g.First()}";
        return o;
    }

    static int combatSolved(RunShell shell) => shell.Trace.Count(t => t["kind"]?.GetValue<string>() == "combat" && t["solve"]?.GetValue<string>() == "bench");

    // ---------------- 汇总 ----------------

    static JsonObject TimingSummary(Dictionary<string, List<double>> t)
    {
        JsonObject o = new();
        foreach ((string k, List<double> v) in t.OrderBy(kv => kv.Key, StringComparer.Ordinal))
        {
            List<double> s = v.OrderBy(x => x).ToList();
            o[k] = new JsonObject
            {
                ["n"] = s.Count, ["median"] = Math.Round(s[s.Count / 2], 1), ["min"] = Math.Round(s[0], 1), ["max"] = Math.Round(s[^1], 1),
                ["total"] = Math.Round(s.Sum(), 1),
            };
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
