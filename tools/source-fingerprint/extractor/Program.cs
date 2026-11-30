// 反编译源码 → 规范化语法树（JSONL，一行一个顶层类型），供 ../fp.py 计算原版源码指纹。
//
// 只做纯语法分析（SDK 自带的 Roslyn，不建语义模型）。这里只做「与游戏语义无关」的规范化：
//   - 丢掉全部 trivia（空白、注释、#region/#if、XML 文档）与特性（[Attr]）；
//   - 括号、global:: 前缀、this./base. 限定（base.X 调用同名成员时保留）不进树；
//   - 局部变量、foreach/for/using 变量、out var 的声明类型统一记为 var（反编译器在 var 与显式类型之间的选择不稳定）；
//   - 编译器生成的只读集合包装（<>z__ReadOnlyArray 等）、集合表达式、带初值的数组创建统一成 Coll；
//   - 嵌入语句（if/else/while/for/foreach/do/using/lock 的分支）统一包成 Block；表达式体统一成块体；
//   - 字符串、字符字面量只输出 SHA-256 前缀，不输出原文；数值字面量按「类型:规范值」输出（8.0m 与 8m 相同）。
// 声明处的标识符标成 d:（局部/参数，下游按出现顺序改名），成员访问名标成 n:，其它简单名标成 i:，声明的成员/类型名标成 m:。
// 表现调用的剔除、局部改名、分块与哈希都在下游 Python 里做。
//
// 用法：FpExtract <反编译根目录> <输出 .jsonl> <命名空间目录>...

using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

if (args.Length < 3)
{
    Console.Error.WriteLine("usage: FpExtract <decompiled-root> <out.jsonl> <namespace-dir>...");
    return 2;
}

var root = args[0];
var outPath = args[1];
Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(outPath))!);
var types = 0;
var parseErrors = 0;
var missing = new List<string>();
using (var w = new StreamWriter(outPath, false, new UTF8Encoding(false)))
{
    w.NewLine = "\n";
    foreach (var nsDir in args.Skip(2))
    {
        var dir = Path.Combine(root, nsDir);
        if (!Directory.Exists(dir)) { missing.Add(nsDir); continue; }
        foreach (var file in Directory.GetFiles(dir, "*.cs").OrderBy(f => f, StringComparer.Ordinal))
        {
            var text = File.ReadAllText(file);
            var tree = CSharpSyntaxTree.ParseText(text, new CSharpParseOptions(LanguageVersion.Preview));
            var errs = tree.GetDiagnostics().Count(d => d.Severity == DiagnosticSeverity.Error);
            parseErrors += errs;
            foreach (var td in tree.GetRoot().DescendantNodes().OfType<MemberDeclarationSyntax>())
            {
                if (td is not (BaseTypeDeclarationSyntax or DelegateDeclarationSyntax)) continue;
                if (td.Parent is TypeDeclarationSyntax) continue; // 嵌套类型并进外层
                var o = Emitter.TypeObj(td, nsDir, Path.GetFileName(file), errs);
                w.WriteLine(o.ToJsonString());
                types++;
            }
        }
    }
}
foreach (var m in missing) Console.Error.WriteLine($"warning: namespace dir not found: {m}");
Console.WriteLine($"{types} types, {parseErrors} parse errors -> {outPath}");
return 0;

static class Emitter
{
    static string? currentMember;

    static readonly HashSet<string> SkipPunct = new() { "(", ")", "{", "}", "[", "]", ";", ",", ".", "::", ":", "=>", "?", "" };

    public static string NormType(string? t) =>
        t == null ? "" : new string(t.Replace("global::", "").Where(c => !char.IsWhiteSpace(c)).ToArray());

    public static string Hash(string s)
    {
        var b = SHA256.HashData(Encoding.UTF8.GetBytes(s));
        return Convert.ToHexString(b, 0, 8).ToLowerInvariant();
    }

    static JsonArray Mods(SyntaxTokenList l) => new(l.Select(m => (JsonNode)m.Text).OrderBy(x => x!.GetValue<string>(), StringComparer.Ordinal).ToArray());

    public static JsonObject TypeObj(MemberDeclarationSyntax td, string ns, string file, int errs)
    {
        var name = td switch
        {
            BaseTypeDeclarationSyntax b => b.Identifier.Text,
            DelegateDeclarationSyntax d => d.Identifier.Text,
            _ => "?",
        };
        var o = new JsonObject
        {
            ["ns"] = ns,
            ["file"] = file,
            ["name"] = name,
            ["kind"] = td.Kind().ToString().Replace("Declaration", ""),
            ["parseErrors"] = errs,
            ["mods"] = Mods(td.Modifiers),
        };
        var members = new JsonArray();
        if (td is TypeDeclarationSyntax t)
        {
            o["tparams"] = t.TypeParameterList?.Parameters.Count ?? 0;
            o["bases"] = new JsonArray((t.BaseList?.Types.Select(x => (JsonNode)NormType(x.Type.ToString())) ?? Enumerable.Empty<JsonNode>()).ToArray());
            AddMembers(t, "", members);
        }
        else if (td is EnumDeclarationSyntax e)
        {
            o["bases"] = new JsonArray((e.BaseList?.Types.Select(x => (JsonNode)NormType(x.Type.ToString())) ?? Enumerable.Empty<JsonNode>()).ToArray());
            foreach (var em in e.Members)
            {
                currentMember = em.Identifier.Text;
                members.Add(Member("enum", em.Identifier.Text, em.Identifier.Text, em.Modifiers, null, Emit(em)));
            }
        }
        else if (td is DelegateDeclarationSyntax dd)
        {
            o["bases"] = new JsonArray();
            currentMember = dd.Identifier.Text;
            members.Add(Member("delegate", dd.Identifier.Text, dd.Identifier.Text + Params(dd.ParameterList), dd.Modifiers, NormType(dd.ReturnType.ToString()), Emit(dd)));
        }
        o["members"] = members;
        return o;
    }

    static string Params(BaseParameterListSyntax? pl) =>
        pl == null ? "()" : "(" + string.Join(",", pl.Parameters.Select(p => string.Join(" ", p.Modifiers.Select(m => m.Text).Append(NormType(p.Type?.ToString()))).Trim())) + ")";

    static JsonObject Member(string mk, string name, string sig, SyntaxTokenList mods, string? type, JsonNode? tree) =>
        new()
        {
            ["mk"] = mk,
            ["name"] = name,
            ["sig"] = sig,
            ["mods"] = Mods(mods),
            ["type"] = type,
            ["tree"] = tree,
        };

    static void AddMembers(TypeDeclarationSyntax t, string prefix, JsonArray members)
    {
        foreach (var m in t.Members)
        {
            switch (m)
            {
                case MethodDeclarationSyntax md:
                    {
                        currentMember = md.Identifier.Text;
                        var tp = md.TypeParameterList?.Parameters.Count ?? 0;
                        var sig = prefix + md.Identifier.Text + (tp > 0 ? "`" + tp : "") + Params(md.ParameterList);
                        members.Add(Member("method", prefix + md.Identifier.Text, sig, md.Modifiers, NormType(md.ReturnType.ToString()), Emit(md)));
                        break;
                    }
                case ConstructorDeclarationSyntax cd:
                    {
                        currentMember = ".ctor";
                        var isStatic = cd.Modifiers.Any(x => x.IsKind(SyntaxKind.StaticKeyword));
                        var n = prefix + (isStatic ? ".cctor" : ".ctor");
                        members.Add(Member("ctor", n, n + Params(cd.ParameterList), cd.Modifiers, null, Emit(cd)));
                        break;
                    }
                case DestructorDeclarationSyntax dd:
                    currentMember = "~";
                    members.Add(Member("dtor", prefix + "~", prefix + "~()", dd.Modifiers, null, Emit(dd)));
                    break;
                case PropertyDeclarationSyntax pd:
                    currentMember = pd.Identifier.Text;
                    members.Add(Member("prop", prefix + pd.Identifier.Text, prefix + pd.Identifier.Text, pd.Modifiers, NormType(pd.Type.ToString()), Emit(pd)));
                    break;
                case IndexerDeclarationSyntax ix:
                    currentMember = "this[]";
                    members.Add(Member("indexer", prefix + "this[]", prefix + "this" + Params(ix.ParameterList), ix.Modifiers, NormType(ix.Type.ToString()), Emit(ix)));
                    break;
                case OperatorDeclarationSyntax od:
                    currentMember = "op";
                    members.Add(Member("operator", prefix + "op" + od.OperatorToken.Text, prefix + "op" + od.OperatorToken.Text + Params(od.ParameterList), od.Modifiers, NormType(od.ReturnType.ToString()), Emit(od)));
                    break;
                case ConversionOperatorDeclarationSyntax co:
                    currentMember = "conv";
                    members.Add(Member("operator", prefix + "conv", prefix + "conv:" + NormType(co.Type.ToString()) + Params(co.ParameterList), co.Modifiers, NormType(co.Type.ToString()), Emit(co)));
                    break;
                case EventDeclarationSyntax ed:
                    currentMember = ed.Identifier.Text;
                    members.Add(Member("event", prefix + ed.Identifier.Text, prefix + ed.Identifier.Text, ed.Modifiers, NormType(ed.Type.ToString()), Emit(ed)));
                    break;
                case BaseFieldDeclarationSyntax fd:
                    foreach (var v in fd.Declaration.Variables)
                    {
                        currentMember = v.Identifier.Text;
                        var tree = new JsonArray(fd is EventFieldDeclarationSyntax ? "EventField" : "Field");
                        foreach (var mod in fd.Modifiers.Select(x => x.Text).OrderBy(x => x, StringComparer.Ordinal)) tree.Add("k:" + mod);
                        tree.Add(Emit(fd.Declaration.Type));
                        tree.Add(Emit(v));
                        members.Add(Member(fd is EventFieldDeclarationSyntax ? "event" : "field", prefix + v.Identifier.Text, prefix + v.Identifier.Text, fd.Modifiers, NormType(fd.Declaration.Type.ToString()), tree));
                    }
                    break;
                case TypeDeclarationSyntax nt:
                    {
                        var np = prefix + nt.Identifier.Text + "/";
                        var hdr = new JsonArray("NestedType", nt.Kind().ToString());
                        foreach (var mod in nt.Modifiers.Select(x => x.Text).OrderBy(x => x, StringComparer.Ordinal)) hdr.Add("k:" + mod);
                        foreach (var b in nt.BaseList?.Types ?? default) hdr.Add("b:" + NormType(b.Type.ToString()));
                        members.Add(Member("nested", np, np, nt.Modifiers, null, hdr));
                        AddMembers(nt, np, members);
                        break;
                    }
                case EnumDeclarationSyntax ne:
                    {
                        var np = prefix + ne.Identifier.Text + "/";
                        currentMember = np;
                        members.Add(Member("nested", np, np, ne.Modifiers, null, Emit(ne)));
                        break;
                    }
                case DelegateDeclarationSyntax dl:
                    currentMember = dl.Identifier.Text;
                    members.Add(Member("delegate", prefix + dl.Identifier.Text, prefix + dl.Identifier.Text + Params(dl.ParameterList), dl.Modifiers, NormType(dl.ReturnType.ToString()), Emit(dl)));
                    break;
            }
        }
    }

    static bool IsEmbeddedParent(SyntaxNode n) =>
        n is IfStatementSyntax or ElseClauseSyntax or WhileStatementSyntax or DoStatementSyntax or ForStatementSyntax
          or ForEachStatementSyntax or ForEachVariableStatementSyntax or UsingStatementSyntax or LockStatementSyntax or FixedStatementSyntax
          or LabeledStatementSyntax;

    static JsonArray Wrap(JsonNode? inner)
    {
        var b = new JsonArray("Block");
        if (inner != null) b.Add(inner);
        return b;
    }

    static bool ArrowIsStatement(SyntaxNode owner)
    {
        switch (owner)
        {
            case MethodDeclarationSyntax md: return RetIsVoid(md.ReturnType, md.Modifiers);
            case LocalFunctionStatementSyntax lf: return RetIsVoid(lf.ReturnType, lf.Modifiers);
            case AccessorDeclarationSyntax ad: return !ad.IsKind(SyntaxKind.GetAccessorDeclaration);
            case ConstructorDeclarationSyntax or DestructorDeclarationSyntax: return true;
            default: return false;
        }
    }

    static bool RetIsVoid(TypeSyntax rt, SyntaxTokenList mods)
    {
        var t = NormType(rt.ToString());
        if (t == "void") return true;
        return mods.Any(m => m.IsKind(SyntaxKind.AsyncKeyword)) && (t == "Task" || t == "ValueTask");
    }

    static JsonArray ArrowToBlock(ArrowExpressionClauseSyntax ar, SyntaxNode owner)
    {
        var e = Emit(ar.Expression);
        var st = ArrowIsStatement(owner) ? new JsonArray("ExpressionStatement", e) : new JsonArray("ReturnStatement", "k:return", e);
        return Wrap(st);
    }

    // Godot 场景树类型（N 开头、第二个字母大写、第三个字母小写的节点类，以及几种常见的 Godot 值类型）。
    // 只用来给声明打 x:godot 标记，类型本身仍不进树（与 var 统一）。
    static readonly System.Text.RegularExpressions.Regex GodotType =
        new(@"(^|[<,.(])(N[A-Z][a-z]\w*|Node|Node2D|Control|Tween|Vector2|Color|Sprite2D|GpuParticles2D|CpuParticles2D|SpineSprite)\b");
    public static bool IsGodotType(string t) => GodotType.IsMatch(NormType(t));

    static bool IsCompilerColl(string typeText) => typeText.Contains("z__ReadOnly");

    static JsonArray Coll(IEnumerable<JsonNode?> items)
    {
        var a = new JsonArray("Coll");
        foreach (var i in items) if (i != null) a.Add(i);
        return a;
    }

    public static JsonNode? Emit(SyntaxNode n)
    {
        switch (n)
        {
            case AttributeListSyntax:
            case EmptyStatementSyntax:
                return null;
            case ParenthesizedExpressionSyntax pe:
                return Emit(pe.Expression);
            case AliasQualifiedNameSyntax aq:
                return Emit(aq.Name);
            case MemberAccessExpressionSyntax ma when ma.Expression is ThisExpressionSyntax
                    || (ma.Expression is BaseExpressionSyntax && ma.Name.Identifier.Text != currentMember):
                {
                    var a = new JsonArray(ma.Name.Kind().ToString(), "i:" + ma.Name.Identifier.Text);
                    if (ma.Name is GenericNameSyntax g) a.Add(Emit(g.TypeArgumentList));
                    return a;
                }
            case ObjectCreationExpressionSyntax oc when IsCompilerColl(oc.Type.ToString()):
                {
                    var tt = oc.Type.ToString();
                    var args = oc.ArgumentList?.Arguments ?? default;
                    if (tt.Contains("SingleElementList")) return Coll(args.Select(x => Emit(x.Expression)));
                    if (args.Count == 1)
                    {
                        var inner = args[0].Expression;
                        if (inner is ArrayCreationExpressionSyntax { Initializer: not null } ac) return Coll(ac.Initializer.Expressions.Select(Emit));
                        if (inner is ImplicitArrayCreationExpressionSyntax ia) return Coll(ia.Initializer.Expressions.Select(Emit));
                        return new JsonArray("CollOf", Emit(inner));
                    }
                    return Coll(args.Select(x => Emit(x.Expression)));
                }
            case CollectionExpressionSyntax ce:
                return Coll(ce.Elements.Select(el => el switch
                {
                    ExpressionElementSyntax ee => Emit(ee.Expression),
                    SpreadElementSyntax se => new JsonArray("Spread", Emit(se.Expression)),
                    _ => Gen(el),
                }));
            case ArrayCreationExpressionSyntax { Initializer: not null } ac2:
                return Coll(ac2.Initializer.Expressions.Select(Emit));
            case ImplicitArrayCreationExpressionSyntax ia2:
                return Coll(ia2.Initializer.Expressions.Select(Emit));
            case VariableDeclarationSyntax vd when vd.Parent is LocalDeclarationStatementSyntax or ForStatementSyntax or UsingStatementSyntax or FixedStatementSyntax:
                {
                    var a = new JsonArray("VariableDeclaration", "k:var");
                    if (IsGodotType(vd.Type.ToString())) a.Add("x:godot");
                    foreach (var v in vd.Variables) a.Add(Emit(v));
                    return a;
                }
            case ForEachStatementSyntax fe:
                {
                    var a = new JsonArray("ForEachStatement");
                    if (fe.AwaitKeyword.Text.Length > 0) a.Add("k:await");
                    a.Add("k:var");
                    if (IsGodotType(fe.Type.ToString())) a.Add("x:godot");
                    a.Add("d:" + fe.Identifier.Text);
                    a.Add(Emit(fe.Expression));
                    a.Add(fe.Statement is BlockSyntax ? Emit(fe.Statement) : Wrap(Emit(fe.Statement)));
                    return a;
                }
            case DeclarationExpressionSyntax de:
                return IsGodotType(de.Type.ToString())
                    ? new JsonArray("DeclarationExpression", "k:var", "x:godot", Emit(de.Designation))
                    : new JsonArray("DeclarationExpression", "k:var", Emit(de.Designation));
            case ArrowExpressionClauseSyntax ar when ar.Parent is PropertyDeclarationSyntax or IndexerDeclarationSyntax:
                return new JsonArray("AccessorList", new JsonArray("GetAccessorDeclaration", "k:get", ArrowToBlock(ar, ar.Parent!)));
            case ArrowExpressionClauseSyntax ar2 when ar2.Parent is BaseMethodDeclarationSyntax or LocalFunctionStatementSyntax or AccessorDeclarationSyntax:
                return ArrowToBlock(ar2, ar2.Parent!);
            case LocalFunctionStatementSyntax lf:
                {
                    var saved = currentMember;
                    var r = Gen(lf);
                    currentMember = saved;
                    return r;
                }
        }
        return Gen(n);
    }

    static JsonArray Gen(SyntaxNode n)
    {
        var a = new JsonArray(n.Kind().ToString());
        var embedded = IsEmbeddedParent(n);
        foreach (var c in n.ChildNodesAndTokens())
        {
            if (c.IsNode)
            {
                var cn = c.AsNode()!;
                var e = Emit(cn);
                if (embedded && cn is StatementSyntax && cn is not BlockSyntax) e = Wrap(e);
                if (e != null) a.Add(e);
            }
            else
            {
                var s = Tok(c.AsToken());
                if (s != null) a.Add(s);
            }
        }
        return a;
    }

    static string NumFmt(object? v) => v switch
    {
        decimal d => "decimal:" + d.ToString("0.############################", CultureInfo.InvariantCulture),
        double db => "double:" + db.ToString("R", CultureInfo.InvariantCulture),
        float f => "float:" + f.ToString("R", CultureInfo.InvariantCulture),
        null => "null",
        _ => v.GetType().Name + ":" + Convert.ToString(v, CultureInfo.InvariantCulture),
    };

    static string IdentTag(SyntaxToken t)
    {
        var p = t.Parent;
        switch (p)
        {
            case VariableDeclaratorSyntax vd:
                return vd.Parent?.Parent is BaseFieldDeclarationSyntax ? "m:" : "d:";
            case ParameterSyntax:
            case ForEachStatementSyntax:
            case SingleVariableDesignationSyntax:
            case CatchDeclarationSyntax:
            case LocalFunctionStatementSyntax:
            case FromClauseSyntax:
            case LetClauseSyntax:
            case JoinClauseSyntax:
            case JoinIntoClauseSyntax:
            case QueryContinuationSyntax:
                return "d:";
            case TypeParameterSyntax:
                return "t:";
            case SimpleNameSyntax sn:
                {
                    var gp = sn.Parent;
                    if (gp is MemberAccessExpressionSyntax ma && ma.Name == sn) return "n:";
                    if (gp is MemberBindingExpressionSyntax or NameColonSyntax or NameEqualsSyntax or QualifiedNameSyntax) return "n:";
                    if (gp is AssignmentExpressionSyntax ae && ae.Left == sn && ae.Parent is InitializerExpressionSyntax ie
                        && (ie.IsKind(SyntaxKind.ObjectInitializerExpression) || ie.IsKind(SyntaxKind.WithInitializerExpression)))
                        return "n:";
                    return "i:";
                }
            default:
                return "m:";
        }
    }

    static string? Tok(SyntaxToken t)
    {
        switch (t.Kind())
        {
            case SyntaxKind.IdentifierToken:
                return IdentTag(t) + t.ValueText;
            case SyntaxKind.NumericLiteralToken:
                return "#" + NumFmt(t.Value);
            case SyntaxKind.StringLiteralToken:
            case SyntaxKind.CharacterLiteralToken:
            case SyntaxKind.InterpolatedStringTextToken:
            case SyntaxKind.Utf8StringLiteralToken:
            case SyntaxKind.SingleLineRawStringLiteralToken:
            case SyntaxKind.MultiLineRawStringLiteralToken:
                return "s:" + Hash(t.ValueText);
        }
        if (SyntaxFacts.IsKeywordKind(t.Kind()) || SyntaxFacts.IsContextualKeyword(t.Kind())) return "k:" + t.Text;
        if (SkipPunct.Contains(t.Text)) return null;
        if (t.Parent is TypeArgumentListSyntax or TypeParameterListSyntax) return null;
        return "o:" + t.Text;
    }
}
