using System.Diagnostics;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json.Nodes;

namespace OfflineSearchHarness;

/// <summary>常驻求解的六种终止状态（sts2-ffi/src/resident.rs 的 ResidentStatus），外加桥自己的两种失败。</summary>
internal enum KernelSolveStatus
{
    Won,
    Lost,
    Timeout,
    Unsupported,
    InvalidRequest,
    InternalError,
    /// <summary>返回码不是 0（指针为空 / 连响应都写不出来），没有响应。</summary>
    TransportError,
    /// <summary>响应 JSON 解析不了或 status 不认识。</summary>
    BadResponse,
}

/// <summary>一次常驻求解的结果。Response 是整份响应（含 solution / finalState / finalStateCheck）。</summary>
internal sealed record KernelSolveResult(
    KernelSolveStatus Status,
    string? ErrorCode,
    string? Error,
    JsonObject? Response,
    int ResponseBytes,
    double CallMs,
    double ParseMs,
    double RustElapsedMs)
{
    public bool HasRoute => Response?["solution"]?["actions"] is JsonArray;
    public JsonArray? Actions => Response?["solution"]?["actions"] as JsonArray;
}

/// <summary>一次路线逐步信息（sts2_rs_route_trace）的结果。</summary>
internal sealed record RouteTraceResult(JsonObject? Response, int ResponseBytes, double CallMs, double ParseMs, double RustElapsedMs, string? Error);

/// <summary>
/// Rust 战斗内核（sts2-ffi 的 C ABI，libsts2_combat_rs.dylib）的进程内桥。
///
/// - 加载：<see cref="NativeLibrary.SetDllImportResolver"/> 只对本程序集的 "sts2_combat_rs" 生效，按构造时给的绝对路径
///   <see cref="NativeLibrary.Load(string)"/>，不走系统搜索路径；一个进程只装一次（同一程序集只能设一个解析回调）。
/// - 版本：主 ABI（sts2_rs_abi_version）必须是 1、常驻 ABI（sts2_rs_resident_abi_version）必须是 1，否则拒绝使用；
///   路线逐步信息入口（sts2_rs_route_trace）是可选的，没有这个导出时 <see cref="HasRouteTrace"/> 为假。
/// - 句柄：构造时建一个常驻句柄，进程内长驻，<see cref="Dispose"/> 时销毁。句柄不可重入：本类用一把锁串行化
///   solve / trim / info（同一句柄并发求解时 Rust 侧会立即回 handle_busy，这里干脆不让它发生）。要并行就开多个桥实例。
/// - 内存：Rust 分配响应缓冲区、调用方释放：每次调用把 (ptr, len) 拷成 byte[] 后立刻 sts2_rs_free_buffer(ptr, len)，
///   恰好一次（try/finally）；请求缓冲区由 C# 持有，用 fixed 钉住、调用期间有效，Rust 不保留指针。
/// - 错误：求解的任何结果（含请求不合法、内核 panic、不支持）都是返回码 0 + 响应里的 status；这里映射成
///   <see cref="KernelSolveStatus"/>，errorCode / error 原样带出。返回码非 0 映射成 TransportError。
/// </summary>
internal sealed unsafe class RustKernelBridge : IDisposable
{
    private const string Lib = "sts2_combat_rs";
    public const uint ExpectedAbi = 1;
    public const uint ExpectedResidentAbi = 1;

    private static string? _resolvedPath;
    private static nint _libHandle;
    private static readonly object InstallLock = new();

    public string LibraryPath { get; }
    public uint AbiVersion { get; }
    public uint ResidentAbiVersion { get; }
    public uint RouteTraceVersion { get; }
    public bool HasRouteTrace => RouteTraceVersion > 0;
    public ulong Handle { get; private set; }
    public string CreateConfig { get; }
    private readonly object _callLock = new();

    // ---------------- P/Invoke（声明照 docs/FFI-RESIDENT-HANDLE-2026-12-01.md 第 10 节；全部是可直接传的类型） ----------------

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern uint sts2_rs_abi_version();
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern uint sts2_rs_resident_abi_version();
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern ulong sts2_rs_resident_create(byte* configJson, nuint configLen);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int sts2_rs_resident_destroy(ulong handle);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int sts2_rs_resident_trim(ulong handle);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int sts2_rs_resident_solve(ulong handle, byte* reqJson, nuint reqLen, out nint outPtr, out nuint outLen);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int sts2_rs_resident_info(ulong handle, out nint outPtr, out nuint outLen);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern void sts2_rs_free_buffer(nint ptr, nuint len);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int sts2_rs_route_trace(byte* reqJson, nuint reqLen, out nint outPtr, out nuint outLen);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern uint sts2_rs_route_trace_version();

    /// <summary>装解析回调并加载动态库（每个进程只能装一个路径；再次调用必须是同一路径）。</summary>
    private static void InstallResolver(string path)
    {
        lock (InstallLock)
        {
            if (_resolvedPath != null)
            {
                if (_resolvedPath != path) throw new InvalidOperationException($"本进程已加载 {_resolvedPath}，不能再换成 {path}");
                return;
            }
            if (!File.Exists(path)) throw new FileNotFoundException($"找不到 Rust 动态库：{path}");
            _libHandle = NativeLibrary.Load(path);
            _resolvedPath = path;
            NativeLibrary.SetDllImportResolver(typeof(RustKernelBridge).Assembly, static (name, _, _) => name == Lib ? _libHandle : 0);
        }
    }

    public RustKernelBridge(string libraryPath, string? createConfigJson = null)
    {
        LibraryPath = Path.GetFullPath(libraryPath);
        InstallResolver(LibraryPath);
        AbiVersion = sts2_rs_abi_version();
        if (AbiVersion != ExpectedAbi) throw new InvalidOperationException($"{LibraryPath}: ABI 版本 {AbiVersion}，需要 {ExpectedAbi}");
        ResidentAbiVersion = sts2_rs_resident_abi_version();
        if (ResidentAbiVersion != ExpectedResidentAbi) throw new InvalidOperationException($"{LibraryPath}: 常驻 ABI 版本 {ResidentAbiVersion}，需要 {ExpectedResidentAbi}");
        RouteTraceVersion = NativeLibrary.TryGetExport(_libHandle, "sts2_rs_route_trace_version", out _) ? sts2_rs_route_trace_version() : 0;
        CreateConfig = createConfigJson ?? "";
        byte[] cfg = Encoding.UTF8.GetBytes(CreateConfig);
        fixed (byte* p = cfg)
            Handle = sts2_rs_resident_create(cfg.Length == 0 ? null : p, (nuint)cfg.Length);
        if (Handle == 0) throw new InvalidOperationException($"sts2_rs_resident_create 失败（配置不合法？）：{CreateConfig}");
    }

    /// <summary>动态库文件的大小与修改时间（每次重编后确认宿主加载的是新的库）。</summary>
    public string LibraryStamp()
    {
        FileInfo fi = new(LibraryPath);
        return $"{fi.Length} bytes, mtime {fi.LastWriteTime:yyyy-MM-dd HH:mm:ss}";
    }

    /// <summary>把 Rust 分配的缓冲区拷出来并立刻释放（恰好一次）。</summary>
    private static byte[] TakeBuffer(nint ptr, nuint len)
    {
        try
        {
            return ptr == 0 ? [] : new ReadOnlySpan<byte>((void*)ptr, checked((int)len)).ToArray();
        }
        finally
        {
            if (ptr != 0) sts2_rs_free_buffer(ptr, len);
        }
    }

    public static KernelSolveStatus ParseStatus(string? s) => s switch
    {
        "Won" => KernelSolveStatus.Won,
        "Lost" => KernelSolveStatus.Lost,
        "Timeout" => KernelSolveStatus.Timeout,
        "Unsupported" => KernelSolveStatus.Unsupported,
        "InvalidRequest" => KernelSolveStatus.InvalidRequest,
        "InternalError" => KernelSolveStatus.InternalError,
        _ => KernelSolveStatus.BadResponse,
    };

    /// <summary>常驻求解：请求是 UTF-8 JSON（liveState + policy + 预算 + returnFinalState …）。</summary>
    public KernelSolveResult Solve(byte[] requestJson)
    {
        lock (_callLock)
        {
            ObjectDisposedException.ThrowIf(Handle == 0, this);
            Stopwatch sw = Stopwatch.StartNew();
            int rc;
            nint outPtr;
            nuint outLen;
            fixed (byte* p = requestJson)
                rc = sts2_rs_resident_solve(Handle, p, (nuint)requestJson.Length, out outPtr, out outLen);
            if (rc != 0)
            {
                // 约定：非 0 时没有响应缓冲区。
                return new KernelSolveResult(KernelSolveStatus.TransportError, $"rc_{rc}", $"sts2_rs_resident_solve 返回 {rc}", null, 0, sw.Elapsed.TotalMilliseconds, 0, 0);
            }
            byte[] bytes = TakeBuffer(outPtr, outLen);
            double callMs = sw.Elapsed.TotalMilliseconds;
            Stopwatch ps = Stopwatch.StartNew();
            JsonObject? resp;
            try { resp = JsonNode.Parse(bytes)?.AsObject(); }
            catch (Exception ex)
            {
                return new KernelSolveResult(KernelSolveStatus.BadResponse, "bad_response_json", ex.Message, null, bytes.Length, callMs, ps.Elapsed.TotalMilliseconds, 0);
            }
            double parseMs = ps.Elapsed.TotalMilliseconds;
            KernelSolveStatus st = ParseStatus(resp?["status"]?.GetValue<string>());
            return new KernelSolveResult(st, resp?["errorCode"]?.GetValue<string>(), resp?["error"]?.GetValue<string>(), resp, bytes.Length,
                callMs, parseMs, resp?["elapsedMs"]?.GetValue<double>() ?? 0);
        }
    }

    /// <summary>释放句柄留着的搜索资源；返回释放的套数（≥ 0），句柄无效等返回负数。</summary>
    public int Trim()
    {
        lock (_callLock) return sts2_rs_resident_trim(Handle);
    }

    /// <summary>句柄统计（solves / panics / trims / pooledResourceSets …）。</summary>
    public JsonObject? Info()
    {
        lock (_callLock)
        {
            int rc = sts2_rs_resident_info(Handle, out nint p, out nuint n);
            if (rc != 0) return null;
            return JsonNode.Parse(TakeBuffer(p, n))?.AsObject();
        }
    }

    /// <summary>路线逐步信息（不占句柄；无状态，可在任何线程调用）。请求：{"state": 根, "actions": 路线}。</summary>
    public RouteTraceResult RouteTrace(byte[] requestJson)
    {
        if (!HasRouteTrace) return new RouteTraceResult(null, 0, 0, 0, 0, $"{LibraryPath} 没有 sts2_rs_route_trace 导出");
        Stopwatch sw = Stopwatch.StartNew();
        int rc;
        nint outPtr;
        nuint outLen;
        fixed (byte* p = requestJson)
            rc = sts2_rs_route_trace(p, (nuint)requestJson.Length, out outPtr, out outLen);
        if (rc != 0) return new RouteTraceResult(null, 0, sw.Elapsed.TotalMilliseconds, 0, 0, $"sts2_rs_route_trace 返回 {rc}");
        byte[] bytes = TakeBuffer(outPtr, outLen);
        double callMs = sw.Elapsed.TotalMilliseconds;
        Stopwatch ps = Stopwatch.StartNew();
        try
        {
            JsonObject? resp = JsonNode.Parse(bytes)?.AsObject();
            return new RouteTraceResult(resp, bytes.Length, callMs, ps.Elapsed.TotalMilliseconds, resp?["elapsedMs"]?.GetValue<double>() ?? 0, null);
        }
        catch (Exception ex)
        {
            return new RouteTraceResult(null, bytes.Length, callMs, ps.Elapsed.TotalMilliseconds, 0, $"响应 JSON 解析失败：{ex.Message}");
        }
    }

    public void Dispose()
    {
        lock (_callLock)
        {
            if (Handle != 0)
            {
                sts2_rs_resident_destroy(Handle);
                Handle = 0;
            }
        }
    }
}
