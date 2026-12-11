"""28 格北京景点棋盘。

棋盘是 10 列 × 6 行的长方形，棋子只走外圈：2×(10+6) − 4 = 28 格。
格号沿路径单调递增，方向为「左下角 → 底边向右 → 右下角 → 右边向上 →
右上角 → 顶边向左 → 左上角 → 左边向下 → 回到起点」。

    ┌──────────────────────────────────────┐
    │ 23 ← 22 21 20 19 18 17 16 15         │   顶边 15–22，向左
    │ ↓                                    │
    │ 27                                   │
    │ ↓                          中 间 区  │
    │ 26                                   │
    │ ↓                                    │
    │ 25                              14   │
    │ ↓                             ↑      │
    │ 24                          13 12 11 10
    │ ↓                             ↑      │
    │ 0  →  1  2  3  4  5  6  7  8  →  9   │   底边 1–8，向右
    └──────────────────────────────────────┘

四角固定在 0（起点）/ 9（监狱）/ 14（免费停车）/ 23（入狱）。
这样 28 格就是「长方形周长」，而不是把 60 个网格铺满——铺满会让
大富翁赖以成立的「绕圈」结构失效（见设计说明书 4.1）。

观光费与升级费全部由地价派生，不手写数字，避免改价时漏改某一行：

    观光费（一级/二级/三级）= 地价 × 10% / 25% / 60%
    升级费（升二级/升三级）= 地价 × 0.6 / 0.9
"""

from __future__ import annotations

from dataclasses import dataclass, field

LEN = 28

START_CASH = 1500
GO_SALARY = 200

# 四角
GO_POS = 0
JAIL_POS = 9
FREE_POS = 14
GO_TO_JAIL_POS = 23

# 小游戏格：13 号是赛车，24 号是拔河。两格轮流触发，玩家每次停留只玩其中一个，
# 具体玩哪个由格号决定，不由随机决定——这样「哪一格玩什么」是可预期的。
MINIGAME_POS = {13: "race", 24: "tug"}

RENT_RATE = (0.10, 0.25, 0.60)      # 一级 / 二级 / 三级
UPGRADE_RATE = (0.60, 0.90)         # 升二级 / 升三级

KIND_NAME = {
    "go": "起点", "jail": "监狱", "free": "免费停车", "gotojail": "入狱",
    "property": "景点", "gas": "加油站", "hotel": "酒店",
    "fate": "命运", "minigame": "小游戏",
}


@dataclass
class Square:
    idx: int
    name: str
    kind: str                       # go/jail/free/gotojail/property/gas/hotel/fate/minigame
    price: int = 0
    rents: list[int] = field(default_factory=list)
    game: str = ""                  # 小游戏格的玩法：race / tug
    note: str = ""

    @property
    def buildable(self) -> bool:
        return self.kind == "property"

    @property
    def purchasable(self) -> bool:
        return self.kind in ("property", "gas", "hotel")

    @property
    def upgrade_cost(self) -> tuple[int, int]:
        """(升二级费用, 升三级费用)。不可升级的格返回 (0, 0)。"""
        if self.kind != "property":
            return (0, 0)
        return (int(round(self.price * UPGRADE_RATE[0])),
                int(round(self.price * UPGRADE_RATE[1])))


def _rents(price: int) -> list[int]:
    return [int(round(price * r)) for r in RENT_RATE]


def _prop(idx: int, name: str, price: int, note: str = "") -> Square:
    return Square(idx, name, "property", price, _rents(price), note=note)


BOARD: list[Square] = [
    Square(0, "起点", "go", note="经过或停留 +¥200"),
    _prop(1, "什刹海", 60, "西城"),
    Square(2, "命运", "fate"),
    _prop(3, "南锣鼓巷", 80, "东城"),
    _prop(4, "北海公园", 100, "西城"),
    Square(5, "加油站", "gas", 150),
    _prop(6, "恭王府", 120, "西城"),
    Square(7, "命运", "fate"),
    _prop(8, "雍和宫", 140, "东城"),
    Square(9, "监狱／探监", "jail", note="被抓走者停留于此"),
    _prop(10, "天坛", 160, "东城"),
    Square(11, "酒店", "hotel", 200),
    _prop(12, "前门大街", 180, "东城"),
    Square(13, "小游戏", "minigame", game="race", note="运动想象赛车"),
    Square(14, "免费停车", "free", note="无事发生"),
    _prop(15, "颐和园", 200, "海淀"),
    _prop(16, "圆明园", 220, "海淀"),
    Square(17, "命运", "fate"),
    _prop(18, "香山公园", 240, "海淀"),
    Square(19, "酒店", "hotel", 200),
    _prop(20, "奥林匹克公园", 260, "朝阳"),
    Square(21, "加油站", "gas", 150),
    _prop(22, "798 艺术区", 280, "朝阳"),
    Square(23, "入狱（被抓走）", "gotojail", note="送入格 9"),
    Square(24, "小游戏", "minigame", game="tug", note="专注力拔河"),
    _prop(25, "水立方", 300, "朝阳"),
    _prop(26, "八达岭长城", 350, "延庆"),
    _prop(27, "故宫", 400, "东城"),
]

assert len(BOARD) == LEN, f"棋盘必须是 {LEN} 格，实际 {len(BOARD)}"
assert BOARD[GO_POS].kind == "go" and BOARD[JAIL_POS].kind == "jail"
assert BOARD[FREE_POS].kind == "free" and BOARD[GO_TO_JAIL_POS].kind == "gotojail"

PROPERTY_IDS = [s.idx for s in BOARD if s.kind == "property"]
GAS_IDS = [s.idx for s in BOARD if s.kind == "gas"]
HOTEL_IDS = [s.idx for s in BOARD if s.kind == "hotel"]
PURCHASABLE_IDS = PROPERTY_IDS + GAS_IDS + HOTEL_IDS
FATE_IDS = [s.idx for s in BOARD if s.kind == "fate"]


def by_id(idx: int) -> Square:
    return BOARD[idx % LEN]


def board_payload() -> list[dict]:
    """给前端的静态棋盘数据，只在页面载入时取一次。"""
    out = []
    for s in BOARD:
        out.append({
            "idx": s.idx,
            "name": s.name,
            "kind": s.kind,
            "kindName": KIND_NAME.get(s.kind, ""),
            "price": s.price,
            "rents": s.rents,
            "upgrade": list(s.upgrade_cost),
            "game": s.game,
            "note": s.note,
        })
    return out
