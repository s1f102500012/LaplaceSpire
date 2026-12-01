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

        bool onlyExplicit = cards.Count + potions.Count + relics.Count + monsters.Count + enchs.Count + affls.Count == 0;
        int n = onlyExplicit ? 0 : new[]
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
        int nAgg = list.Count;
        if (t["scenarios"] is JsonArray explicitList)
            foreach (JsonNode? node in explicitList)
                if (node is JsonObject so)
                    list.Add(BuildExplicit(so, list.Count, seed, maxTurns, cardByEntry));
        Console.WriteLine($"[targeted] explicit={list.Count - nAgg}");
        Console.WriteLine($"[targeted] scenarios={n} cardChunks={cardChunks.Count} encounters={targetEncs.Count} relics={relics.Count} potions={potions.Count} enchs={enchs.Count} affls={affls.Count}");
        return list;
    }

    /// <summary>
    /// 显式场景（遗物 / 招式 / 能力的定向触发，由 tools/lockstep_coverage.py relic-targets 生成或手写）：
    ///   { "tag", "char", "encounter", "act", "relics":[ID], "relicInts":{ID:{字段:值}}, "relicBools":{ID:{字段:值}},
    ///     "cards":[{"id","upgrade"}], "keepStarter":bool, "hp", "maxHp", "gold", "potions":[ID], "potionSlots",
    ///     "powers":[{"id","amount","onPlayer","enemy"}], "orbs":[ID], "extraEnergy", "extraStars", "maxTurns",
    ///     "mode":"Standard|Dread|Blitz", "dominion", "ascension", "clearStarterRelics":bool,
    ///     "seedStr"：建局种子串（成对的开战差分场景用同一个串） }
    /// 未给的字段：角色 IRONCLAD、遭遇随机、保留初始牌组、200/200 生命、4 个药水栏、无额外能量。
    /// </summary>
    private static FuzzScenarioSpec BuildExplicit(JsonObject so, int i, int seed, int maxTurns, Dictionary<string, CardModel> cardByEntry)
    {
        string S(string k, string d) => so[k]?.GetValue<string>() ?? d;
        int I(string k, int d) => so[k]?.GetValue<int>() ?? d;
        bool B(string k, bool d) => so[k]?.GetValue<bool>() ?? d;
        List<string> L(string k) => (so[k] as JsonArray ?? []).Select(static x => x!.GetValue<string>()).ToList();
        string ch = S("char", "IRONCLAD");
        EncounterModel[] encs = ModelDb.AllEncounters.DistinctBy(static e => e.Id).OrderBy(static e => e.Id.Entry, StringComparer.Ordinal).ToArray();
        string enc = so["encounter"] is JsonNode en ? en.GetValue<string>() : encs[new Random(seed * 7 + i).Next(encs.Length)].Id.Entry;
        List<CardInjectionSpec> cards = [];
        foreach (JsonNode? c in so["cards"] as JsonArray ?? [])
        {
            string id = c!["id"]!.GetValue<string>();
            if (!cardByEntry.ContainsKey(id)) { Console.WriteLine($"[targeted] 未知牌 {id}"); continue; }
            int copies = c["copies"]?.GetValue<int>() ?? 1;
            for (int k = 0; k < copies; k++)
                cards.Add(new CardInjectionSpec(id, c["upgrade"]?.GetValue<int>() ?? 0,
                    c["enchant"]?.GetValue<string>(), c["enchantAmount"]?.GetValue<int>() ?? 1,
                    c["affliction"]?.GetValue<string>(), c["afflictionAmount"]?.GetValue<int>() ?? 1,
                    null, (c["enums"] as JsonObject)?.ToDictionary(static kv => kv.Key, static kv => kv.Value!.GetValue<string>())));
        }
        List<RelicInjectionSpec> rspecs = [];
        List<string> relics = L("relics");
        JsonObject? ints = so["relicInts"] as JsonObject, bools = so["relicBools"] as JsonObject;
        foreach (string r in relics.ToList())
        {
            Dictionary<string, int>? im = (ints?[r] as JsonObject)?.ToDictionary(static kv => kv.Key, static kv => kv.Value!.GetValue<int>());
            Dictionary<string, bool>? bm = (bools?[r] as JsonObject)?.ToDictionary(static kv => kv.Key, static kv => kv.Value!.GetValue<bool>());
            if (im != null || bm != null)
            {
                rspecs.Add(new RelicInjectionSpec(r, im, bm));
                relics.Remove(r);
            }
        }
        List<PowerInjectionSpec> powers = [];
        foreach (JsonNode? p in so["powers"] as JsonArray ?? [])
            powers.Add(new PowerInjectionSpec(p!["id"]!.GetValue<string>(), p["amount"]?.GetValue<int>() ?? 1,
                p["onPlayer"]?.GetValue<bool>() ?? true, p["enemy"]?.GetValue<int>() ?? -1));
        int maxHp = I("maxHp", 200);
        string tag = $"explicit_{i:D3}_{S("tag", "x")}".ToLowerInvariant();
        GameMode mode = Enum.TryParse(S("mode", "Standard"), out GameMode gm) ? gm : GameMode.Standard;
        return new FuzzScenarioSpec
        {
            ScenarioIndex = i,
            Phase = "targeted",
            Tag = tag,
            ActionRngSeed = seed * 31 + i * 997 + 23,
            MaxTurns = I("maxTurns", maxTurns),
            Setup = new CombatSetupSpec
            {
                CharacterId = ch,
                EncounterId = enc,
                Seed = so["seedStr"]?.GetValue<string>() ?? $"TGX{seed:X4}_{i:D3}",
                GameMode = mode,
                DominionId = so["dominion"]?.GetValue<string>(),
                Ascension = I("ascension", 0),
                ActIndex = I("act", 0),
                PlayerMaxHp = maxHp,
                PlayerHp = I("hp", maxHp),
                PlayerGold = so["gold"]?.GetValue<int>(),
                ClearStarterDeck = !B("keepStarter", true),
                ClearStarterRelics = B("clearStarterRelics", false),
                Cards = cards.ToArray(),
                Relics = relics.ToArray(),
                RelicSpecs = rspecs.ToArray(),
                PotionSlotCount = I("potionSlots", 4),
                Potions = L("potions").ToArray(),
                InitialPowers = powers.ToArray(),
                InitialOrbs = L("orbs").ToArray(),
                ExtraEnergy = I("extraEnergy", 0),
                ExtraStars = I("extraStars", 0),
            },
        };
    }
}
