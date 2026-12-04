"""轮内断点续跑（ppo_pilot run --spot，rl/spot.py）——不需要宿主：假的 run_round 代替外壳采样（每局结果只由任务决定，
训练局写一个合成的整局文件），小模型 v3 检查点，真的编码与 PPO 更新。

基准 = 不中断一口气跑完（2 轮训练 + 最终评测）。各种中断都在「新机器」上续：只把 --out 目录拷到新位置、scratch 换成空目录，
再 --resume。核对：metrics 每一行（去掉计时与续跑信息）、rounds/*.json 的逐局结果与顺序、state.json、最终检查点
（参数与优化器状态逐位相同）都与基准一致；已落盘的局续跑时不重打；被打断次数与各段还原 / 新打局数记得对。
覆盖：采样到第 k 局后被杀（含评测局混在一起的一轮）、落盘写到一半被杀、更新中途被杀、写检查点中途被杀、写完检查点 /
rounds / metrics / state 之间各处被杀（metrics 不重复）、同一轮先后被杀两次、最终评测中途被杀；
另有：--eval-every、清单指纹对不上 / 块校验不符时报错、没列进清单的块被丢弃、不带 --spot 时不写 partial/。
python -m unittest tests.test_spot_resume
"""
import gzip
import json
import os
import shutil
import tempfile
import unittest
import warnings
from unittest import mock

try:
    import numpy as np
    import torch

    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False

OMNI_V3 = "boss_dom_elite_omni"


class Killed(BaseException):
    """模拟进程被杀（BaseException：不会被 rollout / ppo_pilot 里的 except Exception 兜住）。"""


class FakeRollout:
    """代替 rollout.run_round：每局的结果与整局步只由（种子, 采样编号）决定。kill_after = 这一次调用里回调多少局后「被杀」。"""

    def __init__(self, pool):
        self.pool = pool
        self.kill_after = None    # (第几次调用（从 0 数）, 回调几局后被杀)
        self.calls = 0
        self.played = []          # 每次调用打了哪些局键

    def summary(self, job):
        seed, tau = job[0], float(job[1])
        sample = job[3] if len(job) > 3 else 0
        h = sum(ord(c) * (i + 1) for i, c in enumerate(seed)) + 31 * sample
        if seed.endswith("00005"):
            return {"seed": seed, "sample": sample, "tau": tau, "crash": "ShellDied('假的崩溃')"}
        return {"seed": seed, "sample": sample, "tau": tau, "won": h % 7 == 0, "floor": 5 + h % 40, "act": 1 + h % 3,
                "max_floor": 5 + h % 40, "max_act": 1 + h % 3, "death": None, "steps": 50, "combats": 9,
                "policy_steps": len(self.pool[h % len(self.pool)]) if tau == 1.0 else 30, "mismatch_combats": h % 2,
                "solver_error_combats": 0, "divergent_combats": 0, "over_budget_combats": 0, "labels": [], "error": None,
                "aborted": None, "wall_s": 1.5}, h

    def __call__(self, jobs, prefix, scratch, procs, cat_path, mode="Dread", recycle=25, train_presets=None, dispatch="static",
                 peek=False, guard_opts=None, on_done=None):
        from laplace.rl import spot
        from laplace.rl.rollout import queue_order, static_order

        assert os.path.exists(prefix + ".npz"), prefix
        os.makedirs(os.path.join(scratch, "games"), exist_ok=True)
        if not cat_path and not os.path.exists(os.path.join(scratch, "catalog.json")):
            with open(os.path.join(scratch, "catalog.json"), "w") as f:
                json.dump(self.raw, f)
        played = []
        self.played.append(played)
        res = {}
        call, self.calls = self.calls, self.calls + 1
        for n, j in enumerate(queue_order(jobs)):
            if self.kill_after is not None and self.kill_after[0] == call and n >= self.kill_after[1]:
                self.kill_after = None
                raise Killed(f"采样第 {n} 局时被杀")
            job = jobs[j]
            g = self.summary(job)
            if isinstance(g, tuple):
                g, h = g
                if job[2]:
                    p = os.path.join(scratch, "games", f"{job[0]}-s{job[3] if len(job) > 3 else 0}.json.gz")
                    with gzip.open(p, "wt", encoding="utf-8") as f:
                        json.dump({**g, "steps_rec": self.pool[h % len(self.pool)]}, f)
            played.append(spot.job_key(job))
            res[j] = g
            if on_done is not None:
                on_done(j, g)
        return [res[j] for j in static_order(len(jobs), procs)], {"guard_ok": True, "guard": ["假的存档比对：无差异"]}


def kill_at(name, nth=1):
    cnt = {"n": 0}

    def hook(p):
        if p == name:
            cnt["n"] += 1
            if cnt["n"] == nth:
                raise Killed(f"在 {name} 被杀")
    return hook


def _load_with_dropout(d):
    """学习端读检查点后把 dropout 打开（小模型配置里是 0；正式检查点是 0.12）：考验每轮更新前设 torch 种子。"""
    m, vocab, cv, extra = _REAL_LOAD(d)
    for blk in m.enc.blocks:
        blk.drop.p = 0.1
    return m, vocab, cv, extra


def _REAL_LOAD(d):
    from laplace.data.vocab import Vocab
    from laplace.models.macro_policy import load_policy
    model, extra = load_policy(os.path.join(d, "policy.pt"))
    return model, Vocab.load(os.path.join(d, "policy_vocab.json")), json.load(open(os.path.join(d, "card_value.json"))), extra


VOLATILE_ROW = ("time", "t_rollout_s", "t_encode_s", "t_update_s", "spot", "n_interrupts")


def _row_core(r):
    r = {k: v for k, v in r.items() if k not in VOLATILE_ROW}
    if r.get("update"):
        r["update"] = {k: v for k, v in r["update"].items() if k != "timing"}
    return r


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class SpotResumeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_policy import extend_dominion
        from laplace.rl.ppo_pilot import DOMINIONS, load_ckpt, save_ckpt, upgrade_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_macro_policy import _Env, _legal, _obs
        from tests.test_policy_inputs2 import _event_legal, _event_obs, _map_legal, _map_obs
        from tests.test_policy_inputs3 import _with_act
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        env = _Env(False)
        extend_dominion(env.model, env.vocab, DOMINIONS)
        env.model.add_value_head()
        cls.td = tempfile.mkdtemp()
        v1, v3 = os.path.join(cls.td, "v1"), os.path.join(cls.td, "v3")
        save_ckpt(v1, env.model, env.vocab, {}, {"omni": "boss_dom"})
        upgrade_ckpt(v1, v3, OMNI_V3)
        m, vocab, cv, extra = load_ckpt(v3)
        torch.manual_seed(5)
        with torch.no_grad():
            for p in m.parameters():
                p.add_(0.05 * torch.randn_like(p))
        cls.init = os.path.join(cls.td, "init")
        save_ckpt(cls.init, m, vocab, cv, extra)
        rng = np.random.default_rng(0)
        pool = []
        for gi in range(5):
            act = 1 + gi % 3
            steps = []
            for k in range(2 + gi % 3):
                base = make_obs(floor=4 + k, n_extra=int(rng.integers(0, 12)))
                o_card = _obs()
                o_card["player"]["deck"] = base["player"]["deck"]
                f = lambda o: _with_act(_dread_obs(o), act, gi % 2 == 0)
                obs, screen, legal = [(f(o_card), "card_reward", _legal(1 + k % 3)), (f(_event_obs(base)), "event", _event_legal()),
                                      (f(_map_obs(base)), "map", _map_legal())][(gi + k) % 3]
                (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
                steps.append({"obs": obs, "fields": fields, "tel": [0.1 * k] * 8, "chosen": int(rng.integers(0, len(fields))),
                              "logp": float(-rng.random()), "prog": [4 + k, act], "screen": screen})
            pool.append(steps)
        cls.pool = pool
        cls.raw = env.raw
        cls.base = cls("test_base")._run_case("base", [])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    # ------------------------------------------------------------ 跑法
    def _argv(self, out, scratch, extra=()):
        return ["run", "--init", self.init, "--out", out, "--scratch", scratch, "--rounds", "2", "--games-per-round", "8",
                "--eval-games", "3", "--procs", "3", "--threads", "1", "--encode-procs", "1", "--epochs", "2", "--minibatch", "8",
                "--target-kl", "0", "--lr", "1e-3", "--dispatch", "dynamic", "--resume", "--spot", "--chunk-games", "2",
                "--chunk-s", "0", "--spot-heartbeat-s", "0.05", "--eval-every", "2", *extra]

    def _run_case(self, name, kills, extra=()):
        """kills：依次的中断，每项 ("roll", 第几局后[, 这一段第几次采样（从 0 数）]) 或 ("hook", 位置名[, 第几次]) 或 ("save", None)（save_ckpt 写到一半）。
        每次中断后换一台「新机器」：只拷 --out，scratch 换空目录。返回 (最后的 out 目录, 每段打过的局键)。"""
        from laplace.rl import ppo_pilot, rollout, spot

        fake = FakeRollout(self.pool)
        fake.raw = self.raw
        root = os.path.join(self.td, name)
        shutil.rmtree(root, ignore_errors=True)
        out, scratch = os.path.join(root, "m0", "out"), os.path.join(root, "m0", "scratch")
        real_save = ppo_pilot.save_ckpt
        with mock.patch.object(rollout, "run_round", fake), mock.patch.object(ppo_pilot, "log", lambda *a: None), \
                mock.patch.object(ppo_pilot, "load_ckpt", _load_with_dropout):
            for i, kill in enumerate(list(kills) + [None]):
                spot.KILL_HOOK = None
                fake.kill_after = None
                fake.calls = 0
                patches = []
                if kill and kill[0] == "roll":
                    fake.kill_after = (kill[2] if len(kill) > 2 else 0, kill[1])
                elif kill and kill[0] == "hook":
                    spot.KILL_HOOK = kill_at(kill[1], kill[2] if len(kill) > 2 else 1)
                elif kill and kill[0] == "save":
                    def half_save(d, model, vocab, card_value, extra_, opt=None):
                        os.makedirs(d, exist_ok=True)
                        vocab.save(os.path.join(d, "policy_vocab.json"))
                        with open(os.path.join(d, "policy.pt"), "wb") as f:
                            f.write(b"\x80\x02half")
                        raise Killed("save_ckpt 写到一半被杀")
                    patches.append(mock.patch.object(ppo_pilot, "save_ckpt", half_save))
                for p in patches:
                    p.start()
                try:
                    ppo_pilot.main(self._argv(out, scratch, extra))
                    self.assertIsNone(kill, f"{name}: 第 {i} 段应当被杀却跑完了")
                except Killed:
                    self.assertIsNotNone(kill)
                finally:
                    for p in patches:
                        p.stop()
                    spot.KILL_HOOK = None
                    self.assertIs(ppo_pilot.save_ckpt, real_save)
                if kill is None:
                    break
                nxt = os.path.join(root, f"m{i + 1}")
                shutil.copytree(out, os.path.join(nxt, "out"))
                out, scratch = os.path.join(nxt, "out"), os.path.join(nxt, "scratch")
        return out, fake.played

    def _same_as_base(self, out):
        from laplace.rl import spot

        bout = self.base[0]
        rows = [json.loads(x) for x in open(os.path.join(out, "metrics.jsonl"))]
        brows = [json.loads(x) for x in open(os.path.join(bout, "metrics.jsonl"))]
        self.assertEqual([(r["round"], bool(r.get("final_eval"))) for r in rows],
                         [(r["round"], bool(r.get("final_eval"))) for r in brows])           # 没有重复的行
        for r, b in zip(rows, brows):
            self.assertEqual(_row_core(r), _row_core(b))
        for fn in sorted(os.listdir(os.path.join(bout, "rounds"))):
            x = json.load(open(os.path.join(out, "rounds", fn)))
            y = json.load(open(os.path.join(bout, "rounds", fn)))
            for k in ("train_games", "eval_games"):
                self.assertEqual(x.get(k), y.get(k), (fn, k))
        s, sb = json.load(open(os.path.join(out, "state.json"))), json.load(open(os.path.join(bout, "state.json")))
        for k in ("next_round", "ckpt", "final_eval_round"):
            self.assertEqual(s.get(k), sb.get(k), k)
        for ck in ("r001", "r002"):
            d = spot.ckpt_diff(os.path.join(out, "ckpt", ck), os.path.join(bout, "ckpt", ck))
            self.assertTrue(d["param_keys_equal"] and d["param_bitwise"] and d["optim_bitwise"], (ck, d))
        self.assertFalse(os.path.exists(os.path.join(out, "partial")) and os.listdir(os.path.join(out, "partial")))
        return rows

    # ------------------------------------------------------------ 基准本身
    def test_base(self):
        out, played = self.base
        rows = [json.loads(x) for x in open(os.path.join(out, "metrics.jsonl"))]
        self.assertEqual([(r["round"], bool(r.get("final_eval"))) for r in rows], [(0, False), (1, False), (2, True)])
        self.assertEqual(rows[0]["eval"]["n"], 3)
        self.assertTrue(rows[1]["eval"].get("skipped"))          # --eval-every 2：第 1 轮不打评测
        self.assertEqual(rows[1]["eval"]["n"], 0)
        self.assertEqual(rows[2]["eval"]["n"], 3)                # 最终评测照旧
        self.assertEqual([len(p) for p in played], [11, 8, 3])
        self.assertEqual(rows[0]["train"]["crash"], 1)
        for r in rows:
            self.assertEqual(r["n_interrupts"], 0)
        self.assertEqual(rows[0]["spot"]["update_args"]["lam"], 0.95)
        # 两轮都确实更新了（参数动了）
        from laplace.rl import spot
        self.assertFalse(spot.ckpt_diff(os.path.join(out, "ckpt", "r001"), os.path.join(out, "ckpt", "r002"))["param_bitwise"])

    # ------------------------------------------------------------ 采样中被杀
    def test_kill_in_rollout_round1(self):
        out, played = self._run_case("roll1", [("roll", 5, 1)])   # 第 1 轮：打完 5 局被杀（落了 2 块 = 4 局，第 5 局没落盘）
        rows = self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [11, 5, 4, 3])
        self.assertFalse(set(played[1][:4]) & set(played[2]))   # 已落盘的 4 局没重打
        self.assertIn(played[1][4], played[2])                   # 没落盘的第 5 局重打了
        self.assertEqual(rows[1]["n_interrupts"], 1)
        self.assertEqual([(s["restored"], s["played"]) for s in rows[1]["spot"]["segments"]], [(0, 4), (4, 4)])
        self.assertEqual(rows[0]["n_interrupts"], 0)

    def test_kill_in_rollout_round0_with_eval(self):
        out, played = self._run_case("roll0", [("roll", 3)])      # 第 0 轮（评测局先发，与训练局混在一批）
        self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [3, 9, 8, 3])
        self.assertFalse(set(played[0][:2]) & set(played[1]))

    def test_kill_mid_flush(self):
        out, played = self._run_case("flush", [("hook", "chunk_tmp_written", 2)])    # 第 2 块写了临时文件、还没改名
        self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [4, 9, 8, 3])  # 只有第 1 块（2 局）算数

    def test_kill_after_chunk_rename_before_manifest(self):
        out, played = self._run_case("rename", [("hook", "chunk_renamed", 2)])       # 块改了名但清单没写：当作没写完
        self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [4, 9, 8, 3])

    def test_copy_to_other_path_twice(self):
        out, played = self._run_case("roll2x", [("roll", 4, 1), ("roll", 1)])         # 同一轮在两台机器上先后被杀
        rows = self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [11, 4, 1, 4, 3])
        self.assertEqual(rows[1]["n_interrupts"], 2)

    # ------------------------------------------------------------ 学习端被杀
    def test_kill_in_update(self):
        out, played = self._run_case("upd", [("hook", "update_done", 2)])             # 第 1 轮更新算完、还没存
        rows = self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [11, 8, 3])    # 采样一局都没重打
        self.assertEqual(rows[1]["n_interrupts"], 1)
        self.assertEqual(rows[1]["spot"]["segments"][-1]["phase_at_start"], "update")

    def test_kill_at_update_begin_round0(self):
        out, played = self._run_case("upd0", [("hook", "update_begin", 1)])
        self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [11, 8, 3])

    def test_kill_mid_ckpt_write(self):
        out, played = self._run_case("save", [("save", None)])    # save_ckpt 写到一半（第 0 轮）
        self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [11, 8, 3])

    def test_kill_between_ckpt_and_state(self):
        for i, pt in enumerate(("ckpt_tmp_written", "ckpt_saved", "rounds_written", "metrics_written", "state_written")):
            with self.subTest(pt):
                out, played = self._run_case(f"post{i}", [("hook", pt, 2)])         # 第 1 轮
                self._same_as_base(out)                                               # 含 metrics 不重复
                self.assertEqual([len(p) for p in played], [11, 8, 3])

    def test_two_kills_same_round(self):
        out, played = self._run_case("twice", [("roll", 3), ("hook", "update_done")])  # 第 0 轮：先在采样中、再在更新中
        rows = self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [3, 9, 8, 3])
        self.assertEqual(rows[0]["n_interrupts"], 2)
        self.assertEqual([(s["restored"], s["played"]) for s in rows[0]["spot"]["segments"]], [(0, 2), (2, 9), (11, 0)])

    def test_kill_in_final_eval(self):
        out, played = self._run_case("final", [("roll", 2, 2)])   # 最终评测打 2 局后被杀（落了 1 块）
        rows = self._same_as_base(out)
        self.assertEqual([len(p) for p in played], [11, 8, 2, 1])
        self.assertEqual(rows[2]["n_interrupts"], 1)

    # ------------------------------------------------------------ 不带 --spot
    def test_no_spot_writes_no_partial(self):
        """不带 --spot（也不带 --eval-every）：不写 partial/，metrics 行里没有续跑字段，state.json 的 args 里没有新开关。"""
        from laplace.rl import ppo_pilot, rollout

        fake = FakeRollout(self.pool)
        fake.raw = self.raw
        td = os.path.join(self.td, "nospot")
        argv = self._argv(os.path.join(td, "out"), os.path.join(td, "sc"))
        argv.remove("--spot")
        for opt in ("--chunk-games", "--chunk-s", "--spot-heartbeat-s", "--eval-every"):
            i = argv.index(opt)
            del argv[i:i + 2]
        with mock.patch.object(rollout, "run_round", fake), mock.patch.object(ppo_pilot, "log", lambda *a: None), \
                mock.patch.object(ppo_pilot, "load_ckpt", _load_with_dropout):
            ppo_pilot.main(argv)
        out = os.path.join(td, "out")
        self.assertFalse(os.path.exists(os.path.join(out, "partial")))
        rows = [json.loads(x) for x in open(os.path.join(out, "metrics.jsonl"))]
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertNotIn("spot", r)
            self.assertNotIn("n_interrupts", r)
        self.assertEqual(rows[1]["eval"]["n"], 3)
        self.assertEqual([len(p) for p in fake.played], [11, 11, 3])
        st = json.load(open(os.path.join(out, "state.json")))
        for k in ppo_pilot.NEW_RUN_DEFAULTS:
            self.assertNotIn(k, st["args"])
        # 采样一样、只差 dropout 掩码：样本集合与基准相同
        for fn in ("r000.json",):
            self.assertEqual(json.load(open(os.path.join(out, "rounds", fn)))["train_games"],
                             json.load(open(os.path.join(self.base[0], "rounds", fn)))["train_games"])


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class RoundProgressTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)

    def _rp(self, fp="fp1", scratch="s"):
        from laplace.rl import spot
        return spot.RoundProgress(os.path.join(self.td, "out"), "r005", os.path.join(self.td, scratch), fp, chunk_s=0, chunk_games=2,
                                  hb_s=0.05)

    def _game(self, rp, seed):
        p = os.path.join(rp.scratch, "games", f"{seed}-s0.json.gz")
        with gzip.open(p, "wt") as f:
            json.dump({"seed": seed}, f)

    def test_roundtrip_and_errors(self):
        from laplace.rl import spot
        rp = self._rp()
        self.assertEqual(rp.open(), {})
        for i in range(5):
            self._game(rp, f"T-{i}")
            rp.add(f"T-{i}|0|1", {"seed": f"T-{i}", "tau": 1.0, "i": i})
        rp.close()                                                  # 第 5 局没落盘
        m = json.load(open(os.path.join(rp.dir, spot.MANIFEST)))
        self.assertEqual((m["n_done"], len(m["chunks"])), (4, 2))
        # 没列进清单的块：打开时删掉
        open(os.path.join(rp.dir, "chunk-00009.tar"), "wb").write(b"junk")
        rp2 = self._rp(scratch="s2")
        done = rp2.open()
        rp2.close()
        self.assertEqual(sorted(done), [f"T-{i}|0|1" for i in range(4)])
        self.assertFalse(os.path.exists(os.path.join(rp.dir, "chunk-00009.tar")))
        self.assertEqual(sorted(os.listdir(os.path.join(self.td, "s2", "games"))), [f"T-{i}-s0.json.gz" for i in range(4)])
        self.assertEqual(json.load(open(os.path.join(rp.dir, spot.MANIFEST)))["n_interrupts"], 1)
        # 指纹对不上
        with self.assertRaises(spot.SpotError):
            self._rp(fp="other", scratch="s3").open()
        # 块被改坏
        p = os.path.join(rp.dir, "chunk-00001.tar")
        b = bytearray(open(p, "rb").read())
        b[-1] ^= 1
        open(p, "wb").write(bytes(b))
        with self.assertRaises(spot.SpotError):
            self._rp(scratch="s4").open()

    def test_metrics_replace(self):
        from laplace.rl import spot
        p = os.path.join(self.td, "metrics.jsonl")
        with open(p, "w") as f:
            f.write(json.dumps({"round": 0}) + "\n" + json.dumps({"round": 1, "x": 1}) + "\n")
        spot.atomic_append_jsonl(p, {"round": 1, "x": 2}, lambda r: r.get("round") == 1)
        self.assertEqual([json.loads(x) for x in open(p)], [{"round": 0}, {"round": 1, "x": 2}])


class DispatchOnDoneTest(unittest.TestCase):
    def test_on_done_once_per_job(self):
        """rollout.dispatch_dynamic 的 on_done：每个任务恰好回调一次（含进程整个死掉记的 crash），下标与返回结果一致。"""
        from laplace.rl import rollout as ro
        from tests.test_rollout_dispatch import FakeExec

        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        jobs = [(f"s{j:02d}", 1.0 if j % 3 else 0.0, True, 0, 0.01) for j in range(13)]
        jobs[7] = jobs[7] + ("die",)
        got = []
        res = ro.dispatch_dynamic(jobs, 3, {"log": td}, FakeExec, poll_s=0.3, on_done=lambda j, g: got.append((j, g)))
        self.assertEqual(sorted(j for j, _ in got), list(range(13)))
        by = dict(got)
        self.assertIn("worker_died", by[7]["crash"])
        self.assertEqual([by[j]["seed"] for j in ro.static_order(13, 3)], [r["seed"] for r in res])


if __name__ == "__main__":
    unittest.main()
