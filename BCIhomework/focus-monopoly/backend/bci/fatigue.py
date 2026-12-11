"""认知疲劳。

疲劳不直接扣骰点，而是抬高阈值——玩家看到的是「门槛变高了，我需要更用力」，
而不是「系统莫名其妙少给我点数」。可解释性优先于数值简洁。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Fatigue:
    level: float = 0.0
    gain: float = 0.6          # 每秒累积系数
    decay_per_turn: float = 25.0
    th_gain: float = 15.0      # 满疲劳时 θ_enter 的抬升
    exit_gain: float = 6.0

    def add_focus(self, dt: float, q: float) -> None:
        self.level = min(100.0, self.level + self.gain * max(0.0, q) * dt)

    def over_load(self, amount: float = 15.0) -> None:
        self.level = min(100.0, self.level + amount)

    def rest(self, amount: float) -> None:
        self.level = max(0.0, self.level - amount)

    def end_turn(self) -> None:
        self.level = max(0.0, self.level - self.decay_per_turn)

    def apply(self, th_enter: float, th_exit: float) -> tuple[float, float]:
        k = self.level / 100.0
        return th_enter + self.th_gain * k, th_exit + self.exit_gain * k

    @property
    def exhausted(self) -> bool:
        return self.level > 70.0

    def to_dict(self) -> dict:
        return {"level": round(self.level, 1), "exhausted": self.exhausted}
