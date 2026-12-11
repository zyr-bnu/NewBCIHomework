"""计分：四分量模型与骰点映射。

    P = 0.45·Q + 0.35·D + 0.12·S + 0.08·R

四个分量分别对应四种可训练的能力：
    Q 水平  —— 你有多专注
    D 持续  —— 你保持了多久
    S 稳定  —— 你稳不稳
    R 收官  —— 你收得漂不漂亮

实现要点（相对文档的两处细化，都是跑数据后才发现的）
--------------------------------------------------
1. R 的评估窗口取「首次跌破 θ_exit 那一刻」往前 1 秒，而不是「检定结束
   （含 0.6 s 驻留确认）那一刻」往前 1 秒。因为驻留确认期本身就是专注度
   已经掉下去之后的部分，把它计入收官窗口，会让所有正常退出都被判成
   「收得太急」，R 分量就失效了。

2. S 先对时间做一次线性去趋势，再算残差标准差。检定窗口开头必然包含
   一段从 θ_enter 爬到峰值的上升段，这段斜坡会让原始标准差异常大，
   于是 S 恒为 0——但「缓慢爬升」并不是不稳定，「抖动」才是。去趋势后
   S 度量的是叠加在趋势上的高频抖动，这才是这个分量想表达的东西。

3. Q 的分母是「专注锚点 − θ_exit」而不是「100 − θ_exit」。归一化把个人的
   专注锚点钉在 75 分，再往上只是指数饱和的虚荣分；拿 100 当满分会让
   Q 永远摸到 0.4 上下，p 也就被压在 0.6 以下——骰点只剩 4、5 两档。
   改成以 75 为 1.0，Q 才是「离自己的专注水平还有多远」的真实比例。
"""

from __future__ import annotations

from typing import Iterable

import numpy as np

# 骰点分段（p 的累计切点）。默认宽松一档：4→5 的门槛从 0.62 降到 0.58，
# 5→6 从 0.78 降到 0.74。切点可在 config.fsm.dice_cuts 里改。
DICE_THRESHOLDS = (0.12, 0.26, 0.42, 0.58, 0.74)
WEIGHTS = {"q": 0.45, "d": 0.35, "s": 0.12, "r": 0.08}

LABELS = {1: "检定失败", 2: "勉强", 3: "合格", 4: "良好", 5: "优秀", 6: "完美"}


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return float(max(lo, min(hi, x)))


def compute(buf: list[tuple[float, float, bool]], t_start: float, t_end: float,
            cross_t: float, th_enter: float, th_exit: float,
            t_min: float, t_max: float, sigma_ref: float = 10.0,
            q_hi: float = 100.0,
            cuts: Iterable[float] | None = None) -> dict:
    """buf: [(t, a, valid)]；cross_t: 首次跌破 θ_exit 的时刻。

    q_hi: Q 分量记满分的专注度（一般传专注锚点 75）。只影响 Q，不影响
          谁会被判成「有效」——阈值仍然是 th_enter / th_exit。
    cuts: 骰点前缀和切点，默认 DICE_THRESHOLDS。
    """
    valid = [(t, a) for (t, a, ok) in buf if ok]
    duration = max(0.0, t_end - t_start)

    if not valid:
        return {"ok": False, "p": 0.0, "dice": 1, "q": 0.0, "d": 0.0, "s": 0.0, "r": 0.0,
                "duration": duration, "reason": "no_valid_sample"}

    a_arr = np.array([a for _, a in valid], dtype=float)
    t_arr = np.array([t for t, _ in valid], dtype=float)
    denom = max(1e-6, q_hi - th_exit)
    q = float(np.mean(np.clip((a_arr - th_exit) / denom, 0.0, 1.0)))

    d = _clamp((duration - t_min) / max(1e-6, t_max - t_min))

    # 稳定度：去趋势后的残差标准差，量的是抖动而不是爬升
    if a_arr.size >= 4:
        tt = t_arr - t_arr[0]
        shape = np.polyfit(tt, a_arr, 1)
        resid = a_arr - np.polyval(shape, tt)
    else:
        resid = a_arr - a_arr.mean()
    sigma = float(np.std(resid))
    s = 1.0 - _clamp(sigma / max(1e-6, sigma_ref))

    win = [a for (t, a) in valid if cross_t - 1.0 <= t <= cross_t + 1e-6]
    a_last = float(np.mean(win)) if win else float(a_arr[-1])
    span = max(1e-6, th_enter - th_exit)
    r = _clamp((a_last - th_exit) / span)

    p = WEIGHTS["q"] * q + WEIGHTS["d"] * d + WEIGHTS["s"] * s + WEIGHTS["r"] * r
    steps = tuple(cuts) if cuts else DICE_THRESHOLDS
    dice = 1 + sum(1 for th in steps if p >= th)

    return {
        "ok": True,
        "p": round(p, 4),
        "dice": int(dice),
        "q": round(q, 3),
        "d": round(d, 3),
        "s": round(s, 3),
        "r": round(r, 3),
        "a_last": round(a_last, 1),
        "duration": round(duration, 2),
        "n_valid": len(valid),
        "reason": None,
    }


def diagnose(scores: dict) -> dict:
    """取相对最弱的一项，生成一句可执行的改进建议。"""
    pairs = [
        ("d", "保持时间不足，试着在检定中多坚持两秒"),
        ("q", "专注水平偏低，试着排除干扰后再开始"),
        ("s", "波动太大，比起用力，更需要稳住"),
        ("r", "收得太急，退出前再稳住一秒可以多拿一分"),
    ]
    weakest = min(pairs, key=lambda kv: scores.get(kv[0], 0.0))
    return {"component": weakest[0], "text": weakest[1], "label": LABELS[scores.get("dice", 1)]}


def dice_label(dice: int) -> str:
    return LABELS.get(dice, "")
