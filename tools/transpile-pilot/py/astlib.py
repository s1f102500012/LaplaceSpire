"""通用语法树 JSON（extractor 输出）的遍历与渲染工具。"""

import json
import re

STATIC_LIKE = re.compile(r"^[A-Z]")


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def walk(node):
    """先序遍历所有 dict 节点（语句与表达式）。"""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from walk(v)
    elif isinstance(node, list):
        for x in node:
            yield from walk(x)


def render(e, depth=0):
    """把表达式渲染成紧凑的伪源码（只用于展示与归类，不回写源码）。"""
    if e is None:
        return "null"
    if depth > 40:
        return "…"
    k = e.get("k")
    r = lambda x: render(x, depth + 1)
    if k == "id":
        t = e.get("targs")
        return e["n"] + (f"<{','.join(t)}>" if t else "")
    if k == "mem":
        t = e.get("targs")
        return f"{r(e['e'])}.{e['n']}" + (f"<{','.join(t)}>" if t else "")
    if k == "call":
        return f"{r(e['f'])}({', '.join(arg_str(a, depth) for a in e['args'])})"
    if k == "lit":
        return e["v"] if e["lt"] != "String" else json.dumps(e["v"], ensure_ascii=False)
    if k == "base":
        return "base"
    if k == "this":
        return "this"
    if k == "bin":
        return f"({r(e['l'])} {e['op']} {r(e['r'])})"
    if k == "un":
        return f"({r(e['e'])}{e['op']})" if e.get("post") else f"({e['op']}{r(e['e'])})"
    if k == "assign":
        return f"{r(e['l'])} {e['op']} {r(e['r'])}"
    if k == "cond":
        return f"({r(e['c'])} ? {r(e['t'])} : {r(e['f'])})"
    if k == "await":
        return f"await {r(e['e'])}"
    if k == "cast":
        return f"(({e['t']}){r(e['e'])})"
    if k == "new":
        return f"new {e['t']}({', '.join(arg_str(a, depth) for a in e['args'])})"
    if k == "array":
        return "[" + ", ".join(r(x) for x in (e.get("items") or [])) + "]"
    if k == "lambda":
        body = r(e["body"]) if e.get("body") else "{…}"
        return f"({', '.join(e['ps'])}) => {body}"
    if k == "index":
        return f"{r(e['e'])}[{', '.join(arg_str(a, depth) for a in e['args'])}]"
    if k == "condaccess":
        return f"{r(e['e'])}?{r(e['w'])}"
    if k == "mbind":
        return f".{e['n']}"
    if k == "is":
        return f"({r(e['e'])} is {pat_str(e['pat'])})"
    if k == "outvar":
        return f"out {e['t']} {e['n']}"
    return f"<{k}:{e.get('syn', '')}>"


def pat_str(p):
    k = p.get("k")
    if k == "const":
        return render(p["e"])
    if k == "type":
        return p["t"] + (" " + p["n"] if p.get("n") else "")
    if k == "not":
        return "not " + pat_str(p["p"])
    if k == "rel":
        return p["op"] + " " + render(p["e"])
    return k


def arg_str(a, depth=0):
    s = render(a["e"], depth + 1)
    if a.get("name"):
        s = f"{a['name']}: {s}"
    if a.get("ref"):
        s = f"{a['ref']} {s}"
    return s


def is_static_receiver(e, locals_):
    return e.get("k") == "id" and STATIC_LIKE.match(e["n"]) and e["n"] not in locals_


def recv_shape(e, locals_):
    """接收者表达式的「形态」：去掉 base./this.，局部变量记作 <local>，DynamicVars 下的变量名记作 <Var>。"""
    k = e.get("k")
    if k in ("base", "this"):
        return "this"
    if k == "id":
        if e["n"] in locals_ or not STATIC_LIKE.match(e["n"]):
            return "<local>"
        return e["n"]
    if k == "mem":
        inner = recv_shape(e["e"], locals_)
        n = e["n"]
        if inner == "this":
            return n
        if inner.endswith("DynamicVars") and n not in ("BaseValue", "IntValue"):
            return inner + ".<Var>"
        if inner == "PileType":
            return "PileType.<Pile>"
        return inner + "." + n
    if k == "call":
        return call_key(e, locals_) + "()"
    if k == "index":
        return recv_shape(e["e"], locals_) + "[]"
    if k == "cast":
        return recv_shape(e["e"], locals_)
    if k == "await":
        return recv_shape(e["e"], locals_)
    return f"<{k}>"


def call_key(call, locals_):
    """调用的「API 键」：静态调用 Type.Method；流式构造链 Root.Method…；实例调用 <接收者形态>.Method。"""
    f = call["f"]
    if f["k"] == "id":
        return "this." + f["n"]
    if f["k"] == "mem":
        n = f["n"]
        recv = f["e"]
        if is_static_receiver(recv, locals_):
            return f"{recv['n']}.{n}"
        if recv["k"] == "call":
            root = chain_root(recv, locals_)
            if root:
                return f"{root}….{n}"
        return f"{recv_shape(recv, locals_)}.{n}"
    if f["k"] == "mbind":
        return "?." + f["n"]
    return f"<{f['k']}>"


def chain_root(call, locals_):
    """流式链的根（DamageCmd.Attack(...).FromCard(...)... 的根是 DamageCmd.Attack）。"""
    cur = call
    while cur["k"] == "call" and cur["f"]["k"] == "mem":
        recv = cur["f"]["e"]
        if is_static_receiver(recv, locals_):
            key = f"{recv['n']}.{cur['f']['n']}"
            return key if key in FLUENT_ROOTS else None
        if recv["k"] == "call":
            cur = recv
            continue
        return None
    return None


FLUENT_ROOTS = {"DamageCmd.Attack"}


def method_locals(body, params):
    """收集方法里声明的局部名（参数、let、foreach 变量、lambda 参数、out var）。"""
    names = set(p["n"] for p in params)
    for n in walk(body):
        k = n.get("k")
        if k == "let":
            names.update(d["n"] for d in n["decls"])
        elif k == "foreach":
            names.add(n["v"])
        elif k == "for":
            names.update(d["n"] for d in (n.get("init") or []))
        elif k == "lambda":
            names.update(n["ps"])
        elif k == "outvar":
            names.add(n["n"])
        elif k == "is" and n["pat"].get("n"):
            names.add(n["pat"]["n"])
    return names


def find_method(cls, name):
    for m in cls["methods"]:
        if m["name"] == name:
            return m
    return None


def find_prop(cls, name):
    for p in cls["props"]:
        if p["name"] == name:
            return p
    return None
