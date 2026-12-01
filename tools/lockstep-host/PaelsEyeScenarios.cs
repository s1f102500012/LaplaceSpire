using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// PaelsEye 专项场景（<c>--scenario-set paels-eye</c>，只在本宿主里构造，不改上游生成器与 TargetedScenarios.cs）。
///
/// 目的：PaelsEye 的「额外回合资格」在 Rust 里是回合结束前钩子算出、同一流程里读的临时值，抓取器导出的是派生值
/// （见 CompareNormalizer 的 paels-eye-eligible）。这里把它的各条路径都走到，逐步比两边的回合数、额外回合与之后的状态：
///   - 触发：整副牌不可打出（伤口、受伤、悔恨、疑虑、腐朽、羞耻、灼伤），第 1 回合只能直接结束 → 手牌被消耗、额外回合；
///   - 不触发：保留初始牌组，随机选动作多数回合会出牌；混入少量不可打出的牌，偶尔整手打不出时触发；
///   - 第 1 回合例外：带 WhisperingEarring（原版把第 1 回合算作已出牌），触发推迟到第 2 回合；
///   - 自动打出不算出牌：HistoryCourse（回合开始自动打出上回合的攻击）、WhisperingEarring；
///   - 与其它回合结束效果叠加：CloakClasp（按手牌数给格挡，PaelsEye 先消耗手牌）、Orichalcum、StoneCalendar、
///     RunicPyramid（保留手牌，仍被 PaelsEye 消耗），手里的灼伤 / 悔恨 / 腐朽 / 疑虑 / 羞耻（被消耗后不再结算）、
///     虚无的晕眩 / 虚空。
/// 每个模板 × 6 个角色，遭遇在一组普通 / 弱遭遇里轮换（含会逃跑的 GremlinMerc），玩家 200/200 生命。动作仍由 HotKernel 随机选。
/// </summary>
internal static class PaelsEyeScenarios
{
    private static readonly string[] Chars = ["IRONCLAD", "SILENT", "REGENT", "NECROBINDER", "DEFECT", "FOOL"];

    private static readonly string[] Encounters =
    [
        "FUZZY_WURM_CRAWLER_WEAK", "SLIMES_WEAK", "NIBBITS_WEAK", "BOWLBUGS_WEAK", "CULTISTS_NORMAL", "SPINY_TOAD_NORMAL",
        "GREMLIN_MERC_NORMAL", "SLUDGE_SPINNER_WEAK", "SHRINKER_BEETLE_WEAK", "SEAPUNK_WEAK", "CORPSE_SLUGS_WEAK", "INKLETS_NORMAL",
    ];

    private static readonly string[] Unplayables = ["WOUND", "WOUND", "INJURY", "INJURY", "REGRET", "DOUBT", "DECAY", "SHAME", "BURN", "BURN"];
    private static readonly string[] MixIns = ["BURN", "REGRET", "DAZED", "VOID", "WOUND", "DECAY"];

    private sealed record Template(string Name, bool ClearDeck, string[] Cards, string[] Relics);

    private static readonly Template[] Templates =
    [
        new("unplayable", true, Unplayables, ["PAELS_EYE"]),
        new("unplayable_eot", true, Unplayables, ["PAELS_EYE", "CLOAK_CLASP", "ORICHALCUM", "STONE_CALENDAR"]),
        new("unplayable_earring", true, Unplayables, ["PAELS_EYE", "WHISPERING_EARRING"]),
        new("mixed", false, MixIns, ["PAELS_EYE"]),
        new("mixed_eot", false, MixIns, ["PAELS_EYE", "CLOAK_CLASP", "ORICHALCUM", "RUNIC_PYRAMID"]),
        new("mixed_autoplay", false, MixIns, ["PAELS_EYE", "HISTORY_COURSE", "WHISPERING_EARRING"]),
        new("starter", false, [], ["PAELS_EYE", "STONE_CALENDAR"]),
    ];

    public static List<FuzzScenarioSpec> Build(int seed, int maxTurns)
    {
        HashSet<string> encIds = ModelDb.AllEncounters.Select(static e => e.Id.Entry).ToHashSet(StringComparer.Ordinal);
        string[] encs = Encounters.Where(encIds.Contains).ToArray();
        if (encs.Length < Encounters.Length)
            Console.WriteLine($"[paels-eye] 找不到的遭遇: {string.Join(",", Encounters.Where(e => !encIds.Contains(e)))}");
        HashSet<string> relicIds = ModelDb.AllRelics.Select(static r => r.Id.Entry).ToHashSet(StringComparer.Ordinal);
        HashSet<string> cardIds = ModelDb.AllCards.Select(static c => c.Id.Entry).ToHashSet(StringComparer.Ordinal);

        List<FuzzScenarioSpec> list = [];
        int i = 0;
        foreach (Template t in Templates)
        {
            string[] relics = t.Relics.Where(relicIds.Contains).ToArray();
            if (relics.Length < t.Relics.Length)
                Console.WriteLine($"[paels-eye] {t.Name} 找不到的遗物: {string.Join(",", t.Relics.Where(r => !relicIds.Contains(r)))}");
            CardInjectionSpec[] cards = t.Cards.Where(cardIds.Contains).Select(static c => new CardInjectionSpec(c)).ToArray();
            foreach (string ch in Chars)
            {
                string enc = encs[i % encs.Length];
                list.Add(new FuzzScenarioSpec
                {
                    ScenarioIndex = i,
                    Phase = "paels-eye",
                    Tag = $"paels_{t.Name}_{ch.ToLowerInvariant()}_{enc.ToLowerInvariant()}",
                    ActionRngSeed = seed * 37 + i * 1009 + 11,
                    MaxTurns = maxTurns,
                    Setup = new CombatSetupSpec
                    {
                        CharacterId = ch,
                        EncounterId = enc,
                        Seed = $"PAEL{seed:X4}_{i:D3}",
                        GameMode = GameMode.Standard,
                        Ascension = 0,
                        ActIndex = 0,
                        PlayerMaxHp = 200,
                        PlayerHp = 200,
                        ClearStarterDeck = t.ClearDeck,
                        ClearStarterRelics = false,
                        Cards = cards,
                        Relics = relics,
                        PotionSlotCount = 3,
                        Potions = [],
                        ExtraEnergy = 0,
                        ExtraStars = 0,
                    },
                });
                i++;
            }
        }
        Console.WriteLine($"[paels-eye] scenarios={list.Count}");
        return list;
    }
}
