"""小游戏基类。

约定
----
- 所有状态变更都发生在 `tick()` 里，由服务端的 tick 线程以 20 Hz 驱动；
  HTTP 线程只往命令队列投递 `command()`，不直接改状态。这条约束和回合
  引擎一样，目的是让「一帧」永远看到自洽的状态。
- `tick()` 的第二个参数是「观测」，不是「信号」：小游戏不该知道脑机是
  BDF 回放还是键盘，它只看到 `source` 与已经归一化好的量。
- `finished` 一旦为真就不再推进；结算由调用方（Session）读取
  `won` / `reward` 后交给回合引擎。
"""

from __future__ import annotations

import random


class MiniGame:
    kind = "base"
    title = "小游戏"

    def __init__(self, cfg: dict | None = None, seed: int | None = None):
        self.cfg = cfg or {}
        self.rng = random.Random(seed)

        self.t = 0.0                 # 已进行时间
        self.duration = float(self.cfg.get("duration_s", 20.0))
        self.finished = False
        self.won = False
        self.reward = 0
        self.message = ""
        self.source = "keys"         # eeg / keys，由 Session 每帧填
        self.trials = 0

    # ------------------------------------------------------------------ 生命周期
    def start(self, source: str = "keys") -> None:
        self.source = source
        self.t = 0.0
        self.finished = False

    def tick(self, dt: float, obs: dict) -> None:      # pragma: no cover - 抽象
        raise NotImplementedError

    def command(self, cmd: dict) -> None:
        """处理一条前端指令（按键 / 触摸）。默认忽略。"""

    def close(self) -> None:
        if not self.finished:
            self.finished = True
            self.message = self.message or "已结束"

    # ------------------------------------------------------------------ 工具
    def _finish(self, won: bool, reward: int, message: str) -> None:
        self.finished = True
        self.won = bool(won)
        self.reward = int(reward) if won else 0
        self.message = message

    @property
    def progress(self) -> float:
        return max(0.0, min(1.0, self.t / self.duration if self.duration else 1.0))

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "title": self.title,
            "t": round(self.t, 2),
            "duration": self.duration,
            "progress": round(self.progress, 3),
            "source": self.source,
            "finished": self.finished,
            "won": self.won,
            "reward": self.reward,
            "message": self.message,
        }
