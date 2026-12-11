"""固定阈值：基线跑完定一次，整局不动。

为什么不再用实时自适应
----------------------
自适应阈值（`bci/adaptive.py`）每 45 秒按最近分布重算一次门槛，好处是换人
换天都能贴合，坏处是**同一局里判据在变**：玩家没法把「这次 5 点」和「上次
3 点」放在一起比，实验数据里也解释不清「为什么同样的专注度这轮判得松」。
做课程实验要的是可复现，所以改成：基线一结束就把两个数写死，中途只受
疲劳影响（默认也已关掉）。

阈值怎么定
----------
归一化已经把个人的静息 EI 钉在 40 分、专注 EI 钉在 75 分，所以「基线」
其实已经体现在这条 0–100 的标尺上了。阈值取这条标尺上的两个比例：

    θ出 = 40 + pg_exit_at  × (75 − 40)
    θ进 = 40 + pg_enter_at × (75 − 40)

默认 0.48 / 0.64 → θ出 56.8、θ进 62.4。为什么这么取：

- 静息段的实测中位数落在 40 分上方一点点（基线把 35% 的 gap 当余量），
  真正的「松下来」大约回到 50–52 分。θ出 取 56.8 时，**一放松就能跌破**，
  不用把注意力压到比静息还低——那是不可能做到的，也正是旧值 50 的病根。
- 心算段的实测中位数约 63 分，用力保持时通常 66–75。θ进 取 62.4 略低于
  心算水平，**起手不需要拼命**（这是「进入的值调低」）。
- 迟滞带 5.6 分，够挡住噪声，又不至于「松手半天不落骰」。
"""

from __future__ import annotations

from ..processing.normalize import FOCUS_SCORE, REST_SCORE

# 迟滞带的上下限：太窄会被噪声反复穿越，太宽则要放松很久才落骰
BAND_LO = 4.0
BAND_HI = 20.0


def from_baseline(cfg: dict) -> tuple[float, float]:
    """按配置里的两个比例，算出这一局的固定 (θ进, θ出)。"""
    th = (cfg or {}).get("thresholds", {}) or {}
    lo, hi = REST_SCORE, FOCUS_SCORE
    span = max(1e-6, hi - lo)

    ex = lo + float(th.get("pg_exit_at", 0.48)) * span
    en = lo + float(th.get("pg_enter_at", 0.64)) * span

    # 先夹住出口，再按迟滞带夹住入口，顺序不能反：
    # 反过来的话，出口被夹回来时会把带宽压到 0，噪声一过就来回翻。
    # 出口的上限要再留一个带宽的位置，否则极端比例下入口无处可去。
    ex = min(max(ex, lo + 2.0), hi - 2.0 - BAND_LO)
    en = min(max(en, ex + BAND_LO), min(ex + BAND_HI, hi - 2.0))
    return round(en, 1), round(ex, 1)


def resolve(cfg: dict) -> tuple[float, float]:
    """开局时用哪一对阈值。

    优先级：local.json 里已固化的 fixed_*（上一局基线量的）→ 按锚点比例
    算出的默认对 → 配置文件里写死的 default_*。
    """
    th = (cfg or {}).get("thresholds", {}) or {}
    fe, fx = th.get("fixed_enter"), th.get("fixed_exit")
    if fe is not None and fx is not None:
        return float(fe), float(fx)
    if th.get("from_pregame", True):
        return from_baseline(cfg)
    return float(th.get("default_enter", 62.0)), float(th.get("default_exit", 56.0))
