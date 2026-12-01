using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 遗物私有字段补抓的定向场景（<c>--scenario-set relic-fields</c>，只在本宿主里构造，不改 TargetedScenarios.cs）。
/// 每件遗物一场：开战前用上游 RealCombatDriver 的 RelicSpecs 把私有字段设成非缺省值，看 Rust 能否读到同一值。
///   - PumpkinCandle._kindleCount = 3（原版大于 0 时每回合 +1 最大能量；遗物覆盖对拍 rc-tgt1 f32 同一设置）；
///   - BoneTea / EmberTea / TeaOfDiscourtesy._combatsLeft = 2、Girya._timesLifted = 2（只在开战 / 休息处起作用，
///     这里只确认抓取后两边的字段值一致、不会因为 Rust 缺省值不同而在之后的战斗里分叉）。
/// 遭遇用弱遭遇，玩家 200/200 生命。动作仍由 HotKernel 随机选。
/// </summary>
internal static class RelicFieldScenarios
{
    private static readonly (string Relic, string Field, int Value, string Char, string Enc)[] Items =
    [
        ("PUMPKIN_CANDLE", "_kindleCount", 3, "IRONCLAD", "SLIMES_WEAK"),
        ("PUMPKIN_CANDLE", "_kindleCount", 1, "SILENT", "NIBBITS_WEAK"),
        ("BONE_TEA", "_combatsLeft", 2, "REGENT", "BOWLBUGS_WEAK"),
        ("EMBER_TEA", "_combatsLeft", 2, "DEFECT", "FUZZY_WURM_CRAWLER_WEAK"),
        ("TEA_OF_DISCOURTESY", "_combatsLeft", 2, "NECROBINDER", "SLIMES_WEAK"),
        ("GIRYA", "_timesLifted", 2, "IRONCLAD", "NIBBITS_WEAK"),
    ];

    public static List<FuzzScenarioSpec> Build(int seed, int maxTurns)
    {
        List<FuzzScenarioSpec> list = [];
        for (int i = 0; i < Items.Length; i++)
        {
            (string relic, string field, int value, string ch, string enc) = Items[i];
            list.Add(new FuzzScenarioSpec
            {
                ScenarioIndex = i,
                Phase = "relic-fields",
                Tag = $"relicfield_{relic.ToLowerInvariant()}_{value}_{ch.ToLowerInvariant()}",
                ActionRngSeed = seed * 41 + i * 1013 + 7,
                MaxTurns = maxTurns,
                Setup = new CombatSetupSpec
                {
                    CharacterId = ch,
                    EncounterId = enc,
                    Seed = $"RFLD{seed:X4}_{i:D3}",
                    GameMode = GameMode.Standard,
                    Ascension = 0,
                    ActIndex = 0,
                    PlayerMaxHp = 200,
                    PlayerHp = 200,
                    RelicSpecs = [new RelicInjectionSpec(relic, new Dictionary<string, int> { [field] = value })],
                    PotionSlotCount = 3,
                },
            });
        }
        Console.WriteLine($"[relic-fields] scenarios={list.Count}");
        return list;
    }
}
