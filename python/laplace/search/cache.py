"""同战缓存（规格第 3.3 节）：键 → 已解出的路线（外壳 return_route 的 route；同一个观测键下可能有多个开战根，段合并）与每个根首次解出时的战斗编号。

确定性：工作线程只读层初的快照；各任务新解出的路线在层末由主线程按任务编号依次写回（同一个键先写者胜）。
命中与否最终由外壳按根指纹裁决（cached_route 对不上就拒绝并照常求解），所以键只是「找候选路线」用的。
只保留最近 keep_layers 层写入的条目（跨层几乎不会再遇到同一场战斗），控制内存。
"""


class CombatCache:
    def __init__(self, keep_layers=2):
        self.d = {}
        self.layer_of = {}
        self.keep_layers = keep_layers

    def snapshot(self):
        """给工作线程的只读副本。"""
        return dict(self.d)

    def merge(self, results, depth):
        """results：按任务编号排好的任务结果（每个有 new_cache: {键: 条目}）。返回写入条数。"""
        n = 0
        for res in results:
            nc = res.get("new_cache") or {}
            for k in sorted(nc):
                if k not in self.d:
                    self.d[k] = nc[k]
                    n += 1
                elif "cids" in nc[k] and "cids" in self.d[k]:
                    # 同键多根：按任务编号依次并入新的根（同根先写者胜）
                    old, new = self.d[k], nc[k]
                    have = {sg.get("rootSha") for sg in old["route"]["segments"]}
                    segs = list(old["route"]["segments"]) + [sg for sg in new["route"]["segments"] if sg.get("rootSha") not in have]
                    cids = dict(old["cids"])
                    for r, c in new["cids"].items():
                        cids.setdefault(r, c)
                    self.d[k] = {"route": {"policySha": old["route"].get("policySha"), "segments": segs}, "cids": cids}
                self.layer_of[k] = depth
        old = [k for k, l in self.layer_of.items() if l < depth - self.keep_layers + 1]
        for k in sorted(old):
            del self.d[k]
            del self.layer_of[k]
        return n

    def __len__(self):
        return len(self.d)
