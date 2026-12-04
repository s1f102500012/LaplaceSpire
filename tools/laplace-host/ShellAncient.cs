using System.Reflection;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Rngs;
using MegaCrit.Sts2.Core.Events;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Hooks;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Random;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace OfflineSearchHarness;

/// <summary>
/// 先古之民事件将会给出的初始选项（观测 omniscient.acts[i].ancientOptions）。
/// 做法与进房时相同：该幕的先古之民 ToMutable、Owner = 本局玩家、事件随机数按 EventModel.BeginEvent 的同一公式（局种子 + 玩家位
/// + 事件 ID 的确定性哈希）新建，然后调它自己的 GenerateInitialOptions。随机数只由种子决定；但部分选项池看当前牌组 / 遗物
/// （例如牌组里可附魔的牌数、有没有基础打击、某件遗物是否还允许出现），所以给的是「按当前牌组与遗物，现在进去会看到的选项」。
/// 不进房、不调 BeforeEventStarted（不回血）；生成时会碰到的局内随机数流（例如 DUSTY_TOME 的 SetupForPlayer 用玩家的
/// Rewards 流）先全部记下、生成完原样恢复，所以不改动这一局的任何状态。
/// </summary>
internal static class ShellAncient
{
    static readonly MethodInfo? Gen = typeof(EventModel).GetMethod("GenerateInitialOptions", BindingFlags.Instance | BindingFlags.NonPublic);

    public static JsonNode? Options(RunState st, RoomSet rs)
    {
        if (!rs.HasAncient) return null;
        Player me = st.Players[0];
        List<(Rng rng, SerializableRng saved)> rngs = [];
        foreach (RunRngType t in Enum.GetValues<RunRngType>()) { Rng r = st.Rng.GetRng(t); rngs.Add((r, r.ToSerializable())); }
        foreach (PlayerRngType t in Enum.GetValues<PlayerRngType>()) { Rng r = me.PlayerRng.GetRng(t); rngs.Add((r, r.ToSerializable())); }
        try
        {
            if (Gen == null) return new JsonObject { ["error"] = "找不到 EventModel.GenerateInitialOptions" };
            AncientEventModel ev = (AncientEventModel)rs.Ancient.ToMutable();
            ev.Owner = me;
            ev.Rng = new Rng((ulong)((long)st.Rng.Seed + (long)(ev.IsShared ? 0 : st.GetPlayerSlotIndex(me))) + StringHelper.GetDeterministicHashCode(ev.Id.Entry));
            if (!Hook.ShouldAllowAncient(st, me, ev)) return new JsonObject { ["blocked"] = true, ["options"] = new JsonArray() };
            List<EventOption> opts = ((IEnumerable<EventOption>)Gen.Invoke(ev, null)!).Where(o => o != null).ToList();
            JsonArray a = [];
            foreach (EventOption o in opts)
                a.Add(new JsonObject { ["textKey"] = o.TextKey, ["relic"] = o.Relic?.Id.Entry });
            return new JsonObject { ["event"] = ev.Id.Entry, ["options"] = a };
        }
        catch (Exception ex)
        {
            Exception e = ex is TargetInvocationException { InnerException: { } ie } ? ie : ex;
            return new JsonObject { ["error"] = $"{e.GetType().Name}: {e.Message}" };
        }
        finally
        {
            foreach ((Rng r, SerializableRng s) in rngs) r.LoadFromSerializable(s);
        }
    }
}
