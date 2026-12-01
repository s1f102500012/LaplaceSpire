using System.Text.Json;
using System.Text.Json.Nodes;

namespace OfflineSearchHarness;

/// <summary>
/// 比较层的两件附加工作（与 CompareNormalizer.cs 配套）：
/// 1. 差异明细日志 <c>OUT/diffs.jsonl</c>：有差异的步一行，列出每处差异的路径与两边的值（FieldValueDto 去掉空项），
///    供逐类归因（汇总只有类名和步数）。
/// 2. 扰动探针 <c>--probe-norm N</c>：对每条带扰动的归一化规则，在真实请求上把 Rust 输入状态里那一项换成等价表示
///    （或翻转一个声称不被读取的字段）再跑一次，两份 Rust 输出都过同一归一化后必须完全相同。
///    - 「对齐」方式：扰动对齐状态（replay 请求里的 state），对齐后的全部动作照原样重放——字段在整段前缀里被读就会暴露；
///    - 「R_k」方式：扰动 Rust 本步之前的状态 R_k（Rust 自己导出、自己写过的值），只跑本步动作，两臂都从 R_k 出发。
///    每条规则、每种方式每场最多 4 次、整批最多 N 次；只在「结束回合」的步或本步该规则改写过时探。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    private static StreamWriter? DiffLog;
    private static HostCtx? CurrentHctx;
    private static readonly Dictionary<string, int> ProbePerFight = new(StringComparer.Ordinal);
    private static int ProbeFight = -1;

    private static JsonNode? Compact(JsonNode? v)
    {
        if (v is JsonObject o && o["kind"] != null)
        {
            JsonObject c = new();
            foreach ((string k, JsonNode? x) in o)
                if (x != null) c[k] = x.DeepClone();
            return c;
        }
        return v?.DeepClone();
    }

    private static void WriteDiffLog(StepRecord rec, string rawDiffJson, bool terminal = false)
    {
        JsonObject res = JsonNode.Parse(rawDiffJson)!.AsObject();
        JsonArray items = [];
        foreach (JsonObject x in res["diffs"]!.AsArray().OfType<JsonObject>())
        {
            string plain = x["plainPath"]!.GetValue<string>();
            items.Add(new JsonObject
            {
                ["cls"] = ClassOf(plain),
                ["layer"] = LayerOf(ClassOf(plain)).ToString(),
                ["path"] = x["path"]!.GetValue<string>(),
                ["kind"] = x["kind"]!.GetValue<string>(),
                ["rust"] = Compact(x["a"]),
                ["live"] = Compact(x["b"]),
            });
        }
        JsonObject line = new()
        {
            ["fight"] = rec.Fight, ["tag"] = rec.Tag, ["step"] = rec.Step, ["turn"] = rec.Turn,
            ["kind"] = rec.Kind, ["entity"] = rec.Entity, ["sinceAnchor"] = rec.StepsSinceAnchor, ["terminal"] = terminal,
            ["norm"] = new JsonArray(rec.NormApplied.Select(static s => (JsonNode?)JsonValue.Create(s)).ToArray()),
            ["diffs"] = items,
        };
        DiffLog!.WriteLine(line.ToJsonString());
    }

    private static void ProbeNormRules(Options o, Chain chain, JsonObject rustResp, JsonObject sk1, string work, StepRecord rec, Stats stats)
    {
        if (CurrentHctx is not { } hctx) return;
        if (ProbeFight != rec.Fight) { ProbeFight = rec.Fight; ProbePerFight.Clear(); }
        string reqPath = Path.Combine(work, "req.json");
        if (!File.Exists(reqPath)) return;
        JsonObject lastReq = JsonNode.Parse(File.ReadAllText(reqPath))!.AsObject();
        JsonArray? acts = lastReq["actions"] as JsonArray;
        if (acts == null || acts.Count == 0) return;
        JsonObject thisAction = (JsonObject)acts[^1]!;
        bool endTurn = rec.Kind == "EndTurn";
        Stats scratch = new();

        foreach (CompareNormalizer.Rule rule in CompareNormalizer.Rules)
        {
            if (rule.Perturb == null) continue;
            bool appliedHere = rec.NormApplied.Any(a => a.StartsWith(rule.Id + "x", StringComparison.Ordinal));
            if (!endTurn && !appliedHere) continue;
            foreach (string mode in new[] { "对齐", "R_k" })
            {
                string key = $"{rule.Id}/{mode}";
                int done = stats.ProbeOk.GetValueOrDefault(key) + stats.ProbeFail.GetValueOrDefault(key);
                if (done >= o.ProbeNorm || ProbePerFight.GetValueOrDefault(key) >= 4) continue;

                JsonObject baseReq, pertReq;
                if (mode == "对齐")
                {
                    if (o.Chain != "replay") continue;
                    baseReq = lastReq;
                    pertReq = (JsonObject)lastReq.DeepClone();
                    if (rule.Perturb((JsonObject)pertReq["state"]!) == 0) continue;
                }
                else
                {
                    baseReq = new JsonObject { ["state"] = chain.RustCur.DeepClone(), ["actions"] = new JsonArray(thisAction.DeepClone()) };
                    pertReq = (JsonObject)baseReq.DeepClone();
                    if (rule.Perturb((JsonObject)pertReq["state"]!) == 0) continue;
                }
                ProbePerFight[key] = ProbePerFight.GetValueOrDefault(key) + 1;

                JsonObject? baseResp = mode == "对齐" ? rustResp
                    : CallStep(o, hctx, (JsonObject)baseReq.DeepClone(), Path.Combine(work, "probe-base-req.json"), Path.Combine(work, "probe-base.json"), scratch);
                JsonObject? pertResp = CallStep(o, hctx, (JsonObject)pertReq.DeepClone(), Path.Combine(work, "probe-pert-req.json"), Path.Combine(work, "probe-pert.json"), scratch);
                string bo = baseResp?["outcome"]?.GetValue<string>() ?? "NoResponse";
                string po = pertResp?["outcome"]?.GetValue<string>() ?? "NoResponse";
                if (bo is "Error" or "Unsupported" or "NoResponse" || baseResp?["state"] is not JsonObject)
                {
                    Inc(stats.ProbeSkip, $"{key} 基准臂 {bo}");
                    continue;
                }
                string? failWhy = null;
                if (bo != po || baseResp["won"]?.ToJsonString() != pertResp?["won"]?.ToJsonString())
                    failWhy = $"结局不同 base={bo} pert={po} {pertResp?["error"]?.GetValue<string>()}";
                else if (pertResp?["state"] is JsonObject)
                {
                    JsonObject bn = (JsonObject)baseResp.DeepClone(), pn = (JsonObject)pertResp.DeepClone();
                    CompareNormalizer.ApplyRustOnly((JsonObject)bn["state"]!, sk1);
                    CompareNormalizer.ApplyRustOnly((JsonObject)pn["state"]!, sk1);
                    string bp = Path.Combine(work, "probe-base-n.json"), pp = Path.Combine(work, "probe-pert-n.json");
                    File.WriteAllText(bp, bn.ToJsonString());
                    File.WriteAllText(pp, pn.ToJsonString());
                    DiffResult? d = RunDiff(o, bp, pp, scratch);
                    if (d == null) { Inc(stats.ProbeSkip, $"{key} diff-state 失败"); continue; }
                    if (d.Diffs.Count > 0)
                        failWhy = string.Join("; ", d.Diffs.Take(4).Select(static x => x.PlainPath));
                }
                if (failWhy == null)
                {
                    Inc(stats.ProbeOk, key);
                    continue;
                }
                Inc(stats.ProbeFail, key);
                if (stats.ProbeFailDetails.Count < 200)
                    stats.ProbeFailDetails.Add($"f{rec.Fight:D2} s{rec.Step} {rec.Kind} {rec.Entity} {key}: {failWhy}");
                string dir = Path.Combine(o.OutDir, "repro", "probe", rule.Id, $"{mode}-f{rec.Fight:D2}-s{rec.Step:D3}");
                Directory.CreateDirectory(dir);
                File.WriteAllText(Path.Combine(dir, "base-request.json"), baseReq.ToJsonString());
                File.WriteAllText(Path.Combine(dir, "pert-request.json"), pertReq.ToJsonString());
                File.WriteAllText(Path.Combine(dir, "base-response.json"), baseResp.ToJsonString());
                if (pertResp != null) File.WriteAllText(Path.Combine(dir, "pert-response.json"), pertResp.ToJsonString());
                File.WriteAllText(Path.Combine(dir, "why.txt"), failWhy);
            }
        }
    }
}
