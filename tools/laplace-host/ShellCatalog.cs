using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Localization.DynamicVars;
using MegaCrit.Sts2.Core.Models;

namespace OfflineSearchHarness;

/// <summary>
/// 静态目录：从 ModelDb 只读导出卡牌、遗物、药水、遭遇、事件的基础信息（不开局、不执行战斗）。
///
/// 数值在哪里（读码）：卡牌 / 遗物 / 药水的数值都是动态变量（<c>DynamicVars</c>，<c>DynamicVarSet</c>，由各模型的 <c>CanonicalVars</c> 建出），
/// 本地化模板只引用变量名、不含数值。<c>DynamicVarSet</c> 枚举出来是「名字 → 变量」的键值对（第一版按变量对象反射取 <c>Name</c>，
/// 取到的是键值对、所以全空）。基础值读规范模型（不可变）的 <c>BaseValue</c>；升级后的值要拷一份可变实例
/// （<c>ToMutable</c>）调 <c>UpgradeInternal(silent)</c> + <c>FinalizeUpgradeInternal</c>（与读档恢复升级同一做法，不走钩子），再读变量、费用、星费、关键字。
/// 计算类变量（<c>Calculated*</c>、<c>CalculationBase/Extra</c>）的基础值只是公式的底数 / 系数，实际值要在战斗里算。
/// </summary>
internal static class ShellCatalog
{
    /// <summary>多次升级的牌（MaxUpgradeLevel &gt; 1）最多导出到第几级。</summary>
    const int MaxExportedUpgradeLevels = 5;

    static readonly FieldInfo? CostBase = typeof(CardEnergyCost).GetField("_base", BindingFlags.Instance | BindingFlags.NonPublic);

    public static int Export(string outPath)
    {
        JsonObject root = new() { ["formatVersion"] = 2, ["gameVersion"] = "0.114.0" };
        int upgradeErrors = 0, cardsWithVars = 0, relicsWithVars = 0, potionsWithVars = 0;
        root["cards"] = Each(ModelDb.AllCards, c =>
        {
            JsonObject o = new()
            {
                ["id"] = c.Id.Entry, ["type"] = c.Type.ToString(), ["rarity"] = c.Rarity.ToString(),
                ["cost"] = Safe(() => c.EnergyCost.CostsX ? "X" : c.EnergyCost.Canonical.ToString()),
                ["starCost"] = SafeNode(() => c.HasStarCostX ? "X" : c.CanonicalStarCost >= 0 ? c.CanonicalStarCost : null),
                ["pool"] = Safe(() => c.Pool?.Id.Entry), ["keywords"] = Safe(() => string.Join(",", c.Keywords.Select(k => k.ToString()).OrderBy(x => x, StringComparer.Ordinal))),
                ["maxUpgrades"] = Safe(() => c.MaxUpgradeLevel.ToString()),
                ["vars"] = Vars(c.DynamicVars),
            };
            if (((JsonObject)o["vars"]!).Count > 0) cardsWithVars++;
            JsonArray ups = Upgrades(c, out string? upErr);
            if (ups.Count > 0) o["upgrades"] = ups;
            if (upErr != null) { o["upgradeError"] = upErr; upgradeErrors++; }
            return o;
        });
        root["relics"] = Each(ModelDb.AllRelics, r =>
        {
            JsonObject v = Vars(r.DynamicVars);
            if (v.Count > 0) relicsWithVars++;
            return new JsonObject { ["id"] = r.Id.Entry, ["rarity"] = r.Rarity.ToString(), ["pool"] = Safe(() => r.Pool?.Id.Entry), ["vars"] = v };
        });
        root["potions"] = Each(ModelDb.AllPotions, p =>
        {
            JsonObject v = Vars(p.DynamicVars);
            if (v.Count > 0) potionsWithVars++;
            return new JsonObject { ["id"] = p.Id.Entry, ["rarity"] = p.Rarity.ToString(), ["vars"] = v };
        });
        root["encounters"] = Each(ModelDb.AllEncounters, e => new JsonObject { ["id"] = e.Id.Entry, ["roomType"] = e.RoomType.ToString(), ["isWeak"] = e.IsWeak });
        root["events"] = Each(ModelDb.AllEvents, e => new JsonObject { ["id"] = e.Id.Entry, ["type"] = e.GetType().Name });
        root["counts"] = new JsonObject
        {
            ["cards"] = root["cards"]!.AsArray().Count, ["relics"] = root["relics"]!.AsArray().Count, ["potions"] = root["potions"]!.AsArray().Count,
            ["encounters"] = root["encounters"]!.AsArray().Count, ["events"] = root["events"]!.AsArray().Count,
            ["cardsWithVars"] = cardsWithVars, ["relicsWithVars"] = relicsWithVars, ["potionsWithVars"] = potionsWithVars,
            ["cardUpgradeErrors"] = upgradeErrors,
        };
        Directory.CreateDirectory(Path.GetDirectoryName(outPath)!);
        File.WriteAllText(outPath, root.ToJsonString(new JsonSerializerOptions { WriteIndented = false, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }), new UTF8Encoding(false));
        Console.Error.WriteLine($"[catalog] {root["counts"]!.ToJsonString()} → {outPath}");
        return 0;
    }

    /// <summary>逐级升级一份可变拷贝，记每一级的费用、星费、关键字、变量（完整）与相对上一级变化了的变量名。</summary>
    static JsonArray Upgrades(CardModel canonical, out string? error)
    {
        error = null;
        JsonArray a = [];
        int max;
        try { max = canonical.MaxUpgradeLevel; } catch (Exception ex) { error = Short(ex); return a; }
        if (max <= 0) return a;
        CardModel card;
        try { card = canonical.ToMutable(); }
        catch (Exception ex) { error = $"ToMutable: {Short(ex)}"; return a; }
        JsonObject prev = Vars(card.DynamicVars);
        string? prevCost = CostText(card);
        for (int lvl = 1; lvl <= Math.Min(max, MaxExportedUpgradeLevels); lvl++)
        {
            try
            {
                card.UpgradeInternal(silent: true);
                card.FinalizeUpgradeInternal();
            }
            catch (Exception ex) { error = $"升级到 {lvl} 级：{Short(ex)}"; break; }
            JsonObject vars = Vars(card.DynamicVars);
            JsonArray changed = new(vars.Where(kv => !JsonNode.DeepEquals(kv.Value, prev[kv.Key])).Select(kv => (JsonNode)kv.Key)
                .Concat(prev.Where(kv => !vars.ContainsKey(kv.Key)).Select(kv => (JsonNode)kv.Key)).ToArray());
            string? cost = CostText(card);
            a.Add(new JsonObject
            {
                ["level"] = lvl, ["cost"] = cost, ["costChanged"] = cost != prevCost,
                ["starCost"] = SafeNode(() => card.HasStarCostX ? "X" : card.BaseStarCost >= 0 ? card.BaseStarCost : null),
                ["keywords"] = Safe(() => string.Join(",", card.Keywords.Select(k => k.ToString()).OrderBy(x => x, StringComparer.Ordinal))),
                ["vars"] = vars, ["changedVars"] = changed,
            });
            prev = vars;
            prevCost = cost;
        }
        if (max > MaxExportedUpgradeLevels) a.Add(new JsonObject { ["truncated"] = true, ["maxUpgrades"] = max });
        return a;
    }

    static string? CostText(CardModel c) => Safe(() => c.EnergyCost.CostsX ? "X" : (CostBase?.GetValue(c.EnergyCost) ?? c.EnergyCost.Canonical).ToString());

    static JsonArray Each<T>(IEnumerable<T> xs, Func<T, JsonObject> f)
    {
        JsonArray a = [];
        foreach (T x in xs)
        {
            try { a.Add(f(x)); }
            catch (Exception ex) { a.Add(new JsonObject { ["error"] = $"{ex.GetType().Name}: {ex.Message}" }); }
        }
        return a;
    }

    static string Short(Exception ex) => $"{ex.GetType().Name}: {(ex.Message.Length > 160 ? ex.Message[..160] : ex.Message)}";

    static string? Safe(Func<string?> f) { try { return f(); } catch { return null; } }

    static JsonNode? SafeNode(Func<object?> f)
    {
        try
        {
            return f() switch { null => null, int i => i, string s => s, object o => o.ToString() };
        }
        catch { return null; }
    }

    /// <summary>变量名 → { v：基础值（整数时输出整数），t：变量类型（DamageVar、PowerVar`1[VulnerablePower] 简写成 PowerVar:VulnerablePower 等），s：字符串变量的值 }。</summary>
    static JsonObject Vars(DynamicVarSet set)
    {
        JsonObject o = new();
        foreach ((string name, DynamicVar v) in set.OrderBy(kv => kv.Key, StringComparer.Ordinal))
        {
            Type t = v.GetType();
            string tn = t.IsGenericType ? $"{t.Name[..t.Name.IndexOf('`')]}:{string.Join(",", t.GetGenericArguments().Select(g => g.Name))}" : t.Name;
            decimal bv = v.BaseValue;
            JsonObject e = new() { ["v"] = bv == decimal.Truncate(bv) && Math.Abs(bv) < int.MaxValue ? (JsonNode)(int)bv : (JsonNode)(double)bv, ["t"] = tn };
            if (v is StringVar sv) e["s"] = sv.StringValue;
            o[name] = e;
        }
        return o;
    }
}
