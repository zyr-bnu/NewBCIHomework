"""经济规则：观光费、升级、转盘、变卖、总资产。

与标准大富翁的差别（详见设计说明书 4.3 / 4.4 / 4.7 / 4.10）：

- 只有三级，`level` 取值 1/2/3，买下即一级；
- 没有颜色组，也没有「集齐翻倍」，观光费只看等级；
- 没有抵押，缺钱只能变卖（地价 × 80%，已投入的升级费不返还）；
- 胜负看总资产 = 现金 + Σ(地价 + 已付升级费)。

数值全部从地价派生，不手写，避免改价时漏改某一行。
"""

from __future__ import annotations

from .board import (
    BOARD, GAS_IDS, HOTEL_IDS, PROPERTY_IDS, Square,
)

# ---- 加油站 / 酒店：共用一套六扇区转盘 -------------------------------
#
#   扇区        1    2    3    4    5     6
#   加油站倍率  ×1   ×1   ×2   ×2   ×3    免单
#   酒店天数    1    1    2    2    3     今日客满
#
# 「免单 / 今日客满」都落在第 6 扇区，是同一个泄压阀：占 1/6，把最坏体验
# 的概率压低，同时保留紧张感。

GAS_BASE = 50
HOTEL_BASE = 60
GAS_MULT = (1, 1, 2, 2, 3, 0)
HOTEL_DAYS = (1, 1, 2, 2, 3, 0)
SECTORS = 6

SELL_RATE = 0.80          # 变卖所得 = 地价 × 80%
MAX_LEVEL = 3


def rent_of(sq: Square, level: int) -> int:
    """景点观光费。level 从 1 起。"""
    if sq.kind != "property":
        return 0
    lv = max(1, min(MAX_LEVEL, int(level)))
    return int(sq.rents[lv - 1])


def upgrade_fee(sq: Square, level: int) -> int:
    """由 level 升到 level+1 的费用；已满级返回 0。"""
    if sq.kind != "property" or level >= MAX_LEVEL:
        return 0
    return int(sq.upgrade_cost[level - 1])


def can_upgrade(player, idx: int) -> tuple[bool, str]:
    st = player.props.get(idx)
    if st is None:
        return False, "尚未拥有该地块"
    sq = BOARD[idx]
    if sq.kind != "property":
        return False, "该地块不可升级"
    lv = int(st.get("level", 1))
    if lv >= MAX_LEVEL:
        return False, "已满级"
    fee = upgrade_fee(sq, lv)
    if player.cash < fee:
        return False, f"现金不足（需 ¥{fee}）"
    return True, ""


def wheel_spin(kind: str, sector: int) -> dict:
    """转盘结果。kind = gas / hotel，sector = 0..5。"""
    s = int(sector) % SECTORS
    if kind == "gas":
        mult = GAS_MULT[s]
        return {
            "kind": "gas", "sector": s, "mult": mult,
            "amount": 0 if mult == 0 else GAS_BASE * mult,
            "free": mult == 0,
            "label": "免单" if mult == 0 else f"油价 ×{mult}",
            "pause": 0,
        }
    days = HOTEL_DAYS[s]
    return {
        "kind": "hotel", "sector": s, "days": days, "mult": days,
        "amount": 0 if days == 0 else HOTEL_BASE * days,
        "free": days == 0,
        "label": "今日客满" if days == 0 else f"入住 {days} 天",
        "pause": days,
    }


def sell_value(sq: Square) -> int:
    """变卖所得。升级费不返还——否则「临时升级抬价」会成为无风险套利。"""
    return int(round(sq.price * SELL_RATE))


def prop_value(player, idx: int) -> int:
    """单块地产在总资产里的账面值 = 地价 + 已付升级费。"""
    sq = BOARD[idx]
    st = player.props.get(idx, {})
    return int(sq.price + int(st.get("invested", 0)))


def property_count(player) -> int:
    return len(player.props)


def total_asset(player) -> int:
    """总资产 = 现金 + Σ(地价 + 已付升级费)。这是胜负判定口径。"""
    return int(player.cash + sum(prop_value(player, i) for i in player.props))


# 兼容旧名字：前端和快照里同时给出 totalAsset / netWorth
def net_worth(player) -> int:
    return total_asset(player)


def group_ids(_group: str) -> list[int]:
    """保留空实现：颜色组已取消，但 ai.py / 老测试可能还会调。"""
    return []


def owns_group(_player, _group: str) -> bool:
    return False


def market_summary() -> dict:
    return {
        "properties": len(PROPERTY_IDS),
        "gas": len(GAS_IDS),
        "hotels": len(HOTEL_IDS),
        "maxLevel": MAX_LEVEL,
        "sellRate": SELL_RATE,
    }
