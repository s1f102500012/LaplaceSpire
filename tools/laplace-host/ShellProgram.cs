using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 整局外壳的入口（协议见 docs/host/protocol.md）。
///   serve --lib PATH --repo DIR [--logs DIR]   长驻：标准输入逐行 JSON 命令，标准输出逐行 JSON 响应；日志全部走标准错误
///   catalog --out PATH [--repo DIR]            离线导出静态目录后退出（不开局、不执行战斗）
/// 必须经 Python 驱动（tools/laplace-host/py/laplace_shell.py，含存档目录比对与游戏进程检查）或 tools/laplace-host/run.sh 运行。
/// </summary>
internal static class ShellProgram
{
    static readonly JsonSerializerOptions Line = new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    public static int Main(string[] args)
    {
        string mode = args.Length > 0 ? args[0] : "";
        string lib = "", repo = "", outPath = "", logsDir = Path.Combine(Path.GetTempPath(), "laplace-shell-logs");
        for (int i = 1; i < args.Length; i++)
        {
            string k = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{k} 缺少参数");
            switch (k)
            {
                case "--lib": lib = Path.GetFullPath(Next()); break;
                case "--repo": repo = Path.GetFullPath(Next()); break;
                case "--out": outPath = Path.GetFullPath(Next()); break;
                case "--logs": logsDir = Path.GetFullPath(Next()); break;
                default: throw new ArgumentException($"未知参数 {k}");
            }
        }
        // 标准输出只留给协议：把 Console.Out 换成标准错误，协议自己持有真正的标准输出
        Stream stdout = Console.OpenStandardOutput();
        StreamWriter proto = new(stdout, new UTF8Encoding(false)) { AutoFlush = false, NewLine = "\n" };
        ErrorCounter err = new(Console.Error);
        Console.SetError(err);
        Console.SetOut(err);
        Stopwatch boot = Stopwatch.StartNew();
        ShellHost host = new(err) { Repo = repo };
        host.InstallPatches(logsDir);
        Console.Error.WriteLine($"[boot] {boot.ElapsedMilliseconds} ms；补丁：{string.Join(",", ShellFidelityPatches.Patched)}；界面：{string.Join(",", ShellScreens.Installed)}");
        Console.Error.WriteLine($"[boot] 事件界面置空：{string.Join("; ", EventUiStub.Stubbed)}");
        if (mode == "catalog")
        {
            int rc = ShellCatalog.Export(outPath);
            return rc;
        }
        if (mode != "serve") throw new ArgumentException("用法：serve --lib PATH --repo DIR | catalog --out PATH");
        if (!File.Exists(lib)) throw new ArgumentException($"找不到动态库 {lib}（--lib）");
        host.Bridge = new RustKernelBridge(lib, ResidentConfig());
        Console.Error.WriteLine($"[kernel] 已加载 {host.Bridge.LibraryPath}（{host.Bridge.LibraryStamp()}）ABI={host.Bridge.AbiVersion} residentAbi={host.Bridge.ResidentAbiVersion} routeTrace={host.Bridge.RouteTraceVersion}");
        ShellServer server = new(host, proto, boot.Elapsed.TotalMilliseconds);
        return server.Run(Console.OpenStandardInput());
    }

    /// <summary>
    /// 常驻句柄的建句柄配置（sts2-ffi/src/resident.rs ResidentHandleConfig）。缺省：求解后最多留 1 套搜索资源（与句柄缺省相同），
    /// 某次求解展开超过 30000 个节点就在求解结束后释放留着的资源（retainNodeLimit：资源块大小随单次求解的节点数增长、之后不缩，
    /// 不设时一场大首领战之后整个进程都占着那么大）。只影响资源复用，不影响搜索结果（每次取出资源都 reset_for_new_solve）。
    /// 环境变量 LAPLACE_SHELL_RESIDENT_CONFIG 可改：给一段 JSON 原样传给句柄；给 "none" 传空（旧行为：不封顶）。
    /// </summary>
    internal const string DefaultResidentConfig = "{\"maxPooledResourceSets\":1,\"retainNodeLimit\":30000}";

    static string? ResidentConfig() => Environment.GetEnvironmentVariable("LAPLACE_SHELL_RESIDENT_CONFIG") switch
    {
        null or "" => DefaultResidentConfig,
        "none" => null,
        string s => s,
    };
}

/// <summary>协议循环：一问一答，带请求编号；每个命令的错误都变成结构化错误响应，进程不崩。</summary>
internal sealed class ShellServer
{
    static readonly JsonSerializerOptions Line = new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    readonly ShellHost _host;
    readonly StreamWriter _out;
    readonly ShellDriver _d;
    readonly double _bootMs;
    readonly Dictionary<string, RunSnapshot> _slots = new(StringComparer.Ordinal);
    readonly Dictionary<string, JsonObject?> _policies = new(StringComparer.Ordinal);
    bool _includeSave = true;
    ShellLogs? _logs;
    JsonObject? _lastObs;
    JsonArray? _lastLegal;
    JsonArray _peeksSinceStep = [];
    int _runs;

    public ShellServer(ShellHost host, StreamWriter output, double bootMs)
    {
        _host = host;
        _out = output;
        _bootMs = bootMs;
        _d = new ShellDriver(host.Loop, host);
        ShellEntryCapture.Driver = _d;
    }

    public int Run(Stream input)
    {
        using StreamReader r = new(input, new UTF8Encoding(false));
        Write(new JsonObject { ["id"] = null, ["ok"] = true, ["event"] = "ready", ["bootMs"] = Math.Round(_bootMs) });
        string? line;
        while ((line = r.ReadLine()) != null)
        {
            if (line.Trim().Length == 0) continue;
            JsonNode? id = null;
            JsonObject resp;
            Stopwatch sw = Stopwatch.StartNew();
            try
            {
                JsonObject req = JsonNode.Parse(line) as JsonObject ?? throw new ShellError("bad_request", "请求必须是 JSON 对象");
                id = req["id"]?.DeepClone();
                string cmd = req["cmd"]?.GetValue<string>() ?? throw new ShellError("bad_request", "缺少 cmd");
                if (cmd == "quit") { Write(new JsonObject { ["id"] = id, ["ok"] = true }); break; }
                resp = Handle(cmd, req);
                resp["ok"] = true;
            }
            catch (JsonException ex) { resp = Err("bad_json", ex.Message); }
            catch (ShellError ex) { resp = Err(ex.Code, ex.Message); }
            catch (InvalidOperationException ex) when (ex.Message.Contains("JSON", StringComparison.OrdinalIgnoreCase) || ex.Message.Contains("node", StringComparison.OrdinalIgnoreCase))
            {
                resp = Err("bad_request", ex.Message);
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine($"[shell] 内部错误：{ex}");
                resp = Err("internal_error", $"{ex.GetType().Name}: {ex.Message}");
                if (_d.InProgress && _d.AbortReason == null) _d.Abort("internal_error", $"{ex.GetType().Name}: {ex.Message}");
            }
            resp["id"] = id;
            resp["ms"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3);
            Write(resp);
        }
        _logs?.Close(_d);
        _d.CleanUpRun();
        _host.Bridge?.Dispose();
        return 0;
    }

    static JsonObject Err(string code, string msg) => new() { ["ok"] = false, ["error"] = new JsonObject { ["code"] = code, ["message"] = msg } };

    void Write(JsonObject o)
    {
        _out.Write(o.ToJsonString(Line));
        _out.Write('\n');
        _out.Flush();
    }

    JsonObject? LoadPolicy(string name)
    {
        if (_policies.TryGetValue(name, out JsonObject? p)) return (JsonObject?)p?.DeepClone();
        if (name.Contains('/') || name.Contains('\\') || name.Contains("..")) return null;
        string path = Path.Combine(_host.Repo, "tools/policy-lab/policies", name + ".json");
        JsonObject? o = File.Exists(path) ? JsonNode.Parse(File.ReadAllText(path)) as JsonObject : null;
        _policies[name] = o;
        return (JsonObject?)o?.DeepClone();
    }

    void RequireRun()
    {
        if (!_d.InProgress) throw new ShellError("no_run", "还没有 reset");
    }

    JsonObject State(JsonObject resp)
    {
        Stopwatch sw = Stopwatch.StartNew();
        _lastObs = ShellObservation.Build(_d, _includeSave);
        _lastLegal = LegalJson();
        resp["observation"] = _lastObs;
        resp["legal_actions"] = _lastLegal;
        resp["screen"] = _d.Screen();
        resp["obsMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3);
        if (_d.AbortReason != null)
        {
            resp["aborted"] = _d.AbortReason;
            resp["abort_category"] = _d.AbortCategory;
        }
        return resp;
    }

    JsonArray LegalJson()
    {
        JsonArray a = [];
        foreach (ShellAction x in _d.LegalActions())
        {
            JsonObject o = (JsonObject)x.Info.DeepClone();
            o["key"] = x.Key;
            o["kind"] = x.Kind;
            a.Add(o);
        }
        if (_d.Screen() == "combat") a.Add(new JsonObject { ["key"] = "combat:solve", ["kind"] = "combat", ["cmd"] = "solve_combat" });
        return a;
    }

    JsonObject Handle(string cmd, JsonObject req)
    {
        switch (cmd)
        {
            case "reset":
            {
                _logs?.Close(_d);
                _logs = null;
                string ch = (req["character"]?.GetValue<string>() ?? throw new ShellError("bad_request", "reset 要给 character")).ToUpperInvariant();
                string seed = req["seed"]?.GetValue<string>() ?? throw new ShellError("bad_request", "reset 要给 seed");
                int asc = req["ascension"]?.GetValue<int>() ?? 10;
                string modeName = req["game_mode"]?.GetValue<string>() ?? "Standard";
                if (!Enum.TryParse(modeName, ignoreCase: true, out GameMode mode) || mode is not (GameMode.Standard or GameMode.Dread))
                    throw new ShellError("bad_request", $"game_mode 只支持 Standard / Dread（{modeName}）");
                // 恐惧模式进阶固定 10、无修饰（游戏代码不拦，约束只在开局界面上：StartRunLobby.SetGameMode）
                if (mode == GameMode.Dread && asc != 10) throw new ShellError("bad_request", $"恐惧模式的进阶固定为 10（给了 {asc}）");
                _includeSave = req["include_save"]?.GetValue<bool>() ?? true;
                string runId = req["run_id"]?.GetValue<string>() ?? $"{ch}-{seed}-{mode}-A{asc}";
                _slots.Clear();
                _peeksSinceStep = [];
                _d.Reset(ch, seed, asc, mode, runId);
                _runs++;
                // 新的一局：把常驻句柄留着的搜索资源放掉（只影响内存复用，不影响结果）
                _host.Bridge?.Trim();
                if (req["log_dir"]?.GetValue<string>() is { Length: > 0 } dir) _logs = new ShellLogs(Path.GetFullPath(dir), runId);
                _logs?.Start(_d, req);
                return State(new JsonObject { ["run_id"] = runId, ["runsInProcess"] = _runs });
            }
            case "observe":
                RequireRun();
                return new JsonObject { ["observation"] = _lastObs = ShellObservation.Build(_d, _includeSave), ["screen"] = _d.Screen() };
            case "legal_actions":
                RequireRun();
                return new JsonObject { ["legal_actions"] = _lastLegal = LegalJson(), ["screen"] = _d.Screen() };
            case "step":
            {
                RequireRun();
                string key = req["action"]?.GetValue<string>() ?? (req["index"] is JsonNode ix && _lastLegal != null && ix.GetValue<int>() >= 0 && ix.GetValue<int>() < _lastLegal.Count
                    ? _lastLegal[ix.GetValue<int>()]!["key"]!.GetValue<string>() : throw new ShellError("bad_request", "step 要给 action（语义键）或 index"));
                JsonObject? obs = _lastObs;
                JsonArray? legal = _lastLegal;
                string screen = _d.Screen();
                Stopwatch sw = Stopwatch.StartNew();
                _d.Step(key);
                _d.StepNo++;
                double ms = sw.Elapsed.TotalMilliseconds;
                _logs?.Step(_d, screen, obs, legal, key, req["extra"], _peeksSinceStep, null, ms);
                _peeksSinceStep = [];
                JsonObject resp = State(new JsonObject { ["stepMs"] = Math.Round(ms, 3) });
                if (_d.AbortReason != null) resp["aborted"] = _d.AbortReason;
                _logs?.MaybeTail(_d);
                return resp;
            }
            case "solve_combat":
            {
                RequireRun();
                SolveOptions opt = new()
                {
                    Preset = req["preset"]?.GetValue<string>() ?? "auto",
                    Policy = req["policy"] as JsonObject,
                    Pricing = req["pricing"] as JsonObject,
                    Dop = req["dop"]?.GetValue<int>() ?? 1,
                    MaxResolves = req["max_resolves"]?.GetValue<int>() ?? 3,
                    ReproDir = _logs?.ReproDir ?? (req["repro_dir"]?.GetValue<string>() is { } rd ? Path.GetFullPath(rd) : null),
                    VictoryPool = req["victory_pool"]?.GetValue<bool>() ?? false,
                    VictoryPoolLimit = req["victory_pool_limit"]?.GetValue<int>(),
                    CachedRoute = req["cached_route"] switch
                    {
                        null => null,
                        JsonObject cr => cr,
                        _ => throw new ShellError("bad_request", "cached_route 要是对象（上一次 return_route 返回的 combat_log.route）"),
                    },
                    ReturnRoute = req["return_route"]?.GetValue<bool>() ?? false,
                    CombatBudgetMs = req["combat_budget_ms"]?.GetValue<int>() ?? 0,
                    OverBudgetPreset = req["over_budget_preset"]?.GetValue<string>() ?? "fast-normal",
                    SelectMode = req["select_mode"]?.GetValue<string>() is { } sm
                        ? (sm is "pause" or "push" ? sm : throw new ShellError("bad_request", $"select_mode 只支持 pause / push（{sm}）"))
                        : SolveOptions.DefaultSelectMode,
                };
                JsonObject? obs = _lastObs;
                JsonArray? legal = _lastLegal;
                Stopwatch sw = Stopwatch.StartNew();
                JsonObject log = _d.SolveCombat(opt, LoadPolicy);
                double ms = sw.Elapsed.TotalMilliseconds;
                log["t"]!["total"] = Math.Round(ms, 3);
                _d.StepNo++;
                _logs?.Combat(log);
                _logs?.Step(_d, "combat", obs, legal, "combat:solve", req["extra"], _peeksSinceStep, log["combat_id"]?.GetValue<string>(), ms);
                _peeksSinceStep = [];
                JsonObject resp = State(new JsonObject { ["combat_log"] = log });
                if (_d.AbortReason != null) resp["aborted"] = _d.AbortReason;
                _logs?.MaybeTail(_d);
                return resp;
            }
            case "snapshot":
            {
                RequireRun();
                string slot = req["slot"]?.GetValue<string>() ?? $"s{_slots.Count}";
                Stopwatch sw = Stopwatch.StartNew();
                _slots[slot] = RunSnapshot.Take(_d);
                JsonObject sr = new() { ["slot"] = slot, ["snapshotMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3), ["bytes"] = _slots[slot].SaveJson.Length };
                if (req["export"]?.GetValue<bool>() == true) sr["data"] = _slots[slot].ToData();
                return sr;
            }
            case "restore":
            {
                if (req["data"] == null) RequireRun();
                // include_save：与 reset 同义（观测里带不带整份官方存档）；不给就沿用。没 reset 过的进程缺省是 true。
                if (req["include_save"] is JsonNode inc) _includeSave = inc.GetValue<bool>();
                RunSnapshot? snap;
                string slot;
                if (req["data"] is JsonObject data)
                {
                    // 跨进程恢复：数据来自另一个外壳进程的 snapshot(export)。要求本进程已经 reset 过同一局（角色、种子、模式由存档决定，这里只核对存档里的种子）
                    snap = RunSnapshot.FromData(data);
                    slot = req["slot"]?.GetValue<string>() ?? "imported";
                    _slots[slot] = snap;
                }
                else
                {
                    slot = req["slot"]?.GetValue<string>() ?? throw new ShellError("bad_request", "restore 要给 slot 或 data");
                    if (!_slots.TryGetValue(slot, out snap)) throw new ShellError("no_such_slot", $"没有快照槽位 {slot}");
                }
                Stopwatch sw = Stopwatch.StartNew();
                string prevRun = _d.InProgress ? $"{_d.Character}|{_d.Seed}|{_d.Mode}|{_d.Ascension}" : "";
                if (!_d.InProgress) ShellHost.RestoreBootProgress();
                snap.Restore(_d, reenterRoom: false);
                // 上一条分支 peek 的结果不能记到恢复后的第一步上
                _peeksSinceStep = [];
                // 步号随快照还原（旧快照 / 旧数据没有这个字段时沿用进程里的值，同旧行为）
                if (snap.StepNo is int sn) _d.StepNo = sn;
                if (req["data"] != null)
                {
                    RunState rs = ShellDriver.S;
                    _d.Character = rs.Players[0].Character.Id.Entry;
                    _d.Seed = rs.Rng.StringSeed;
                    _d.Mode = rs.GameMode;
                    _d.Ascension = rs.AscensionLevel;
                    if (req["run_id"]?.GetValue<string>() is { } rid) _d.RunId = rid;
                    else if (_d.RunId.Length == 0) _d.RunId = $"{_d.Character}-{_d.Seed}-{_d.Mode}-A{_d.Ascension}";
                    // 恢复成另一局（角色 / 种子 / 模式 / 进阶不同）：上一局的日志到此为止，关掉，不让新局的记录写进旧文件
                    if (_logs != null && prevRun != $"{_d.Character}|{_d.Seed}|{_d.Mode}|{_d.Ascension}")
                    {
                        _logs.Close(_d);
                        _logs = null;
                    }
                }
                _d.AbortReason = null;
                _d.AbortCategory = null;
                _d.EndInfo = null;
                _d.AfterAction();
                _logs?.Event(_d, "restore", new JsonObject { ["slot"] = slot });
                return State(new JsonObject { ["slot"] = slot, ["restoreMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3) });
            }
            case "close_logs":
            {
                // 写尾记（还没写过的话）并关掉本局的日志文件；之后本进程不再写日志，直到下一次带 log_dir 的 reset。
                // 调用方要把日志文件改名 / 搬走之前先调这个（束搜索最终轨迹重走）。没有打开的日志时什么都不做。
                bool had = _logs != null;
                _logs?.Close(_d);
                _logs = null;
                return new JsonObject { ["closed"] = had };
            }
            case "drop":
            {
                string slot = req["slot"]?.GetValue<string>() ?? throw new ShellError("bad_request", "drop 要给 slot");
                if (!_slots.Remove(slot)) throw new ShellError("no_such_slot", $"没有快照槽位 {slot}");
                return new JsonObject { ["slot"] = slot };
            }
            case "fingerprint":
                RequireRun();
                return new JsonObject { ["fingerprint"] = RunSnapshot.Fingerprint() };
            case "peek":
            {
                RequireRun();
                JsonArray q = req["queries"] as JsonArray ?? throw new ShellError("bad_request", "peek 要给 queries 数组");
                Stopwatch sw = Stopwatch.StartNew();
                JsonObject r = _d.Peek(q);
                r["peekMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3);
                _peeksSinceStep.Add(new JsonObject { ["queries"] = q.DeepClone(), ["result"] = r.DeepClone() });
                if (_d.AbortReason != null) { r["aborted"] = _d.AbortReason; r["abort_category"] = _d.AbortCategory; }
                return r;
            }
            case "resolve_combat_skip":
                throw new ShellError("not_implemented", "resolve_combat_skip 是预留命令，Step 1 不实现");
            case "catalog":
            {
                string path = req["out"]?.GetValue<string>() ?? throw new ShellError("bad_request", "catalog 要给 out（输出路径）");
                if (ShellCatalog.Export(Path.GetFullPath(path)) != 0) throw new ShellError("internal_error", "目录导出失败");
                return new JsonObject { ["out"] = Path.GetFullPath(path) };
            }
            case "stats":
            {
                Process p = Process.GetCurrentProcess();
                p.Refresh();
                bool gc = req["gc"]?.GetValue<bool>() ?? false;
                JsonObject timings = new();
                foreach ((string k, (int n, double total)) in _d.Timings)
                    timings[k] = new JsonObject { ["n"] = n, ["total"] = Math.Round(total, 3) };
                return new JsonObject
                {
                    ["rssMB"] = Math.Round(p.WorkingSet64 / 1048576.0, 1),
                    ["managedMB"] = Math.Round(GC.GetTotalMemory(gc) / 1048576.0, 1),
                    ["runsInProcess"] = _runs, ["handle"] = _host.Bridge?.Info(), ["timings"] = timings,
                    ["gameErrorLines"] = _host.Errors.ErrorLines, ["gameWarnLines"] = _host.Errors.WarnLines, ["writeGuardHits"] = ShellWriteGuard.Hits, ["abandonedDecisions"] = ShellDriver.AbandonedDecisions,
                    ["hookActionMarshalled"] = ShellHookActionThreadFix.Marshalled,
                };
            }
            case "debug_enter_event" or "debug_enter_room" or "debug_grant_relic" or "debug_grant_card" or "debug_win_combat" or "debug_grant_gold" or "debug_offer_rewards" or "debug_stall_turn_loop":
            {
                // 只用于测试的调试命令（ShellDebug.cs）：不在正常流程里使用，用过之后尾记 debug_used 为真
                RequireRun();
                Stopwatch sw = Stopwatch.StartNew();
                JsonObject r = _d.Debug(cmd, req);
                _logs?.Event(_d, "debug", new JsonObject { ["cmd"] = cmd, ["request"] = req.DeepClone(), ["result"] = r.DeepClone() });
                r["debugMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3);
                JsonObject resp = State(r);
                if (_d.AbortReason != null) resp["aborted"] = _d.AbortReason;
                _logs?.MaybeTail(_d);
                return resp;
            }
            default:
                throw new ShellError("unknown_command", $"不认识的命令 {cmd}");
        }
    }
}
