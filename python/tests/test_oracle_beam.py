"""束搜索接估值头（--oracle）：遥测在线累计与离线抽取一致、NumPy 与 PyTorch 前向一致、缺省关时不加载任何东西、排序分混合。

python -m unittest tests.test_oracle_beam（没有 numpy 的环境里除缺省检查外全部跳过；没有 torch 时跳过前向对拍）。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings

try:
    import numpy as np

    HAVE_NP = True
except ImportError:
    HAVE_NP = False
try:
    import torch  # noqa: F401

    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False

DATA = os.path.join(os.path.dirname(__file__), "data")
CATALOG = os.path.join(DATA, "oracle_catalog_subset.json")
PY_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DefaultOffTest(unittest.TestCase):
    def test_knobs_empty_and_no_numpy_import(self):
        from laplace.search.beam import BeamConfig

        self.assertEqual(BeamConfig().knobs(), {})
        code = ("import sys; import laplace.search.cli, laplace.search.beam, laplace.search.expand, laplace.search.oracle; "
                "print(int('numpy' in sys.modules), int('torch' in sys.modules))")
        out = subprocess.run([sys.executable, "-c", code], cwd=PY_DIR, capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out, ["0", "0"])  # 缺省路径（含 oracle 模块本身）不 import numpy / torch

    def test_np_module_has_no_torch(self):
        if not HAVE_NP:
            self.skipTest("需要 numpy")
        code = "import sys; import laplace.models.macro_oracle_np; print(int('torch' in sys.modules))"
        out = subprocess.run([sys.executable, "-c", code], cwd=PY_DIR, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "0")


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class TelemetryOnlineOfflineTest(unittest.TestCase):
    def test_beam_trajectory_step_by_step(self):
        from laplace.data.macro_dataset import read_combats, telemetry
        from laplace.search.oracle import extend_tel
        from laplace.search.oracle_tel import combat_record, telemetry_list

        with open(os.path.join(DATA, "beam_tel_sample.json")) as f:
            d = json.load(f)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "x.combat.jsonl")
            with open(p, "w") as f:
                for c in d["combats"]:
                    f.write(json.dumps(c) + "\n")
            offline_records = read_combats(p)
        # 在线：束节点停在地图界面；两次地图界面之间（一个房间）的战斗就是这个节点 expand 产出的 combats
        node_tel, prev, checked = [], -1, 0
        for s in d["steps"]:
            if s["screen"] != "map":
                continue
            room = [{"tel": combat_record(c)} for c in d["combats"] if prev <= c["macro_step"] < s["step"]]
            node_tel = extend_tel(node_tel, room)
            prev = s["step"]
            online = np.array(telemetry_list(node_tel, s["act"]), np.float32)
            offline = telemetry(offline_records, s["step"], s["act"])
            self.assertTrue(np.array_equal(online, offline), (s, online, offline))
            checked += 1
        self.assertGreater(checked, 40)
        self.assertGreater(float(online[7]), 1.0)  # 走到第三幕时已打 20+ 场


def _toy_export(td, cat):
    """随机初始化一个小模型（残差头不置 0），存成训练目录的样子，再导出。返回 (导出前缀, 模型)。"""
    from laplace.models.export_macro_oracle import export_ckpt
    from laplace.models.macro_features import build_macro_vocab
    from laplace.models.macro_oracle import MacroConfig, MacroOracleNet, save_member

    torch.manual_seed(3)
    vocab = build_macro_vocab(cat, sources=["Balanced"])
    cfg = MacroConfig.from_vocab(vocab, d_model=32, n_layers=2, n_heads=4, d_ff=64, dropout=0.0, residual=False)
    m = MacroOracleNet(cfg).eval()
    with torch.no_grad():
        for p in m.parameters():
            p.add_(0.05 * torch.randn_like(p))
    vocab.save(os.path.join(td, "macro_vocab.json"))
    save_member(os.path.join(td, "member_fold0_boss.pt"), m, 1.3, {"omni": "boss", "use_source": True})
    out = os.path.join(td, "exp")
    export_ckpt(os.path.join(td, "member_fold0_boss.pt"), out)
    return out, m


def _obs(i):
    from tests.test_macro_oracle import make_obs

    return make_obs(floor=3 + i, hp=30 + 5 * i, n_extra=i % 4, screen="map")


@unittest.skipUnless(HAVE_NP and HAVE_TORCH, "需要 numpy + torch")
class NumpyTorchParityTest(unittest.TestCase):
    def test_parity_lin_and_full(self):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_oracle_np import NpMacroOracle
        from laplace.search.scoring import Cat, node_scores

        warnings.simplefilter("ignore")
        with open(CATALOG) as f:
            raw = json.load(f)
        with tempfile.TemporaryDirectory() as td:
            out, tm = _toy_export(td, Catalog(raw))
            for mode in ("lin", "full"):
                m = NpMacroOracle(out, raw, mode)
                items = [m.encode(_obs(i), node_scores(_obs(i), Cat(raw)), [0.1 * i, 1, 0.2, 1, 0.1, 0.2, 0.3, 0.4]) for i in range(6)]
                b = m.batch(items)
                o = m.forward(b)
                tb = {k: torch.from_numpy(np.ascontiguousarray(v)) for k, v in b.items()}
                with torch.no_grad():
                    to = tm(tb) if mode == "full" else tm.linear_only(tb)
                err = max(float(np.abs(o[k] - to[k].numpy()).max()) for k in o)
                self.assertLess(err, 1e-5, mode)
                if mode == "full":
                    resid = float((to["v_win_logit"] - tm.linear_only(tb)["v_win_logit"]).abs().max())
                    self.assertGreater(resid, 1e-3)  # 残差确实参与了比较


class _N:
    def __init__(self, obs, total, surv):
        self.obs, self.tel = obs, []
        self.scores = {"total": total, "surv": surv, "scale": 0.0, "tempo": 0.0}


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class RescoreTest(unittest.TestCase):
    def test_blend_and_surv_untouched(self):
        from laplace.models.export_macro_oracle import _write
        from laplace.models.macro_features import F_LIN, F_TEL, LIN_NAMES, build_macro_vocab
        from laplace.data.catalog import Catalog
        from laplace.search.oracle import BeamOracle

        with open(CATALOG) as f:
            raw = json.load(f)
        vocab = build_macro_vocab(Catalog(raw))
        W = {"lin.weight": np.zeros((7, F_LIN)), "lin.bias": np.zeros(7), "lin_tel.weight": np.zeros((7, F_TEL)),
             "lin_char.weight": np.zeros((vocab.size("character"), 7)), "lin_src.weight": np.zeros((vocab.size("source"), 7))}
        W["lin.weight"][0, LIN_NAMES.index("hp_frac")] = 4.0
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "e"), W, {"format": 1, "modes": ["lin"], "cfg": {}, "vocab": vocab.to_json(), "omni": "none",
                                              "use_source": True, "use_tel": True, "source": "beam", "t_lin": 1.0})
            for w in (1.0, 0.5):
                bo = BeamOracle(os.path.join(td, "e.npz"), "lin", w, raw)
                nodes = [_N(_obs(i), total=10.0 * i, surv=5.0 - i) for i in range(3)]
                bo.rescore(nodes)
                for i, n in enumerate(nodes):
                    hp = n.obs["player"]["hp"] / n.obs["player"]["maxHp"]
                    p = 1 / (1 + np.exp(-4.0 * hp))
                    self.assertAlmostEqual(n.scores["oracle_p"], p, places=5)
                    self.assertAlmostEqual(n.scores["total"], (1 - w) * (i / 2) + w * p, places=5)
                    self.assertEqual(n.scores["surv"], 5.0 - i)
                    self.assertEqual(n.scores["v0_total"], 10.0 * i)
                self.assertEqual(bo.stats()["states"], 3)


if __name__ == "__main__":
    unittest.main()
