using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Combat.History;
using MegaCrit.Sts2.Core.Combat.History.Entries;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;

namespace OfflineSearchHarness;

/// <summary>
/// 对拍的实体覆盖统计（只观察真游戏，不影响动作选择与 Rust 旁路）。
///
/// 「执行」的口径来自真游戏的 <see cref="CombatHistory"/>（订阅 Changed，逐条读新条目，含开战与结局那一步）：
///   card       被打出的牌 ENTRY+升级（CardPlayStarted，含自动出牌；auto 另记 card_auto）
///   power      被施加的能力（PowerReceived）；power_flash 在场时闪过（PowerModel.Flashed）
///   potion     被使用的药水（PotionUsed）
///   move       怪物执行过的招式 MONSTER/MOVE（MonsterPerformedMove）
///   orb        被生成的充能球（OrbChanneled）；generated 战斗中生成的牌（CardGenerated）
///   relic_flash 遗物闪过（RelicModel.Flashed，原版遗物触发效果时普遍调用 Flash，作为「触发过」的近似）
/// 「在场」的口径来自每个步边界的真游戏状态：relic / monster / enchant / affliction / dominion / character / power_present。
/// 每个键记两种次数：exec（真游戏里发生过）与 compared（发生在 Rust 旁路做了比较的步里，即 steps.jsonl 状态为 compared/outcomeOnly）。
/// 边界情形（edge:*）见 <see cref="ObserveStepEdges"/>，同样按步记。
/// </summary>
internal sealed class LockstepCoverage
{
    private sealed class Counts { public int Exec; public int Compared; }

    private readonly Dictionary<string, Dictionary<string, Counts>> _cats = new(StringComparer.Ordinal);
    private readonly HashSet<(string Cat, string Key)> _step = [];
    private readonly List<JsonObject> _fights = [];
    private HashSet<string>? _fightKeys;
    private JsonObject? _fightRow;
    private CombatHistory? _history;
    private int _historySeen;
    private readonly HashSet<RelicModel> _relicSubs = [];
    private readonly HashSet<PowerModel> _powerSubs = [];
    private readonly HashSet<CardModel> _generated = new(ReferenceEqualityComparer.Instance);
    // 遗物触发判定（见 RelicTriggerProbe）：计数器/状态事件、私有字段逐步比对、每步触发键
    private readonly Dictionary<RelicModel, (Action Counter, Action Status)> _relicEvt = new(ReferenceEqualityComparer.Instance);
    private readonly Dictionary<RelicModel, string> _relicFields = new(ReferenceEqualityComparer.Instance);
    private static readonly Dictionary<Type, System.Reflection.FieldInfo[]> RelicFieldCache = [];
    private readonly List<JsonObject> _stepRows = [];
    private int _fightIdx = -1;
    private int _stepIdx;
    public int StepsCommitted;
    public int StepsCompared;

    // ---------------- 订阅 ----------------

    public void Attach()
    {
        _history = CombatManager.Instance.History;
        _historySeen = _history.Entries.Count();
        _history.Changed += OnHistoryChanged;
        // LOCKSTEP_NO_RELIC_PROBE=1 关掉遗物触发探针（A/B 核对探针不改变真游戏行为用）
        if (Environment.GetEnvironmentVariable("LOCKSTEP_NO_RELIC_PROBE") != "1")
        {
            RelicTriggerProbe.Install();
            RelicTriggerProbe.Sink = Add;
        }
    }

    /// <summary>宿主执行动作的窗口（真游戏 RunRealCombatAction 前后），遗物修正/效果只在窗口内与开战期间记。</summary>
    public void BeginAction() => RelicTriggerProbe.InAction = true;

    public void EndAction() => RelicTriggerProbe.InAction = false;

    public void Detach()
    {
        if (_history != null)
            _history.Changed -= OnHistoryChanged;
        RelicTriggerProbe.Sink = null;
        UnsubscribeModels();
    }

    private void OnHistoryChanged()
    {
        if (_history == null)
            return;
        IList<CombatHistoryEntry> list = _history.Entries as IList<CombatHistoryEntry> ?? _history.Entries.ToList();
        if (list.Count < _historySeen)
            _historySeen = 0; // Clear()
        for (int i = _historySeen; i < list.Count; i++)
        {
            try { OnEntry(list[i]); }
            catch { /* 只做统计，读不了的条目跳过 */ }
        }
        _historySeen = list.Count;
    }

    private void OnEntry(CombatHistoryEntry e)
    {
        switch (e)
        {
            case CardPlayStartedEntry cp:
            {
                CardModel c = cp.CardPlay.Card;
                string key = $"{c.Id.Entry}+{c.CurrentUpgradeLevel}";
                Add("card", key);
                if (cp.CardPlay.IsAutoPlay) Add("card_auto", key);
                if (c.EnergyCost.CostsX) Add("edge", "x_cost_played");
                else if (!cp.CardPlay.IsAutoPlay && cp.CardPlay.Resources.EnergySpent == 0) Add("edge", "zero_cost_played");
                if (_generated.Contains(c)) Add("edge", "generated_card_played");
                if (c.Enchantment is { } en) Add("enchant_played", en.Id.Entry);
                if (c.Affliction is { } af) Add("affliction_played", af.Id.Entry);
                break;
            }
            case PowerReceivedEntry pr:
                Add("power", pr.Power.Id.Entry);
                SubscribePower(pr.Power);
                break;
            case PotionUsedEntry pu:
                Add("potion", pu.Potion.Id.Entry);
                break;
            case MonsterPerformedMoveEntry mm:
                Add("move", $"{mm.Monster.Id.Entry}/{mm.Move.Id}");
                break;
            case OrbChanneledEntry oc:
                Add("orb", oc.Orb.Id.Entry);
                break;
            case CardGeneratedEntry cg:
                Add("generated", cg.Card.Id.Entry);
                _generated.Add(cg.Card);
                break;
            case DamageReceivedEntry dr:
                if (dr.Receiver.IsPlayer && dr.Result.UnblockedDamage == 0 && dr.Result.BlockedDamage > 0)
                    Add("edge", "player_hit_fully_blocked");
                if (!dr.Receiver.IsPlayer && dr.Result.OverkillDamage > 0)
                    Add("edge", "enemy_overkill");
                break;
        }
    }

    private void SubscribePower(PowerModel p)
    {
        if (_powerSubs.Add(p))
            p.Flashed += OnPowerFlashed;
    }

    private void OnPowerFlashed(PowerModel p) => Add("power_flash", p.Id.Entry);

    private void OnRelicFlashed(RelicModel r, IEnumerable<Creature> _) => Add("relic_flash", r.Id.Entry);

    private void UnsubscribeModels()
    {
        foreach (RelicModel r in _relicSubs) r.Flashed -= OnRelicFlashed;
        foreach ((RelicModel r, (Action c, Action st)) in _relicEvt) { r.DisplayAmountChanged -= c; r.StatusChanged -= st; }
        _relicEvt.Clear();
        _relicFields.Clear();
        foreach (PowerModel p in _powerSubs) p.Flashed -= OnPowerFlashed;
        _relicSubs.Clear();
        _powerSubs.Clear();
        _generated.Clear();
    }

    // ---------------- 场 / 步 ----------------

    public void BeginFight(int fight, string tag, string phase, int seed)
    {
        _fightKeys = new HashSet<string>(StringComparer.Ordinal);
        _fightRow = new JsonObject { ["fight"] = fight, ["tag"] = tag, ["phase"] = phase, ["seed"] = seed };
        _step.Clear();
        _fightIdx = fight;
        _stepIdx = 0;
        RelicTriggerProbe.InSetup = true;
        RelicTriggerProbe.InAction = false;
        if (_history != null)
            _historySeen = _history.Entries.Count();
    }

    public void EndFight(int steps)
    {
        RelicTriggerProbe.InSetup = false;
        RelicTriggerProbe.InAction = false;
        Commit(false, final: true);
        UnsubscribeModels();
        if (_fightRow != null && _fightKeys != null)
        {
            _fightRow["steps"] = steps;
            _fightRow["keys"] = new JsonArray(_fightKeys.OrderBy(static k => k, StringComparer.Ordinal).Select(static k => (JsonNode?)k).ToArray());
            _fights.Add(_fightRow);
        }
        _fightRow = null;
        _fightKeys = null;
    }

    /// <summary>把本步缓冲的键计入总数。compared = 本步 Rust 旁路做了比较。</summary>
    public void Commit(bool compared, bool final = false)
    {
        int stepIdx = final ? -1 : _stepIdx++;
        if (_step.Count == 0)
            return;
        // 每步的触发键（遗物触发、招式、能力），供 lockstep_coverage.py 与 steps.jsonl 按 (fight, step) 连接
        JsonArray trig = [];
        foreach ((string cat, string key) in _step)
            if ((cat.StartsWith("relic_", StringComparison.Ordinal) && cat != "relic_hook" && cat != "relic_hook_setup")
                || cat is "move" or "power" or "power_flash")
                trig.Add($"{cat}:{key}");
        if (trig.Count > 0)
            _stepRows.Add(new JsonObject { ["fight"] = _fightIdx, ["step"] = stepIdx, ["compared"] = compared, ["keys"] = trig });
        StepsCommitted++;
        if (compared) StepsCompared++;
        foreach ((string cat, string key) in _step)
        {
            if (!_cats.TryGetValue(cat, out var d))
                _cats[cat] = d = new Dictionary<string, Counts>(StringComparer.Ordinal);
            if (!d.TryGetValue(key, out Counts? c))
                d[key] = c = new Counts();
            c.Exec++;
            if (compared) c.Compared++;
            _fightKeys?.Add($"{cat}:{key}");
        }
        _step.Clear();
    }

    private void Add(string cat, string key) => _step.Add((cat, key));

    /// <summary>步边界的在场实体。</summary>
    public void ObservePresence(CombatState combat)
    {
        try
        {
            Player? player = LocalContext.GetMe(combat);
            if (player == null)
                return;
            Add("character", player.Character.Id.Entry);
            foreach (RelicModel r in player.Relics)
            {
                Add("relic", r.Id.Entry);
                if (_relicSubs.Add(r))
                    r.Flashed += OnRelicFlashed;
                if (!_relicEvt.ContainsKey(r))
                {
                    RelicModel rr = r;
                    Action c = () => Add(RelicTriggerProbe.InSetup ? "relic_counter_setup" : "relic_counter", rr.Id.Entry);
                    Action st = () => Add(RelicTriggerProbe.InSetup ? "relic_status_setup" : "relic_status", rr.Id.Entry);
                    r.DisplayAmountChanged += c;
                    r.StatusChanged += st;
                    _relicEvt[r] = (c, st);
                }
                string fv = RelicFieldValues(r);
                if (_relicFields.TryGetValue(r, out string? prev) && prev != fv)
                    Add(RelicTriggerProbe.InSetup ? "relic_field_setup" : "relic_field", r.Id.Entry);
                _relicFields[r] = fv;
            }
            if (combat.RunState.Dominion is { } dom)
                Add("dominion", dom.Id.Entry);
            if (player.PlayerCombatState is { } pcs)
            {
                foreach (CardModel c in pcs.AllCards)
                {
                    if (c.Enchantment is { } e) Add("enchant", e.Id.Entry);
                    if (c.Affliction is { } a) Add("affliction", a.Id.Entry);
                }
                foreach (OrbModel o in pcs.OrbQueue.Orbs)
                    Add("orb_present", o.Id.Entry);
            }
            foreach (Creature cr in combat.Creatures)
            {
                if (cr.Monster is { } m) Add("monster", m.Id.Entry);
                foreach (PowerModel pw in cr.Powers)
                {
                    Add("power_present", pw.Id.Entry);
                    SubscribePower(pw);
                }
            }
        }
        catch
        {
            // 战斗结束后部分状态不可读，跳过
        }
        finally
        {
            RelicTriggerProbe.InSetup = false;
        }
    }

    /// <summary>遗物类自己声明的标量私有字段（计数器、标志）的值串。</summary>
    private static string RelicFieldValues(RelicModel r)
    {
        Type t = r.GetType();
        if (!RelicFieldCache.TryGetValue(t, out var fs))
        {
            fs = t.GetFields(System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.Public
                    | System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.DeclaredOnly)
                .Where(static f => f.FieldType.IsPrimitive || f.FieldType.IsEnum || f.FieldType == typeof(decimal)
                    || Nullable.GetUnderlyingType(f.FieldType) is { } u && (u.IsPrimitive || u.IsEnum))
                .ToArray();
            RelicFieldCache[t] = fs;
        }
        if (fs.Length == 0)
            return "";
        try { return string.Join("|", fs.Select(f => f.GetValue(r)?.ToString() ?? "null")); }
        catch { return "?"; }
    }

    /// <summary>步前快照（边界情形用）。</summary>
    public readonly record struct PreStep(int AliveEnemies, int Draw, int Discard, int Hand);

    public static PreStep Snapshot(CombatState combat)
    {
        try
        {
            Player? p = LocalContext.GetMe(combat);
            PlayerCombatState? pcs = p?.PlayerCombatState;
            return new PreStep(combat.Enemies.Count(static e => e.IsAlive),
                pcs?.DrawPile.Cards.Count ?? 0, pcs?.DiscardPile.Cards.Count ?? 0, pcs?.Hand.Cards.Count ?? 0);
        }
        catch
        {
            return default;
        }
    }

    /// <summary>
    /// 边界情形（按步记）：
    ///   multi_enemy_death_one_action  一个动作后存活敌人比动作前少 2 个以上（含敌人回合内）
    ///   lethal_action                 本动作后战斗胜利
    ///   player_defeated               本动作后战斗失败
    ///   reshuffle_signature           动作前弃牌堆 ≥2、动作后弃牌堆为 0 且抽牌堆变多（重洗的特征，近似）
    ///   hand_full                     动作前或后手牌 ≥10
    ///   player_low_hp                 动作后玩家生命 ≤ 最大生命的 20%（且 >0）
    /// 另由历史条目记：x_cost_played / zero_cost_played / generated_card_played / player_hit_fully_blocked / enemy_overkill。
    /// </summary>
    public void ObserveStepEdges(CombatState combat, PreStep pre, CombatHotOutcomeLike outcome)
    {
        try
        {
            PreStep post = Snapshot(combat);
            if (outcome == CombatHotOutcomeLike.Victory) Add("edge", "lethal_action");
            if (outcome == CombatHotOutcomeLike.Defeat) Add("edge", "player_defeated");
            int alivePost = outcome == CombatHotOutcomeLike.Victory ? 0 : post.AliveEnemies;
            if (pre.AliveEnemies - alivePost >= 2) Add("edge", "multi_enemy_death_one_action");
            if (outcome == CombatHotOutcomeLike.Ongoing)
            {
                if (pre.Discard >= 2 && post.Discard == 0 && post.Draw > pre.Draw) Add("edge", "reshuffle_signature");
                if (pre.Hand >= 10 || post.Hand >= 10) Add("edge", "hand_full");
                Player? p = LocalContext.GetMe(combat);
                if (p != null && p.Creature.CurrentHp > 0 && p.Creature.CurrentHp * 5 <= p.Creature.MaxHp)
                    Add("edge", "player_low_hp");
            }
            else if (pre.Hand >= 10) Add("edge", "hand_full");
        }
        catch
        {
        }
    }

    internal enum CombatHotOutcomeLike { Ongoing, Victory, Defeat, Other }

    // ---------------- 输出 ----------------

    public void Write(string path, JsonObject runInfo)
    {
        JsonObject cats = [];
        foreach ((string cat, var d) in _cats.OrderBy(static kv => kv.Key, StringComparer.Ordinal))
        {
            JsonObject o = [];
            foreach ((string key, Counts c) in d.OrderBy(static kv => kv.Key, StringComparer.Ordinal))
                o[key] = new JsonArray(c.Exec, c.Compared);
            cats[cat] = o;
        }
        JsonObject root = new()
        {
            ["format"] = "lockstep-coverage-v1",
            ["run"] = runInfo,
            ["stepsCommitted"] = StepsCommitted,
            ["stepsCompared"] = StepsCompared,
            ["categories"] = cats,
            ["fights"] = new JsonArray(_fights.Select(static f => (JsonNode?)f).ToArray()),
        };
        File.WriteAllText(path, root.ToJsonString(new JsonSerializerOptions { WriteIndented = false }));
        string trigPath = Path.Combine(Path.GetDirectoryName(Path.GetFullPath(path)) ?? ".", "triggers.jsonl");
        File.WriteAllLines(trigPath, _stepRows.Select(static r => r.ToJsonString()));
    }
}
