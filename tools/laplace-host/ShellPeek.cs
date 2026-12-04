using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// peek：在同一次「保存 → 试走 → 恢复」里取完多类未来信息。
/// 地图界面：用房间边界快照（恢复后站回地图）。房间里（事件、待解战斗）：用进房快照恢复、再重放本房间里已做过的动作回到当前状态
/// （本房间里打过战斗时不支持，战斗重放要重新求解）。试走期间不写日志、不计步数。
/// </summary>
internal sealed partial class ShellDriver
{
    public void ResetRoomState()
    {
        ShellDecisions.Reset();
        _rewards.Clear();
        _shopLeft.Clear();
        _restLeft.Clear();
        _restChosen.Clear();
        _treasurePhase.Clear();
        _fakeMerchantLeft.Clear();
        _selectChosen.Clear();
        _selectFor = null;
        _combatBegan.Clear();
        ShellWinCapture.BeforeKill = null;
        GameOverHandled = false;
    }

    /// <summary>
    /// 恢复快照之前：把还挂着的决策点（选牌 / 卡牌奖励 / 卡包 / 奖励组）以「不选」收尾，让等着它们的旧任务走完。
    /// 原来只把这些引用置空（ResetRoomState），等它们的旧任务永远挂着：例如 peek 进战斗房时，开战回合开始的遗物
    /// （TOASTY_MITTENS 的 AfterPlayerTurnStart → CardSelectCmd.FromHand）挂起选牌，恢复之后同一进程里再进战斗房就不开战
    /// （房间直接被当成走完，回到地图）。收尾只作用于马上要被丢弃的旧局面。
    /// </summary>
    public void AbandonPendingDecisions()
    {
        for (int round = 0; round < 10; round++)
        {
            bool any = false;
            if (ShellDecisions.CardSelect is { } cs) { ShellDecisions.CardSelect = null; any |= cs.Tcs.TrySetResult([]); }
            if (ShellDecisions.CardReward is { } cr) { ShellDecisions.CardReward = null; any |= cr.Tcs.TrySetResult(null); }
            if (ShellDecisions.Bundle is { } b) { ShellDecisions.Bundle = null; any |= b.Tcs.TrySetResult([]); }
            foreach (PendingRewards p in _rewards.ToList()) { _rewards.Remove(p); any |= p.Gate.TrySetResult(); }
            if (!any) return;
            AbandonedDecisions++;
            try { Loop.DrainPending(); } catch (Exception ex) { Console.Error.WriteLine($"[restore] 收尾挂起的决策点时出错：{ex.GetType().Name}: {ex.Message}"); }
        }
    }

    /// <summary>恢复快照时收尾过挂起决策点的次数（stats 里能看到）。</summary>
    public static int AbandonedDecisions;

    public JsonObject Peek(JsonArray queries)
    {
        if (!InProgress) throw new ShellError("no_run", "还没有 reset");
        if (AbortReason != null) throw new ShellError("run_aborted", $"这一局已中止：{AbortReason}");
        string screen = Screen();
        bool atMap = screen == "map";
        if (!atMap && screen is not ("event" or "combat" or "card_select" or "rest_site"))
            throw new ShellError("peek_unsupported", $"peek 只在地图、事件、待解战斗、房间里的选牌 / 休息处界面可用（当前 {screen}）");
        if (!atMap && (EntrySnapshot == null || RoomHadCombat))
            throw new ShellError("peek_unsupported", "本房间没有进房快照或已经打过战斗，不能在房间里试走");
        // 记下回到当前状态需要的东西
        RunSnapshot? mapSnap = atMap ? RunSnapshot.Take(this) : null;
        RunSnapshot? entry = EntrySnapshot;
        List<string> roomActions = [.. RoomActions];
        string fp0 = RunSnapshot.Fingerprint();
        int step0 = StepNo;
        JsonArray results = [];
        bool prevReplay = Replaying;
        Replaying = true;
        try
        {
            foreach (JsonNode? q in queries)
            {
                string kind = q?["kind"]?.GetValue<string>() ?? throw new ShellError("bad_request", "peek 的每个查询要有 kind");
                JsonObject r = new() { ["kind"] = kind };
                switch (kind)
                {
                    case "nodes":
                        if (!atMap) throw new ShellError("peek_unsupported", "nodes 只在地图界面可用");
                        bool rewards = q!["combat_rewards"]?.GetValue<bool>() ?? true;
                        List<MapPoint> pts = ShellMap.Travelable(S).OrderBy(p => p.coord.col).ToList();
                        if (q["coords"] is JsonArray cs)
                            pts = pts.Where(p => cs.Any(c => c![0]!.GetValue<int>() == p.coord.col && c[1]!.GetValue<int>() == p.coord.row)).ToList();
                        JsonArray nodes = [];
                        foreach (MapPoint p in pts)
                        {
                            DoMapMove(p);
                            AfterAction();
                            ThrowIfFatal();
                            JsonObject info = RoomInfo();
                            info["coord"] = PointLabel(p);
                            if (rewards && Screen() == "combat") info["combatRewards"] = ForceWinRewards();
                            nodes.Add(info);
                            BackTo(mapSnap, entry, roomActions);
                        }
                        r["nodes"] = nodes;
                        break;
                    case "path":
                        if (!atMap) throw new ShellError("peek_unsupported", "path 只在地图界面可用");
                        JsonArray rooms = [];
                        foreach (JsonNode? c in q!["coords"]!.AsArray())
                        {
                            MapPoint? p = ShellMap.Travelable(S).FirstOrDefault(x => x.coord.col == c![0]!.GetValue<int>() && x.coord.row == c[1]!.GetValue<int>());
                            if (p == null) { rooms.Add(new JsonObject { ["coord"] = $"{c![0]},{c[1]}", ["error"] = "不可达" }); break; }
                            DoMapMove(p);
                            AfterAction();
                            ThrowIfFatal();
                            JsonObject info = RoomInfo();
                            info["coord"] = PointLabel(p);
                            rooms.Add(info);
                            if (RunEnded()) break;
                            SkipRoomForPath();
                        }
                        r["rooms"] = rooms;
                        r["note"] = "路线上的房间内容被强制跳过（战斗直接杀光敌人、不领奖励；事件、商店等直接离开）；问号房的房型只取决于随机数流、概率状态与路线，是准确的，其余信息只对第一个房间准确";
                        BackTo(mapSnap, entry, roomActions);
                        break;
                    case "event_options":
                    case "rest_options":
                    {
                        // rest_options：休息处每个选项选完之后（与 event_options 同一写法）；expand = true：选项引出房间里的选牌时，
                        // 对选牌界面的每个候选再试走一层（选它、多选时再确认），记「选它之后」相对「选项之后」的变化（select.cands）
                        string want = kind == "event_options" ? "event" : "rest_site";
                        if (screen != want) throw new ShellError("peek_unsupported", $"{kind} 只在 {want} 界面可用");
                        bool expand = q!["expand"]?.GetValue<bool>() ?? false;
                        JsonArray opts = [];
                        foreach (ShellAction a in LegalActions().Where(a => a.Kind == (want == "event" ? "event" : "rest")).ToList())
                        {
                            OutcomeState s0 = OutcomeState.Take();
                            JsonObject before = Brief();
                            Step(a.Key);
                            ThrowIfFatal();
                            JsonObject after = Brief();
                            JsonObject o = new() { ["action"] = a.Key, ["before"] = before, ["after"] = after, ["screen"] = Screen(),
                                                   ["outcome"] = OutcomeState.Take().DiffFrom(s0) };
                            if (Screen() is "card_select" or "card_reward" or "rewards" or "choose_bundle" or "crystal_sphere")
                            {
                                o["pendingLegal"] = new JsonArray(LegalActions().Select(x => (JsonNode)x.Key).ToArray());
                                // 试走停在决策点时带上它的内容（与观测 screen 同一写法：选牌的来源、候选牌、最少 / 最多等）
                                o["pending"] = ShellObservation.ScreenJson(this, Screen());
                            }
                            if (AbortReason != null) o["aborted"] = AbortReason;
                            if (expand && Screen() == "card_select" && AbortReason == null)
                            {
                                PendingCardSelect ps = ShellDecisions.CardSelect!;
                                List<string> picks = LegalActions().Where(x => x.Kind is "card_select_pick" or "card_select_add").Select(x => x.Key).ToList();
                                JsonArray cands = [];
                                foreach (string pk in picks)
                                {
                                    BackTo(mapSnap, entry, roomActions);
                                    Step(a.Key);
                                    ThrowIfFatal();
                                    cands.Add(PickOutcome(pk));
                                    AbortReason = null; AbortCategory = null;
                                }
                                o["select"] = new JsonObject { ["context"] = ps.Ctx.Kind, ["multi"] = Math.Min(ps.Max, ps.Options.Count) > 1, ["cands"] = cands };
                            }
                            opts.Add(o);
                            AbortReason = null; AbortCategory = null;
                            BackTo(mapSnap, entry, roomActions);
                        }
                        r["options"] = opts;
                        break;
                    }
                    case "select_outcomes":
                    {
                        // 房间里的选牌界面：每个候选「只选它（多选时再确认）」之后的变化；multi = 这个界面可选多张（单张结果不代表多张一起选）
                        if (screen != "card_select") throw new ShellError("peek_unsupported", "select_outcomes 只在选牌界面可用");
                        PendingCardSelect ps = ShellDecisions.CardSelect!;
                        List<string> picks = LegalActions().Where(x => x.Kind is "card_select_pick" or "card_select_add").Select(x => x.Key).ToList();
                        JsonArray cands = [];
                        foreach (string pk in picks)
                        {
                            cands.Add(PickOutcome(pk));
                            AbortReason = null; AbortCategory = null;
                            BackTo(mapSnap, entry, roomActions);
                        }
                        r["context"] = ps.Ctx.Kind;
                        r["multi"] = Math.Min(ps.Max, ps.Options.Count) > 1;
                        r["cands"] = cands;
                        break;
                    }
                    case "combat_rewards":
                        if (screen != "combat") throw new ShellError("peek_unsupported", "combat_rewards 只在待解战斗界面可用");
                        r["rewards"] = ForceWinRewards();
                        BackTo(mapSnap, entry, roomActions);
                        break;
                    default:
                        throw new ShellError("bad_request", $"不认识的 peek 种类 {kind}");
                }
                results.Add(r);
            }
        }
        catch
        {
            // 试走里发现战斗管理器坏了（Fatal）：照样恢复回 peek 之前，但这一局保持中止（BackTo 末尾会重新标上 Fatal）
            try { BackTo(mapSnap, entry, roomActions); }
            catch (Exception ex) { if (Fatal == null) Abort("peek_restore_failed", ex.Message); }
            if (Fatal is { } f && AbortReason == null) Abort(f.Category, f.Reason);
            throw;
        }
        finally
        {
            Replaying = prevReplay;
            StepNo = step0;
        }
        string fp1 = RunSnapshot.Fingerprint();
        if (fp1 != fp0) Abort("peek_restore_mismatch", $"peek 恢复后的整份存档与 peek 之前不一致：{string.Join("; ", ShellUtil.DiffJson(fp0, fp1))}");
        return new JsonObject { ["results"] = results, ["restoredIdentical"] = fp1 == fp0 };
    }

    /// <summary>试走中战斗管理器坏了（Fatal）：中止这一局并结束 peek（错误码 run_aborted）。</summary>
    void ThrowIfFatal()
    {
        if (Fatal is not { } f) return;
        throw new ShellError("run_aborted", $"peek 试走时这一局中止（{f.Category}）：{f.Reason}");
    }

    void BackTo(RunSnapshot? mapSnap, RunSnapshot? entry, List<string> roomActions)
    {
        AbortReason = null;
        AbortCategory = null;
        EndInfo = null;
        if (mapSnap != null)
        {
            mapSnap.Restore(this, reenterRoom: false);
            EntrySnapshot = null;
            RoomActions.Clear();
            if (Fatal is { } f) { Abort(f.Category, f.Reason); ThrowIfFatal(); }
            return;
        }
        entry!.Restore(this, reenterRoom: true);
        AfterAction();
        ThrowIfFatal();
        bool prev = Replaying;
        Replaying = true;
        try { foreach (string k in roomActions) Step(k); }
        finally { Replaying = prev; }
        EntrySnapshot = entry;
        RoomActions.Clear();
        RoomActions.AddRange(roomActions);
        RoomHadCombat = false;
    }

    /// <summary>选牌界面上选 pk（加入式的再确认）之后的变化；调用方负责恢复。</summary>
    JsonObject PickOutcome(string pk)
    {
        OutcomeState s0 = OutcomeState.Take();
        Step(pk);
        ThrowIfFatal();
        if (pk.StartsWith("card_select:add:") && Screen() == "card_select" && LegalActions().Any(x => x.Key == "card_select:confirm"))
        {
            Step("card_select:confirm");
            ThrowIfFatal();
        }
        JsonObject o = new() { ["action"] = pk, ["screen"] = Screen(), ["outcome"] = OutcomeState.Take().DiffFrom(s0) };
        if (AbortReason != null) o["aborted"] = AbortReason;
        return o;
    }

    JsonObject Brief()
    {
        var me = Me;
        return new JsonObject
        {
            ["hp"] = me.Creature.CurrentHp, ["maxHp"] = me.Creature.MaxHp, ["gold"] = me.Gold,
            ["deck"] = new JsonArray(me.Deck.Cards.Select(c => (JsonNode)(c.Id.Entry + (c.CurrentUpgradeLevel > 0 ? "+" + c.CurrentUpgradeLevel : ""))).ToArray()),
            ["relics"] = new JsonArray(me.Relics.Select(r => (JsonNode)r.Id.Entry).ToArray()),
            ["potions"] = new JsonArray(me.PotionSlots.Select(p => (JsonNode?)p?.Id.Entry).ToArray()),
        };
    }

    /// <summary>刚进房时的内容：房型、遭遇、事件与选项、商店货架、宝箱遗物、休息处选项。</summary>
    JsonObject RoomInfo()
    {
        RunState st = S;
        AbstractRoom? room = st.CurrentRoom;
        JsonObject o = new() { ["screen"] = Screen(), ["room"] = room?.GetType().Name, ["roomType"] = room?.RoomType.ToString(), ["floor"] = st.TotalFloor };
        if (room is CombatRoom cr) o["encounter"] = cr.Encounter.Id.Entry;
        if (room is EventRoom)
        {
            EventModel? ev = RunManager.Instance.EventSynchronizer.GetLocalEvent();
            o["event"] = ev?.Id.Entry;
            if (ev != null) o["options"] = new JsonArray(ev.CurrentOptions.Select(x => (JsonNode)$"{x.TextKey}{(x.IsLocked ? "(锁)" : "")}").ToArray());
        }
        if (room is MerchantRoom)
            o["shop"] = ShellObservation.Shop(RunManager.Instance.MerchantSynchronizer.GetLocalInventory());
        if (room is TreasureRoom)
            o["treasureRelics"] = new JsonArray((RunManager.Instance.TreasureRoomRelicSynchronizer.CurrentRelics ?? []).Select(r => (JsonNode)r.Id.Entry).ToArray());
        if (Screen() == "rest_site")
            o["restOptions"] = new JsonArray(RunManager.Instance.RestSiteSynchronizer.GetLocalOptions().Select(x => (JsonNode)x.OptionId).ToArray());
        // 进房就停在决策点（开战弹选牌、事件开场的选牌等）：带上它的内容与合法动作
        if (Screen() is "card_select" or "card_reward" or "rewards" or "choose_bundle" or "crystal_sphere")
        {
            o["pending"] = ShellObservation.ScreenJson(this, Screen());
            o["pendingLegal"] = new JsonArray(LegalActions().Select(x => (JsonNode)x.Key).ToArray());
        }
        return o;
    }

    /// <summary>
    /// 用最便宜的方式结束当前战斗（杀光敌人 + 检查胜负，同 AlphaDefect 的 resolve），读战后奖励组。
    /// 摸底已实测奖励只取决于进场前的状态；但金币比例（逃跑的敌人）、偷钱的敌人、看战斗过程的遗物会让它与实打不同。
    /// </summary>
    JsonNode ForceWinRewards()
    {
        Time("peek 强制结束战斗", () =>
        {
            for (int round = 0; round < 8 && CombatManager.Instance.IsInProgress; round++)
            {
                CombatState? cs = CombatManager.Instance.DebugOnlyGetState();
                if (cs == null) break;
                List<Creature> foes = cs.Creatures.Where(c => !c.IsPlayer && c.Side != Me.Creature.Side && c.IsAlive).ToList();
                foreach (Creature f in foes)
                {
                    if (!f.IsAlive || !CombatManager.Instance.IsInProgress) continue;
                    RunTask(CreatureCmd.Kill(f, force: true), "peek 杀敌");
                }
                RunTask(CombatManager.Instance.CheckWinCondition(), "peek 检查胜负");
            }
        });
        Pump(null, "peek 战斗结束后");
        if (CombatManager.Instance.IsInProgress) return new JsonObject { ["error"] = "杀了 8 轮敌人战斗仍未结束" };
        PendingRewards? p = TopRewards;
        if (p == null) return new JsonObject { ["rewards"] = new JsonArray(), ["screen"] = Screen() };
        return new JsonObject { ["rewards"] = ShellObservation.RewardsJson(p.Set) };
    }

    void SkipRoomForPath()
    {
        for (int guard = 0; guard < 20; guard++)
        {
            string s = Screen();
            if (s == "map" || s == "game_over") return;
            if (s == "combat") { ForceWinRewards(); continue; }
            if (s == "rewards") { ProceedRewards(TopRewards!); AfterAction(); continue; }
            switch (S.CurrentRoom)
            {
                case MerchantRoom m: _shopLeft.Add(m); break;
                case RestSiteRoom r: _restLeft.Add(r); break;
                case TreasureRoom t: _treasurePhase[t] = 2; break;
                case EventRoom: return;   // 事件不处理完就走：下一格投票照样能进（EventRoom.Exit 做清理）
                default:
                    if (ShellDecisions.CardSelect is { } cs) { cs.Tcs.TrySetResult([]); Pump(null, "path 跳过选牌"); }
                    else if (ShellDecisions.CardReward is { } cr) { cr.Tcs.TrySetResult(null); Pump(null, "path 跳过"); }
                    else if (ShellDecisions.Bundle is { } b) { b.Tcs.TrySetResult([]); Pump(null, "path 跳过"); }
                    else return;
                    break;
            }
            AfterAction();
        }
    }
}

/// <summary>试走前后的玩家状态（生命、金币、牌组带升级 / 附魔 / 苦难的完整牌、遗物、药水），DiffFrom 给出多重集差。</summary>
internal sealed class OutcomeState
{
    int _hp, _mhp, _gold;
    readonly List<(string Key, JsonObject Card)> _cards = [];
    readonly List<string> _relics = [], _potions = [];

    static string CardKey(CardModel c) => $"{c.Id.Entry}+{c.CurrentUpgradeLevel}"
        + (c.Enchantment == null ? "" : $"#{c.Enchantment.Id.Entry}x{c.Enchantment.Amount}")
        + (c.Affliction == null ? "" : $"!{c.Affliction.Id.Entry}");

    public static OutcomeState Take()
    {
        var me = ShellDriver.Me;
        OutcomeState s = new() { _hp = me.Creature.CurrentHp, _mhp = me.Creature.MaxHp, _gold = me.Gold };
        foreach (CardModel c in me.Deck.Cards) s._cards.Add((CardKey(c), ShellObservation.CardJson(c)));
        s._relics.AddRange(me.Relics.Select(r => r.Id.Entry));
        s._potions.AddRange(me.PotionSlots.Where(p => p != null).Select(p => p!.Id.Entry));
        return s;
    }

    static (List<T> added, List<T> removed) Diff<T>(List<T> b, List<T> a, Func<T, string> key)
    {
        List<T> rem = [], add = [];
        var pool = a.ToList();
        foreach (T x in b)
        {
            int i = pool.FindIndex(y => key(y) == key(x));
            if (i >= 0) pool.RemoveAt(i); else rem.Add(x);
        }
        add.AddRange(pool);
        return (add, rem);
    }

    public JsonObject DiffFrom(OutcomeState b)
    {
        var (ca, cr) = Diff(b._cards, _cards, x => x.Key);
        var (ra, rr) = Diff(b._relics, _relics, x => x);
        var (pa, pr) = Diff(b._potions, _potions, x => x);
        return new JsonObject
        {
            ["dhp"] = _hp - b._hp, ["dmhp"] = _mhp - b._mhp, ["dgold"] = _gold - b._gold, ["mhp"] = b._mhp, ["hp"] = _hp,
            ["cardsAdded"] = new JsonArray(ca.Select(x => (JsonNode)x.Card.DeepClone()).ToArray()),
            ["cardsRemoved"] = new JsonArray(cr.Select(x => (JsonNode)x.Card.DeepClone()).ToArray()),
            ["relicsAdded"] = new JsonArray(ra.Select(x => (JsonNode)x).ToArray()), ["relicsRemoved"] = new JsonArray(rr.Select(x => (JsonNode)x).ToArray()),
            ["potionsAdded"] = new JsonArray(pa.Select(x => (JsonNode)x).ToArray()), ["potionsRemoved"] = new JsonArray(pr.Select(x => (JsonNode)x).ToArray()),
        };
    }
}
