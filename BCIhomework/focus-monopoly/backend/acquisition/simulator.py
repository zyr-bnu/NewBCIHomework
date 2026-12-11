"""模拟信号源：按住空格 = 保持专注。

用途有二：
1. 设备未接入时驱动全流程，验证状态机、计分与游戏逻辑；
2. 作为算法回归测试的可复现输入（固定随机种子）。

模型说明
--------
专注度 a 是一个一阶惯性系统：
  上升：a += (ceiling - a) * (1 - exp(-dt / TAU_UP))       TAU_UP = 0.45 s
  下降：a += (baseline - a) * (1 - exp(-dt / TAU_DOWN))   TAU_DOWN = 0.11 s

其中 ceiling 随「连续保持时长」缓慢衰减，用来模拟认知疲劳：
  ceiling = CEIL_MAX - CEIL_SAG * min(1, hold_s / SAG_TIME)
这使「一直死扛」不再是占优策略——扛到 20 秒后专注度反而上不去，
与设计文档 2.6 节的意图一致。

按下空格后约 1.0 s 进入有效检定（越阈 + 驻留），松开后约 0.75 s 落骰。
"""

from __future__ import annotations

import random
import time
from typing import Optional

from .base import AttentionSample, DeviceAdapter

BASELINE = 35.0
CEIL_MAX = 88.0
CEIL_SAG = 12.0
SAG_TIME = 15.0
TAU_UP = 0.45
TAU_DOWN = 0.11
NOISE_SD = 2.2


class SpaceHoldSimulator(DeviceAdapter):
    name = "simulator:space-hold"
    kind = "index"

    def __init__(self, seed: Optional[int] = None, cfg: Optional[dict] = None):
        c = (cfg or {}).get("simulator", {})
        self.baseline = float(c.get("baseline", BASELINE))
        self.ceil_max = float(c.get("ceil_max", CEIL_MAX))
        self.ceil_sag = float(c.get("ceil_sag", CEIL_SAG))
        self.sag_time = float(c.get("sag_time", SAG_TIME))
        self.tau_up = float(c.get("tau_up", TAU_UP))
        self.tau_down = float(c.get("tau_down", TAU_DOWN))
        self.noise_sd = float(c.get("noise_sd", NOISE_SD))

        self._rng = random.Random(seed)
        self._open = False
        self._t_last = time.monotonic()
        self._a = self.baseline
        self._hold_s = 0.0
        self._holding = False
        self._sqi = 96.0
        self._sqi_penalty_until = 0.0

    # ---- DeviceAdapter ----
    def open(self) -> None:
        self._open = True
        self._t_last = time.monotonic()

    def close(self) -> None:
        self._open = False

    # ---- 外部控制 ----
    def set_holding(self, holding: bool) -> None:
        """前端按下/松开空格时调用。"""
        if holding and not self._holding:
            self._hold_s = 0.0
        self._holding = holding

    def inject_poor_contact(self, seconds: float = 2.0) -> None:
        """模拟电极接触不良：这段时间内 SQI 降到 25，用于演示作废流程。"""
        self._sqi_penalty_until = time.monotonic() + seconds

    def reset(self) -> None:
        self._a = self.baseline
        self._hold_s = 0.0
        self._holding = False

    # ---- 采样 ----
    def poll(self) -> Optional[AttentionSample]:
        if not self._open:
            return None

        now = time.monotonic()
        dt = min(0.25, max(0.001, now - self._t_last))
        self._t_last = now

        if self._holding:
            self._hold_s += dt
            ceiling = self.ceil_max - self.ceil_sag * min(1.0, self._hold_s / self.sag_time)
            self._a += (ceiling - self._a) * (1.0 - pow(2.718281828, -dt / self.tau_up))
        else:
            self._a += (self.baseline - self._a) * (1.0 - pow(2.718281828, -dt / self.tau_down))
            if self._a < self.baseline + 2:
                self._hold_s = 0.0

        a = self._a + self._rng.gauss(0.0, self.noise_sd)
        a = max(0.0, min(100.0, a))

        if now < self._sqi_penalty_until:
            sqi = 25.0
        else:
            sqi = self._sqi + self._rng.gauss(0.0, 1.5)
            sqi = max(0.0, min(100.0, sqi))

        return AttentionSample(t=now, a=a, sqi=sqi)

    # ---- 调试 ----
    @property
    def holding(self) -> bool:
        return self._holding

    @property
    def hold_seconds(self) -> float:
        return self._hold_s
