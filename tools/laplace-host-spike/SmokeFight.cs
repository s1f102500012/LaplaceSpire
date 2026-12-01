using System.Diagnostics;
using System.Reflection;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>冒烟中要结束这一局的情况（内核不支持、导入失败、对不上后无法继续）。</summary>
internal sealed class SmokeAbort(string category, string reason) : Exception(reason)
{
    public string Category { get; } = category;
}

/// <summary>一局冒烟的上下文：语料与复现材料的落盘位置、这一局的元信息、逐场结果的回调。</summary>
internal sealed class SmokeContext
{
    public required string RunId;
    public required string Character;
    public required string Seed;
    public required int Ascension;
    public required string RootsDir;     // roots/<局>/
    public required string MismatchDir;  // mismatch/<局>/
    public required Action<JsonObject> OnFight;
    public int MaxResolves = 3;
    public int Dop = 4;
}

/// <summary>
/// 冒烟的一场战斗：抓根（存进语料）→ `sts2 bench` 生产配置（dop 4、不限时）→ 路线放回真游戏逐步执行，
/// 胜利那一刻比较终局摘要（对拍器 RouteReplay 的 Hook.AfterCombatEnd 快照与 CompareTerminalSummary）。
/// 回放中途走不下去：存复现材料，从真游戏当前状态重新抓根、重解剩余部分再接着放（在线重解，每场最多 MaxResolves 次）。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    static Harmony? _smokeEndPatch;

    internal static void SmokeInstallEndPatch()
    {
        _smokeEndPatch ??= PatchCombatEnd();
    }

    internal static void SmokeUninstallEndPatch()
    {
        _smokeEndPatch?.UnpatchAll(EndHarmonyId);
        _smokeEndPatch = null;
    }

    sealed record Segment(int Index, string Kind, JsonObject Root, string RootPath, JsonArray Actions, JsonObject Solve);

    internal static JsonObject SmokeFight(SpikeCombat sc, RunShell shell, CombatRoom room)
    {
        SmokeContext ctx = sc.Smoke!;
        MainLoopContext loop = shell.Loop;
        int fightNo = sc.Fights++;
        string work = Path.Combine(sc.WorkDir, $"fight-{fightNo:D3}");
        Directory.CreateDirectory(work);
        RunState rs = RunShell.S;
        int floor = rs.TotalFloor;
        string enc = room.Encounter.Id.Entry;
        string tag = $"{floor:D2}-{enc}";
        JsonObject res = new()
        {
            ["kind"] = "fight", ["runId"] = ctx.RunId, ["character"] = ctx.Character, ["seed"] = ctx.Seed, ["ascension"] = ctx.Ascension,
            ["fightNo"] = fightNo, ["act"] = rs.CurrentActIndex + 1, ["floor"] = floor, ["actFloor"] = rs.ActFloor,
            ["roomType"] = room.RoomType.ToString(), ["encounter"] = enc,
            ["parentRoom"] = rs.CurrentRoomCount > 1 ? rs.BaseRoom?.GetType().Name : null,
        };
        List<string> mismatch = [];
        JsonArray segInfo = [];
        res["segments"] = segInfo;
        res["mismatch"] = new JsonArray();
        try
        {
            SmokeFightInner(sc, ctx, shell, loop, room, work, tag, res, mismatch, segInfo);
        }
        finally
        {
            _endWatchPlayer = null;
            res["mismatch"] = new JsonArray(mismatch.Distinct().Select(m => (JsonNode)m).ToArray());
            ctx.OnFight(res);
        }
        return res;
    }

    static void SmokeFightInner(SpikeCombat sc, SmokeContext ctx, RunShell shell, MainLoopContext loop, CombatRoom room, string work,
        string tag, JsonObject res, List<string> mismatch, JsonArray segInfo)
    {
        CombatState combat = room.CombatState;
        Player player = LocalContext.GetMe(combat)!;
        shell.Time("等开战", () => WaitPlayable(shell, combat, player));
        if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
        {
            res["status"] = "开局即结束";
            return;
        }
        res["startHp"] = player.Creature.CurrentHp;
        res["startMaxHp"] = player.Creature.MaxHp;
        res["startGold"] = player.Gold;
        InCombatRustHostMetadata meta0 = InCombatLiveStateCapturer.CaptureHostMetadata(combat);
        int imc = meta0.InitialEncounterMonsterCount;
        HostCtx hctx = new(meta0.ActIndex, meta0.MapCol, meta0.MapRow);

        string? firstClaim = null;
        int resolves = 0;
        HotCombatOutcome live = HotCombatOutcome.Ongoing;
        for (int segNo = 0; ; segNo++)
        {
            // ---- 抓根（第 0 段是开战第 1 回合，存进语料；之后是在线重解的中途根，只存进复现材料与工作目录） ----
            Stats stats = new();
            JsonObject? root = shell.Time("抓根", () => TryCaptureJson(combat, imc, stats, out _));
            if (root == null)
            {
                string why = string.Join(";", stats.CaptureFailByType.Keys);
                res["status"] = "抓取失败";
                res["captureFail"] = why;
                throw new SmokeAbort("抓取失败", $"{tag} 第 {segNo} 段抓根失败：{why}");
            }
            root["actIndex"] = meta0.ActIndex;
            root["mapCol"] = meta0.MapCol;
            root["mapRow"] = meta0.MapRow;
            string rootText = root.ToJsonString();
            string rootPath = Path.Combine(work, $"root-seg{segNo}.json");
            File.WriteAllText(rootPath, rootText);
            if (segNo == 0)
            {
                Directory.CreateDirectory(ctx.RootsDir);
                string name = tag;
                for (int dup = 2; File.Exists(Path.Combine(ctx.RootsDir, name + ".json")); dup++) name = $"{tag}-{dup}";
                string corpus = Path.Combine(ctx.RootsDir, name + ".json");
                File.WriteAllText(corpus, rootText);
                JsonObject meta = new()
                {
                    ["runId"] = ctx.RunId, ["character"] = ctx.Character, ["seed"] = ctx.Seed, ["ascension"] = ctx.Ascension,
                    ["act"] = res["act"]!.DeepClone(), ["floor"] = res["floor"]!.DeepClone(), ["actFloor"] = res["actFloor"]!.DeepClone(),
                    ["roomType"] = res["roomType"]!.DeepClone(), ["encounter"] = res["encounter"]!.DeepClone(),
                    ["parentRoom"] = res["parentRoom"]?.DeepClone(),
                    ["startHp"] = res["startHp"]!.DeepClone(), ["startMaxHp"] = res["startMaxHp"]!.DeepClone(),
                    ["mapCol"] = meta0.MapCol, ["mapRow"] = meta0.MapRow, ["rootSha"] = RunShell.Sha(rootText),
                    ["gameVersion"] = "0.114.0",
                };
                File.WriteAllText(Path.Combine(ctx.RootsDir, name + ".meta.json"), meta.ToJsonString());
                res["root"] = Path.GetRelativePath(Path.GetDirectoryName(Path.GetDirectoryName(ctx.RootsDir)!)!, corpus);
            }

            // ---- 求解 ----
            string outPath = Path.Combine(work, $"bench-seg{segNo}.json");
            string pol = Path.Combine(sc.RepoRoot, "tools/policy-lab/policies");
            List<string> args = ["bench", rootPath, "--policy", Path.Combine(pol, "prod.json"), "--boss-policy", Path.Combine(pol, "prod-boss.json"),
                "--dop", ctx.Dop.ToString(), "-o", outPath];
            Stopwatch solveSw = Stopwatch.StartNew();
            (int rc, string so, string se) = Exec(sc.Sts2, args, stats);
            double solveMs = solveSw.Elapsed.TotalMilliseconds;
            shell.Timings.TryAdd("求解", []);
            shell.Timings["求解"].Add(solveMs);
            JsonObject seg = new() { ["seg"] = segNo, ["kind"] = segNo == 0 ? "开战" : "在线重解", ["solveMs"] = Math.Round(solveMs) };
            segInfo.Add(seg);
            if (rc != 0 || !File.Exists(outPath))
            {
                res["status"] = "求解失败";
                seg["error"] = Trim(se.Trim(), 400);
                throw new SmokeAbort(ClassifyKernelError(se), $"{tag} 第 {segNo} 段 bench 失败 rc={rc}：{Trim(se.Trim(), 300)}");
            }
            JsonObject r0 = JsonNode.Parse(File.ReadAllText(outPath))!["roots"]![0]!.AsObject();
            if (r0["error"] != null)
            {
                res["status"] = "求解失败";
                seg["error"] = Trim(r0["error"]!.ToJsonString(), 400);
                SaveRepro(ctx, $"{tag}-seg{segNo}-solve-error", root, null, new JsonObject { ["error"] = r0["error"]!.DeepClone() }, work);
                throw new SmokeAbort(ClassifyKernelError(r0["error"]!.ToJsonString()), $"{tag} 第 {segNo} 段求解报错：{Trim(r0["error"]!.ToJsonString(), 300)}");
            }
            JsonArray actions = r0["actions"]!.AsArray();
            bool claimWon = r0["won"]?.GetValue<bool>() == true;
            seg["claim"] = $"{(claimWon ? "胜" : "负")}/{r0["finalHp"]}";
            seg["nodes"] = r0["nodesExpanded"]?.DeepClone();
            seg["benchElapsedMs"] = r0["elapsedMs"]?.DeepClone();
            seg["termination"] = r0["termination"]?.DeepClone();
            seg["routeSteps"] = actions.Count;
            if (segNo == 0)
            {
                firstClaim = claimWon ? "胜" : "负";
                res["claim"] = seg["claim"]!.DeepClone();
                res["claimWon"] = claimWon;
                res["solveMs"] = Math.Round(solveMs);
                res["nodes"] = r0["nodesExpanded"]?.DeepClone();
                res["routeSteps"] = actions.Count;
                if (!claimWon) res["noWinFound"] = true;
            }

            // ---- 回放 ----
            Options o = new() { Sts2 = sc.Sts2, OutDir = work, Anchor = "fight", Chain = "replay", StepCmd = "step-host", MaxReproPerClass = 0,
                IgnoreFile = Path.Combine(sc.RepoRoot, "tools/lockstep-host/ignore.txt") };
            // 定位用：LAPLACE_SMOKE_STEPDIFF=<局>/<层>-<遭遇>[,...] 时，这场每步后抓真游戏状态与 Rust 状态做 diff-state（对拍器的分层：只看实质层）
            bool diag = (Environment.GetEnvironmentVariable("LAPLACE_SMOKE_STEPDIFF") ?? "").Split(',').Contains($"{ctx.RunId}/{tag}");
            JsonObject? r0s = CallStep(o, hctx, new JsonObject { ["state"] = root.DeepClone(), ["actions"] = new JsonArray() },
                Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
            if (r0s?["outcome"]?.GetValue<string>() != "Ok" || r0s["state"] is not JsonObject rk)
            {
                res["status"] = "Rust 根导入失败";
                string err = $"{r0s?["errorCode"]} {r0s?["error"]} {r0s?["unknownId"]?.ToJsonString()}";
                seg["error"] = Trim(err, 400);
                SaveRepro(ctx, $"{tag}-seg{segNo}-import", root, actions, new JsonObject { ["error"] = err }, work);
                throw new SmokeAbort(r0s?["errorCode"]?.GetValue<string>() == "UnknownId" ? "内核不支持" : "导入失败", $"{tag} 第 {segNo} 段 step-host 根导入失败：{Trim(err, 300)}");
            }
            // 终局比较的真游戏基线取这一段的导入时刻（与内核摘要的「开战」口径一致，TERMINAL-SUMMARY 第 9 节第 1 条）
            _endWatchPlayer = player;
            _endSnapshot = null;
            _endExtra = null;
            if (segNo == 0) _genPotions.Clear();
            Dictionary<string, int> liveStartRun = RunRngCounters(player), liveStartPlayer = PlayerRngCounters(player);

            JsonObject rustCur = (JsonObject)rk.DeepClone();
            JsonObject? rustLast = r0s;
            JsonArray prefix = [];
            string status = "completed";
            bool combatGone = false;
            string? stop = null;
            int stopStep = -1, executed = 0;
            Stopwatch replaySw = Stopwatch.StartNew();
            double liveMs = 0;
            for (int k = 0; k < actions.Count; k++)
            {
                JsonObject act = actions[k]!.AsObject();
                JsonObject? rustResp = RunRustRouteStep(o, hctx, root, prefix, act, stats, work, out List<RustWindow> windows, out string? rustErr);
                if (rustResp == null) { status = "rust_route_broken"; stop = rustErr; stopStep = k; break; }
                RealCombatAction? la = MapRouteAction(combat, player, rustCur, act, out string? why, out _);
                if (la == null) { status = "live_map_fail"; stop = why; stopStep = k; break; }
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
                    if (selector.LastError == null && (!CombatManager.Instance.IsInProgress || !ReferenceEquals(CombatManager.Instance.DebugOnlyGetState(), combat)))
                    {
                        // 真游戏的战斗在执行这一步时结束了：上一步执行完时还在战斗中（否则下面的 goneAfterStep 已经接住），
                        // 所以是这一步的动作打完了战斗。事件战（EnterCombatWithoutExitingEvent，BATTLEWORN_DUMMY 等）
                        // 胜利后立刻恢复父事件、离开战斗，RealCombatDriver 在动作之后找本地玩家时抛
                        // 「Local player not found in combat」。这一步算已执行，Rust 一侧也要走这一步再比结局
                        // （第八轮前按「这一步之前就结束了」处理，Rust 少走最后一步，误报「真游戏已结束而内核未结束」）。
                        combatGone = true;
                        executed++;
                        prefix.Add(act.DeepClone());
                        rustLast = rustResp;
                        if (rustResp["state"] is JsonObject rkGone) rustCur = (JsonObject)rkGone.DeepClone();
                        seg["goneDuringStep"] = k;
                        seg["goneInfo"] = $"{e.GetType().Name}: {Trim(e.Message, 120)}; room={RunShell.S.CurrentRoom?.GetType().Name} " +
                            $"ranOutOfTime={(room.Encounter as MegaCrit.Sts2.Core.Models.Encounters.BattlewornDummyEventEncounter)?.RanOutOfTime} round={combat.RoundNumber}";
                        break;
                    }
                    status = selector.LastError != null ? "pick_map_fail" : "live_rejected";
                    stop = selector.LastError?.Message ?? $"{e.GetType().Name}: {Trim(e.Message, 300)}";
                    stopStep = k;
                    break;
                }
                liveMs += lsw.Elapsed.TotalMilliseconds;
                executed++;
                if (diag) StepDiag(o, ctx, tag, segNo, k, combat, imc, rustResp, stats, seg);
                prefix.Add(act.DeepClone());
                rustLast = rustResp;
                if (rustResp["state"] is JsonObject rk1) rustCur = (JsonObject)rk1.DeepClone();
                // 战斗以逃跑等方式结束时 GetLiveOutcome 仍报 Ongoing，但 CombatManager 已不在战斗中（BATTLEWORN_DUMMY 的限时假人逃走）
                if (live == HotCombatOutcome.Ongoing && (!CombatManager.Instance.IsInProgress || !ReferenceEquals(CombatManager.Instance.DebugOnlyGetState(), combat)))
                {
                    combatGone = true;
                    seg["goneAfterStep"] = k;
                    seg["goneInfo"] = $"cm.inProgress={CombatManager.Instance.IsInProgress} sameState={ReferenceEquals(CombatManager.Instance.DebugOnlyGetState(), combat)} room={RunShell.S.CurrentRoom?.GetType().Name} " +
                        $"ranOutOfTime={(room.Encounter as MegaCrit.Sts2.Core.Models.Encounters.BattlewornDummyEventEncounter)?.RanOutOfTime} round={combat.RoundNumber}";
                    break;
                }
                if (live != HotCombatOutcome.Ongoing || rustResp["outcome"]?.GetValue<string>() == "CombatEnded") break;
            }
            replaySw.Stop();
            shell.Timings.TryAdd("回放（含逐步 step-host）", []);
            shell.Timings["回放（含逐步 step-host）"].Add(replaySw.Elapsed.TotalMilliseconds);
            shell.Timings.TryAdd("回放（仅真游戏执行）", []);
            shell.Timings["回放（仅真游戏执行）"].Add(liveMs);
            string rustOutcome = rustLast?["outcome"]?.GetValue<string>() ?? "?";
            bool rustEnded = rustOutcome == "CombatEnded";
            if (status == "completed" && live == HotCombatOutcome.Ongoing && !combatGone) status = rustEnded ? "rust_ended_live_ongoing" : "route_unfinished";
            seg["status"] = status;
            seg["executed"] = executed;
            seg["replayMs"] = Math.Round(replaySw.Elapsed.TotalMilliseconds);
            seg["stepHostCalls"] = stats.RustCalls;
            if (stop != null) { seg["stop"] = Trim(stop, 400); seg["stopStep"] = stopStep; }

            if (live != HotCombatOutcome.Ongoing || combatGone)
            {
                // ---- 战斗结束：比较结局与终局摘要 ----
                if (combatGone) { seg["combatEndedWithoutOutcome"] = true; res["combatEndedWithoutOutcome"] = true; }
                bool dead = live is HotCombatOutcome.Defeat or HotCombatOutcome.EventDefeat || player.Creature.CurrentHp <= 0;
                bool liveWon = (live == HotCombatOutcome.Victory || combatGone) && !dead;
                bool rustWon = rustEnded && rustLast?["won"]?.GetValue<bool>() == true;
                res["live"] = combatGone ? "EndedWithoutOutcome" : live.ToString();
                res["liveWon"] = liveWon;
                res["rustOutcome"] = rustOutcome;
                res["rustWon"] = rustWon;
                Dictionary<string, object?> liveExtra = _endExtra ?? LiveTerminalExtra(player, null);
                Dictionary<string, object?> liveEnd = _endSnapshot ?? LiveBrief(null, player);
                res["endHp"] = (int)liveEnd["hp"]!;
                res["afterHp"] = player.Creature.CurrentHp;
                List<string> segMismatch = [];
                if (!rustEnded) segMismatch.Add("结局:真游戏已结束而内核未结束");
                else if (rustWon != liveWon) segMismatch.Add(rustWon ? "结局:内核胜真游戏负" : "结局:内核负真游戏胜");
                if (firstClaim != null && segNo == 0 && (firstClaim == "胜") != liveWon)
                    segMismatch.Add(firstClaim == "胜" ? "结局:求解器自称胜真游戏负" : "结局:求解器自称负真游戏胜");
                JsonObject cmpOut = new();
                if (rustLast?["terminalSummary"] is JsonObject ts)
                {
                    foreach ((string key, string jkey) in new[] { ("hp", "hp"), ("maxHp", "maxHp"), ("gold", "gold") })
                    {
                        int? rEnd = ts[jkey]?["end"]?.GetValue<int>();
                        int lEnd = (int)liveEnd[key]!;
                        if (rEnd != lEnd) { segMismatch.Add($"终局:{key}"); cmpOut[key] = $"内核 {rEnd} 真游戏 {lEnd}"; }
                    }
                    try
                    {
                        Dictionary<string, object?> cmp = CompareTerminalSummary(ts, liveExtra, liveStartRun, liveStartPlayer, liveWon);
                        foreach ((string k, object? v) in cmp)
                        {
                            if (v is Dictionary<string, object?> d && d.TryGetValue("ok", out object? ok) && ok is false)
                            {
                                segMismatch.Add($"终局:{k}");
                                cmpOut[k] = JsonSerializerNode(d["diffs"]);
                            }
                        }
                        if (cmp.TryGetValue("relicCountersUntracked", out object? un) && un is List<string> ul && ul.Count > 0)
                            res["relicCountersUntracked"] = new JsonArray(ul.Select(x => (JsonNode)x).ToArray());
                        res["terminalCompared"] = true;
                        // 比较了多少东西（证明比较不是空的）：跑局级流的总消耗、牌组张数、遗物计数与牌组私有数值的比较项数
                        res["cmpStats"] = new JsonObject
                        {
                            ["rngRunConsumed"] = ts["rng"]!["run"]!.AsArray().Sum(c => c!["consumed"]!.GetValue<int>()),
                            ["rngPlayerConsumed"] = ts["rng"]!["player"]!.AsArray().Sum(c => c!["consumed"]!.GetValue<int>()),
                            ["deck"] = ts["deck"]!["end"]!.AsArray().Count,
                            ["thiefReturned"] = ts["deck"]!["returnedByThiefDeath"]!.AsArray().Count,
                            ["relicCounters"] = cmp.GetValueOrDefault("relicCountersCompared") is int rc0 ? rc0 : 0,
                            ["deckFields"] = cmp.GetValueOrDefault("deckFieldsCompared") is int df0 ? df0 : 0,
                            ["potionSlots"] = ts["potionSlots"]!.AsArray().Count,
                        };
                    }
                    catch (Exception ex)
                    {
                        segMismatch.Add("终局:比较出错");
                        cmpOut["error"] = $"{ex.GetType().Name}: {Trim(ex.Message, 200)}";
                    }
                }
                else if (rustEnded)
                {
                    segMismatch.Add("终局:内核没有导出终局摘要");
                }
                if (cmpOut.Count > 0) seg["terminalDiffs"] = cmpOut;
                if (segMismatch.Count > 0)
                {
                    mismatch.AddRange(segMismatch);
                    seg["mismatch"] = new JsonArray(segMismatch.Select(m => (JsonNode)m).ToArray());
                    SaveRepro(ctx, $"{tag}-seg{segNo}-terminal", root, actions, new JsonObject
                    {
                        ["classes"] = new JsonArray(segMismatch.Select(m => (JsonNode)m).ToArray()), ["diffs"] = cmpOut.DeepClone(),
                        ["live"] = live.ToString(), ["liveEnd"] = JsonSerializerNode(liveEnd), ["liveExtra"] = JsonSerializerNode(liveExtra),
                        ["liveStartRun"] = JsonSerializerNode(liveStartRun), ["liveStartPlayer"] = JsonSerializerNode(liveStartPlayer),
                        ["rustOutcome"] = rustOutcome, ["executed"] = executed, ["segment"] = segNo,
                    }, work, rustLast);
                }
                res["status"] = segNo == 0 ? "completed" : "completed_after_resolve";
                res["resolves"] = resolves;
                return;
            }

            // ---- 战斗没结束：回放中途走不下去或路线放完 ----
            string cls = $"回放:{status}";
            mismatch.Add(cls);
            SaveRepro(ctx, $"{tag}-seg{segNo}-{status}", root, actions, new JsonObject
            {
                ["class"] = cls, ["status"] = status, ["stop"] = stop, ["stopStep"] = stopStep, ["executed"] = executed,
                ["rustOutcome"] = rustOutcome, ["segment"] = segNo,
                ["stopAction"] = stopStep >= 0 ? actions[stopStep]!.DeepClone() : null,
            }, work, rustLast);
            if (++resolves > ctx.MaxResolves)
            {
                res["status"] = "对不上后无法继续";
                res["resolves"] = resolves - 1;
                throw new SmokeAbort("对不上后无法继续", $"{tag} 在线重解 {ctx.MaxResolves} 次后仍没打完：{cls} {Trim(stop ?? "", 200)}");
            }
            try { WaitPlayable(shell, combat, player); }
            catch (Exception ex)
            {
                res["status"] = "对不上后无法继续";
                res["resolves"] = resolves;
                throw new SmokeAbort("对不上后无法继续", $"{tag} {cls} 之后等不到可操作：{Trim(ex.Message, 200)}");
            }
            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
            {
                res["status"] = "失败后战斗已结束";
                res["live"] = RealCombatDriver.GetLiveOutcome(combat).ToString();
                res["resolves"] = resolves;
                return;
            }
        }
    }

    static void StepDiag(Options o, SmokeContext ctx, string tag, int segNo, int k, CombatState combat, int imc, JsonObject rustResp, Stats stats, JsonObject seg)
    {
        string dir = Path.Combine(ctx.MismatchDir, $"{tag}-seg{segNo}-stepdiff");
        Directory.CreateDirectory(dir);
        JsonObject? sk = TryCaptureJson(combat, imc, stats, out string? fail);
        if (sk == null || rustResp["state"] is not JsonObject rs) { seg[$"diag{k}"] = $"抓取失败 {fail}"; return; }
        string a = Path.Combine(dir, $"s{k:D3}-rust.json"), b = Path.Combine(dir, $"s{k:D3}-live.json");
        File.WriteAllText(a, rs.ToJsonString());
        File.WriteAllText(b, sk.ToJsonString());
        DiffResult? d = RunDiff(o, a, b, stats);
        if (d == null) return;
        List<string> subst = d.Diffs.Select(x => ClassOf(x.PlainPath)).Distinct().Where(c => LayerOf(c) == Layer.Subst).ToList();
        if (subst.Count == 0) { File.Delete(a); File.Delete(b); return; }
        File.WriteAllText(Path.Combine(dir, $"s{k:D3}-diff.json"), d.RawJson);
        JsonArray arr = seg["stepDiffs"] as JsonArray ?? new JsonArray();
        seg["stepDiffs"] = arr;
        if (arr.Count < 40) arr.Add($"s{k}: {string.Join(",", subst.Take(8))}");
    }

    static JsonNode? JsonSerializerNode(object? o) => System.Text.Json.JsonSerializer.SerializeToNode(o);

    static string ClassifyKernelError(string s)
        => s.Contains("UnknownId", StringComparison.Ordinal) || s.Contains("Unsupported", StringComparison.OrdinalIgnoreCase) || s.Contains("不支持", StringComparison.Ordinal)
            ? "内核不支持" : "求解失败";

    /// <summary>复现材料：根状态（可直接 sts2 bench / step-host）、路线、出问题的步与两边的差异、Rust 最后一步响应、出问题那一步的请求。</summary>
    static void SaveRepro(SmokeContext ctx, string name, JsonObject root, JsonArray? actions, JsonObject info, string work, JsonObject? rustLast = null)
    {
        string dir = Path.Combine(ctx.MismatchDir, name);
        Directory.CreateDirectory(dir);
        File.WriteAllText(Path.Combine(dir, "root.json"), root.ToJsonString());
        if (actions != null) File.WriteAllText(Path.Combine(dir, "route.json"), new JsonObject { ["actions"] = actions.DeepClone() }.ToJsonString());
        info["runId"] = ctx.RunId;
        info["character"] = ctx.Character;
        info["seed"] = ctx.Seed;
        File.WriteAllText(Path.Combine(dir, "info.json"), info.ToJsonString(new System.Text.Json.JsonSerializerOptions { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }));
        if (rustLast != null) File.WriteAllText(Path.Combine(dir, "rust-last.json"), rustLast.ToJsonString());
        string req = Path.Combine(work, "req.json");
        if (File.Exists(req)) File.Copy(req, Path.Combine(dir, "last-step-request.json"), true);
    }
}
