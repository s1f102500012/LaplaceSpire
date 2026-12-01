"""自检共用：走一步（局外用简单策略，战斗用 solve_combat）、取指纹。"""
import copy
import hashlib

from ..host_client.client import ShellError


def fp(sh):
    return hashlib.sha256(sh.call("fingerprint")["fingerprint"].encode()).hexdigest()[:16]


def advance(sh, resp, pol, key=None):
    """走一步，返回 (新响应, 用的动作键)。key 给了就照它走。"""
    if resp["screen"] == "combat":
        r = sh.call("solve_combat", preset="auto")
        return r, "combat:solve"
    k = key or pol.act(resp)
    return sh.call("step", action=k), k


def done(resp):
    return resp["screen"] in ("game_over", "aborted") or bool(resp.get("aborted"))


def walk(sh, resp, pol, n, keys=None):
    """走 n 步（或照 keys 走），每步后记 (界面, 动作, 指纹)。"""
    traj = []
    i = 0
    while i < n and not done(resp):
        k = keys[i][1] if keys else None
        resp, used = advance(sh, resp, pol, k)
        traj.append((resp["screen"], used, fp(sh)))
        i += 1
    return resp, traj


def clone(pol):
    return copy.deepcopy(pol)
