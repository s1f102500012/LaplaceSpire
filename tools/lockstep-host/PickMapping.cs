using System.Text;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.TestSupport;

namespace OfflineSearchHarness;

/// <summary>
/// 选牌按身份映射（2026-12-01）。
///
/// 旧办法：Rust 每问一次选择，就按 HotKernel 选牌的（牌 ID、升级、同键次序）在 Rust 候选里找下标。
/// HotKernel 的「同键次序」按它自己的完整状态键计，Rust 侧只按 ID+升级 数，同名多副本时会选到另一张（H1 类）。
///
/// 新办法：先让真游戏执行本步，<see cref="RecordingCardSelector"/> 在每次选牌时记下真游戏实际选中的那几张牌
/// 此刻的可观察身份（所在牌堆、位置、身份键），Rust 再按同一身份键在候选里找：
/// - 身份键 = 牌 ID | 升级 | 当前实际费用（能量/星，生成牌不计）| 附魔（ID、层数、状态）| 苦痛（ID、层数）
///   | 有效关键词（本地 ∪ 外加 − 外减，排序）| 下次打出消耗 | 基础重放次数 | 本回合保留 | 本回合奇巧；
///   另要求所在牌堆相同。
/// - 同堆同键的候选有多张：取「在该堆同键牌里的名次」与真游戏那张相同的；名次对不上就取第一张——键相同即可观察状态全同，任选其一安全。
/// - 找不到：记为「选牌映射失败」单独计数并跳过本步，不退回旧的按次序办法。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    internal static readonly string[] PileNames = ["hand", "draw", "discard", "exhaust", "play"];

    /// <summary>真游戏选中的一张牌在选牌那一刻的身份。Pile 为 "none" 表示不在任何战斗牌堆（生成的候选牌），Rank 此时是候选列表下标。</summary>
    internal sealed record LiveCardIdentity(string Pile, int Index, int Rank, string Key)
    {
        public override string ToString() => $"{Pile}[{Index}]#{Rank} {Key}";
    }

    internal sealed record LiveChoiceWindow(int Min, int Max, int OptionCount, List<LiveCardIdentity> Picks);

    /// <summary>
    /// 包一层上游 LockstepCardSelector：选法完全不变（仍按 HotKernel 的选牌喂回真游戏），只额外记下真游戏每个选择窗口实际选中的牌。
    /// 真游戏在候选数 ≤ 最少选数且不要求手动确认时不调选择器（原版 CardSelectCmd 自动全选），这种窗口不会被记下。
    /// </summary>
    internal sealed class RecordingCardSelector(ICardSelector inner, Player player) : ICardSelector
    {
        public List<LiveChoiceWindow> Windows { get; } = [];

        public async Task<IEnumerable<CardModel>> GetSelectedCards(IEnumerable<CardModel> options, int minSelect, int maxSelect)
        {
            List<CardModel> optList = options.ToList();
            List<CardModel> picked = (await inner.GetSelectedCards(optList, minSelect, maxSelect)).ToList();
            Windows.Add(new LiveChoiceWindow(minSelect, maxSelect, optList.Count, picked.Select(c => IdentifyLiveCard(player, c, optList)).ToList()));
            return picked;
        }

        public CardRewardSelection GetSelectedCardReward(IReadOnlyList<CardCreationResult> options, IReadOnlyList<CardRewardAlternative> alternatives)
            => inner.GetSelectedCardReward(options, alternatives);
    }

    /// <summary>真游戏一张候选牌此刻的身份：所在牌堆、位置、同堆同键名次、身份键；不在战斗牌堆的生成候选记 none + 候选下标。</summary>
    internal static LiveCardIdentity IdentifyLiveCard(Player player, CardModel c, List<CardModel> optList)
    {
        PlayerCombatState pcs = player.PlayerCombatState!;
        foreach ((string name, Func<PlayerCombatState, CardPile> pileOf) in CostPiles)
        {
            IReadOnlyList<CardModel> cards = pileOf(pcs).Cards;
            int idx = -1;
            for (int i = 0; i < cards.Count; i++)
            {
                if (ReferenceEquals(cards[i], c)) { idx = i; break; }
            }
            if (idx < 0)
                continue;
            string key = LiveIdentityKey(c, withCost: true);
            int rank = 0;
            for (int i = 0; i < idx; i++)
            {
                if (LiveIdentityKey(cards[i], withCost: true) == key)
                    rank++;
            }
            return new LiveCardIdentity(name, idx, rank, key);
        }
        int oi = optList.FindIndex(x => ReferenceEquals(x, c));
        return new LiveCardIdentity("none", oi, oi, LiveIdentityKey(c, withCost: false));
    }

    // ---------------- 身份键 ----------------

    private static string LiveIdentityKey(CardModel c, bool withCost)
    {
        HashSet<string> kw = c.GetKeywordsWithSources(KeywordSources.Local).Select(static k => k.ToString()).ToHashSet(StringComparer.Ordinal);
        foreach (var k in c._keywordsAddedFromOutside) kw.Add(k.ToString());
        foreach (var k in c._keywordsRemovedFromOutside) kw.Remove(k.ToString());
        return FormatIdentityKey(
            c.Id.ToString(), c.CurrentUpgradeLevel, withCost ? LiveCost(c) : "-",
            c.Enchantment is null ? "-" : $"{c.Enchantment.Id}:{c.Enchantment.Amount}:{c.Enchantment.Status}",
            c.Affliction is null ? "-" : $"{c.Affliction.Id}:{c.Affliction.Amount}",
            kw, c.ExhaustOnNextPlay, c.BaseReplayCount, c._hasSingleTurnRetain, c._hasSingleTurnSly);
    }

    private static string RustIdentityKey(JsonObject card, string? cost)
    {
        HashSet<string> kw = Strings(card["localKeywords"]).ToHashSet(StringComparer.Ordinal);
        foreach (string k in Strings(card["keywordsAddedFromOutside"])) kw.Add(k);
        foreach (string k in Strings(card["keywordsRemovedFromOutside"])) kw.Remove(k);
        string ench = card["enchantment"] is JsonObject e
            ? $"{e["enchantmentId"]!.GetValue<string>()}:{e["amount"]!.GetValue<int>()}:{e["status"]!.GetValue<string>()}" : "-";
        string aff = card["affliction"] is JsonObject a
            ? $"{a["afflictionId"]!.GetValue<string>()}:{a["amount"]!.GetValue<int>()}" : "-";
        return FormatIdentityKey(
            card["cardId"]!.GetValue<string>(), card["upgradeLevel"]!.GetValue<int>(), cost ?? "-", ench, aff, kw,
            Bool(card["exhaustOnNextPlay"]), card["baseReplayCount"]?.GetValue<int>() ?? 0,
            Bool(card["temporaryRetainThisTurn"]), Bool(card["temporarySlyThisTurn"]));
    }

    private static string FormatIdentityKey(string id, int upg, string cost, string ench, string aff, HashSet<string> kw,
        bool exhaustNext, int replay, bool retain, bool sly)
    {
        StringBuilder sb = new();
        sb.Append(id).Append('+').Append(upg).Append('|').Append(cost).Append("|ench=").Append(ench).Append("|aff=").Append(aff)
          .Append("|kw=").Append(string.Join(",", kw.OrderBy(static k => k, StringComparer.Ordinal)));
        if (exhaustNext) sb.Append("|exhaustNext");
        if (replay != 0) sb.Append("|replay=").Append(replay);
        if (retain) sb.Append("|retain1");
        if (sly) sb.Append("|sly1");
        return sb.ToString();
    }

    private static IEnumerable<string> Strings(JsonNode? n)
        => n is JsonArray arr ? arr.Select(static x => x!.GetValue<string>()) : [];

    private static bool Bool(JsonNode? n) => n is JsonValue v && v.TryGetValue(out bool b) && b;

    /// <summary>Rust 状态里每张牌的（牌堆、位置、身份键、同堆同键名次）。费用取 step-host 响应的 derived.costs。</summary>
    private sealed record RustCardIdentity(int Handle, string Pile, int Index, int Rank, string Key);

    private static Dictionary<int, RustCardIdentity> IndexRustCards(JsonObject state, JsonObject? derivedCosts)
    {
        Dictionary<int, JsonObject> byHandle = [];
        foreach (JsonNode? c in state["cards"]!.AsArray())
            byHandle[c!["handle"]!.GetValue<int>()] = c.AsObject();
        Dictionary<int, RustCardIdentity> res = [];
        foreach (string pile in PileNames)
        {
            if (state["player"]?[$"{pile}Handles"] is not JsonArray hs)
                continue;
            JsonArray? costs = derivedCosts?[pile] as JsonArray;
            Dictionary<string, int> seen = new(StringComparer.Ordinal);
            for (int i = 0; i < hs.Count; i++)
            {
                int h = hs[i]!.GetValue<int>();
                if (!byHandle.TryGetValue(h, out JsonObject? card))
                    continue;
                string? cost = costs != null && i < costs.Count ? costs[i]!.GetValue<string>() : "?";
                string key = RustIdentityKey(card, cost);
                seen.TryGetValue(key, out int rank);
                seen[key] = rank + 1;
                res[h] = new RustCardIdentity(h, pile, i, rank, key);
            }
        }
        foreach ((int h, JsonObject card) in byHandle)
        {
            if (!res.ContainsKey(h))
                res[h] = new RustCardIdentity(h, "none", -1, -1, RustIdentityKey(card, null));
        }
        return res;
    }

    /// <summary>
    /// 把真游戏一个窗口选中的牌映射到 Rust 本窗口的候选下标。全部找到返回下标表；任何一张找不到返回 null，why 给出原因。
    /// </summary>
    private static List<int>? MapLiveWindow(LiveChoiceWindow w, JsonArray cands, Dictionary<int, RustCardIdentity> ids, out string? why)
    {
        why = null;
        List<int> sel = [];
        foreach (LiveCardIdentity p in w.Picks)
        {
            int exact = -1, first = -1;
            for (int i = 0; i < cands.Count; i++)
            {
                if (sel.Contains(i))
                    continue;
                if (!ids.TryGetValue(cands[i]!.GetValue<int>(), out RustCardIdentity? r))
                    continue;
                if (r.Pile != p.Pile || r.Key != p.Key)
                    continue;
                if (first < 0)
                    first = i;
                // 牌堆内：同键名次相同；生成牌：候选下标相同。
                if ((p.Pile != "none" && r.Rank == p.Rank) || (p.Pile == "none" && i == p.Rank))
                {
                    exact = i;
                    break;
                }
            }
            int found = exact >= 0 ? exact : first;
            if (found < 0)
            {
                why = DescribeMiss(p, cands, ids);
                return null;
            }
            sel.Add(found);
        }
        return sel;
    }

    private static string DescribeMiss(LiveCardIdentity p, JsonArray cands, Dictionary<int, RustCardIdentity> ids)
    {
        string id = p.Key[..p.Key.IndexOf('|')];
        List<string> same = [];
        foreach (JsonNode? c in cands)
        {
            if (ids.TryGetValue(c!.GetValue<int>(), out RustCardIdentity? r) && r.Key.StartsWith(id + "|", StringComparison.Ordinal))
                same.Add($"{r.Pile}[{r.Index}]#{r.Rank} {r.Key}");
        }
        return $"真游戏 {p}；Rust 同 ID 候选 {(same.Count == 0 ? "无" : string.Join(" / ", same))}";
    }

    /// <summary>映射失败的类别（计数用）：同 ID 候选没有 / 同 ID 有但牌堆不同 / 身份键哪一段不同。</summary>
    private static string MissCategory(string why)
    {
        if (why.Contains("同 ID 候选 无", StringComparison.Ordinal))
            return "Rust 候选里没有同 ID 牌";
        return "Rust 候选里有同 ID 牌但身份键或牌堆不同";
    }

    /// <summary>
    /// 选牌映射失败 / Rust 多问窗口时存一个包（每类最多 3 个）：最后一次发给 Rust 的请求、它的 NeedsChoice 响应、真游戏记下的窗口、已映射的窗口。
    /// 目录 OUT/repro/pick/&lt;跳过原因&gt;/fNN-sNNN/。
    /// </summary>
    private static void SavePickRepro(Options o, Stats stats, StepRecord rec, string work, List<LiveChoiceWindow> live, List<List<int>> mapped, string? why)
    {
        string cls = "pick/" + (rec.Reason ?? "?");
        stats.ReproSaved.TryGetValue(cls, out int n);
        if (n >= 3)
            return;
        stats.ReproSaved[cls] = n + 1;
        string dir = Path.Combine(o.OutDir, "repro", "pick", Sanitize(rec.Reason ?? "?"), $"f{rec.Fight:D2}-s{rec.Step:D3}");
        Directory.CreateDirectory(dir);
        File.Copy(Path.Combine(work, "req.json"), Path.Combine(dir, "step-request.json"), true);
        File.Copy(Path.Combine(work, "rk1.json"), Path.Combine(dir, "rust-response.json"), true);
        File.WriteAllText(Path.Combine(dir, "live-windows.json"), System.Text.Json.JsonSerializer.Serialize(new
        {
            rec.Fight, rec.Tag, rec.Step, rec.Entity, rec.Reason, Why = why, MappedWindows = mapped,
            Live = live.Select(static w => new { w.Min, w.Max, w.OptionCount, Picks = w.Picks.Select(static p => p.ToString()) }),
        }, Pretty));
    }

    /// <summary>出牌映射用的身份键（只用状态 JSON，不含费用；费用逐位置已由实质层比较保证一致）。</summary>
    private static string JsonPlayIdentity(JsonObject st, int handIdx)
    {
        int h = st["player"]!["handHandles"]!.AsArray()[handIdx]!.GetValue<int>();
        JsonObject? c = st["cards"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == h)?.AsObject();
        return c == null ? "?" : RustIdentityKey(c, null);
    }
}
