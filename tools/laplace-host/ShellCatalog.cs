using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Models;

namespace OfflineSearchHarness;

/// <summary>静态目录：从 ModelDb 只读导出卡牌、遗物、药水、遭遇、事件的基础信息（不开局、不执行战斗）。见第 6 条（未完成的部分写在文档里）。</summary>
internal static class ShellCatalog
{
    public static int Export(string outPath)
    {
        JsonObject root = new() { ["formatVersion"] = 1, ["gameVersion"] = "0.114.0" };
        root["cards"] = Each(ModelDb.AllCards, c =>
        {
            JsonObject o = new()
            {
                ["id"] = c.Id.Entry, ["type"] = c.Type.ToString(), ["rarity"] = c.Rarity.ToString(), ["cost"] = Safe(() => c.EnergyCost.Canonical.ToString()),
                ["pool"] = Safe(() => c.Pool?.Id.Entry), ["keywords"] = Safe(() => string.Join(",", c.Keywords)), ["maxUpgrades"] = Safe(() => c.MaxUpgradeLevel.ToString()),
                ["vars"] = Vars(c),
            };
            return o;
        });
        root["relics"] = Each(ModelDb.AllRelics, r => new JsonObject { ["id"] = r.Id.Entry, ["rarity"] = r.Rarity.ToString(), ["pool"] = Safe(() => r.Pool?.Id.Entry), ["vars"] = Vars(r) });
        root["potions"] = Each(ModelDb.AllPotions, p => new JsonObject { ["id"] = p.Id.Entry, ["rarity"] = p.Rarity.ToString(), ["vars"] = Vars(p) });
        root["encounters"] = Each(ModelDb.AllEncounters, e => new JsonObject { ["id"] = e.Id.Entry, ["roomType"] = e.RoomType.ToString(), ["isWeak"] = e.IsWeak });
        root["events"] = Each(ModelDb.AllEvents, e => new JsonObject { ["id"] = e.Id.Entry, ["type"] = e.GetType().Name });
        root["counts"] = new JsonObject
        {
            ["cards"] = root["cards"]!.AsArray().Count, ["relics"] = root["relics"]!.AsArray().Count, ["potions"] = root["potions"]!.AsArray().Count,
            ["encounters"] = root["encounters"]!.AsArray().Count, ["events"] = root["events"]!.AsArray().Count,
        };
        Directory.CreateDirectory(Path.GetDirectoryName(outPath)!);
        File.WriteAllText(outPath, root.ToJsonString(new JsonSerializerOptions { WriteIndented = false, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }), new UTF8Encoding(false));
        Console.Error.WriteLine($"[catalog] {root["counts"]!.ToJsonString()} → {outPath}");
        return 0;
    }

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

    static string? Safe(Func<string?> f) { try { return f(); } catch { return null; } }

    static JsonObject Vars(AbstractModel m)
    {
        JsonObject o = new();
        try
        {
            if (m.GetType().GetProperty("DynamicVars")?.GetValue(m) is System.Collections.IEnumerable vars)
                foreach (object v in vars)
                {
                    var t = v.GetType();
                    string? name = t.GetProperty("Name")?.GetValue(v)?.ToString();
                    object? val = t.GetProperty("BaseValue")?.GetValue(v);
                    if (name != null && val != null) o[name] = val.ToString();
                }
        }
        catch { }
        return o;
    }
}
