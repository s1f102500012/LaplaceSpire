"""PPO 试点的轮内断点续跑（ppo_pilot run --spot），给随时可能被回收的抢占式机器用。

一轮跑到任何位置被杀（采样中、评测中、编码中、更新中、写检查点中），把 --out 目录原样还原到一台新机器上 --resume，
就接着这一轮跑：已经落盘的对局不重打，没落盘的重打；采样完了就直接重做编码与更新。

落盘格式：<out>/partial/<轮标签>/（轮标签 r036 = 训练轮，r040-final = 最终评测）
- chunk-00001.tar …：每块是不压缩的 tar，results.json（[{key, g}]：逐局摘要）+ games/<种子>-s<采样编号>.json.gz（训练局的
  整局策略步，原样是外壳写到 scratch 的那个文件）。先写 .tmp 再改名；块名一旦出现内容就不再变。
- catalog.json：外壳导出的静态目录（续跑的那台机器可能一个外壳都不用起就直接进学习端）。
- manifest.json（清单，最后写、原子改名）：块列表（文件名、sha256、大小、局键）、这一轮任务的指纹、各阶段累计秒数、
  被打断几次、每段的还原 / 新打局数、存档比对报告。清单里没列的块一律当作没写完，打开时删掉。
局键 = "种子|采样编号|tau"（job_key）。块按局数（chunk_games）或按时间（chunk_s，缺省 150 秒）攒够就落一块。

确定性：每局的随机数只由任务本身决定（NeuralPolicy 用无状态 u01(种子, 观测步号, "neural:<采样编号>")，外壳每局 reset），
与哪个进程、第几个领到、前面打过什么无关；结果按任务下标重排（与不中断时同一顺序）。学习端 --spot 时每轮更新前
torch.manual_seed(round_torch_seed(seed, 轮号))：dropout 掩码只取决于（seed, 轮号），不再取决于这个进程之前跑过几轮。
外壳里的战斗求解器带墙钟预算（以及单场战斗的墙钟兜底），同一局在负载不同的时候重打不保证逐位相同——
这是外壳本身的性质，与续跑无关（不中断的两次运行之间也一样）；已落盘的局续跑时原样使用，不会重打。

另有几个给云上脚本用的子命令（不改训练状态）：
    python -m laplace.rl.spot compare --a-out A --a-scratch SA --b-out B --b-scratch SB --round K   # 两次运行同一轮的样本与检查点比对
    python -m laplace.rl.spot recheck --out B --scratch SB --round K       # 用留下的整局数据重做第 K 轮更新，比对存下的检查点
    python -m laplace.rl.spot smoke --ckpt DIR --scratch DIR [--peek]      # 经存档保护起外壳打 2 局（上机快速检查）
    python -m laplace.rl.spot progress --out OUT                           # 打印当前轮的进度（JSON 一行）
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import threading
import time

PARTIAL = "partial"
MANIFEST = "manifest.json"
CATALOG = "catalog.json"
FORMAT = 1
_GAME_RE = re.compile(r"^[A-Za-z0-9._-]+-s\d+\.json\.gz$")
_CHUNK_RE = re.compile(r"^chunk-(\d{5})\.tar$")
VOLATILE_GAME_KEYS = ("wall_s", "peek_ms")       # 比对整局时忽略的计时字段

# 单元测试用：在关键位置模拟「进程被杀」（KILL_HOOK(位置名) 里抛异常）。正式运行时是 None。
KILL_HOOK = None


class SpotError(RuntimeError):
    pass


def kill_point(name):
    if KILL_HOOK is not None:
        KILL_HOOK(name)


def job_key(job) -> str:
    sample = int(job[3]) if len(job) > 3 else 0
    return f"{job[0]}|{sample}|{float(job[1]):g}"


def game_key(g) -> str:
    return f"{g['seed']}|{int(g.get('sample') or 0)}|{float(g['tau']):g}"


def round_torch_seed(seed, k) -> int:
    """--spot 时第 k 轮更新前的 torch 种子：只取决于（--seed, 轮号）。"""
    return (int(seed) * 1_000_003 + int(k) * 7_919 + 12_345) % (2 ** 62)


def fingerprint(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def sha256_file(p) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def atomic_write_bytes(p, data: bytes):
    tmp = f"{p}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, p)


def atomic_write_json(p, obj, **kw):
    atomic_write_bytes(p, json.dumps(obj, ensure_ascii=False, **kw).encode())


def atomic_append_jsonl(p, row, replace_if):
    """metrics.jsonl 的续跑安全写法：先去掉 replace_if(旧行) 为真的行（上次中断前已经追加过的同一轮），再追加，整份原子替换。"""
    lines = []
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for ln in f:
                if not ln.strip():
                    continue
                try:
                    if replace_if(json.loads(ln)):
                        continue
                except ValueError:
                    pass
                lines.append(ln if ln.endswith("\n") else ln + "\n")
    lines.append(json.dumps(row, ensure_ascii=False) + "\n")
    atomic_write_bytes(p, "".join(lines).encode("utf-8"))


def clean_partials(out, keep_tag):
    """删掉 partial/ 下除 keep_tag 以外的目录（前一轮写完检查点、改完 state.json 之后没来得及清的）。"""
    root = os.path.join(out, PARTIAL)
    if not os.path.isdir(root):
        return []
    gone = []
    for d in sorted(os.listdir(root)):
        if d != keep_tag:
            shutil.rmtree(os.path.join(root, d), ignore_errors=True)
            gone.append(d)
    return gone


class RoundProgress:
    """一轮（或最终评测）的分块落盘与还原。用法：
        rp = RoundProgress(out, "r036", scratch, fp, chunk_s=150)
        done = rp.open()                        # {局键: 摘要}；已完成训练局的整局文件已解回 scratch/games
        ...run_round(剩下的任务, on_done=lambda j, g: rp.add(局键, g))...
        rp.finish_rollout(guard_report)         # 余下的落一块、记采样完成
        rp.phase("encode"); rp.phase("update")  # 阶段计时（心跳线程每 hb_s 秒把累计秒数写进清单）
        rp.remove()                             # 检查点与 state.json 都写好之后
    """

    def __init__(self, out, tag, scratch, fp, chunk_s=150.0, chunk_games=0, hb_s=30.0, log=None):
        self.out, self.tag, self.scratch, self.fp = out, tag, scratch, fp
        self.dir = os.path.join(out, PARTIAL, tag)
        self.chunk_s, self.chunk_games, self.hb_s = float(chunk_s or 0), int(chunk_games or 0), float(hb_s)
        self.log = log or (lambda *a: None)
        self.lock = threading.RLock()
        self.pending = []
        self.m = None
        self.cur, self.cur_t0, self.cur_base = None, None, 0.0
        self.last_flush = time.time()
        self._stop = threading.Event()
        self._hb = None
        self.seg_played = 0

    # ------------------------------------------------------------ 打开 / 还原
    def open(self) -> dict:
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(os.path.join(self.scratch, "games"), exist_ok=True)
        mp = os.path.join(self.dir, MANIFEST)
        resumed = os.path.exists(mp)
        if resumed:
            with open(mp, encoding="utf-8") as f:
                m = json.load(f)
            if m.get("format") != FORMAT:
                raise SpotError(f"{mp} 的格式 {m.get('format')} 不认识")
            if m.get("fingerprint") != self.fp:
                raise SpotError(f"{mp} 是另一套任务的进度（指纹 {str(m.get('fingerprint'))[:12]} ≠ {self.fp[:12]}）："
                                "续跑的轮数 / 局数 / 评测设置 / 检查点要与中断前相同；确实要重来就删掉这个目录")
        else:
            m = {"format": FORMAT, "tag": self.tag, "fingerprint": self.fp, "chunks": [], "next_chunk": 1, "n_done": 0,
                 "catalog": None, "rollout_done": False, "phase": None, "t": {}, "n_interrupts": 0, "segments": [], "guard": [],
                 "created": time.strftime("%Y-%m-%d %H:%M:%S")}
        listed = {c["name"] for c in m["chunks"]}
        for fn in os.listdir(self.dir):                  # 清单没列的块 / 临时文件 = 没写完，删掉
            if fn == MANIFEST or (fn == CATALOG and m.get("catalog")):
                continue
            if fn not in listed:
                p = os.path.join(self.dir, fn)
                (shutil.rmtree if os.path.isdir(p) else os.remove)(p)
        done = {}
        for c in m["chunks"]:
            p = os.path.join(self.dir, c["name"])
            if not os.path.exists(p) or os.path.getsize(p) != c["size"] or sha256_file(p) != c["sha256"]:
                raise SpotError(f"{p} 缺失或校验不符（清单记 {c['sha256'][:12]}，{c['size']} 字节）")
            for k, g in self._extract(p):
                done[k] = g
        if len(done) != m["n_done"]:
            raise SpotError(f"{self.dir}：块里有 {len(done)} 局，清单记 {m['n_done']} 局")
        if m.get("catalog"):
            p = os.path.join(self.dir, CATALOG)
            if not os.path.exists(p) or sha256_file(p) != m["catalog"]:
                raise SpotError(f"{p} 缺失或校验不符")
            shutil.copyfile(p, os.path.join(self.scratch, CATALOG))
        if resumed:
            m["n_interrupts"] = int(m.get("n_interrupts", 0)) + 1
        m["segments"].append({"start": time.strftime("%Y-%m-%d %H:%M:%S"), "restored": len(done), "played": 0,
                              "phase_at_start": m.get("phase") if resumed else None})
        self.m = m
        self._write()
        self._hb = threading.Thread(target=self._heartbeat, daemon=True)
        self._hb.start()
        if resumed:
            self.log(f"轮内续跑 {self.tag}：从块里还原 {len(done)} 局（{len(m['chunks'])} 块），中断前在「{m.get('phase')}」阶段，"
                     f"这一轮已被打断 {m['n_interrupts']} 次")
        return done

    def results(self) -> dict:
        """从块里重新读出全部逐局摘要（不写整局文件）。采样结束后用它，结果的来源与续跑时还原的相同。"""
        with self.lock:
            out = {}
            for c in self.m["chunks"]:
                for k, g in self._extract(os.path.join(self.dir, c["name"]), write_games=False):
                    out[k] = g
            return out

    def _extract(self, p, write_games=True):
        out = []
        with tarfile.open(p, "r:") as tf:
            res = None
            for mem in tf.getmembers():
                if not mem.isfile():
                    raise SpotError(f"{p} 里有非普通文件 {mem.name!r}")
                if mem.name == "results.json":
                    res = json.loads(tf.extractfile(mem).read().decode("utf-8"))
                elif mem.name.startswith("games/") and _GAME_RE.match(mem.name[6:]):
                    if write_games:
                        dst = os.path.join(self.scratch, "games", mem.name[6:])
                        atomic_write_bytes(dst, tf.extractfile(mem).read())
                else:
                    raise SpotError(f"{p} 里有不认识的成员 {mem.name!r}")
            if res is None:
                raise SpotError(f"{p} 里没有 results.json")
        for r in res:
            out.append((r["key"], r["g"]))
        return out

    # ------------------------------------------------------------ 落盘
    def add(self, key, g):
        with self.lock:
            self.pending.append((key, g))
            self.seg_played += 1
            due = (self.chunk_games and len(self.pending) >= self.chunk_games) or \
                  (self.chunk_s and time.time() - self.last_flush >= self.chunk_s)
            if due:
                self.flush()

    def _game_file(self, key):
        seed, sample, _tau = key.split("|")
        p = os.path.join(self.scratch, "games", f"{seed}-s{sample}.json.gz")
        return p if os.path.exists(p) else None

    def flush(self):
        with self.lock:
            if not self.pending:
                return
            kill_point("flush_begin")
            m = self.m
            name = f"chunk-{m['next_chunk']:05d}.tar"
            p = os.path.join(self.dir, name)
            tmp = p + ".tmp"
            keys = [k for k, _ in self.pending]
            with tarfile.open(tmp, "w", format=tarfile.PAX_FORMAT) as tf:
                data = json.dumps([{"key": k, "g": g} for k, g in self.pending], ensure_ascii=False).encode("utf-8")
                ti = tarfile.TarInfo("results.json")
                ti.size, ti.mtime = len(data), 0
                tf.addfile(ti, io.BytesIO(data))
                for k in keys:
                    gp = self._game_file(k)
                    if gp:
                        with open(gp, "rb") as f:
                            b = f.read()
                        ti = tarfile.TarInfo("games/" + os.path.basename(gp))
                        ti.size, ti.mtime = len(b), 0
                        tf.addfile(ti, io.BytesIO(b))
            kill_point("chunk_tmp_written")
            os.replace(tmp, p)
            kill_point("chunk_renamed")
            cp = os.path.join(self.scratch, CATALOG)
            if not m.get("catalog") and os.path.exists(cp):
                dst = os.path.join(self.dir, CATALOG)
                shutil.copyfile(cp, dst + ".tmp")
                os.replace(dst + ".tmp", dst)
                m["catalog"] = sha256_file(dst)
            m["chunks"].append({"name": name, "sha256": sha256_file(p), "size": os.path.getsize(p), "n": len(keys), "keys": keys})
            m["next_chunk"] += 1
            m["n_done"] += len(keys)
            m["segments"][-1]["played"] = self.seg_played
            self._write()
            self.pending.clear()
            self.last_flush = time.time()
            self.log(f"落盘 {self.tag}/{name}：{len(keys)} 局（累计 {m['n_done']} 局）")

    def finish_rollout(self, guard_report=None):
        with self.lock:
            self.flush()
            self.m["rollout_done"] = True
            if guard_report is not None:
                self.m["guard"].append(guard_report)
            self.m["segments"][-1]["played"] = self.seg_played
            self.phase(None)

    # ------------------------------------------------------------ 阶段计时
    def phase(self, name):
        """切到阶段 name（rollout / encode / update / save；None = 停表）。各阶段秒数跨段累计（被杀的那一段算到最后一次心跳）。"""
        with self.lock:
            self._tick()
            self.cur = name
            self.cur_t0 = time.time()
            self.cur_base = float(self.m["t"].get(name, 0.0)) if name else 0.0
            self.m["phase"] = name or self.m.get("phase")
            self._write()

    def _tick(self):
        if self.cur:
            self.m["t"][self.cur] = round(self.cur_base + time.time() - self.cur_t0, 1)

    def timings(self) -> dict:
        with self.lock:
            self._tick()
            return dict(self.m["t"])

    def _heartbeat(self):
        while not self._stop.wait(self.hb_s):
            with self.lock:
                if self.cur:
                    self._tick()
                    self._write()

    def _write(self):
        self.m["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        atomic_write_json(os.path.join(self.dir, MANIFEST), self.m, indent=1)

    # ------------------------------------------------------------ 收尾
    @property
    def rollout_done(self):
        return bool(self.m and self.m.get("rollout_done"))

    def summary(self) -> dict:
        """写进 metrics 行的续跑信息。"""
        with self.lock:
            return {"n_interrupts": int(self.m.get("n_interrupts", 0)), "segments": list(self.m.get("segments", [])),
                    "chunks": len(self.m.get("chunks", [])), "t": self.timings()}

    def close(self):
        self._stop.set()
        if self._hb is not None:
            self._hb.join(timeout=5)
            self._hb = None

    def remove(self):
        self.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def read_progress(out) -> dict:
    """当前轮的进度（给状态文本用）：state.json 的 next_round / ckpt + partial/ 下清单的局数、阶段、累计秒数。"""
    r = {}
    try:
        with open(os.path.join(out, "state.json")) as f:
            st = json.load(f)
        r.update(next_round=st.get("next_round"), ckpt=st.get("ckpt"), final_eval_round=st.get("final_eval_round"))
    except (OSError, ValueError) as e:
        r["state_error"] = repr(e)[:200]
    root = os.path.join(out, PARTIAL)
    for d in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        try:
            with open(os.path.join(root, d, MANIFEST)) as f:
                m = json.load(f)
            r.setdefault("partial", {})[d] = {"n_done": m.get("n_done"), "chunks": len(m.get("chunks", [])), "phase": m.get("phase"),
                                              "rollout_done": m.get("rollout_done"), "n_interrupts": m.get("n_interrupts"),
                                              "t": m.get("t"), "updated": m.get("updated"), "n_jobs": m.get("n_jobs")}
        except (OSError, ValueError):
            pass
    return r


# ---------------------------------------------------------------- 比对 / 复核 / 冒烟（云上脚本用）

def _load_game(p):
    import gzip
    with gzip.open(p, "rt", encoding="utf-8") as f:
        g = json.load(f)
    for k in VOLATILE_GAME_KEYS:
        g.pop(k, None)
    return g


def _first_diff(x, y, path=""):
    if type(x) is not type(y):
        return f"{path}: 类型 {type(x).__name__} vs {type(y).__name__}"
    if isinstance(x, dict):
        for k in sorted(set(x) | set(y)):
            if k not in x or k not in y:
                return f"{path}.{k}: 一边没有"
            d = _first_diff(x[k], y[k], f"{path}.{k}")
            if d:
                return d
        return None
    if isinstance(x, list):
        if len(x) != len(y):
            return f"{path}: 长度 {len(x)} vs {len(y)}"
        for i, (a, b) in enumerate(zip(x, y)):
            d = _first_diff(a, b, f"{path}[{i}]")
            if d:
                return d
        return None
    return None if x == y else f"{path}: {str(x)[:60]!r} vs {str(y)[:60]!r}"


def ckpt_diff(da, db) -> dict:
    """两个检查点目录：policy.pt 的参数与 optim.pt 的状态逐项比（最大绝对差、是否逐位相同）。"""
    import torch

    from .ppo_pilot import load_ckpt

    ma, _, _, _ = load_ckpt(da)
    mb, _, _, _ = load_ckpt(db)
    sa, sb = ma.state_dict(), mb.state_dict()
    r = {"param_keys_equal": sorted(sa) == sorted(sb), "param_max_abs": 0.0, "param_bitwise": True}
    for k in sa:
        if k not in sb or sa[k].shape != sb[k].shape:
            r["param_keys_equal"] = False
            continue
        if sa[k].is_floating_point():
            d = float((sa[k].double() - sb[k].double()).abs().max()) if sa[k].numel() else 0.0
            r["param_max_abs"] = max(r["param_max_abs"], d)
        if not torch.equal(sa[k], sb[k]):
            r["param_bitwise"] = False
    oa, ob = os.path.join(da, "optim.pt"), os.path.join(db, "optim.pt")
    if os.path.exists(oa) and os.path.exists(ob):
        xa, xb = torch.load(oa, map_location="cpu"), torch.load(ob, map_location="cpu")
        mx, bw = 0.0, True
        for i, st in xa["state"].items():
            for kk, v in st.items():
                w = xb["state"].get(i, {}).get(kk)
                v, w = torch.as_tensor(v), torch.as_tensor(w) if w is not None else None
                if w is None or v.shape != w.shape:
                    bw = False
                    mx = float("inf")
                    continue
                if v.is_floating_point() and v.numel():
                    mx = max(mx, float((v.double() - w.double()).abs().max()))
                bw = bw and torch.equal(v, w)
        r.update(optim_max_abs=mx, optim_bitwise=bw)
    return r


def cmd_compare(a):
    import glob

    k = a.round
    tag = f"r{k:03d}"
    rep = {"round": k}
    ga = {os.path.basename(p): p for p in glob.glob(os.path.join(a.a_scratch, tag, "games", "*.json.gz"))}
    gb = {os.path.basename(p): p for p in glob.glob(os.path.join(a.b_scratch, tag, "games", "*.json.gz"))}
    rep["games_a"], rep["games_b"] = len(ga), len(gb)
    rep["games_only_a"], rep["games_only_b"] = sorted(set(ga) - set(gb))[:10], sorted(set(gb) - set(ga))[:10]
    same, diffs = 0, []
    for n in sorted(set(ga) & set(gb)):
        d = _first_diff(_load_game(ga[n]), _load_game(gb[n]))
        if d is None:
            same += 1
        else:
            diffs.append(f"{n}: {d}")
    rep["games_identical"], rep["games_diff"], rep["games_diff_examples"] = same, len(diffs), diffs[:5]

    def results(out):
        with open(os.path.join(out, "rounds", f"{tag}.json"), encoding="utf-8") as f:
            d = json.load(f)
        return [game_key(g) for g in d["train_games"] + d["eval_games"]], d["row"]
    ka, ra = results(a.a_out)
    kb, rb = results(a.b_out)
    rep["result_keys_equal"], rep["result_order_equal"] = sorted(ka) == sorted(kb), ka == kb
    rep["result_n"] = [len(ka), len(kb)]
    rep["result_dupes"] = [len(ka) - len(set(ka)), len(kb) - len(set(kb))]
    rep["spot_b"] = rb.get("spot")
    nk = f"r{k + 1:03d}"
    rep["ckpt"] = ckpt_diff(os.path.join(a.a_out, "ckpt", nk), os.path.join(a.b_out, "ckpt", nk))
    print(json.dumps(rep, ensure_ascii=False))


def cmd_recheck(a):
    """用 --keep-scratch 留下的第 K 轮整局数据，按那一轮记下的更新参数重做编码 + 更新，与存下的 ckpt/r{K+1} 比。"""
    import glob

    import torch

    from ..data.catalog import Catalog
    from ..models.macro_features import omni_slot_ids
    from .ppo_fast import auto_procs
    from .ppo_pilot import OMNI, encode_games, load_ckpt, load_optim, make_opt, potion_schedule, ppo_update, save_ckpt

    k = a.round
    tag = f"r{k:03d}"
    with open(os.path.join(a.out, "rounds", f"{tag}.json"), encoding="utf-8") as f:
        row = json.load(f)["row"]
    ua = (row.get("spot") or {}).get("update_args")
    if not ua:
        raise SystemExit(f"rounds/{tag}.json 里没有 spot.update_args（不是 --spot 跑的轮）")
    torch.set_num_threads(int(ua["threads"]))
    ns = argparse.Namespace(**ua)
    ckd = os.path.join(a.out, row["ckpt_used"])
    model, vocab, card_value, extra = load_ckpt(ckd)
    sc = os.path.join(a.scratch, tag)
    raw_cat = json.load(open(ua.get("catalog") or os.path.join(sc, CATALOG)))
    cat = Catalog(raw_cat)
    paths = sorted(glob.glob(os.path.join(sc, "games", f"{ua['train_seed_prefix']}-*.json.gz")))
    items, games, table = encode_games(paths, vocab, cat, raw_cat, card_value, int(extra.get("feat_ver", 1)),
                                       procs=auto_procs(int(ua.get("encode_procs", 1))))
    ctab = table.arrays(cat, vocab)
    omni_ids = omni_slot_ids(vocab, extra.get("omni", OMNI))
    if model.pcfg.potion_swap and extra.get("potion_round0") is None:
        extra["potion_round0"] = k                      # 与 ppo_pilot run 相同（第一次训药水取舍的轮）
    pmult, ns.potion_kl_now = potion_schedule(ns, extra, k)
    opt = make_opt(model, ns.lr, ns.wd, pmult)
    try:
        load_optim(opt, os.path.join(ckd, "optim.pt"), ns.lr, ns.wd, potion_mult=pmult)     # 与 ppo_pilot run 同一条加载路径
    except Exception:
        opt = make_opt(model, ns.lr, ns.wd, pmult)
    torch.manual_seed(round_torch_seed(ns.seed, k))
    st = ppo_update(model, opt, items, games, ctab, omni_ids, ns)
    dst = os.path.join(a.work, f"recheck-r{k + 1:03d}")
    shutil.rmtree(dst, ignore_errors=True)
    save_ckpt(dst, model, vocab, card_value, dict(extra, ppo_round=k + 1), opt)
    rep = {"round": k, "n_games": len(games), "n_steps": len(items), "minibatches": st.get("minibatches"),
           "minibatches_recorded": (row.get("update") or {}).get("minibatches"),
           "ckpt": ckpt_diff(os.path.join(a.out, "ckpt", f"r{k + 1:03d}"), dst)}
    print(json.dumps(rep, ensure_ascii=False))


def cmd_smoke(a):
    """经存档保护（rollout.run_round 里的 guard.Guard）起外壳打几局评测局。退出码 0 = 存档比对无差异且没有崩溃局。"""
    from .rollout import run_round

    seeds = [f"{a.seed_prefix}-{i:03d}" for i in range(1, a.games + 1)]
    t0 = time.time()
    allr, gd = run_round([(s, 0.0, False) for s in seeds], os.path.join(a.ckpt, "policy"), a.scratch, a.procs, a.catalog,
                         mode=a.mode, recycle=0, dispatch="dynamic", peek=a.peek)
    rep = {"games": len(allr), "crash": sum(1 for g in allr if g.get("crash")), "guard_ok": gd["guard_ok"],
           "floors": [g.get("max_floor") for g in allr], "wall_s": round(time.time() - t0, 1),
           "crash_examples": [g["crash"][:200] for g in allr if g.get("crash")][:2]}
    print(json.dumps(rep, ensure_ascii=False))
    if not gd["guard_ok"]:
        print("存档比对有差异：" + "\n".join(gd["guard"]), file=sys.stderr)
        raise SystemExit(3)
    if rep["crash"]:
        raise SystemExit(2)


def cmd_progress(a):
    print(json.dumps(read_progress(a.out), ensure_ascii=False))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("compare")
    for x in ("a-out", "a-scratch", "b-out", "b-scratch"):
        c.add_argument("--" + x, required=True)
    c.add_argument("--round", type=int, required=True)
    r = sp.add_parser("recheck")
    r.add_argument("--out", required=True)
    r.add_argument("--scratch", required=True)
    r.add_argument("--work", required=True, help="重做出的检查点放这里")
    r.add_argument("--round", type=int, required=True)
    s = sp.add_parser("smoke")
    s.add_argument("--ckpt", required=True)
    s.add_argument("--scratch", required=True)
    s.add_argument("--games", type=int, default=2)
    s.add_argument("--procs", type=int, default=2)
    s.add_argument("--seed-prefix", default="DRX-DEFECT-Q")
    s.add_argument("--mode", default="Dread")
    s.add_argument("--catalog", default=None)
    s.add_argument("--peek", action="store_true")
    p = sp.add_parser("progress")
    p.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    {"compare": cmd_compare, "recheck": cmd_recheck, "smoke": cmd_smoke, "progress": cmd_progress}[a.cmd](a)


if __name__ == "__main__":
    main()
