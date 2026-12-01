using System.Diagnostics;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 战斗交接（摸底）：第 1 回合可操作时抓 LiveStateJson（对拍器的 TryCaptureJson），子进程 `sts2 bench` 用生产策略求解，
/// 再把路线放回同一场真游戏战斗逐步执行（对拍器 RouteReplay 的映射：RunRustRouteStep / MapRouteAction / RouteCardSelector），
/// 不比较每步状态。战后结算与奖励由原版自己走。
/// 同一个根状态（整份 JSON 的哈希）的求解结果在进程内缓存：根完全相同 ⇒ 路线相同（--dop 1、不限时、按节点上限，求解可复现）。
/// </summary>
internal sealed class SpikeCombat(string sts2, string repoRoot, string workDir)
{
    public readonly string Sts2 = sts2;
    public readonly string RepoRoot = repoRoot;
    public readonly string WorkDir = workDir;
    public readonly Dictionary<string, JsonArray> RouteCache = new(StringComparer.Ordinal);
    public bool UseCache = true;
    /// <summary>追加给 sts2 bench 的参数（E 的对照：故意用弱档求解，让同一场战斗打出不同的过程）。</summary>
    public List<string> ExtraBenchArgs = [];
    public int Fights;
    /// <summary>冒烟模式（SmokeRunner）：非空时战斗走 SmokeFight（语料存盘、dop 4、终局摘要比较、在线重解）。</summary>
    public SmokeContext? Smoke;

    public JsonObject FightCurrent(RunShell shell, CombatRoom room)
        => Smoke != null ? RustLockstepFuzzer.SmokeFight(this, shell, room) : RustLockstepFuzzer.SpikeFight(this, shell, room);
}

internal static partial class RustLockstepFuzzer
{
    internal static void SpikeInitModLogger(string dir) => InitReplayModLogger(dir);

    internal static JsonObject SpikeFight(SpikeCombat sc, RunShell shell, CombatRoom room)
    {
        MainLoopContext loop = shell.Loop;
        int fightNo = sc.Fights++;
        string work = Path.Combine(sc.WorkDir, $"fight-{fightNo:D3}");
        Directory.CreateDirectory(work);
        JsonObject res = new() { ["encounter"] = room.Encounter.Id.Entry, ["roomType"] = room.RoomType.ToString() };

        // ---- 等到第 1 回合可操作 ----
        CombatState combat = room.CombatState;
        Player player = LocalContext.GetMe(combat)!;
        RunShell.T("fight wait");
        shell.Time("等开战", () => WaitPlayable(shell, combat, player));
        RunShell.T("fight playable");
        if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
        {
            res["status"] = "开局即结束";
            return res;
        }
        res["start"] = $"{player.Creature.CurrentHp}/{player.Creature.MaxHp}";

        // ---- 抓根 ----
        Stats stats = new();
        RunShell.T("fight meta");
        InCombatRustHostMetadata meta0 = InCombatLiveStateCapturer.CaptureHostMetadata(combat);
        RunShell.T("fight capture");
        int imc = meta0.InitialEncounterMonsterCount;
        HostCtx hctx = new(meta0.ActIndex, meta0.MapCol, meta0.MapRow);
        JsonObject? root = shell.Time("抓根", () => TryCaptureJson(combat, imc, stats, out _));
        if (root == null)
        {
            res["status"] = "抓取失败";
            res["captureFail"] = string.Join(";", stats.CaptureFailByType.Keys);
            return res;
        }
        root["actIndex"] = meta0.ActIndex;
        root["mapCol"] = meta0.MapCol;
        root["mapRow"] = meta0.MapRow;
        string rootText = root.ToJsonString();
        string rootSha = RunShell.Sha(rootText);
        res["rootSha"] = rootSha;
        string rootPath = Path.Combine(work, "root.json");
        File.WriteAllText(rootPath, rootText);

        // ---- 求解（sts2 bench，生产策略，单线程，不限时） ----
        JsonArray? actions;
        if (sc.UseCache && sc.ExtraBenchArgs.Count == 0 && sc.RouteCache.TryGetValue(rootSha, out JsonArray? cached))
        {
            actions = (JsonArray)cached.DeepClone();
            res["solve"] = "cache";
        }
        else
        {
            string outPath = Path.Combine(work, "bench.json");
            string pol = Path.Combine(sc.RepoRoot, "tools/policy-lab/policies");
            List<string> args = ["bench", rootPath, "--policy", Path.Combine(pol, "prod.json"), "--boss-policy", Path.Combine(pol, "prod-boss.json"), "--dop", "1", "-o", outPath, .. sc.ExtraBenchArgs];
            (int rc, string so, string se) = shell.Time("求解", () => Exec(sc.Sts2, args, stats));
            if (rc != 0 || !File.Exists(outPath))
            {
                res["status"] = "求解失败";
                res["error"] = Trim(se.Trim(), 300);
                return res;
            }
            JsonObject r0 = JsonNode.Parse(File.ReadAllText(outPath))!["roots"]![0]!.AsObject();
            if (r0["error"] != null)
            {
                res["status"] = "求解失败";
                res["error"] = r0["error"]!.ToJsonString();
                return res;
            }
            actions = r0["actions"]!.AsArray();
            res["claim"] = $"{(r0["won"]?.GetValue<bool>() == true ? "胜" : "负")}/{r0["finalHp"]}";
            res["nodes"] = r0["nodesExpanded"]?.DeepClone();
            if (sc.ExtraBenchArgs.Count == 0) sc.RouteCache[rootSha] = (JsonArray)actions.DeepClone();
            res["solve"] = "bench";
        }
        res["routeSteps"] = actions.Count;

        // ---- 回放（照 RouteReplay.ReplayOne，去掉逐步状态比较；不清掉整局） ----
        Options o = new() { Sts2 = sc.Sts2, OutDir = work, Anchor = "fight", Chain = "replay", StepCmd = "step-host", MaxReproPerClass = 0 };
        Stopwatch replaySw = Stopwatch.StartNew();
        JsonObject? r0s = CallStep(o, hctx, new JsonObject { ["state"] = root.DeepClone(), ["actions"] = new JsonArray() },
            Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
        if (r0s?["outcome"]?.GetValue<string>() != "Ok" || r0s["state"] is not JsonObject rk)
        {
            res["status"] = "Rust 根导入失败";
            res["error"] = $"{r0s?["errorCode"]} {r0s?["error"]}";
            return res;
        }
        JsonObject rustCur = (JsonObject)rk.DeepClone();
        JsonArray prefix = [];
        HotCombatOutcome live = HotCombatOutcome.Ongoing;
        string status = "completed";
        int executed = 0;
        string? lastRustOutcome = null;
        double liveMs = 0;
        for (int k = 0; k < actions.Count; k++)
        {
            JsonObject act = actions[k]!.AsObject();
            RunShell.T($"fight step {k} {act.ToJsonString()}");
            JsonObject? rustResp = RunRustRouteStep(o, hctx, root, prefix, act, stats, work, out List<RustWindow> windows, out string? rustErr);
            if (rustResp == null)
            {
                status = "rust_route_broken";
                res["stop"] = $"s{k} {rustErr}";
                break;
            }
            RealCombatAction? la = MapRouteAction(combat, player, rustCur, act, out string? why, out _);
            if (la == null)
            {
                status = "live_map_fail";
                res["stop"] = $"s{k} {why}";
                break;
            }
            RouteCardSelector selector = new(windows, player);
            Stopwatch lsw = Stopwatch.StartNew();
            try
            {
                using (RunManager.Instance.CardSelectorStack.PushSelector(player, selector))
                    live = RealCombatDriver.RunRealCombatAction(loop, combat, la.Value, externalErrorProbe: () => selector.LastError);
            }
            catch (Exception ex)
            {
                Exception e = ex;
                while (e is TargetInvocationException or AggregateException && e.InnerException != null) e = e.InnerException;
                status = selector.LastError != null ? "pick_map_fail" : "live_rejected";
                res["stop"] = $"s{k} {(selector.LastError?.Message ?? $"{e.GetType().Name}: {Trim(e.Message, 300)}")}";
                break;
            }
            liveMs += lsw.Elapsed.TotalMilliseconds;
            executed++;
            prefix.Add(act.DeepClone());
            if (rustResp["state"] is JsonObject rk1) rustCur = (JsonObject)rk1.DeepClone();
            lastRustOutcome = rustResp["outcome"]?.GetValue<string>();
            if (live != HotCombatOutcome.Ongoing || lastRustOutcome == "CombatEnded") break;
        }
        replaySw.Stop();
        shell.Timings.TryAdd("回放（含逐步 step-host）", []);
        shell.Timings["回放（含逐步 step-host）"].Add(replaySw.Elapsed.TotalMilliseconds);
        shell.Timings.TryAdd("回放（仅真游戏执行）", []);
        shell.Timings["回放（仅真游戏执行）"].Add(liveMs);
        if (status == "completed" && live == HotCombatOutcome.Ongoing) status = "route_unfinished";
        res["status"] = status;
        res["executed"] = executed;
        res["live"] = live.ToString();
        res["rustOutcome"] = lastRustOutcome;
        res["endHp"] = $"{player.Creature.CurrentHp}/{player.Creature.MaxHp}";
        res["stepHostCalls"] = stats.RustCalls;
        return res;
    }

    static void WaitPlayable(RunShell shell, CombatState combat, Player player)
    {
        DateTime deadline = DateTime.UtcNow.AddSeconds(30);
        while (true)
        {
            shell.Loop.DrainPending();
            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing && !CombatManager.Instance.IsInProgress) return;
            var ex = RunManager.Instance.ActionExecutor;
            if (CombatManager.Instance.IsInProgress && !CombatManager.Instance.IsOverOrEnding
                && combat.CurrentSide == CombatSide.Player
                && player.PlayerCombatState is { Phase: PlayerTurnPhase.Play }
                && !CombatManager.Instance.PlayerActionsDisabled
                && !ex.IsRunning && ex.FinishedExecutingActions().IsCompleted)
                return;
            if (DateTime.UtcNow > deadline) throw new TimeoutException($"30s 内没有到第 1 回合可操作：{shell.Describe()}");
            shell.Loop.PumpOnce(1);
        }
    }
}
