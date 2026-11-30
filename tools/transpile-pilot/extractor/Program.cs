// 反编译源码 → 通用语法树 JSON。
//
// 用 SDK 自带的 Roslyn 做纯语法分析（不建语义模型：游戏程序集与 Godot 引用都不在这里）。
// 每个实体类输出：类名、基类、构造函数的 base(...) 实参、属性（表达式体或 get 块）、方法（名字、修饰符、参数、方法体）。
// 方法体按语句/表达式结构化成 JSON；没专门处理的语法种类输出 {"k":"raw","syn":种类}，交给下游统计。
// 下游（Python）负责把它提升成 IR。这里不做任何游戏语义判断。
//
// 用法：Extractor <反编译根目录> <输出 JSON> <命名空间目录>...
//   例：Extractor <dir> target/transpile-pilot/ast/cards.json MegaCrit.Sts2.Core.Models.Cards

using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

if (args.Length < 3)
{
    Console.Error.WriteLine("usage: Extractor <decompiled-root> <out.json> <namespace-dir>...");
    return 2;
}

var root = args[0];
var outPath = args[1];
var result = new JsonObject();
var classes = new JsonArray();
var parseErrors = 0;
foreach (var nsDir in args.Skip(2))
{
    var dir = Path.Combine(root, nsDir);
    foreach (var file in Directory.GetFiles(dir, "*.cs").OrderBy(f => f, StringComparer.Ordinal))
    {
        var text = File.ReadAllText(file);
        var tree = CSharpSyntaxTree.ParseText(text, new CSharpParseOptions(LanguageVersion.Preview));
        var diags = tree.GetDiagnostics().Where(d => d.Severity == DiagnosticSeverity.Error).ToList();
        parseErrors += diags.Count;
        foreach (var cls in tree.GetRoot().DescendantNodes().OfType<ClassDeclarationSyntax>())
        {
            if (cls.Parent is ClassDeclarationSyntax) continue; // 嵌套类（编译器生成的状态机等）不单列
            classes.Add(Dump.Class(cls, nsDir, Path.GetFileName(file), diags.Count));
        }
    }
}
result["parseErrors"] = parseErrors;
result["classes"] = classes;
Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(outPath))!);
File.WriteAllText(outPath, result.ToJsonString(new JsonSerializerOptions { WriteIndented = false }));
Console.WriteLine($"{classes.Count} classes, {parseErrors} parse errors -> {outPath}");
return 0;

static class Dump
{
    static int Line(SyntaxNode n) => n.GetLocation().GetLineSpan().StartLinePosition.Line + 1;

    public static JsonObject Class(ClassDeclarationSyntax cls, string ns, string file, int diagCount)
    {
        var o = new JsonObject
        {
            ["name"] = cls.Identifier.Text,
            ["ns"] = ns,
            ["file"] = file,
            ["parseErrors"] = diagCount,
            ["modifiers"] = new JsonArray(cls.Modifiers.Select(m => (JsonNode)m.Text).ToArray()),
            ["base"] = cls.BaseList?.Types.FirstOrDefault()?.Type.ToString(),
        };
        var props = new JsonArray();
        var methods = new JsonArray();
        var fields = new JsonArray();
        var ctors = new JsonArray();
        var nested = new JsonArray();
        foreach (var m in cls.Members)
        {
            switch (m)
            {
                case PropertyDeclarationSyntax p:
                    {
                        var po = new JsonObject
                        {
                            ["name"] = p.Identifier.Text,
                            ["type"] = p.Type.ToString(),
                            ["modifiers"] = Mods(p.Modifiers),
                            ["line"] = Line(p),
                        };
                        if (p.ExpressionBody != null) po["expr"] = Expr(p.ExpressionBody.Expression);
                        else if (p.AccessorList != null)
                        {
                            foreach (var acc in p.AccessorList.Accessors)
                            {
                                var key = acc.Keyword.Text;
                                if (acc.Body != null) po[key] = Block(acc.Body);
                                else if (acc.ExpressionBody != null) po[key] = new JsonArray(new JsonObject { ["k"] = "return", ["e"] = Expr(acc.ExpressionBody.Expression) });
                                else po[key] = "auto";
                            }
                        }
                        if (p.Initializer != null) po["init"] = Expr(p.Initializer.Value);
                        props.Add(po);
                        break;
                    }
                case MethodDeclarationSyntax md:
                    {
                        var mo = new JsonObject
                        {
                            ["name"] = md.Identifier.Text,
                            ["ret"] = md.ReturnType.ToString(),
                            ["modifiers"] = Mods(md.Modifiers),
                            ["params"] = new JsonArray(md.ParameterList.Parameters.Select(pp => (JsonNode)new JsonObject { ["n"] = pp.Identifier.Text, ["t"] = pp.Type?.ToString() }).ToArray()),
                            ["line"] = Line(md),
                            ["lines"] = md.GetLocation().GetLineSpan().EndLinePosition.Line - md.GetLocation().GetLineSpan().StartLinePosition.Line + 1,
                        };
                        if (md.Body != null) mo["body"] = Block(md.Body);
                        else if (md.ExpressionBody != null) mo["body"] = new JsonArray(new JsonObject { ["k"] = "return", ["e"] = Expr(md.ExpressionBody.Expression), ["line"] = Line(md) });
                        methods.Add(mo);
                        break;
                    }
                case ConstructorDeclarationSyntax cd:
                    {
                        var co = new JsonObject
                        {
                            ["modifiers"] = Mods(cd.Modifiers),
                            ["params"] = cd.ParameterList.Parameters.Count,
                        };
                        if (cd.Initializer != null)
                        {
                            co["init"] = cd.Initializer.ThisOrBaseKeyword.Text;
                            co["args"] = Args(cd.Initializer.ArgumentList.Arguments);
                        }
                        if (cd.Body != null) co["body"] = Block(cd.Body);
                        ctors.Add(co);
                        break;
                    }
                case FieldDeclarationSyntax fd:
                    foreach (var v in fd.Declaration.Variables)
                    {
                        var fo = new JsonObject { ["name"] = v.Identifier.Text, ["type"] = fd.Declaration.Type.ToString(), ["modifiers"] = Mods(fd.Modifiers) };
                        if (v.Initializer != null) fo["init"] = Expr(v.Initializer.Value);
                        fields.Add(fo);
                    }
                    break;
                case BaseTypeDeclarationSyntax bt:
                    nested.Add(bt.Identifier.Text);
                    break;
            }
        }
        o["props"] = props;
        o["methods"] = methods;
        o["fields"] = fields;
        o["ctors"] = ctors;
        o["nested"] = nested;
        return o;
    }

    static JsonArray Mods(SyntaxTokenList l) => new JsonArray(l.Select(m => (JsonNode)m.Text).ToArray());

    static JsonArray Args(SeparatedSyntaxList<ArgumentSyntax> args)
    {
        var a = new JsonArray();
        foreach (var arg in args)
        {
            var ao = new JsonObject { ["e"] = Expr(arg.Expression) };
            if (arg.NameColon != null) ao["name"] = arg.NameColon.Name.Identifier.Text;
            if (arg.RefKindKeyword.Text.Length > 0) ao["ref"] = arg.RefKindKeyword.Text;
            a.Add(ao);
        }
        return a;
    }

    public static JsonArray Block(BlockSyntax b)
    {
        var a = new JsonArray();
        foreach (var s in b.Statements) a.Add(Stmt(s));
        return a;
    }

    static JsonArray Body(StatementSyntax s) => s is BlockSyntax b ? Block(b) : new JsonArray(Stmt(s));

    static JsonObject Stmt(StatementSyntax s)
    {
        JsonObject o;
        switch (s)
        {
            case LocalDeclarationStatementSyntax ld:
                o = new JsonObject { ["k"] = "let", ["t"] = ld.Declaration.Type.ToString() };
                var decls = new JsonArray();
                foreach (var v in ld.Declaration.Variables)
                    decls.Add(new JsonObject { ["n"] = v.Identifier.Text, ["e"] = v.Initializer != null ? Expr(v.Initializer.Value) : null });
                o["decls"] = decls;
                if (ld.UsingKeyword.Text.Length > 0) o["using"] = true;
                break;
            case ExpressionStatementSyntax es:
                o = new JsonObject { ["k"] = "expr", ["e"] = Expr(es.Expression) };
                break;
            case IfStatementSyntax ifs:
                o = new JsonObject { ["k"] = "if", ["c"] = Expr(ifs.Condition), ["then"] = Body(ifs.Statement) };
                if (ifs.Else != null) o["else"] = Body(ifs.Else.Statement);
                break;
            case ForEachStatementSyntax fe:
                o = new JsonObject { ["k"] = "foreach", ["v"] = fe.Identifier.Text, ["t"] = fe.Type.ToString(), ["coll"] = Expr(fe.Expression), ["body"] = Body(fe.Statement) };
                if (fe.AwaitKeyword.Text.Length > 0) o["await"] = true;
                break;
            case ForStatementSyntax fs:
                o = new JsonObject { ["k"] = "for" };
                if (fs.Declaration != null)
                    o["init"] = new JsonArray(fs.Declaration.Variables.Select(v => (JsonNode)new JsonObject { ["n"] = v.Identifier.Text, ["e"] = v.Initializer != null ? Expr(v.Initializer.Value) : null }).ToArray());
                o["cond"] = fs.Condition != null ? Expr(fs.Condition) : null;
                o["incr"] = new JsonArray(fs.Incrementors.Select(e => (JsonNode)Expr(e)).ToArray());
                o["body"] = Body(fs.Statement);
                break;
            case WhileStatementSyntax ws:
                o = new JsonObject { ["k"] = "while", ["c"] = Expr(ws.Condition), ["body"] = Body(ws.Statement) };
                break;
            case DoStatementSyntax ds:
                o = new JsonObject { ["k"] = "do", ["c"] = Expr(ds.Condition), ["body"] = Body(ds.Statement) };
                break;
            case ReturnStatementSyntax rs:
                o = new JsonObject { ["k"] = "return", ["e"] = rs.Expression != null ? Expr(rs.Expression) : null };
                break;
            case BlockSyntax bs:
                o = new JsonObject { ["k"] = "block", ["body"] = Block(bs) };
                break;
            case BreakStatementSyntax:
                o = new JsonObject { ["k"] = "break" };
                break;
            case ContinueStatementSyntax:
                o = new JsonObject { ["k"] = "continue" };
                break;
            case ThrowStatementSyntax ts:
                o = new JsonObject { ["k"] = "throw", ["e"] = ts.Expression != null ? Expr(ts.Expression) : null };
                break;
            case SwitchStatementSyntax ss:
                {
                    o = new JsonObject { ["k"] = "switch", ["e"] = Expr(ss.Expression) };
                    var secs = new JsonArray();
                    foreach (var sec in ss.Sections)
                    {
                        var labels = new JsonArray();
                        foreach (var lab in sec.Labels)
                        {
                            if (lab is CaseSwitchLabelSyntax cl) labels.Add(Expr(cl.Value));
                            else if (lab is DefaultSwitchLabelSyntax) labels.Add(new JsonObject { ["k"] = "default" });
                            else labels.Add(new JsonObject { ["k"] = "raw", ["syn"] = lab.Kind().ToString() });
                        }
                        var stmts = new JsonArray();
                        foreach (var st in sec.Statements) stmts.Add(Stmt(st));
                        secs.Add(new JsonObject { ["labels"] = labels, ["body"] = stmts });
                    }
                    o["sections"] = secs;
                    break;
                }
            case TryStatementSyntax tr:
                o = new JsonObject { ["k"] = "try", ["body"] = Block(tr.Block) };
                if (tr.Finally != null) o["finally"] = Block(tr.Finally.Block);
                o["catches"] = tr.Catches.Count;
                break;
            case UsingStatementSyntax us:
                o = new JsonObject { ["k"] = "raw", ["syn"] = "UsingStatement", ["body"] = Body(us.Statement) };
                break;
            case EmptyStatementSyntax:
                o = new JsonObject { ["k"] = "empty" };
                break;
            case LocalFunctionStatementSyntax lf:
                o = new JsonObject { ["k"] = "raw", ["syn"] = "LocalFunction", ["n"] = lf.Identifier.Text };
                break;
            default:
                o = new JsonObject { ["k"] = "raw", ["syn"] = s.Kind().ToString() };
                break;
        }
        o["line"] = Line(s);
        return o;
    }

    public static JsonObject? Expr(ExpressionSyntax? e)
    {
        if (e == null) return null;
        switch (e)
        {
            case ParenthesizedExpressionSyntax pe:
                return Expr(pe.Expression);
            case IdentifierNameSyntax id:
                return new JsonObject { ["k"] = "id", ["n"] = id.Identifier.Text };
            case GenericNameSyntax g:
                return new JsonObject { ["k"] = "id", ["n"] = g.Identifier.Text, ["targs"] = TArgs(g) };
            case QualifiedNameSyntax qn:
                return new JsonObject { ["k"] = "mem", ["e"] = Expr(qn.Left), ["n"] = qn.Right.Identifier.Text, ["targs"] = qn.Right is GenericNameSyntax qg ? TArgs(qg) : null };
            case AliasQualifiedNameSyntax aq:
                return new JsonObject { ["k"] = "id", ["n"] = aq.Name.Identifier.Text, ["targs"] = aq.Name is GenericNameSyntax ag ? TArgs(ag) : null };
            case PredefinedTypeSyntax pt:
                return new JsonObject { ["k"] = "id", ["n"] = pt.Keyword.Text };
            case MemberAccessExpressionSyntax ma:
                return new JsonObject { ["k"] = "mem", ["e"] = Expr(ma.Expression), ["n"] = ma.Name.Identifier.Text, ["targs"] = ma.Name is GenericNameSyntax mg ? TArgs(mg) : null };
            case InvocationExpressionSyntax inv:
                return new JsonObject { ["k"] = "call", ["f"] = Expr(inv.Expression), ["args"] = Args(inv.ArgumentList.Arguments) };
            case LiteralExpressionSyntax lit:
                return new JsonObject { ["k"] = "lit", ["v"] = lit.Token.ValueText, ["lt"] = lit.Kind().ToString().Replace("LiteralExpression", "") };
            case BaseExpressionSyntax:
                return new JsonObject { ["k"] = "base" };
            case ThisExpressionSyntax:
                return new JsonObject { ["k"] = "this" };
            case BinaryExpressionSyntax be:
                return new JsonObject { ["k"] = "bin", ["op"] = be.OperatorToken.Text, ["l"] = Expr(be.Left), ["r"] = Expr(be.Right) };
            case PrefixUnaryExpressionSyntax pu:
                return new JsonObject { ["k"] = "un", ["op"] = pu.OperatorToken.Text, ["e"] = Expr(pu.Operand) };
            case PostfixUnaryExpressionSyntax po:
                return new JsonObject { ["k"] = "un", ["op"] = po.OperatorToken.Text, ["post"] = true, ["e"] = Expr(po.Operand) };
            case AssignmentExpressionSyntax ae:
                return new JsonObject { ["k"] = "assign", ["op"] = ae.OperatorToken.Text, ["l"] = Expr(ae.Left), ["r"] = Expr(ae.Right) };
            case ConditionalExpressionSyntax ce:
                return new JsonObject { ["k"] = "cond", ["c"] = Expr(ce.Condition), ["t"] = Expr(ce.WhenTrue), ["f"] = Expr(ce.WhenFalse) };
            case AwaitExpressionSyntax aw:
                return new JsonObject { ["k"] = "await", ["e"] = Expr(aw.Expression) };
            case CastExpressionSyntax cs:
                return new JsonObject { ["k"] = "cast", ["t"] = cs.Type.ToString(), ["e"] = Expr(cs.Expression) };
            case ObjectCreationExpressionSyntax oc:
                return new JsonObject { ["k"] = "new", ["t"] = oc.Type.ToString(), ["args"] = oc.ArgumentList != null ? Args(oc.ArgumentList.Arguments) : new JsonArray(), ["init"] = Init(oc.Initializer) };
            case ImplicitObjectCreationExpressionSyntax io:
                return new JsonObject { ["k"] = "new", ["t"] = "", ["args"] = Args(io.ArgumentList.Arguments), ["init"] = Init(io.Initializer) };
            case ArrayCreationExpressionSyntax ac:
                return new JsonObject { ["k"] = "array", ["t"] = ac.Type.ElementType.ToString(), ["items"] = Init(ac.Initializer) };
            case ImplicitArrayCreationExpressionSyntax ia:
                return new JsonObject { ["k"] = "array", ["t"] = "", ["items"] = Init(ia.Initializer) };
            case CollectionExpressionSyntax col:
                return new JsonObject { ["k"] = "array", ["t"] = "", ["items"] = new JsonArray(col.Elements.Select(el => el is ExpressionElementSyntax ee ? (JsonNode?)Expr(ee.Expression) : new JsonObject { ["k"] = "raw", ["syn"] = el.Kind().ToString() }).ToArray()) };
            case SimpleLambdaExpressionSyntax sl:
                return Lambda(new[] { sl.Parameter.Identifier.Text }, sl.ExpressionBody, sl.Block);
            case ParenthesizedLambdaExpressionSyntax pl:
                return Lambda(pl.ParameterList.Parameters.Select(p => p.Identifier.Text).ToArray(), pl.ExpressionBody, pl.Block);
            case AnonymousMethodExpressionSyntax am:
                return Lambda(am.ParameterList?.Parameters.Select(p => p.Identifier.Text).ToArray() ?? Array.Empty<string>(), am.ExpressionBody, am.Block);
            case ElementAccessExpressionSyntax ea:
                return new JsonObject { ["k"] = "index", ["e"] = Expr(ea.Expression), ["args"] = Args(ea.ArgumentList.Arguments) };
            case ConditionalAccessExpressionSyntax ca:
                return new JsonObject { ["k"] = "condaccess", ["e"] = Expr(ca.Expression), ["w"] = Expr(ca.WhenNotNull) };
            case MemberBindingExpressionSyntax mb:
                return new JsonObject { ["k"] = "mbind", ["n"] = mb.Name.Identifier.Text, ["targs"] = mb.Name is GenericNameSyntax bg ? TArgs(bg) : null };
            case IsPatternExpressionSyntax ip:
                return new JsonObject { ["k"] = "is", ["e"] = Expr(ip.Expression), ["pat"] = Pattern(ip.Pattern) };
            case TypeOfExpressionSyntax to:
                return new JsonObject { ["k"] = "typeof", ["t"] = to.Type.ToString() };
            case DefaultExpressionSyntax de:
                return new JsonObject { ["k"] = "lit", ["v"] = "default", ["lt"] = "Default", ["t"] = de.Type.ToString() };
            case DeclarationExpressionSyntax dex:
                return new JsonObject { ["k"] = "outvar", ["t"] = dex.Type.ToString(), ["n"] = dex.Designation.ToString() };
            case InterpolatedStringExpressionSyntax:
                return new JsonObject { ["k"] = "str" };
            case ThrowExpressionSyntax:
                return new JsonObject { ["k"] = "throwexpr" };
            case SwitchExpressionSyntax sw:
                {
                    var arms = new JsonArray();
                    foreach (var arm in sw.Arms)
                        arms.Add(new JsonObject { ["pat"] = Pattern(arm.Pattern), ["when"] = arm.WhenClause != null ? Expr(arm.WhenClause.Condition) : null, ["e"] = Expr(arm.Expression) });
                    return new JsonObject { ["k"] = "switchexpr", ["e"] = Expr(sw.GoverningExpression), ["arms"] = arms };
                }
            case QueryExpressionSyntax q:
                {
                    // 只结构化 from x in coll [where …]* select x 这一种；其它子句原样标记
                    var o = new JsonObject { ["k"] = "query", ["v"] = q.FromClause.Identifier.Text, ["coll"] = Expr(q.FromClause.Expression) };
                    var wheres = new JsonArray();
                    var others = new JsonArray();
                    foreach (var cl in q.Body.Clauses)
                    {
                        if (cl is WhereClauseSyntax wc) wheres.Add(Expr(wc.Condition));
                        else others.Add(cl.Kind().ToString());
                    }
                    o["wheres"] = wheres;
                    o["others"] = others;
                    if (q.Body.SelectOrGroup is SelectClauseSyntax sc) o["select"] = Expr(sc.Expression);
                    else others.Add(q.Body.SelectOrGroup.Kind().ToString());
                    if (q.Body.Continuation != null) others.Add("QueryContinuation");
                    return o;
                }
            case ArrayTypeSyntax or NullableTypeSyntax or TupleTypeSyntax:
                return new JsonObject { ["k"] = "id", ["n"] = e.ToString() };
            default:
                return new JsonObject { ["k"] = "raw", ["syn"] = e.Kind().ToString() };
        }
    }

    static JsonObject Pattern(PatternSyntax p)
    {
        switch (p)
        {
            case ConstantPatternSyntax cp: return new JsonObject { ["k"] = "const", ["e"] = Expr(cp.Expression) };
            case DeclarationPatternSyntax dp: return new JsonObject { ["k"] = "type", ["t"] = dp.Type.ToString(), ["n"] = dp.Designation.ToString() };
            case TypePatternSyntax tp: return new JsonObject { ["k"] = "type", ["t"] = tp.Type.ToString() };
            case UnaryPatternSyntax up: return new JsonObject { ["k"] = "not", ["p"] = Pattern(up.Pattern) };
            case BinaryPatternSyntax bp: return new JsonObject { ["k"] = bp.OperatorToken.Text, ["l"] = Pattern(bp.Left), ["r"] = Pattern(bp.Right) };
            case RelationalPatternSyntax rp: return new JsonObject { ["k"] = "rel", ["op"] = rp.OperatorToken.Text, ["e"] = Expr(rp.Expression) };
            case RecursivePatternSyntax rp2: return new JsonObject { ["k"] = "recursive", ["t"] = rp2.Type?.ToString(), ["n"] = rp2.Designation?.ToString() };
            case VarPatternSyntax vp: return new JsonObject { ["k"] = "var", ["n"] = vp.Designation.ToString() };
            case DiscardPatternSyntax: return new JsonObject { ["k"] = "discard" };
            case ParenthesizedPatternSyntax pp: return Pattern(pp.Pattern);
            default: return new JsonObject { ["k"] = "raw", ["syn"] = p.Kind().ToString() };
        }
    }

    static JsonObject Lambda(string[] ps, ExpressionSyntax? body, BlockSyntax? block)
    {
        var o = new JsonObject { ["k"] = "lambda", ["ps"] = new JsonArray(ps.Select(p => (JsonNode)p).ToArray()) };
        if (body != null) o["body"] = Expr(body);
        if (block != null) o["block"] = Block(block);
        return o;
    }

    static JsonArray? Init(InitializerExpressionSyntax? init)
    {
        if (init == null) return null;
        return new JsonArray(init.Expressions.Select(x => (JsonNode?)Expr(x)).ToArray());
    }

    static JsonArray TArgs(GenericNameSyntax g) => new JsonArray(g.TypeArgumentList.Arguments.Select(t => (JsonNode)t.ToString()).ToArray());
}
