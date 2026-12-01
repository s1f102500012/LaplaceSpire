using System.Collections;
using System.Reflection;

namespace OfflineSearchHarness;

/// <summary>
/// 排查托管堆增长用（--static-census）：数各程序集里静态字段上的集合（ICollection）的元素个数，
/// 另对几个单例（RunManager / CombatManager / SaveManager 的 Instance）往下走一层实例字段。两次快照相减，列出涨得最多的。
/// 只读反射，不改任何东西。
/// </summary>
internal static class StaticCensus
{
    public static Dictionary<string, long> Take()
    {
        Dictionary<string, long> d = new(StringComparer.Ordinal);
        string[] asms = ["sts2", "OfflineSearchHarness", "CombatSolver"];
        // 读静态字段会触发类型的静态构造；界面 / 资源 / 本地化一类的静态构造会打到 Godot 原生层（原生陷阱，退出码 97），跳过这些命名空间。
        string[] skipNs = ["Nodes", "Godot", "RichText", "Screens", "Ui", "UI", "Vfx", "Audio", "Localization", "Assets", "Animation", "Input",
            "Platform", "Settings", "Debug", "DevConsole", "Achievements", "Sentry", "Modding", "Steam", "Leaderboard", "Fonts", "Text", "Images"];
        foreach (Assembly a in AppDomain.CurrentDomain.GetAssemblies())
        {
            if (!asms.Contains(a.GetName().Name)) continue;
            Type[] types;
            try { types = a.GetTypes(); } catch (ReflectionTypeLoadException ex) { types = ex.Types.Where(t => t != null).ToArray()!; }
            foreach (Type t in types)
            {
                if (t.ContainsGenericParameters) continue;
                string ns = t.Namespace ?? "";
                if (skipNs.Any(x => ns.Contains(x, StringComparison.Ordinal)) || typeof(Godot.GodotObject).IsAssignableFrom(t)) continue;
                if (CctorTouchesGodot(t)) continue;
                foreach (FieldInfo f in t.GetFields(BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
                {
                    if (f.IsLiteral) continue;
                    object? v;
                    try { v = f.GetValue(null); } catch { continue; }
                    if (v == null) continue;
                    string key = $"{t.FullName}.{f.Name}";
                    if (v is ICollection c) d[key] = c.Count;
                    if (key.EndsWith("Instance", StringComparison.Ordinal) || key.EndsWith("_instance", StringComparison.Ordinal) || key.Contains("<Instance>"))
                        WalkInstance(v, key, d, 0);
                }
            }
        }
        return d;
    }

    /// <summary>静态构造的 IL 里直接调用 / 构造 / 读写了 GodotSharp 程序集的成员（只看一层）。</summary>
    private static bool CctorTouchesGodot(Type t)
    {
        ConstructorInfo? cc = t.TypeInitializer;
        byte[]? il;
        try { il = cc?.GetMethodBody()?.GetILAsByteArray(); } catch { return true; }
        if (il == null) return false;
        Assembly godot = typeof(Godot.GodotObject).Assembly;
        for (int i = 0; i + 4 < il.Length; i++)
        {
            // call 0x28 / callvirt 0x6F / newobj 0x73 / ldsfld 0x7E / stsfld 0x80 / ldtoken 0xD0 后面跟 4 字节元数据令牌
            if (il[i] is not (0x28 or 0x6F or 0x73 or 0x7E or 0x80 or 0xD0)) continue;
            int tok = BitConverter.ToInt32(il, i + 1);
            int table = tok >>> 24;
            if (table is not (0x06 or 0x0A or 0x2B or 0x04 or 0x01 or 0x02 or 0x1B)) continue;
            try
            {
                MemberInfo? m = t.Module.ResolveMember(tok, t.IsGenericType ? t.GetGenericArguments() : null, null);
                Type? dt = m as Type ?? m?.DeclaringType;
                if (dt?.Assembly == godot) return true;
                if (m is MethodBase mb && mb.GetParameters().Any(p => p.ParameterType.Assembly == godot)) return true;
                if (m is FieldInfo fi && fi.FieldType.Assembly == godot) return true;
            }
            catch { }
        }
        return false;
    }

    private static void WalkInstance(object o, string prefix, Dictionary<string, long> d, int depth)
    {
        if (depth > 1) return;
        for (Type? t = o.GetType(); t != null && t != typeof(object); t = t.BaseType)
        {
            foreach (FieldInfo f in t.GetFields(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly))
            {
                object? v;
                try { v = f.GetValue(o); } catch { continue; }
                if (v == null) continue;
                string key = $"{prefix}->{f.Name}";
                if (v is ICollection c) d[key] = c.Count;
                else if (v is Delegate del) d[key + "(delegates)"] = del.GetInvocationList().Length;
                else if (!f.FieldType.IsValueType && f.FieldType != typeof(string) && depth == 0) WalkInstance(v, key, d, depth + 1);
            }
        }
    }

    public static List<string> Diff(Dictionary<string, long> a, Dictionary<string, long> b, int top = 25)
        => b.Select(kv => (kv.Key, delta: kv.Value - a.GetValueOrDefault(kv.Key), kv.Value))
            .Where(x => x.delta > 0).OrderByDescending(x => x.delta).Take(top)
            .Select(x => $"{x.Key}: +{x.delta} (现 {x.Value})").ToList();
}
