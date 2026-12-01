using System.Diagnostics;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Platform;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.Metrics;
using MegaCrit.Sts2.Core.Saves;

namespace OfflineSearchHarness;

/// <summary>
/// 整局冒烟（--smoke）：每个角色若干个固定种子，从开局一路打到角色死亡或打完最后的首领（或房间数上限 / 外壳过不去 / 内核不支持 /
/// 对不上后无法继续）。每场战斗走 SmokeFight（语料、生产配置求解、回放与终局摘要比较、在线重解）。
/// 逐局、逐场结果追加到 OUT/runs.jsonl、OUT/fights.jsonl；OUT/started.txt 记已开始的局，续跑时跳过已结束的局，
/// 开始了却没有结束记录的局（进程崩溃）记为「宿主崩溃」不再重跑。
/// </summary>
internal static class SmokeRunner
{
    internal sealed class Opt
    {
        public List<string> Characters = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER"];
        public int SeedsPerCharacter = 1;
        public int SeedStart = 1;
        public int Ascension = 10;
        public int MaxRooms = 80;
        public int Dop = 4;
        public string Sts2 = "";
        public string Repo = "";
        public string Out = "";
        public HashSet<string>? Only;
    }

    static readonly JsonSerializerOptions Line = new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    public static int Run(Opt o, MainLoopContext loop, Harmony h)
    {
        Directory.CreateDirectory(o.Out);
        SmokeWriteGuard.Install(h);
        RustLockstepFuzzer.SmokeInstallEndPatch();
        string runsPath = Path.Combine(o.Out, "runs.jsonl"), fightsPath = Path.Combine(o.Out, "fights.jsonl"), startedPath = Path.Combine(o.Out, "started.txt");
        HashSet<string> done = ReadIds(runsPath, "runId");
        HashSet<string> started = File.Exists(startedPath) ? File.ReadAllLines(startedPath).Where(l => l.Length > 0).ToHashSet() : [];
        using StreamWriter runs = new(runsPath, append: true, new UTF8Encoding(false));
        using StreamWriter fights = new(fightsPath, append: true, new UTF8Encoding(false));
        // 崩溃过的局补一条结束记录（不重跑）
        foreach (string id in started.Where(id => !done.Contains(id)))
        {
            runs.WriteLine(new JsonObject { ["runId"] = id, ["end"] = "宿主崩溃", ["reason"] = "上次运行在这一局中途退出（段错误 / 原生陷阱 / 被杀），续跑时不重跑" }.ToJsonString(Line));
            done.Add(id);
        }
        runs.Flush();
        string bootProgress = JsonSerializer.Serialize(SaveManager.Instance.Progress.ToSerializable(), JsonSerializationUtility.GetTypeInfo<SerializableProgress>());
        Console.WriteLine($"[smoke] 角色 {string.Join(",", o.Characters)} × {o.SeedsPerCharacter} 种子，已完成 {done.Count} 局，out={o.Out}");
        Console.WriteLine($"[smoke] 可用角色：{string.Join(",", ModelDb.AllCharacters.Select(c => c.Id.Entry))}");
        Stopwatch total = Stopwatch.StartNew();
        int ran = 0;
        // 种子在外层：先每个角色各跑第 1 个种子，再第 2 个……中途停下时各角色的局数接近
        for (int i = o.SeedStart; i < o.SeedStart + o.SeedsPerCharacter; i++)
        {
            foreach (string ch in o.Characters)
            {
                string runId = $"SMOKE-{ch}-{i:D2}";
                if (done.Contains(runId) || (o.Only != null && !o.Only.Contains(runId))) continue;
                File.AppendAllText(startedPath, runId + "\n");
                JsonObject row = RunOne(o, loop, ch, runId, bootProgress, f => { fights.WriteLine(f.ToJsonString(Line)); fights.Flush(); });
                runs.WriteLine(row.ToJsonString(Line));
                runs.Flush();
                ran++;
                Console.WriteLine($"[smoke-run] {row.ToJsonString(Line)}");
                Console.WriteLine($"[smoke] 已跑 {ran} 局，用时 {total.Elapsed.TotalSeconds:F0}s；写盘拦截 {SmokeWriteGuard.Hits}");
            }
        }
        RustLockstepFuzzer.SmokeUninstallEndPatch();
        Console.WriteLine($"[smoke] 完成 {ran} 局，用时 {total.Elapsed.TotalSeconds:F0}s；写盘拦截 {SmokeWriteGuard.Hits}");
        return 0;
    }

    /// <summary>
    /// 通关分支的定向探针（冒烟批里没有自然通关时用）：开局、过先古之民后直接 EnterAct(最后一幕)，再调 EnterNextAct——
    /// 与打完最后的首领、领完奖励后 ActChangeSynchronizer 调的是同一个入口；最后一幕时它进 TheArchitect 事件房，
    /// 外壳照常处理事件（选项 → TheArchitect.WinRun → RunManager.WinRun → OnEnded(胜) → 杀死全部玩家）。
    /// 不经过最后一幕的首领战；只验证「整局胜利」这一段原版做了什么、外壳要补什么、有没有写盘。
    /// </summary>
    public static int ProbeVictory(Opt o, MainLoopContext loop, Harmony h, string character, string seed)
    {
        Directory.CreateDirectory(o.Out);
        SmokeWriteGuard.Install(h);
        SpikeCombat combat = new(o.Sts2, o.Repo, Path.Combine(o.Out, "work-victory"));
        RunShell shell = new(loop, combat) { Policy = new SpikePolicy { Smoke = true } };
        JsonObject row = new() { ["probe"] = "victory", ["character"] = character, ["seed"] = seed };
        try
        {
            shell.StartNew(character, o.Ascension, seed);
            shell.FinishRoom();
            int last = RunShell.S.Acts.Count - 1;
            shell.RunTask(RunManager.Instance.EnterAct(last), $"EnterAct({last})");
            shell.Settle("进最后一幕后");
            row["actBefore"] = RunShell.S.CurrentActIndex;
            row["roomBefore"] = RunShell.S.CurrentRoom?.GetType().Name;
            shell.RunTask(RunManager.Instance.EnterNextAct(), "EnterNextAct（最后一幕）");
            shell.Settle("EnterNextAct 后");
            var st = RunShell.S;
            row["room"] = st.CurrentRoom?.GetType().Name;
            row["isVictoryRoom"] = st.CurrentRoom?.IsVictoryRoom ?? false;
            row["event"] = st.CurrentRoom is EventRoom ? RunManager.Instance.EventSynchronizer.GetLocalEvent()?.Id.Entry : null;
            bool alive = shell.FinishRoom();
            st = RunShell.S;
            row["finishRoomReturned"] = alive;
            row["hasRunEnded"] = RunManager.Instance.HasRunEnded;
            row["isGameOver"] = st.IsGameOver;
            row["playerHp"] = st.Players[0].Creature.CurrentHp;
            row["shouldSave"] = RunManager.Instance.ShouldSave;
            row["victory"] = RunManager.Instance.HasRunEnded && (st.CurrentRoom?.IsVictoryRoom ?? false);
        }
        catch (Exception ex)
        {
            row["error"] = $"{ex.GetType().Name}: {ex.Message}";
            Console.WriteLine($"[probe-victory] {ex}");
        }
        row["writeGuardHits"] = new JsonArray(SmokeWriteGuard.HitNames.Select(x => (JsonNode)x).ToArray());
        row["trace"] = new JsonArray(shell.Trace.Select(t => (JsonNode)t.DeepClone()).ToArray());
        File.WriteAllText(Path.Combine(o.Out, "probe-victory.json"), row.ToJsonString(new JsonSerializerOptions { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }));
        Console.WriteLine($"[probe-victory] {row.ToJsonString(Line)}");
        shell.Dispose();
        CleanUpRun(loop);
        return row["error"] == null ? 0 : 1;
    }

    static HashSet<string> ReadIds(string path, string key)
    {
        HashSet<string> s = [];
        if (!File.Exists(path)) return s;
        foreach (string l in File.ReadLines(path))
        {
            if (l.Trim().Length == 0) continue;
            try { if (JsonNode.Parse(l)?[key]?.GetValue<string>() is { } v) s.Add(v); } catch (JsonException) { }
        }
        return s;
    }

    static JsonObject RunOne(Opt o, MainLoopContext loop, string ch, string runId, string bootProgress, Action<JsonObject> onFight)
    {
        Stopwatch sw = Stopwatch.StartNew();
        string seed = runId;
        // 每局从启动时的进度状态开始（「首次见到」只影响图鉴字段，但让每局结果与批内次序无关）
        CleanUpRun(loop);
        SaveManager.Instance.Progress = ProgressState.FromSerializable(
            JsonSerializer.Deserialize(bootProgress, JsonSerializationUtility.GetTypeInfo<SerializableProgress>())!,
            new MegaCrit.Sts2.Core.Saves.Validation.DeserializationContext());
        SpikeUiFlows.CombatsWon = 0;
        int fightsN = 0, fightsWon = 0, mismatchFights = 0, resolves = 0;
        string? lastEncounter = null;
        int lastFightStartHp = 0;
        SmokeContext ctx = new()
        {
            RunId = runId, Character = ch, Seed = seed, Ascension = o.Ascension, Dop = o.Dop,
            RootsDir = Path.Combine(o.Out, "roots", runId), MismatchDir = Path.Combine(o.Out, "mismatch", runId),
            OnFight = f =>
            {
                fightsN++;
                if (f["liveWon"]?.GetValue<bool>() == true) fightsWon++;
                if (f["mismatch"] is JsonArray m && m.Count > 0) mismatchFights++;
                resolves += f["resolves"]?.GetValue<int>() ?? 0;
                lastEncounter = f["encounter"]?.GetValue<string>();
                lastFightStartHp = f["startHp"]?.GetValue<int>() ?? 0;
                onFight(f);
            },
        };
        SpikeCombat combat = new(o.Sts2, o.Repo, Path.Combine(o.Out, "work", runId)) { Smoke = ctx, UseCache = false };
        JsonObject row = new() { ["runId"] = runId, ["character"] = ch, ["seed"] = seed, ["ascension"] = o.Ascension };
        RunShell shell = new(loop, combat) { Policy = new SpikePolicy { Smoke = true } };
        string end = "?";
        string? reason = null;
        try
        {
            shell.StartNew(ch, o.Ascension, seed);
            row["acts"] = new JsonArray(RunShell.S.Acts.Select(a => (JsonNode)a.Id.Entry).ToArray());
            bool alive = shell.FinishRoom();
            int act = 0;
            while (alive)
            {
                if (RunShell.S.CurrentActIndex != act)
                {
                    act = RunShell.S.CurrentActIndex;
                    alive = shell.FinishRoom();
                    continue;
                }
                if (shell.RoomsEntered >= o.MaxRooms) { end = "房间上限"; reason = $"进了 {shell.RoomsEntered} 个房间仍未结束"; break; }
                shell.MoveNext();
                alive = shell.FinishRoom();
            }
            if (!alive)
            {
                var st = RunShell.S;
                bool victory = RunManager.Instance.HasRunEnded && (st.CurrentRoom?.IsVictoryRoom ?? false);
                end = victory ? "通关" : "死亡";
                row["runEndedByGame"] = RunManager.Instance.HasRunEnded;
                row["shouldSave"] = RunManager.Instance.ShouldSave;
                if (!victory)
                {
                    reason = st.CurrentRoom is CombatRoom cr ? $"死于 {cr.Encounter.Id.Entry}" : $"死于 {st.CurrentRoom?.GetType().Name}";
                    // 测试模式下 CreatureCmd.Kill 的死亡分支不调 RunManager.OnEnded（正式游戏会调，再弹结算界面）。
                    // 外壳照正式游戏补调一次（ShouldSave 为假：只做 ToSave 与「败给的敌人」图鉴标记，都在内存里；写盘的部分另有 SmokeWriteGuard 兜底）。
                    if (!RunManager.Instance.HasRunEnded && !RunManager.Instance.ShouldSave)
                    {
                        var r = RunManager.Instance.OnEnded(isVictory: false);
                        row["onEndedCalledByShell"] = true;
                        row["onEndedSuccess"] = r.success;
                    }
                }
            }
        }
        catch (SmokeAbort a)
        {
            end = a.Category;
            reason = a.Message;
        }
        catch (Exception ex)
        {
            end = "外壳过不去";
            Exception e = ex;
            while (e is TargetInvocationException or AggregateException && e.InnerException != null) e = e.InnerException;
            reason = $"{e.GetType().Name}: {e.Message}";
            Console.WriteLine($"[smoke-error] {runId} {ex}");
        }
        try
        {
            var st = RunManager.Instance.DebugOnlyGetState();
            if (st != null)
            {
                row["act"] = st.CurrentActIndex + 1;
                row["floor"] = st.TotalFloor;
                row["actFloor"] = st.ActFloor;
                row["room"] = st.CurrentRoom?.GetType().Name;
                row["hp"] = $"{st.Players[0].Creature.CurrentHp}/{st.Players[0].Creature.MaxHp}";
                row["gold"] = st.Players[0].Gold;
                row["deckSize"] = st.Players[0].Deck.Cards.Count;
                row["relics"] = st.Players[0].Relics.Count;
            }
        }
        catch { }
        row["end"] = end;
        row["reason"] = reason;
        row["rooms"] = shell.RoomsEntered;
        row["fights"] = fightsN;
        row["fightsWon"] = fightsWon;
        row["mismatchFights"] = mismatchFights;
        row["resolves"] = resolves;
        row["lastEncounter"] = lastEncounter;
        row["lastFightStartHp"] = lastFightStartHp;
        row["sec"] = Math.Round(sw.Elapsed.TotalSeconds, 1);
        row["timings"] = Timing(shell.Timings);
        // 房间级轨迹（进房、事件、商店、休息、宝箱、奖励、游戏结束）
        string trDir = Path.Combine(o.Out, "trace");
        Directory.CreateDirectory(trDir);
        using (StreamWriter w = new(Path.Combine(trDir, runId + ".jsonl"), false, new UTF8Encoding(false)))
            foreach (JsonObject t in shell.Trace) w.WriteLine(t.ToJsonString(Line));
        row["events"] = new JsonArray(shell.Trace.Where(t => t["kind"]?.GetValue<string>() == "event_option").Select(t => t["event"]!.GetValue<string>()).Distinct().Select(x => (JsonNode)x).ToArray());
        shell.Dispose();
        CleanUpRun(loop);
        return row;
    }

    static void CleanUpRun(MainLoopContext loop)
    {
        try
        {
            if (RunManager.Instance.IsInProgress) RunManager.Instance.CleanUp(graceful: false);
            else if (CombatManager.Instance.IsInProgress) CombatManager.Instance.Reset(graceful: false);
            loop.DrainPending();
        }
        catch (Exception ex) { Console.WriteLine($"[smoke] 清理整局时出错：{ex.GetType().Name}: {ex.Message}"); }
    }

    static JsonObject Timing(Dictionary<string, List<double>> t)
    {
        JsonObject o = new();
        foreach ((string k, List<double> v) in t)
            if (v.Count > 0) o[k] = new JsonObject { ["n"] = v.Count, ["total"] = Math.Round(v.Sum()), ["max"] = Math.Round(v.Max()) };
        return o;
    }
}

/// <summary>
/// 整局结束（死亡、通关）路径上会写盘或联网的入口，兜底拦截（返回 false 跳过原方法；它们本来都在 RunManager.ShouldSave 之下，
/// 外壳的 ShouldSave 恒为假，正常不会走到）。命中次数记在 Hits，冒烟汇总里报告。不注入 __args。
/// </summary>
internal static class SmokeWriteGuard
{
    public static int Hits;
    public static readonly List<string> HitNames = [];

    public static void Install(Harmony h)
    {
        MethodInfo pre = typeof(SmokeWriteGuard).GetMethod(nameof(Block), BindingFlags.Static | BindingFlags.NonPublic)!;
        foreach ((Type t, string name) in new (Type, string)[]
        {
            (typeof(SaveManager), nameof(SaveManager.UpdateProgressWithRunData)),
            (typeof(SaveManager), nameof(SaveManager.SaveRunHistory)),
            (typeof(SaveManager), nameof(SaveManager.DeleteCurrentRun)),
            (typeof(RunHistoryUtilities), nameof(RunHistoryUtilities.CreateRunHistoryEntry)),
            (typeof(MetricUtilities), nameof(MetricUtilities.UploadRunMetrics)),
            (typeof(MetricUtilities), nameof(MetricUtilities.UploadSettingsMetric)),
            (typeof(MetricUtilities), nameof(MetricUtilities.UploadEpochMetric)),
            (typeof(StatsManager), nameof(StatsManager.IncrementArchitectDamage)),
        })
        {
            List<MethodInfo> ms = AccessTools.GetDeclaredMethods(t).Where(m => m.Name == name && !m.IsAbstract && !m.ContainsGenericParameters).ToList();
            if (ms.Count == 0) throw new MissingMethodException($"SmokeWriteGuard 目标方法不存在：{t.Name}.{name}");
            foreach (MethodInfo m in ms) h.Patch(m, prefix: new HarmonyMethod(pre) { priority = Priority.First });
        }
    }

    static bool Block(MethodBase __originalMethod)
    {
        Hits++;
        HitNames.Add($"{__originalMethod.DeclaringType?.Name}.{__originalMethod.Name}");
        Console.WriteLine($"[write-guard] 拦截 {__originalMethod.DeclaringType?.Name}.{__originalMethod.Name}");
        return false;
    }
}
