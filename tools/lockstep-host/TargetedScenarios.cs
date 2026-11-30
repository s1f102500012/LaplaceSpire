using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 定向补漏场景（只在本宿主里构造，不改上游生成器）。
///
/// 输入 JSON（由 tools/lockstep_coverage.py targets 生成）：
///   { "cards": [{"id":"ENTRY","upgrade":0}], "potions": [...], "relics": [...], "monsters": [...],
///     "enchantments": [...], "afflictions": [...] }
/// 构造规则：
///   - 牌按所属角色分组（共享牌轮流分给 6 个角色），每场 6 张目标牌、每张 2 份，清空初始牌组，
///     额外能量 4（储君另加 3 星），玩家 200/200 生命，让牌尽量被抽到并打出；
///   - 遭遇：优先轮流用「包含未覆盖怪物」的遭遇（ModelDb.AllEncounters 的 AllPossibleMonsters，非事件遭遇优先），
///     用完后轮流用全部遭遇；
///   - 每场 3 个目标遗物、3 瓶目标药水（4 个药水栏）；附魔/苦痛贴到本场能贴的目标牌上（同上游的安全检查）；
///   - 场数 = 各类目标按上述每场容量所需场数的最大值。
/// 动作仍由 HotKernel 覆盖引导地选（可配 --guide-prior / --guide-upgrade）。
/// </summary>
internal static class TargetedScenarios
{
    private static readonly string[] Chars = ["IRONCLAD", "SILENT", "REGENT", "NECROBINDER", "DEFECT", "FOOL"];

    public static List<FuzzScenarioSpec> Build(string path, int seed, int maxTurns)
    {
        JsonObject t = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
        List<(string Id, int Upg)> cards = (t["cards"] as JsonArray ?? [])
            .Select(static n => (n!["id"]!.GetValue<string>(), n["upgrade"]?.GetValue<int>() ?? 0)).ToList();
        List<string> Strs(string k) => (t[k] as JsonArray ?? []).Select(static n => n!.GetValue<string>()).ToList();
        List<string> potions = Strs("potions"), relics = Strs("relics"), monsters = Strs("monsters"),
            enchs = Strs("enchantments"), affls = Strs("afflictions");

        Dictionary<string, CardModel> cardByEntry = ModelDb.AllCards.DistinctBy(static c => c.Id).ToDictionary(static c => c.Id.Entry, StringComparer.Ordinal);
        Dictionary<string, string> owner = new(StringComparer.Ordinal);
        foreach (CharacterModel ch in ModelDb.AllCharacters)
            foreach (CardModel c in ch.CardPool.AllCards)
                owner.TryAdd(c.Id.Entry, ch.Id.Entry);

        // 牌按角色分组
        Dictionary<string, List<(string, int)>> byChar = Chars.ToDictionary(static c => c, static _ => new List<(string, int)>());
        int shared = 0;
        foreach ((string id, int upg) in cards)
        {
            if (!cardByEntry.ContainsKey(id)) continue;
            string ch = owner.TryGetValue(id, out string? o) && byChar.ContainsKey(o) ? o : Chars[shared++ % Chars.Length];
            byChar[ch].Add((id, upg));
        }
        List<(string Char, List<(string Id, int Upg)> Cards)> cardChunks = [];
        foreach (string ch in Chars)
            for (int i = 0; i < byChar[ch].Count; i += 6)
                cardChunks.Add((ch, byChar[ch].Skip(i).Take(6).ToList()));

        // 怪物 → 遭遇
        EncounterModel[] encs = ModelDb.AllEncounters.DistinctBy(static e => e.Id).OrderBy(static e => e.Id.Entry, StringComparer.Ordinal).ToArray();
        HashSet<string> eventEnc = ModelDb.EventEncounters.Select(static e => e.Id.Entry).ToHashSet(StringComparer.Ordinal);
        List<string> targetEncs = [];
        HashSet<string> monstersLeft = new(monsters, StringComparer.Ordinal);
        foreach (EncounterModel e in encs.OrderBy(e => eventEnc.Contains(e.Id.Entry) ? 1 : 0))
        {
            if (monstersLeft.Count == 0) break;
            string[] ms;
            try { ms = e.AllPossibleMonsters.Select(static m => m.Id.Entry).ToArray(); }
            catch { continue; }
            if (ms.Any(monstersLeft.Contains))
            {
                targetEncs.Add(e.Id.Entry);
                foreach (string m in ms) monstersLeft.Remove(m);
            }
        }
        if (monstersLeft.Count > 0)
            Console.WriteLine($"[targeted] 找不到遭遇的怪物 {monstersLeft.Count}: {string.Join(",", monstersLeft)}");

        int n = new[]
        {
            cardChunks.Count, targetEncs.Count, (relics.Count + 2) / 3, (potions.Count + 2) / 3,
            (enchs.Count + 1) / 2, affls.Count,
        }.Max();
        Random rng = new(seed);
        List<FuzzScenarioSpec> list = new(n);
        for (int i = 0; i < n; i++)
        {
            (string ch, List<(string Id, int Upg)> cs) = i < cardChunks.Count ? cardChunks[i] : (Chars[i % Chars.Length], []);
            string enc = i < targetEncs.Count ? targetEncs[i] : encs[rng.Next(encs.Length)].Id.Entry;
            List<string> myEnch = enchs.Skip(i * 2).Take(2).ToList();
            string? myAffl = i < affls.Count ? affls[i] : null;
            List<CardInjectionSpec> specs = [];
            foreach ((string id, int upg) in cs)
            {
                CardModel c = cardByEntry[id];
                for (int copy = 0; copy < 2; copy++)
                {
                    string? en = null;
                    string? af = null;
                    for (int k = 0; k < myEnch.Count; k++)
                    {
                        EnchantmentModel? em = ModelDb.DebugEnchantments.FirstOrDefault(x => x.Id.Entry == myEnch[k]);
                        if (em != null && RealCombatDriver.CanSafelyEnchant(em, c)) { en = myEnch[k]; myEnch.RemoveAt(k); break; }
                    }
                    if (myAffl != null)
                    {
                        AfflictionModel? am = ModelDb.DebugAfflictions.FirstOrDefault(x => x.Id.Entry == myAffl);
                        if (am != null && am.CanAfflict(c)) { af = myAffl; myAffl = null; }
                    }
                    specs.Add(new CardInjectionSpec(id, upg, en, en != null ? 2 : 1, af, 1));
                }
            }
            // 没有目标牌的场（只为遗物/药水/怪物/附魔）保留初始牌组
            bool keepStarter = specs.Count == 0;
            // 附魔/苦痛没贴上的，贴到一张基础牌上
            if (myEnch.Count > 0 || myAffl != null)
            {
                foreach (string basic in new[] { "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "BASH", "SHRUG_IT_OFF", "INFLAME", "ANGER" })
                {
                    if (!cardByEntry.TryGetValue(basic, out CardModel? c)) continue;
                    string? en = null, af = null;
                    for (int k = 0; k < myEnch.Count; k++)
                    {
                        EnchantmentModel? em = ModelDb.DebugEnchantments.FirstOrDefault(x => x.Id.Entry == myEnch[k]);
                        if (em != null && RealCombatDriver.CanSafelyEnchant(em, c)) { en = myEnch[k]; myEnch.RemoveAt(k); break; }
                    }
                    if (myAffl != null)
                    {
                        AfflictionModel? am = ModelDb.DebugAfflictions.FirstOrDefault(x => x.Id.Entry == myAffl);
                        if (am != null && am.CanAfflict(c)) { af = myAffl; myAffl = null; }
                    }
                    if (en != null || af != null)
                        specs.Add(new CardInjectionSpec(basic, 0, en, 2, af, 1));
                }
            }
            string tag = $"targeted_{i:D3}_{ch.ToLowerInvariant()}_{enc.ToLowerInvariant()}";
            list.Add(new FuzzScenarioSpec
            {
                ScenarioIndex = i,
                Phase = "targeted",
                Tag = tag,
                ActionRngSeed = seed * 31 + i * 997 + 23,
                MaxTurns = maxTurns,
                Setup = new CombatSetupSpec
                {
                    CharacterId = ch,
                    EncounterId = enc,
                    Seed = $"TGT{seed:X4}_{i:D3}",
                    GameMode = GameMode.Standard,
                    Ascension = 0,
                    ActIndex = i % 3,
                    PlayerMaxHp = 200,
                    PlayerHp = 200,
                    ClearStarterDeck = !keepStarter,
                    ClearStarterRelics = false,
                    Cards = specs.ToArray(),
                    Relics = relics.Skip(i * 3).Take(3).ToArray(),
                    PotionSlotCount = 4,
                    Potions = potions.Skip(i * 3).Take(3).ToArray(),
                    ExtraEnergy = 4,
                    ExtraStars = ch == "REGENT" ? 3 : 0,
                },
            });
        }
        Console.WriteLine($"[targeted] scenarios={n} cardChunks={cardChunks.Count} encounters={targetEncs.Count} relics={relics.Count} potions={potions.Count} enchs={enchs.Count} affls={affls.Count}");
        return list;
    }
}
