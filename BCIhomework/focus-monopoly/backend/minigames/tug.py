"""专注力拔河（α / β 神经反馈）。

玩法
----
屏幕上是两个互相拉扯的小球：左边是对手，右边是你。通过放松（提高前额
α 功率，8–13 Hz）或专注（提高 β/α 比值）把自己这一侧的球往前推。把球
推过阈值位置并**保持 5 秒**即胜利。失败无惩罚。

为什么是「保持」而不是「推过去就赢」
------------------------------------
神经反馈真正难的是**维持**，不是冲一下。如果推过去就结算，玩家只要抓住
一次瞬时的高 α 就够了，整个玩法会退化成「等一个幸运窗口」。加上 5 秒
保持，判据就从「峰值」变成了「平台」——这与掷骰那边用 T_min/T_max 框定
一段过程是同一个思路。

拉力值怎么来
------------
有设备时，用已经标定好的 0–100 专注度反推：

    α 模式：pull = 0.5 + (θ_enter − a) / 60      （越放松越大）
    β 模式：pull = 0.5 + (a − θ_enter) / 60      （越专注越大）

α 与 EI = ln β − ln(α+θ) 单调反向，所以「用 1 − 专注度」在数学上等价于
「用相对 α 功率」，但省掉了一套独立的归一化——分子分母都已经在标定里
锚定过了。这不是近似，是同一个量换了个刻度。

无设备时按空格，`pull` 直接取按键状态并做一阶平滑。降级路径的拉力曲线
刻意做得和设备路径不一样（更快到位），因为它要替代的是一个需要练习的
动作，不该再额外惩罚键盘玩家。
"""

from __future__ import annotations

import math

from .base import MiniGame


class TugGame(MiniGame):
    kind = "tug"
    title = "专注力拔河"

    def __init__(self, cfg: dict | None = None, seed=None):
        super().__init__(cfg, seed)
        self.duration = float(self.cfg.get("duration_s", 30.0))
        self.target = float(self.cfg.get("target", 0.80))
        self.hold_need = float(self.cfg.get("hold_s", 5.0))
        self.mode = str(self.cfg.get("mode", "alpha"))       # alpha / beta
        self.opp_base = float(self.cfg.get("opponent", 0.75))
        self.opp_wave = float(self.cfg.get("opponent_wave", 0.12))
        self.opp_hz = float(self.cfg.get("opponent_hz", 0.32))
        self.k = float(self.cfg.get("gain", 0.50))
        self.warmup = float(self.cfg.get("warmup_s", 1.5))
        self.reward_win = int(self.cfg.get("reward", 300))

        self.pos = 0.0
        self.hold = 0.0
        self.pull = 0.5
        self.opp = self.opp_base
        self.peak = 0.0
        self.a_ref = 60.0        # 由 Session 每帧写入当前 θ_enter

    # ------------------------------------------------------------------ 生命周期
    def start(self, source: str = "keys") -> None:
        super().start(source)
        self.pos = 0.0
        self.hold = 0.0
        self.pull = 0.5
        self.opp = self.opp_base
        self.peak = 0.0

    # ------------------------------------------------------------------ 推进
    def tick(self, dt: float, obs: dict) -> None:
        if self.finished:
            return
        dt = max(0.0, min(0.1, dt))
        self.source = obs.get("source", self.source)
        self.t += dt

        self.a_ref = float(obs.get("a_ref", self.a_ref))
        # 对手不只会拉，还会「越拉越松」：球越靠近对手那一端，它使的劲越小。
        # 没有这一项的话，开局发呆 1.5 秒就会直接输，手感像掉进陷阱。
        fatigue = 1.0 - 0.40 * max(0.0, -self.pos)
        self.opp = (self.opp_base + self.opp_wave
                    * math.sin(self.t * 2 * math.pi * self.opp_hz)) * fatigue

        if self.source == "eeg":
            a = float(obs.get("a", 50.0))
            if self.mode == "beta":
                raw = 0.5 + (a - self.a_ref) / 60.0
            else:
                raw = 0.5 + (self.a_ref - a) / 60.0
            raw = max(0.0, min(1.0, raw))
            tau = 0.45
        else:
            raw = 1.0 if obs.get("hold") else 0.0
            tau = 0.25
        self.pull += (raw - self.pull) * (1.0 - math.exp(-dt / tau))

        if self.t < self.warmup:
            # 开局 1.5 秒只是「握绳」，球不动，给玩家看清规则的时间
            return

        self.pos += (self.pull - self.opp) * self.k * dt
        self.pos = max(-1.0, min(1.0, self.pos))
        self.peak = max(self.peak, self.pos)

        if self.pos >= self.target:
            self.hold += dt
            if self.hold >= self.hold_need:
                self._finish(True, self.reward_win,
                             f"推过 {self.target:.0%} 并保持 {self.hold_need:.0f} 秒，挑战成功")
                return
        else:
            self.hold = 0.0

        if self.pos <= -1.0:
            self._finish(False, 0, "被对手拉过底线，挑战失败（无惩罚）")
            return

        if self.t >= self.duration:
            self._finish(False, 0, "时间到，未能保持到位（无惩罚）")

    # ------------------------------------------------------------------ 快照
    def to_dict(self) -> dict:
        d = super().to_dict()
        d.update({
            "pos": round(self.pos, 3),
            "target": self.target,
            "hold": round(self.hold, 2),
            "holdNeed": self.hold_need,
            "pull": round(self.pull, 3),
            "opp": round(self.opp, 3),
            "mode": self.mode,
            "peak": round(self.peak, 3),
        })
        return d
