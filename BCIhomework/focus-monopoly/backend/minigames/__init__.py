"""小游戏：把脑机机制复用到掷骰之外的唯一一处玩法。

两个玩法（设计说明书 4.6）：

    race  运动想象赛车 —— 3 条车道、2–4 秒想象期、坚持 20 秒
    tug   专注力拔河   —— α 相对功率驱动，把球推过阈值并保持 5 秒

它们在棋盘上轮流出现：13 号格是赛车，24 号格是拔河。两个都不设失败惩罚，
拿不到奖金而已——小游戏的定位是「给运气不好的人一条靠能力回血的通道」，
不是第二套惩罚机制。

**无脑机时的降级路径**与需求一致：赛车用左右方向键，拔河用空格键。
降级不是临时后门，而是首选的演示路径：答辩现场设备出问题的概率不低，
必须有一套不依赖放大器的等价玩法。
"""

from __future__ import annotations

from .base import MiniGame
from .race import RaceGame
from .tug import TugGame

REGISTRY = {"race": RaceGame, "tug": TugGame}


def make(kind: str, cfg: dict | None = None, seed: int | None = None) -> MiniGame:
    cls = REGISTRY.get(kind, RaceGame)
    return cls(cfg or {}, seed=seed)


__all__ = ["MiniGame", "RaceGame", "TugGame", "REGISTRY", "make"]
