using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace OfflineSearchHarness;

/// <summary>
/// 日志（写到 reset 里给的 log_dir；不给就不写）。每局两份：
///   &lt;run_id&gt;.macro.jsonl   局外轨迹，每步一条（观测、合法动作、所选动作、调用方附加信息原样、peek 及结果、关联的战斗日志编号），最后一条是尾记
///   &lt;run_id&gt;.combat.jsonl  战斗日志，每场一条，自包含
/// 复现材料（回放发散、终局摘要对不上）在 &lt;log_dir&gt;/repro/。
/// </summary>
internal sealed class ShellLogs
{
    static readonly JsonSerializerOptions Line = new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    readonly StreamWriter _macro;
    readonly StreamWriter _combat;
    public readonly string ReproDir;
    readonly string _runId;
    bool _tailed;
    int _combats, _divergent, _mismatch, _solverErr;
    JsonObject? _resetReq;
    readonly List<string> _tags = [];

    public ShellLogs(string dir, string runId)
    {
        Directory.CreateDirectory(dir);
        _runId = runId;
        string safe = string.Concat(runId.Select(c => Path.GetInvalidFileNameChars().Contains(c) || c == '/' ? '_' : c));
        _macro = new StreamWriter(Path.Combine(dir, safe + ".macro.jsonl"), false, new UTF8Encoding(false));
        _combat = new StreamWriter(Path.Combine(dir, safe + ".combat.jsonl"), false, new UTF8Encoding(false));
        ReproDir = Path.Combine(dir, "repro");
    }

    void W(StreamWriter w, JsonObject o)
    {
        w.WriteLine(o.ToJsonString(Line));
        w.Flush();
    }

    public void Start(ShellDriver d, JsonObject req)
    {
        _resetReq = (JsonObject)req.DeepClone();
        W(_macro, new JsonObject { ["kind"] = "start", ["run_id"] = _runId, ["character"] = d.Character, ["seed"] = d.Seed, ["ascension"] = d.Ascension, ["game_mode"] = d.Mode.ToString(), ["reset"] = _resetReq.DeepClone() });
    }

    public void Step(ShellDriver d, string screen, JsonObject? obs, JsonArray? legal, string action, JsonNode? extra, JsonArray peeks, string? combatId, double ms)
    {
        W(_macro, new JsonObject
        {
            ["kind"] = "step", ["run_id"] = _runId, ["step"] = d.StepNo - 1, ["screen"] = screen,
            ["act"] = obs?["run"]?["act"]?.DeepClone(), ["floor"] = obs?["run"]?["floor"]?.DeepClone(),
            ["observation"] = obs?.DeepClone(), ["legal_actions"] = legal?.DeepClone(), ["action"] = action,
            ["extra"] = extra?.DeepClone(), ["peek_used"] = peeks.Count > 0, ["peek"] = peeks.Count > 0 ? peeks.DeepClone() : null,
            ["combat_log_id"] = combatId, ["ms"] = Math.Round(ms, 3),
        });
        if (extra?["policy"] is JsonNode pol && !_tags.Contains(pol.ToJsonString())) _tags.Add(pol.ToJsonString());
    }

    public void Event(ShellDriver d, string kind, JsonObject o)
    {
        o["kind"] = kind;
        o["run_id"] = _runId;
        o["step"] = d.StepNo;
        W(_macro, o);
    }

    public void Combat(JsonObject log)
    {
        _combats++;
        if (log["divergence"]?.GetValue<bool>() == true) _divergent++;
        if (log["mismatch"] is JsonArray m && m.Count > 0) _mismatch++;
        if (log["solver_errors"] is JsonArray se && se.Count > 0) _solverErr++;
        W(_combat, log);
    }

    public void MaybeTail(ShellDriver d)
    {
        if (_tailed) return;
        if (d.EndInfo == null) return;
        Tail(d);
    }

    void Tail(ShellDriver d)
    {
        _tailed = true;
        JsonObject e = d.EndInfo ?? new JsonObject { ["unfinished"] = true };
        W(_macro, new JsonObject
        {
            ["kind"] = "end", ["run_id"] = _runId, ["steps"] = d.StepNo,
            ["won"] = e["victory"]?.GetValue<bool>() == true, ["aborted"] = d.AbortReason != null, ["abort_category"] = d.AbortCategory, ["abort_reason"] = d.AbortReason,
            ["death_act"] = e["act"]?.DeepClone(), ["death_floor"] = e["floor"]?.DeepClone(), ["death_encounter"] = e["deathEncounter"]?.DeepClone(),
            ["death_event"] = e["deathEvent"]?.DeepClone(), ["final_hp"] = e["hp"]?.DeepClone(), ["final_max_hp"] = e["maxHp"]?.DeepClone(),
            ["combats"] = _combats, ["has_combat_replan"] = _divergent > 0, ["combats_with_mismatch"] = _mismatch,
            ["combats_with_solver_error"] = _solverErr,
            ["debug_used"] = d.DebugUsed,
            ["game_mode"] = d.Mode.ToString(), ["end"] = e.DeepClone(),
            ["policy_tags"] = new JsonArray(_tags.Select(x => JsonNode.Parse(x)).ToArray()),
            ["pricing_tag"] = _resetReq?["pricing_tag"]?.DeepClone(),
        });
    }

    public void Close(ShellDriver d)
    {
        if (!_tailed) Tail(d);
        _macro.Dispose();
        _combat.Dispose();
    }
}
