using System.Reflection;
using HarmonyLib;

namespace OfflineSearchHarness;

/// <summary>排查段错误用：LAPLACE_TRACE_TYPES=类型全名前缀,... 时给这些类型的所有声明方法加前缀打点（只打印，不改行为）。</summary>
internal static class TraceProbe
{
    public static void Install(Harmony h)
    {
        string? spec = Environment.GetEnvironmentVariable("LAPLACE_TRACE_TYPES");
        if (string.IsNullOrEmpty(spec)) return;
        string[] prefixes = spec.Split(',', StringSplitOptions.RemoveEmptyEntries);
        MethodInfo pre = typeof(TraceProbe).GetMethod(nameof(Pre), BindingFlags.Static | BindingFlags.NonPublic)!;
        int n = 0;
        foreach (Type t in typeof(MegaCrit.Sts2.Core.Models.AbstractModel).Assembly.GetTypes())
        {
            if (t.FullName == null || !prefixes.Any(p => t.FullName.StartsWith(p, StringComparison.Ordinal))) continue;
            if (t.ContainsGenericParameters) continue;
            foreach (MethodInfo m in t.GetMethods(BindingFlags.Instance | BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
            {
                if (m.IsAbstract || m.ContainsGenericParameters || m.GetMethodBody() == null) continue;
                try { h.Patch(m, prefix: new HarmonyMethod(pre)); n++; } catch { }
            }
        }
        Console.WriteLine($"[trace-probe] {n} 个方法");
    }

    static void Pre(MethodBase __originalMethod) => RunShell.T($"→ {__originalMethod.DeclaringType?.Name}.{__originalMethod.Name}");
}
