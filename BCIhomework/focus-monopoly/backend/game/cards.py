"""命运牌：12 张，首轮洗牌，抽出的牌放回牌堆底部循环。

只要三类效果：**加钱 / 减钱 / 被抓走**（外加一张原地暂停）。不做移动类
卡牌——棋盘只有 28 格，没有「前进到某块地」的地标价值，移动类卡牌会让
位置信息变得不可读（见设计说明书 4.5）。

收益期望 = (150+200+120+50+100 −100−80−60−120) ÷ 12 ≈ **+21.7**，略偏正。
这是有意的：命运格承担「给落后玩家一点翻盘素材」的角色，期望为负会让它
在心理上退化成「又一个惩罚格」，与叙事角色不符。

三张「被抓走」卡不设保释：10 回合太短，三选一的出狱机制（付罚金／用卡／
掷点）在当前回合数下几乎必然选付钱，等于一张 −¥50 的卡，不如直接简化为
时间成本。
"""

from __future__ import annotations

FATE = [
    {"id": "M1", "text": "志愿服务获表彰", "effect": {"kind": "cash", "delta": 150}},
    {"id": "M2", "text": "摄影大赛获奖", "effect": {"kind": "cash", "delta": 200}},
    {"id": "M3", "text": "旅游旺季分红", "effect": {"kind": "cash", "delta": 120}},
    {"id": "M4", "text": "帮游客指路被点赞", "effect": {"kind": "cash", "delta": 50}},
    {"id": "M5", "text": "城市文明奖", "effect": {"kind": "cash", "delta": 100}},
    {"id": "M6", "text": "遗失钱包", "effect": {"kind": "cash", "delta": -100}},
    {"id": "M7", "text": "违章停车罚款", "effect": {"kind": "cash", "delta": -80}},
    {"id": "M8", "text": "手机掉进后海", "effect": {"kind": "cash", "delta": -60}},
    {"id": "M9", "text": "景区维护摊派", "effect": {"kind": "cash", "delta": -120}},
    {"id": "M10", "text": "无证摆摊被带走", "effect": {"kind": "jail", "turns": 2}},
    {"id": "M11", "text": "深夜翻越景区围栏", "effect": {"kind": "jail", "turns": 1}},
    {"id": "M12", "text": "地铁临时管制", "effect": {"kind": "pause", "turns": 1}},
]

assert len(FATE) == 12


def expected_value() -> float:
    """牌堆期望收益，自检里用来守住「略偏正」这个设计约定。"""
    total = sum(c["effect"].get("delta", 0) for c in FATE)
    return total / len(FATE)
