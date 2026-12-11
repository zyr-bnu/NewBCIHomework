"""念力掷骰状态机。

    IDLE ──(a ≥ θ_enter 持续 0.75s)──▶ ROLLING ──(跌破 θ_exit 持续 0.6s)──▶ RELEASE
      ▲                                    │                                   │
      └────────────(冷却 1.5s)─────────────┴────────────(超时 12s)─────────────┘

设计要点
--------
1. 双阈值迟滞：进入用 θ_enter，退出用 θ_exit，中间留 Δθ ≥ 8 的容错带。
   单阈值在真实信噪比下会高频穿越，状态机被噪声驱动。
2. 驻留确认：dwell_in / dwell_out 让「持续状态」可测量，瞬时尖峰不算数。
3. 低质量样本直接跳过，不做「当作 0 分」处理——否则玩家稍一动就会被打断。
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from . import scoring


class Phase(str, Enum):
    IDLE = "IDLE"
    ROLLING = "ROLLING"
    RELEASE = "RELEASE"


class RollFSM:
    def __init__(self, cfg: dict, th_enter: float = 60.0, th_exit: float = 50.0):
        c = cfg.get("fsm", {})
        self.dwell_in = float(c.get("dwell_in_s", 0.75))
        self.dwell_out = float(c.get("dwell_out_s", 0.60))
        self.t_min = float(c.get("t_min_s", 3.0))
        self.t_max = float(c.get("t_max_s", 12.0))
        self.t_warn = float(c.get("t_warn_s", 9.0))
        self.t_cool = float(c.get("t_cool_s", 1.5))
        self.sqi_min = float(c.get("sqi_min", 40.0))
        self.sigma_ref = float(c.get("sigma_ref", 10.0))
        # Q 记满分的落点：默认就是归一化的专注锚点（75），不是 100。
        self.q_hi = float(c.get("q_hi", 75.0))
        cuts = c.get("dice_cuts")
        # 必须是 5 个切点，否则骰面就不是 1–6 了，宁可用默认值
        self.dice_cuts = (tuple(float(v) for v in cuts)
                          if isinstance(cuts, (list, tuple)) and len(cuts) == 5 else None)

        self.th_enter = th_enter
        self.th_exit = th_exit

        self.phase = Phase.IDLE
        self.last_t: Optional[float] = None
        self.t_above = 0.0
        self.t_below = 0.0
        self.t_start = 0.0
        self.t_release = 0.0
        self.cross_t: Optional[float] = None
        self.invalid_time = 0.0
        self.buf: list[tuple[float, float, bool]] = []
        self.warned = False
        self.overload = False
        self.last_result: Optional[dict] = None
        self._p_live = 0.0
        self._a = 50.0

    # ------------------------------------------------------------------
    def set_thresholds(self, th_enter: float, th_exit: float) -> None:
        self.th_enter = float(th_enter)
        self.th_exit = float(th_exit)

    def reset(self) -> None:
        self.phase = Phase.IDLE
        self.last_t = None
        self.t_above = self.t_below = 0.0
        self.buf = []
        self.invalid_time = 0.0
        self.cross_t = None
        self.warned = False
        self.overload = False
        self._p_live = 0.0

    # ------------------------------------------------------------------
    def update(self, t: float, a: float, sqi: float) -> list[dict]:
        events: list[dict] = []

        if self.last_t is None:
            self.last_t = t
            return events
        dt = min(0.3, max(0.0, t - self.last_t))
        self.last_t = t
        self._a = a

        if sqi < self.sqi_min:
            if self.phase == Phase.ROLLING:
                self.invalid_time += dt
            return events

        if self.phase == Phase.IDLE:
            if a >= self.th_enter:
                self.t_above += dt
            else:
                self.t_above = 0.0
            if self.t_above >= self.dwell_in:
                self._begin(t)
                events.append({"type": "roll_start", "t": t})

        elif self.phase == Phase.ROLLING:
            self.buf.append((t, a, True))
            if a < self.th_exit:
                if self.cross_t is None:
                    self.cross_t = t
                self.t_below += dt
            else:
                self.t_below = 0.0
                self.cross_t = None

            elapsed = t - self.t_start
            if not self.warned and elapsed >= self.t_warn:
                self.warned = True
                events.append({"type": "roll_warning", "t": t, "elapsed": elapsed})

            if self.t_below >= self.dwell_out:
                events.extend(self._finalize(t, overload=False))
            elif elapsed >= self.t_max:
                events.extend(self._finalize(t, overload=True))

        elif self.phase == Phase.RELEASE:
            if t - self.t_release >= self.t_cool:
                self.phase = Phase.IDLE
                self.t_above = 0.0
                self.t_below = 0.0

        return events

    # ------------------------------------------------------------------
    def _begin(self, t: float) -> None:
        self.phase = Phase.ROLLING
        self.t_start = t
        self.buf = []
        self.invalid_time = 0.0
        self.t_below = 0.0
        self.cross_t = None
        self.warned = False
        self.overload = False

    def _finalize(self, t: float, overload: bool) -> list[dict]:
        # 评分窗口截到「首次跌破 θ_exit」那一刻。之后的 0.6 s 是驻留确认，
        # 玩家其实已经脱离专注了；把它算进 Q/D/S 会让所有正常退出都被判低分。
        cross = self.cross_t if self.cross_t is not None else t

        # 超时封顶只适用于「到 12 秒还死死扛着、始终没跌破 θ_exit」的情况。
        # 如果玩家在 12 秒前已经自然跌破阈值（cross_t 存在），只是驻留确认
        # 把最终判定推过了 12 秒，那属于正常收官，不该被罚——否则 12 s 给 6 点、
        # 12.5 s 反而给 5 点，玩家会觉得多坚持反而被坑。
        if overload and self.cross_t is not None:
            overload = False

        duration = max(1e-6, cross - self.t_start)
        full = max(1e-6, t - self.t_start)
        valid_ratio = 1.0 - self.invalid_time / full
        self.overload = overload

        if valid_ratio < 0.60:
            self.phase = Phase.IDLE
            self.t_above = 0.0
            self.buf = []
            return [{"type": "roll_void", "t": t, "reason": "signal",
                     "valid_ratio": round(valid_ratio, 2), "duration": round(full, 2)}]

        engaged = [(tt, aa, ok) for (tt, aa, ok) in self.buf if tt <= cross + 1e-9]

        if duration < self.t_min:
            result = {"ok": False, "p": 0.0, "dice": 1, "q": 0.0,
                      "d": round(duration / self.t_min, 3), "s": 0.0, "r": 0.0,
                      "duration": round(duration, 2), "reason": "too_short"}
        else:
            result = scoring.compute(engaged, self.t_start, cross, cross,
                                     self.th_enter, self.th_exit,
                                     self.t_min, self.t_max, self.sigma_ref,
                                     q_hi=self.q_hi, cuts=self.dice_cuts)

        if overload and result.get("ok"):
            result["dice"] = min(5, result["dice"])

        diag = scoring.diagnose(result) if result.get("ok") else {"component": "-", "text": "本次未形成有效检定", "label": "检定失败"}
        result.update({
            "type": "roll_result",
            "t": t,
            "overload": overload,
            "valid_ratio": round(valid_ratio, 2),
            "curve": [(round(tt - self.t_start, 2), round(aa, 1)) for tt, aa, _ in engaged],
            "diagnosis": diag,
            "th_enter": self.th_enter,
            "th_exit": self.th_exit,
        })

        self.last_result = result
        self.phase = Phase.RELEASE
        self.t_release = t
        self.buf = []
        return [result]

    # ------------------------------------------------------------------
    def abort(self, t: float) -> list[dict]:
        """玩家主动放弃。骰点记 1，不施加疲劳。"""
        if self.phase != Phase.ROLLING:
            return []
        duration = max(1e-6, t - self.t_start)
        result = {"type": "roll_result", "ok": False, "dice": 1, "p": 0.0,
                  "q": 0.0, "d": 0.0, "s": 0.0, "r": 0.0,
                  "duration": round(duration, 2), "reason": "aborted",
                  "overload": False, "valid_ratio": 1.0, "curve": [],
                  "diagnosis": {"component": "-", "text": "已放弃本次检定", "label": "检定失败"},
                  "th_enter": self.th_enter, "th_exit": self.th_exit, "t": t}
        self.last_result = result
        self.phase = Phase.RELEASE
        self.t_release = t
        self.buf = []
        return [result]

    # ------------------------------------------------------------------
    def live(self) -> dict:
        """给界面的实时状态。"""
        elapsed = 0.0
        p = 0.0
        if self.phase == Phase.ROLLING:
            elapsed = self.last_t - self.t_start if self.last_t else 0.0
            if elapsed > 0.4 and self.buf:
                cross = self.cross_t if self.cross_t is not None else (self.last_t or 0.0)
                partial = scoring.compute(self.buf, self.t_start, self.last_t or 0.0, cross,
                                          self.th_enter, self.th_exit,
                                          self.t_min, self.t_max, self.sigma_ref,
                                          q_hi=self.q_hi, cuts=self.dice_cuts)
                p = partial.get("p", 0.0) if partial.get("ok") else 0.0

        return {
            "phase": self.phase.value,
            "a": round(self._a, 1),
            "hold": round(elapsed, 2),
            "p": round(p, 3),
            "th_enter": round(self.th_enter, 1),
            "th_exit": round(self.th_exit, 1),
            "warn": self.warned,
            "overload": self.overload,
        }
