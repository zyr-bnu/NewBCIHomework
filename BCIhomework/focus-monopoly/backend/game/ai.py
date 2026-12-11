"""AI 对手：规则树，不做搜索，不在骰子上作弊。

AI 不进行脑机检定，直接掷均匀骰（1–6 等概率）——它没有脑机，这是唯一
公平的做法。强度只通过起始资金系数与两个决策阈值调节。

    优先级：
    1. 落在无主地块，且现金 > 价格 × 1.4        → 购买
    2. 落在自己的地块，且现金 > 升级费 × 1.6     → 升级
    3. 现金 < 200                              → 保留现金，不买不升
    4. 其他                                    → 结束回合

因为胜负是「总资产」而非「活到最后」，升级在账面上是一次 1:1 的资产转换
（现金 → 地产投入），本身不改变总资产；真实收益来自后续的观光费，风险
来自流动性——升级后现金不足、被迫变卖时只能拿回地价的 80%，净亏 20%。
所以升级判断必须同时看升级费与安全现金线，这就是系数 1.6 的由来。

保守型把两个系数上调到 1.8 / 2.0，激进型下调到 1.1 / 1.2。风格不改变骰子
分布，保证公平可解释。
"""

from __future__ import annotations

from . import economy
from .board import BOARD

STYLES = {
    "conservative": {"buy": 1.8, "upgrade": 2.0, "reserve": 240},
    "balanced":     {"buy": 1.4, "upgrade": 1.6, "reserve": 200},
    "aggressive":   {"buy": 1.1, "upgrade": 1.2, "reserve": 120},
}

# 现金低于这条线就什么都不做（设计说明书 4.8 第 3 条）
CASH_FLOOR = 200


def _cfg(style: str) -> dict:
    return STYLES.get(style, STYLES["balanced"])


def should_buy(player, sq, style: str = "balanced") -> bool:
    if not sq.purchasable or sq.price <= 0:
        return False
    cfg = _cfg(style)
    if player.cash < sq.price:
        return False
    if player.cash < CASH_FLOOR:
        return False
    if player.cash - sq.price < cfg["reserve"] * 0.6:
        return False
    return player.cash >= sq.price * cfg["buy"]


def choose_upgrade(player, style: str = "balanced"):
    """返回最值得升级的一格，没有则 None。

    评分用「每元升级费换来的观光费增量」，而不是绝对增量：后者会让 AI
    永远只升最贵的地，早期就再也升不动任何东西。
    """
    cfg = _cfg(style)
    if player.cash < CASH_FLOOR:
        return None

    best, best_score = None, 0.0
    for idx in list(player.props.keys()):
        sq = BOARD[idx]
        ok, _ = economy.can_upgrade(player, idx)
        if not ok:
            continue
        lv = int(player.props[idx].get("level", 1))
        fee = economy.upgrade_fee(sq, lv)
        if fee <= 0 or player.cash < fee * cfg["upgrade"]:
            continue
        if player.cash - fee < cfg["reserve"]:
            continue
        gain = economy.rent_of(sq, lv + 1) - economy.rent_of(sq, lv)
        score = gain / float(fee)
        if score > best_score:
            best, best_score = idx, score
    return best


# 旧名字保留，避免外部脚本 import 失败
def choose_build(player, style: str = "balanced"):
    return choose_upgrade(player, style)


def valuation(player, sq) -> float:
    """愿意为一块地付出的上限。仅用于日志/调参，不参与决策。"""
    return float(sq.price)
