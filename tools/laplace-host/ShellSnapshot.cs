using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace OfflineSearchHarness;

/// <summary>
/// 整局快照：官方存档序列化（RunManager.ToSave → SerializableRun JSON）+ 摸底文档的三处补丁：
/// 地图点 CanBeModified 往返丢失、存档外的四个同步编号、进程级进度状态。拷自摸底 RunSnapshot，改成两种恢复方式：
/// 房间边界快照恢复后站回地图（LoadIntoLatestMapCoord(new MapRoom())），进房快照恢复后重进那一格（LoadIntoLatestMapCoord(null)）。
/// </summary>
internal sealed record RunSnapshot(
    string SaveJson,
    uint NextActionId,
    uint NextHookId,
    List<uint> ChoiceIds,
    List<int> RewardIds,
    int MapGenerationCount,
    List<MapCoord> CantModify,
    string ProgressJson)
{
    /// <summary>取快照时外壳的步号（ShellDriver.StepNo）；restore 时还原。旧数据没有这个字段时为 null（恢复时沿用进程里的值）。</summary>
    public int? StepNo { get; init; }

    /// <summary>取快照时这一局是否用过调试命令（ShellDriver.DebugUsed）；restore 时还原。只在为真时写进导出数据（缺省数据逐字不变），
    /// 没有这个字段即为假。束搜索的侦察（--scout-route）在快照上用 debug_win_combat，恢复正式快照后尾记不应带上侦察的痕迹。</summary>
    public bool DebugUsedAt { get; init; }

    static string ProgressToJson() => JsonSerializer.Serialize(SaveManager.Instance.Progress.ToSerializable(),
        JsonSerializationUtility.GetTypeInfo<SerializableProgress>());

    static IEnumerable<MapPoint> AllPoints(ActMap m)
    {
        var pts = m.GetAllMapPoints().Append(m.StartingMapPoint).Append(m.BossMapPoint);
        if (m.SecondBossMapPoint != null) pts = pts.Append(m.SecondBossMapPoint);
        return pts.Distinct();
    }

    public static RunSnapshot TakeRaw()
    {
        RunManager rm = RunManager.Instance;
        SerializableRun save = rm.ToSave(null);
        string json = JsonSerializer.Serialize(save, JsonSerializationUtility.GetTypeInfo<SerializableRun>());
        return new RunSnapshot(json,
            rm.ActionQueueSet.NextActionId,
            rm.ActionQueueSynchronizer.NextHookId,
            rm.PlayerChoiceSynchronizer.ChoiceIds.ToList(),
            rm.RewardsSetSynchronizer.GetNextRewardIds().ToList(),
            rm.MapSelectionSynchronizer.MapGenerationCount,
            AllPoints(ShellDriver.S.Map).Where(p => !p.CanBeModified).Select(p => p.coord).ToList(),
            ProgressToJson());
    }

    /// <summary>房间边界的快照：只允许在地图界面（当前房间已经按官方路径离开，见 ShellDriver.EnsureRoomExited）。</summary>
    public static RunSnapshot Take(ShellDriver d)
    {
        string screen = d.Screen();
        if (screen != "map" || ShellDriver.S.CurrentRoom is not MapRoom)
            throw new ShellError("illegal_snapshot_point", $"快照只能在离开房间之后的地图界面取（当前界面 {screen}，房间 {ShellDriver.S.CurrentRoom?.GetType().Name}）");
        return TakeRaw() with { StepNo = d.StepNo, DebugUsedAt = d.DebugUsed };
    }

    public void Restore(ShellDriver d, bool reenterRoom)
    {
        RunManager rm = RunManager.Instance;
        d.AbandonPendingDecisions();
        d.DetachRunHooks();
        if (rm.IsInProgress) rm.CleanUp(graceful: false);
        else if (CombatManager.Instance.IsInProgress) CombatManager.Instance.Reset(graceful: false);
        d.Loop.DrainPending();
        // 旧局面拆掉之后，上一场战斗的回合循环必须已经结束（否则之后的战斗房不开战）；没结束记 Fatal（stale_turn_loop），恢复照常做完，由 AfterAction 中止
        d.CheckTurnLoopDead("恢复快照");
        d.ResetRoomState();
        ShellScreens.ForgetOptions();
        SaveManager.Instance.Progress = ProgressState.FromSerializable(
            JsonSerializer.Deserialize(ProgressJson, JsonSerializationUtility.GetTypeInfo<SerializableProgress>())!,
            new MegaCrit.Sts2.Core.Saves.Validation.DeserializationContext());
        SerializableRun save = JsonSerializer.Deserialize(SaveJson, JsonSerializationUtility.GetTypeInfo<SerializableRun>())
            ?? throw new InvalidDataException("快照反序列化为空");
        RunState state = RunState.FromSerializable(save);
        d.Pump(rm.SetUpSavedSingleplayer(state, save), "SetUpSavedSingleplayer");
        // 与新开局一致（SetUpNewSingleplayer(shouldSave:false)）；SetUpSavedSingleplayer 固定设成 true
        rm.ShouldSave = false;
        rm.Launch();
        d.AttachRunHooks();
        d.Pump(rm.GenerateMap(), "GenerateMap");
        HashSet<MapCoord> cm = CantModify.ToHashSet();
        foreach (MapPoint p in AllPoints(state.Map))
            if (cm.Contains(p.coord)) p.CanBeModified = false;
        rm.ActionQueueSet.FastForwardNextActionId(NextActionId);
        rm.ActionQueueSynchronizer.FastForwardHookId(NextHookId);
        rm.PlayerChoiceSynchronizer.FastForwardChoiceIds(ChoiceIds.ToList());
        rm.RewardsSetSynchronizer.FastForwardRewardIds(RewardIds.ToList());
        // 地图生成次数（只用于联机投票的新旧判断）：读档后从 1 数起，第二幕以后会与不经存取的局面不同；摸底的指纹包含它但恢复时没设回。
        rm.MapSelectionSynchronizer.MapGenerationCount = MapGenerationCount;
        d.InProgress = true;
        d.DebugUsed = DebugUsedAt;
        if (reenterRoom)
        {
            ShellDriver.CaptureEntry = false;
            d.Pump(rm.LoadIntoLatestMapCoord(null), "重进房间");
        }
        else d.Pump(rm.LoadIntoLatestMapCoord(new MapRoom()), "LoadIntoLatestMapCoord");
    }

    /// <summary>序列化成一段数据（跨进程：进程 A 导出、进程 B 恢复出同一局）。</summary>
    public JsonObject ToData()
    {
        JsonObject o = new()
        {
        ["formatVersion"] = 1,
        ["save"] = SaveJson,
        ["nextActionId"] = NextActionId,
        ["nextHookId"] = NextHookId,
        ["choiceIds"] = new JsonArray(ChoiceIds.Select(x => (JsonNode)x).ToArray()),
        ["rewardIds"] = new JsonArray(RewardIds.Select(x => (JsonNode)x).ToArray()),
        ["mapGenerationCount"] = MapGenerationCount,
        ["cantModify"] = new JsonArray(CantModify.Select(c => (JsonNode)new JsonArray(c.col, c.row)).ToArray()),
        ["progress"] = ProgressJson,
        ["stepNo"] = StepNo,
        };
        if (DebugUsedAt) o["debugUsed"] = true;
        return o;
    }

    public static RunSnapshot FromData(JsonObject o)
    {
        if (o["formatVersion"]?.GetValue<int>() != 1) throw new ShellError("bad_request", "快照数据的格式版本不是 1");
        return new RunSnapshot(
            o["save"]!.GetValue<string>(),
            o["nextActionId"]!.GetValue<uint>(),
            o["nextHookId"]!.GetValue<uint>(),
            o["choiceIds"]!.AsArray().Select(x => x!.GetValue<uint>()).ToList(),
            o["rewardIds"]!.AsArray().Select(x => x!.GetValue<int>()).ToList(),
            o["mapGenerationCount"]!.GetValue<int>(),
            o["cantModify"]!.AsArray().Select(x => new MapCoord(x![0]!.GetValue<int>(), x[1]!.GetValue<int>())).ToList(),
            o["progress"]!.GetValue<string>()) { StepNo = o["stepNo"]?.GetValue<int>(), DebugUsedAt = o["debugUsed"]?.GetValue<bool>() ?? false };
    }

    /// <summary>当前整局的指纹：官方存档 JSON（去掉时间、重载次数）+ 同步编号 + 地图生成次数 + 进度哈希。逐字比较用。</summary>
    public static string Fingerprint()
    {
        RunManager rm = RunManager.Instance;
        JsonObject o = JsonSerializer.SerializeToNode(rm.ToSave(null), JsonSerializationUtility.GetTypeInfo<SerializableRun>())!.AsObject();
        foreach (string k in new[] { "save_time", "start_time", "run_time", "win_time", "num_reloads" }) o.Remove(k);
        o["~ids"] = new JsonObject
        {
            ["nextActionId"] = rm.ActionQueueSet.NextActionId,
            ["nextHookId"] = rm.ActionQueueSynchronizer.NextHookId,
            ["choiceIds"] = new JsonArray(rm.PlayerChoiceSynchronizer.ChoiceIds.Select(x => (JsonNode)x).ToArray()),
            ["rewardIds"] = new JsonArray(rm.RewardsSetSynchronizer.GetNextRewardIds().Select(x => (JsonNode)x).ToArray()),
            ["mapGenerationCount"] = rm.MapSelectionSynchronizer.MapGenerationCount,
            ["progressSha"] = ShellUtil.Sha(ProgressToJson()),
        };
        return o.ToJsonString();
    }
}

internal static class ShellUtil
{
    /// <summary>两份指纹逐键比较，返回不同的路径（最多 n 条）。拷自摸底 RunSnapshot.DiffFingerprints。</summary>
    public static List<string> DiffJson(string a, string b, int n = 8)
    {
        List<string> o = [];
        Walk(JsonNode.Parse(a), JsonNode.Parse(b), "$", o, n);
        return o;
    }

    static void Walk(JsonNode? a, JsonNode? b, string path, List<string> o, int n)
    {
        if (o.Count >= n) return;
        if (a is JsonObject oa && b is JsonObject ob)
        {
            foreach (string k in oa.Select(kv => kv.Key).Union(ob.Select(kv => kv.Key))) Walk(oa[k], ob[k], $"{path}.{k}", o, n);
            return;
        }
        if (a is JsonArray aa && b is JsonArray ab)
        {
            if (aa.Count != ab.Count) { o.Add($"{path} 长度 {aa.Count} vs {ab.Count}"); return; }
            for (int i = 0; i < aa.Count; i++) Walk(aa[i], ab[i], $"{path}[{i}]", o, n);
            return;
        }
        string sa = a?.ToJsonString() ?? "null", sb = b?.ToJsonString() ?? "null";
        if (sa != sb) o.Add($"{path}: {(sa.Length > 60 ? sa[..60] : sa)} vs {(sb.Length > 60 ? sb[..60] : sb)}");
    }

    public static string Sha(string s) => Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(s)))[..16];
}
