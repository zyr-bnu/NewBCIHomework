"""自适应阈值：把「进/出」两道门槛钉在玩家自己的分布上。

为什么要这个
------------
归一化把静息锚点钉到 40 分、专注锚点到 75 分，但 `thresholds` 里的
60 / 50 是常数。基线一换人、换天、电极阻抗一变，`a` 的实际游走区间
整体平移，同一个门槛就会出现两种相反的毛病：

- 门槛偏**高**：`a` 常年在 θ进 之下，点「开始掷骰」等 8 秒自动收摊
  （看起来像「投不出去」）；
- 门槛偏**低**：`a` 常年跌不破 θ出，每次检定都靠 `t_max` 封顶
  （看起来像「投得出去，但永远 12 秒，且每次都是 5 点」）。

两种都是「门槛与分布错位」，不是玩家不配合。实测那一局就是后者：
检定期间 `a` 落在 66–75，θ出 只有 50，差 16 分，八次全封顶。

判据
----
窗口里同时收「闲着」和「检定中」的样本——只收闲着的不行，坐着不动时
分布太窄，P80 与 P45 只差一两分，分位数没有意义；真正要用的是两段的
**差距**，那才是这个人的可调范围。

    band    = P80 − P45         （夹在 min_gap 与 max_gap 之间）
    θ出     = P50 − 0.15·band  （略低于中位：松开就能碰到）
    θ进     = θ出 + band        （要真的用力才够得着）

三条硬约束，都是踩过的坑：

1. **只在 IDLE 更新、检定中冻结**。否则检定里的上升段会把 θ进 自己推高，
   形成「越玩越难起手」的棘轮；`max_gap` 是第二道保险。
2. **分位差不足 `min_gap` 时强制拉开**。没有迟滞带的话，状态机会被噪声
   驱动着反复穿越。
3. **还没有检定样本时用软模式**（`θ进 = P50+6`、`θ出 = P50−2`）。第一次
   掷骰前窗口里只有闲着的数据，按分位数算出来的门槛可能根本够不着。

`default_*` 只在样本不足 `min_samples` 时兜底。
"""

from __future__ import annotations

from typing import Optional, Tuple

import numpy as np


class AdaptiveThresholds:
    def __init__(self, window_s: float = 45.0, enter_pct: float = 80.0,
                 exit_pct: float = 45.0, min_gap: float = 8.0,
                 max_gap: float = 14.0, min_samples: int = 60,
                 effort_min: int = 20, lo: float = 25.0, hi: float = 97.0,
                 soft_enter: float = 6.0, soft_exit: float = 2.0):
        self.window_s = float(window_s)
        self.enter_pct = float(enter_pct)
        self.exit_pct = float(exit_pct)
        self.min_gap = float(min_gap)
        self.max_gap = float(max_gap)
        self.min_samples = int(min_samples)
        self.effort_min = int(effort_min)
        self.lo = float(lo)
        self.hi = float(hi)
        self.soft_enter = float(soft_enter)
        self.soft_exit = float(soft_exit)
        self._t: list[float] = []
        self._a: list[float] = []
        self._effort: list[bool] = []

    # ------------------------------------------------------------------
    def reset(self) -> None:
        self._t.clear()
        self._a.clear()
        self._effort.clear()

    @property
    def n(self) -> int:
        return len(self._a)

    @property
    def n_effort(self) -> int:
        return sum(1 for e in self._effort if e)

    def add(self, t: float, a: float, ok: bool = True, effort: bool = False) -> None:
        """喂一个样本。effort=True 表示这一帧状态机处于 ROLLING。"""
        if not ok:
            return
        self._t.append(float(t))
        self._a.append(float(a))
        self._effort.append(bool(effort))
        if t - self._t[0] > self.window_s * 1.25:
            cut = t - self.window_s
            i = 0
            nn = len(self._t)
            while i < nn and self._t[i] < cut:
                i += 1
            if i:
                del self._t[:i]
                del self._a[:i]
                del self._effort[:i]

    # ------------------------------------------------------------------
    def compute(self) -> Optional[Tuple[float, float]]:
        """返回 (θ进, θ出)，或 None 表示样本不足、继续用 default_*。"""
        if len(self._a) < self.min_samples:
            return None
        arr = np.asarray(self._a, dtype=float)
        arr = arr[np.isfinite(arr)]
        if arr.size < self.min_samples:
            return None

        p50 = float(np.percentile(arr, 50.0))
        if self.n_effort >= self.effort_min:
            p_hi = float(np.percentile(arr, self.enter_pct))
            p_lo = float(np.percentile(arr, self.exit_pct))
            band = min(max(p_hi - p_lo, self.min_gap), self.max_gap)
            th_exit = p50 - 0.15 * band
        else:
            band = max(self.min_gap, self.soft_enter + self.soft_exit)
            th_exit = p50 - self.soft_exit

        th_exit = min(max(th_exit, self.lo), self.hi - band)
        th_enter = min(th_exit + band, self.hi)
        if th_enter - th_exit < self.min_gap:
            th_exit = max(self.lo, th_enter - self.min_gap)
        return round(th_enter, 1), round(th_exit, 1)

    # ------------------------------------------------------------------
    def to_dict(self) -> dict:
        got = self.compute()
        return {
            "n": self.n,
            "n_effort": self.n_effort,
            "window_s": self.window_s,
            "mode": "percentile" if self.n_effort >= self.effort_min else "soft",
            "th_enter": got[0] if got else None,
            "th_exit": got[1] if got else None,
        }
