"""两阶段校准：静息基线（60 s）+ 专注峰值（90 s）。

既然设备还没通，校准对「模拟源」同样成立——只是输入从 EI 变成了
直接由空格蓄力产生的专注度。接口保持一致：

    Calibrator.add(score)   # 每来一个样本喂一次
    Calibrator.finish()     # 返回 (th_enter, th_exit, normalizer_anchors)

θ_enter = rest + 0.45·(focus − rest)
θ_exit  = rest + 0.30·(focus − rest)
Δθ 不足 8 分时强制拉开——迟滞带太窄，状态机会被噪声驱动。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

import numpy as np

MIN_HYSTERESIS = 8.0
WEAK_MODULATION = 12.0     # 静息与专注差小于这个值 → 宽容模式


class Stage(str, Enum):
    IDLE = "idle"
    REST = "rest"
    FOCUS = "focus"
    DONE = "done"


@dataclass
class Calibrator:
    rest_s: float = 60.0
    focus_s: float = 90.0
    skip_head_s: float = 15.0     # 每段开头丢弃，作为适应期

    stage: Stage = Stage.IDLE
    elapsed: float = 0.0
    _rest: list[float] = field(default_factory=list)
    _focus: list[float] = field(default_factory=list)
    result: dict | None = None

    # ------------------------------------------------------------------
    def start(self) -> None:
        self.stage = Stage.REST
        self.elapsed = 0.0
        self._rest = []
        self._focus = []
        self.result = None

    def tick(self, dt: float) -> None:
        if self.stage in (Stage.REST, Stage.FOCUS):
            self.elapsed += dt
            limit = self.rest_s if self.stage == Stage.REST else self.focus_s
            if self.elapsed >= limit:
                if self.stage == Stage.REST:
                    self.stage = Stage.FOCUS
                    self.elapsed = 0.0
                else:
                    self.finish()

    def add(self, score: float) -> None:
        if self.stage == Stage.REST and self.elapsed >= self.skip_head_s:
            self._rest.append(float(score))
        elif self.stage == Stage.FOCUS and self.elapsed >= self.skip_head_s:
            self._focus.append(float(score))

    # ------------------------------------------------------------------
    def finish(self) -> dict:
        rest = np.array(self._rest) if self._rest else np.array([40.0])
        focus = np.array(self._focus) if self._focus else np.array([70.0])

        rest_mean, rest_std = float(rest.mean()), float(rest.std())
        focus_mean = float(focus.mean())

        spread = focus_mean - rest_mean
        weak = spread < WEAK_MODULATION

        th_enter = rest_mean + 0.45 * spread
        th_exit = rest_mean + 0.30 * spread
        if th_enter - th_exit < MIN_HYSTERESIS:
            th_enter = th_exit + MIN_HYSTERESIS

        quality = "pass"
        if weak:
            quality = "lenient"
            th_enter *= 0.90
            th_exit *= 0.90

        self.result = {
            "rest_mean": round(rest_mean, 2),
            "rest_std": round(rest_std, 2),
            "focus_mean": round(focus_mean, 2),
            "focus_std": round(float(focus.std()), 2),
            "spread": round(spread, 2),
            "th_enter": round(th_enter, 1),
            "th_exit": round(th_exit, 1),
            "quality": quality,
            "n_rest": len(self._rest),
            "n_focus": len(self._focus),
        }
        self.stage = Stage.DONE
        return self.result

    # ------------------------------------------------------------------
    @property
    def progress(self) -> float:
        if self.stage == Stage.REST:
            return 0.5 * min(1.0, self.elapsed / self.rest_s)
        if self.stage == Stage.FOCUS:
            return 0.5 + 0.5 * min(1.0, self.elapsed / self.focus_s)
        return 1.0 if self.stage == Stage.DONE else 0.0

    def to_dict(self) -> dict:
        return {
            "stage": self.stage.value,
            "progress": round(self.progress, 3),
            "elapsed": round(self.elapsed, 1),
            "result": self.result,
        }
