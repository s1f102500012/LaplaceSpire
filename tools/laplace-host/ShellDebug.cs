using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 只用于测试的调试命令（debug_*）：把局面直接送进平常很少走到的界面（指定事件、指定房间、给遗物 / 金币、发自定义奖励组），
/// 用来检查这些界面的合法动作枚举、执行与快照恢复。**不在正常流程里使用**：用过之后这一局的尾记 debug_used 为真，
/// 局外轨迹里每次调用记一条 kind=debug。只在地图界面（当前房间已离开、至少走过一格）可用。
///
/// 走到的游戏代码（读码确认不写盘、不联网）：RunManager.EnterRoomDebug（与 EnterMapPointInternal 同样的离房 / 建房 / 进房，
/// 不调 SaveRun；CombatReplayWriter.RecordInitialState 只记内存）、RelicCmd.Obtain（MarkRelicAsSeen 只改内存进度）、
/// PlayerCmd.GainGold、RewardsCmd.OfferCustom（与事件发奖励同一条路）。
/// </summary>
internal sealed partial class ShellDriver
{
    /// <summary>这一局用过调试命令。</summary>
    public bool DebugUsed;

    public JsonObject Debug(string cmd, JsonObject req)
    {
        if (!InProgress) throw new ShellError("no_run", "还没有 reset");
        if (AbortReason != null) throw new ShellError("run_aborted", $"这一局已中止：{AbortReason}");
        string screen = Screen();
        RunState st = S;
        if (cmd == "debug_win_combat")
        {
            // 只供测试（第三幕侦察）：战斗界面上复用 peek 的「杀光敌人 + 检查胜负」结束当前战斗，停在战后奖励界面，不恢复快照。
            // 战后奖励与实打可能不同的情形同 peek nodes（逃跑 / 偷钱的敌人、看战斗过程的遗物）；血量、药水不变。
            if (screen != "combat") throw new ShellError("wrong_screen", $"debug_win_combat 只能在战斗界面用；当前 {screen}");
            DebugUsed = true;
            int errBefore0 = Host.Errors.ErrorLines;
            JsonObject w = new() { ["debug"] = cmd, ["result"] = ForceWinRewards() };
            CheckGameErrors(errBefore0, cmd);
            AfterAction();
            return w;
        }
        if (screen != "map" || st.CurrentRoom is not MapRoom || st.VisitedMapCoords.Count == 0)
            throw new ShellError("wrong_screen", $"调试命令只能在地图界面（已离开房间、至少走过一格）用；当前 {screen}，房间 {st.CurrentRoom?.GetType().Name}，已走 {st.VisitedMapCoords.Count} 格");
        DebugUsed = true;
        int errBefore = Host.Errors.ErrorLines;
        JsonObject r = new() { ["debug"] = cmd };
        switch (cmd)
        {
            case "debug_enter_event":
            {
                string id = Req(req, "event");
                EventModel ev = ModelDb.AllEvents.FirstOrDefault(e => e.Id.Entry == id) ?? throw new ShellError("bad_request", $"没有事件 {id}");
                EnterDebugRoom(RoomType.Event, MapPointType.Unknown, ev);
                r["event"] = id;
                break;
            }
            case "debug_enter_room":
            {
                string rt = Req(req, "room_type");
                if (!Enum.TryParse(rt, ignoreCase: true, out RoomType roomType) || roomType is RoomType.Map or RoomType.Unassigned or RoomType.Event)
                    throw new ShellError("bad_request", $"room_type 只支持 Monster / Elite / Boss / Shop / Treasure / RestSite（{rt}）；事件用 debug_enter_event");
                AbstractModel? model = null;
                if (req["encounter"]?.GetValue<string>() is { } encId)
                {
                    EncounterModel enc = ModelDb.AllEncounters.FirstOrDefault(e => e.Id.Entry == encId) ?? throw new ShellError("bad_request", $"没有遭遇 {encId}");
                    model = enc.ToMutable();
                }
                // 只供测试：进房前把洗牌随机数（RunRngSet.Shuffle，开战时 PopulateCombatState 用它打乱抽牌堆、战斗中洗牌也用它）
                // 多推进若干步，同一局面换一种抽牌顺序（首领探针量抽牌噪声用）
                int adv = req["shuffle_advance"]?.GetValue<int>() ?? 0;
                if (adv < 0) throw new ShellError("bad_request", "shuffle_advance 不能为负");
                if (adv > 0)
                {
                    for (int i = 0; i < adv; i++) st.Rng.Shuffle.NextUnsignedLong();   // v0.114 的 Rng 没有计数器，逐个取数推进
                    r["shuffleAdvance"] = adv;
                }
                EnterDebugRoom(roomType, MapPointType.Unassigned, model);
                r["roomType"] = roomType.ToString();
                break;
            }
            case "debug_grant_relic":
            {
                string id = Req(req, "relic");
                RelicModel relic = ModelDb.AllRelics.FirstOrDefault(x => x.Id.Entry == id) ?? throw new ShellError("bad_request", $"没有遗物 {id}");
                Time("调试", () => Pump(RelicCmd.Obtain(relic.ToMutable(), Me), $"debug_grant_relic {id}"));
                r["relic"] = id;
                break;
            }
            case "debug_grant_card":
            {
                // 与事件 / 遗物往牌组加牌同一条路：RunState.CreateCard（从规范牌建可变实例）→ CardPileCmd.Add(…, PileType.Deck)；
                // 要升级时再走 CardCmd.Upgrade（休息处锻造同一条路）。只改内存。
                string id = Req(req, "card");
                int ups = req["upgrades"]?.GetValue<int>() ?? 0;
                if (ups < 0) throw new ShellError("bad_request", "upgrades 不能为负");
                CardModel canon = ModelDb.AllCards.FirstOrDefault(c => c.Id.Entry == id) ?? throw new ShellError("bad_request", $"没有牌 {id}");
                CardModel card = st.CreateCard(canon, Me);
                Time("调试", () => Pump(CardPileCmd.Add(card, PileType.Deck), $"debug_grant_card {id}"));
                for (int i = 0; i < ups && card.IsUpgradable; i++)
                    CardCmd.Upgrade(card);
                r["card"] = id;
                r["upgrades"] = card.CurrentUpgradeLevel;
                r["deckSize"] = PileType.Deck.GetPile(Me).Cards.Count;
                break;
            }
            case "debug_grant_gold":
            {
                int amount = req["amount"]?.GetValue<int>() ?? throw new ShellError("bad_request", "debug_grant_gold 要给 amount");
                if (amount <= 0) throw new ShellError("bad_request", "amount 要大于 0");
                Time("调试", () => Pump(PlayerCmd.GainGold(amount, Me), "debug_grant_gold"));
                r["gold"] = Me.Gold;
                break;
            }
            case "debug_offer_rewards":
            {
                JsonArray spec = req["rewards"] as JsonArray ?? throw new ShellError("bad_request", "debug_offer_rewards 要给 rewards 数组");
                List<Reward> list = spec.Select(x => BuildReward(x as JsonObject ?? throw new ShellError("bad_request", "rewards 的每项要是对象"))).ToList();
                if (list.Count == 0) throw new ShellError("bad_request", "rewards 不能为空");
                // 与事件 / 遗物发奖励同一条路：RewardsSet.WithCustomRewards(...).Offer()（挂起在奖励界面，任务等调用方领完才完成）
                Time("调试", () => Pump(RewardsCmd.OfferCustom(Me, list), "debug_offer_rewards"));
                break;
            }
            case "debug_stall_turn_loop":
            {
                // 回归自检用：模拟「上一场战斗的回合循环永远不结束」（event-sweep 第 3.3 节的机理）——把战斗管理器记的回合循环任务
                // 换成一个永远不完成的任务。之后进战斗房应中止为 combat_not_started，恢复快照 / reset 应中止为 stale_turn_loop。
                CombatManager.Instance._turnLoopTask = new TaskCompletionSource().Task;
                r["stalled"] = true;
                break;
            }
            default:
                throw new ShellError("unknown_command", $"不认识的调试命令 {cmd}");
        }
        CheckGameErrors(errBefore, cmd);
        AfterAction();
        return r;
    }

    static string Req(JsonObject req, string key) => req[key]?.GetValue<string>() is { Length: > 0 } s ? s : throw new ShellError("bad_request", $"要给 {key}");

    void EnterDebugRoom(RoomType roomType, MapPointType pointType, AbstractModel? model)
    {
        RoomActions.Clear();
        EntrySnapshot = null;
        RoomHadCombat = false;
        Time("调试", () => Pump(RunManager.Instance.EnterRoomDebug(roomType, pointType, model, showTransition: false), $"EnterRoomDebug {roomType}"));
    }

    /// <summary>{"kind":"card","count"?:3} | {"kind":"gold","amount"} | {"kind":"potion","id"?} | {"kind":"relic","id"?} | {"kind":"linked","of":[...]}</summary>
    Reward BuildReward(JsonObject o)
    {
        string kind = o["kind"]?.GetValue<string>() ?? throw new ShellError("bad_request", "奖励项要给 kind");
        var me = Me;
        switch (kind)
        {
            case "card":
                return new CardReward(CardCreationOptions.ForRoom(me, RoomType.Monster), o["count"]?.GetValue<int>() ?? 3, me);
            case "gold":
                return new GoldReward(o["amount"]?.GetValue<int>() ?? throw new ShellError("bad_request", "gold 要给 amount"), me);
            case "potion":
                if (o["id"]?.GetValue<string>() is { } pid)
                    return new PotionReward((ModelDb.AllPotions.FirstOrDefault(p => p.Id.Entry == pid) ?? throw new ShellError("bad_request", $"没有药水 {pid}")).ToMutable(), me);
                return new PotionReward(me);
            case "relic":
                if (o["id"]?.GetValue<string>() is { } rid)
                    return new RelicReward((ModelDb.AllRelics.FirstOrDefault(p => p.Id.Entry == rid) ?? throw new ShellError("bad_request", $"没有遗物 {rid}")).ToMutable(), me);
                return new RelicReward(me);
            case "linked":
            {
                JsonArray of = o["of"] as JsonArray ?? throw new ShellError("bad_request", "linked 要给 of 数组");
                List<Reward> kids = of.Select(x => BuildReward(x as JsonObject ?? throw new ShellError("bad_request", "of 的每项要是对象"))).ToList();
                if (kids.Count < 2) throw new ShellError("bad_request", "linked 至少两项");
                return new LinkedRewardSet(kids, me);
            }
            default:
                throw new ShellError("bad_request", $"不支持的奖励种类 {kind}");
        }
    }
}
