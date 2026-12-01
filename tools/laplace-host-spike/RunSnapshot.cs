using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace OfflineSearchHarness;

/// <summary>
/// 房间边界的整局快照：官方存档序列化（RunManager.ToSave → SerializableRun JSON）+ 存档里没有的几个同步编号。
/// 恢复：RunManager.CleanUp → RunState.FromSerializable → SetUpSavedSingleplayer → Launch → GenerateMap（用存档里的地图）
/// → 快进编号 → LoadIntoLatestMapCoord(new MapRoom())（站回最后一格、不重进那个房间）。
/// </summary>
internal sealed record RunSnapshot(
    string SaveJson,
    uint NextActionId,
    uint NextHookId,
    List<uint> ChoiceIds,
    List<int> RewardIds,
    int MapGenerationCount,
    int MapDecisions,
    int CardRewards,
    List<MegaCrit.Sts2.Core.Map.MapCoord> CantModify,
    string ProgressJson)
{
    /// <summary>
    /// 进程级的进度状态（SaveManager.Progress，离线时只在内存里）：「首次见到」的卡牌、药水、遗物、敌人由它判断，
    /// 判为首次时才写进玩家的 discovered_* 列表（ProgressSaveManager.MarkPotionAsSeen 等）。不随整局存档走，
    /// 分叉之间会串，所以一起存、一起恢复。
    /// </summary>
    static string ProgressToJson() => JsonSerializer.Serialize(SaveManager.Instance.Progress.ToSerializable(),
        JsonSerializationUtility.GetTypeInfo<SerializableProgress>());

    public static bool RestoreProgress = true;
    public static bool FastForwardIds = true;

    /// <summary>
    /// 官方存档的一个往返缺口：SerializableMapPoint.CanBeModified 默认值是 true，却按 WhenWritingDefault 序列化，
    /// 于是值为 false 的点不写进存档、读回来变成 true（真游戏读档也一样）。这里另记这些点，恢复后改回 false。
    /// </summary>
    static IEnumerable<MegaCrit.Sts2.Core.Map.MapPoint> AllPoints(MegaCrit.Sts2.Core.Map.ActMap m)
    {
        var pts = m.GetAllMapPoints().Append(m.StartingMapPoint).Append(m.BossMapPoint);
        if (m.SecondBossMapPoint != null) pts = pts.Append(m.SecondBossMapPoint);
        return pts.Distinct();
    }

    /// <summary>恢复后把 CanBeModified 改回原值（关掉它可以看到官方存档单独往返时的差异）。</summary>
    public static bool FixCanModify = true;

    public static RunSnapshot Take(RunShell shell)
    {
        if (!shell.AtMapBoundary()) throw new InvalidOperationException($"不在地图边界：{shell.Describe()}");
        var rm = RunManager.Instance;
        SerializableRun save = rm.ToSave(null);
        string json = JsonSerializer.Serialize(save, JsonSerializationUtility.GetTypeInfo<SerializableRun>());
        return new RunSnapshot(json,
            rm.ActionQueueSet.NextActionId,
            rm.ActionQueueSynchronizer.NextHookId,
            rm.PlayerChoiceSynchronizer.ChoiceIds.ToList(),
            rm.RewardsSetSynchronizer.GetNextRewardIds().ToList(),
            rm.MapSelectionSynchronizer.MapGenerationCount,
            shell.MapDecisions, shell.CardRewards,
            AllPoints(RunShell.S.Map).Where(p => !p.CanBeModified).Select(p => p.coord).ToList(),
            ProgressToJson());
    }

    public void Restore(RunShell shell)
    {
        var rm = RunManager.Instance;
        shell.DetachRunHooks();
        if (rm.IsInProgress) rm.CleanUp(graceful: false);
        else if (CombatManager.Instance.IsInProgress) CombatManager.Instance.Reset(graceful: false);
        shell.Loop.DrainPending();
        if (RestoreProgress)
            SaveManager.Instance.Progress = ProgressState.FromSerializable(
                JsonSerializer.Deserialize(ProgressJson, JsonSerializationUtility.GetTypeInfo<SerializableProgress>())!,
                new MegaCrit.Sts2.Core.Saves.Validation.DeserializationContext());
        SerializableRun save = JsonSerializer.Deserialize(SaveJson, JsonSerializationUtility.GetTypeInfo<SerializableRun>())
            ?? throw new InvalidDataException("快照反序列化为空");
        RunState state = RunState.FromSerializable(save);
        shell.RunTask(rm.SetUpSavedSingleplayer(state, save), "SetUpSavedSingleplayer");
        // 与新开局一致（SetUpNewSingleplayer(shouldSave:false)）；SetUpSavedSingleplayer 固定设成 true
        rm.ShouldSave = false;
        rm.Launch();
        shell.AttachRunHooks();
        shell.RunTask(rm.GenerateMap(), "GenerateMap");
        if (FixCanModify)
        {
            HashSet<MegaCrit.Sts2.Core.Map.MapCoord> cm = CantModify.ToHashSet();
            foreach (var p in AllPoints(state.Map))
                if (cm.Contains(p.coord)) p.CanBeModified = false;
        }
        if (FastForwardIds)
        {
            rm.ActionQueueSet.FastForwardNextActionId(NextActionId);
            rm.ActionQueueSynchronizer.FastForwardHookId(NextHookId);
            rm.PlayerChoiceSynchronizer.FastForwardChoiceIds(ChoiceIds.ToList());
            rm.RewardsSetSynchronizer.FastForwardRewardIds(RewardIds.ToList());
        }
        shell.RunTask(rm.LoadIntoLatestMapCoord(new MapRoom()), "LoadIntoLatestMapCoord");
        shell.Settle("恢复后");
        shell.MapDecisions = MapDecisions;
        shell.CardRewards = CardRewards;
    }

    /// <summary>
    /// 当前整局的指纹：官方存档 JSON（去掉存档时间、运行时长、重载次数这些与局面无关的字段）+ 同步编号 + 地图生成次数。
    /// 返回规范化后的 JSON 文本（逐字比较用）。
    /// </summary>
    public static string Fingerprint()
    {
        var rm = RunManager.Instance;
        SerializableRun save = rm.ToSave(null);
        JsonObject o = JsonSerializer.SerializeToNode(save, JsonSerializationUtility.GetTypeInfo<SerializableRun>())!.AsObject();
        foreach (string k in new[] { "save_time", "start_time", "run_time", "win_time", "num_reloads", "SaveTime", "StartTime", "RunTime", "WinTime", "NumReloads" })
            o.Remove(k);
        o["~ids"] = new JsonObject
        {
            ["nextActionId"] = rm.ActionQueueSet.NextActionId,
            ["nextHookId"] = rm.ActionQueueSynchronizer.NextHookId,
            ["choiceIds"] = new JsonArray(rm.PlayerChoiceSynchronizer.ChoiceIds.Select(x => (JsonNode)x).ToArray()),
            ["rewardIds"] = new JsonArray(rm.RewardsSetSynchronizer.GetNextRewardIds().Select(x => (JsonNode)x).ToArray()),
            ["mapGenerationCount"] = rm.MapSelectionSynchronizer.MapGenerationCount,
            ["progressSha"] = RunShell.Sha(ProgressToJson()),
        };
        return o.ToJsonString();
    }

    /// <summary>两份指纹逐键比较，返回不同的路径（最多 n 条）。</summary>
    public static List<string> DiffFingerprints(string a, string b, int n = 400)
    {
        List<string> outList = [];
        Walk(JsonNode.Parse(a), JsonNode.Parse(b), "$", outList, n);
        return outList;
    }

    static void Walk(JsonNode? a, JsonNode? b, string path, List<string> outList, int n)
    {
        if (outList.Count >= n) return;
        if (a is JsonObject oa && b is JsonObject ob)
        {
            foreach (string k in oa.Select(kv => kv.Key).Union(ob.Select(kv => kv.Key)))
                Walk(oa[k], ob[k], $"{path}.{k}", outList, n);
            return;
        }
        if (a is JsonArray aa && b is JsonArray ab)
        {
            if (aa.Count != ab.Count) { outList.Add($"{path} 长度 {aa.Count} vs {ab.Count}"); return; }
            for (int i = 0; i < aa.Count; i++) Walk(aa[i], ab[i], $"{path}[{i}]", outList, n);
            return;
        }
        string sa = a?.ToJsonString() ?? "null", sb = b?.ToJsonString() ?? "null";
        if (sa != sb) outList.Add($"{path}: {Cut(sa)} vs {Cut(sb)}");
    }

    static string Cut(string s) => s.Length <= 80 ? s : s[..80] + "…";
}
