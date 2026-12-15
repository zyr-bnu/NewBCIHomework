"""左右手运动想象（MI）解码：C3/C4 的 μ/β 事件相关去同步（ERD）。

为什么不再用专注度
------------------
专注度 `a` 来自 F3/F4 的 EI = ln β − ln(α+θ)，回答的是「此刻有多投入」，
与「在想哪只手」没有一一对应关系。拿 `1 − a/100` 当想象成功判据，本质上
仍然是注意力的解码，只是换了个阈值。

这里改用运动想象本身的生理指标：

    想象左手 → 对侧右半球感觉运动区（C4）的 μ(8–13 Hz) / β(13–30 Hz) 功率下降；
    想象右手 → 对侧左半球（C3）的 μ/β 功率下降。

对每个频带取对数偏侧比

    li_b = ln(P_C3,b / P_C4,b)

左手想象时 C4 被抑制得更狠 → C3/C4 变大 → li_b 增大；右手想象相反。
α 与 β 两带按权重合并成单一分数 `li`。

基线校准
--------
基线流程里的 rest / mi_left / mi_right 三段各有一串 li。用它定三件事：
  rest_li   静息偏置（有人天生 C3/C4 功率不对称，必须先减掉）
  left_rel  左手段相对静息的中位数（生理上应为正）
  right_rel 右手段相对静息的中位数（生理上应为负）

判定用两者的中点做边界、半间距做置信尺度；方向由本次基线学出来
（即便 C3/C4 接反或个体反向，也按基线标定的「左手模式」解码，不会静默失效）。

本模块只用标准库：pregame 也要复用其中的校准函数。
"""

from __future__ import annotations

import math
from typing import Optional

EPS = 1e-12


def _channel(ch_bands: dict, name: str) -> dict:
    if not ch_bands:
        return {}
    for k, v in ch_bands.items():
        if str(k).strip().upper() == name:
            return v or {}
    return {}


def _power(d: dict, band: str) -> float:
    try:
        return float(d.get(band, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def band_laterality(ch_bands: Optional[dict]) -> Optional[dict]:
    """单窗 C3/C4 对数偏侧比（ln(C3/C4)）。缺导或功率非正 → None。"""
    ch_bands = ch_bands or {}
    c3, c4 = _channel(ch_bands, "C3"), _channel(ch_bands, "C4")
    if not c3 or not c4:
        return None
    out: dict = {"alpha": None, "beta": None}
    for band in ("alpha", "beta"):
        p3, p4 = _power(c3, band), _power(c4, band)
        if p3 > EPS and p4 > EPS:
            out[band] = math.log(p3 / p4)
    if out["alpha"] is None and out["beta"] is None:
        return None
    return out


def combine_li(lat: dict, w_alpha: float = 0.5, w_beta: float = 0.5) -> float:
    """按可用频带重新归一化权重后合并偏侧比。"""
    acc, tot = 0.0, 0.0
    a, b = lat.get("alpha"), lat.get("beta")
    if a is not None and w_alpha > 0:
        acc += w_alpha * a
        tot += w_alpha
    if b is not None and w_beta > 0:
        acc += w_beta * b
        tot += w_beta
    return acc / tot if tot > 0 else 0.0


def _median(xs: list[float]) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    return float(s[n // 2]) if n % 2 else 0.5 * float(s[n // 2 - 1] + s[n // 2])


def _stage_li(bands: dict, stage: str,
              w_alpha: float, w_beta: float) -> list[float]:
    """从 pregame 的 bands 结构里抽出该段逐窗合并 li。"""
    sb = (bands or {}).get(stage) or {}
    c3 = sb.get("C3") or {}
    c4 = sb.get("C4") or {}
    a3, a4 = c3.get("alpha") or [], c4.get("alpha") or []
    b3, b4 = c3.get("beta") or [], c4.get("beta") or []
    n_a = min(len(a3), len(a4))
    n_b = min(len(b3), len(b4))
    out: list[float] = []
    for i in range(max(n_a, n_b)):
        lat: dict = {}
        if i < n_a:
            p3, p4 = float(a3[i]), float(a4[i])
            if p3 > EPS and p4 > EPS:
                lat["alpha"] = math.log(p3 / p4)
        if i < n_b:
            p3, p4 = float(b3[i]), float(b4[i])
            if p3 > EPS and p4 > EPS:
                lat["beta"] = math.log(p3 / p4)
        if lat:
            out.append(combine_li(lat, w_alpha, w_beta))
    return out


def calibrate_from_bands(bands: dict, w_alpha: float = 0.5,
                         w_beta: float = 0.5, min_n: int = 5) -> dict:
    """用基线的 rest / mi_left / mi_right 三段频带功率定 MI 解码校准。"""
    rest = _stage_li(bands, "rest", w_alpha, w_beta)
    left = _stage_li(bands, "mi_left", w_alpha, w_beta)
    right = _stage_li(bands, "mi_right", w_alpha, w_beta)
    n = {"rest": len(rest), "left": len(left), "right": len(right)}
    if len(rest) < min_n or len(left) < min_n or len(right) < min_n:
        return {"ready": False, "reason": "insufficient_windows", "n": n}

    rest_li = float(_median(rest))
    left_rel = float(_median(left)) - rest_li
    right_rel = float(_median(right)) - rest_li
    half = abs(left_rel - right_rel) / 2.0
    return {
        "ready": True,
        "rest_li": round(rest_li, 4),
        "left_rel": round(left_rel, 4),
        "right_rel": round(right_rel, 4),
        "mid_rel": round(0.5 * (left_rel + right_rel), 4),
        "half_sep": round(half, 4),
        "orientation": 1 if left_rel >= right_rel else -1,
        "n": n,
    }


class MIDecoder:
    """在线 MI 解码器：吃 `ch_bands`，吐方向与证据分数。

    方向约定与前端 `promptDir` 一致：`-1` = 左手，`+1` = 右手，`0` = 未定。
    """

    def __init__(self, cfg: Optional[dict] = None):
        c = dict(cfg or {})
        self.w_alpha = float(c.get("w_alpha", 0.5))
        self.w_beta = float(c.get("w_beta", 0.5))
        self.min_sep = float(c.get("min_sep", 0.05))
        self.margin_frac = float(c.get("margin_frac", 0.25))
        self.ema_alpha = float(c.get("ema_alpha", 0.6))
        self.calibrated = False
        self.calib: dict = {}
        self._ema: Optional[float] = None
        self._last: dict = self._blank(ok=False)
        self.set_calibration(c.get("calib") or {})

    def _blank(self, ok: bool = False) -> dict:
        return {"ok": ok, "dir": 0, "score": 0.0, "li": None,
                "calibrated": self.calibrated}

    def set_calibration(self, cal: Optional[dict]) -> None:
        cal = dict(cal or {})
        if not cal.get("ready"):
            self.calib = {"rest_li": 0.0, "left_rel": 0.0, "right_rel": 0.0,
                          "mid_rel": 0.0, "half_sep": 0.0, "orientation": 1}
            self.calibrated = False
        else:
            self.calib = {
                "rest_li": float(cal.get("rest_li", 0.0) or 0.0),
                "left_rel": float(cal.get("left_rel", 0.0) or 0.0),
                "right_rel": float(cal.get("right_rel", 0.0) or 0.0),
                "mid_rel": float(cal.get("mid_rel", 0.0) or 0.0),
                "half_sep": float(cal.get("half_sep", 0.0) or 0.0),
                "orientation": int(cal.get("orientation", 1) or 1),
            }
            self.calibrated = True
        self._ema = None
        self._last = self._blank(ok=False)

    def reset(self) -> None:
        self._ema = None
        self._last = self._blank(ok=False)

    def margin(self) -> float:
        return max(self.min_sep, self.margin_frac * abs(self.calib.get("half_sep", 0.0)))

    @property
    def state(self) -> dict:
        return dict(self._last)

    def update(self, ch_bands: Optional[dict]) -> dict:
        lat = band_laterality(ch_bands)
        if lat is None:
            self._ema = None
            self._last = self._blank(ok=False)
            return self.state

        li = combine_li(lat, self.w_alpha, self.w_beta)
        if self._ema is None:
            self._ema = li
        else:
            a = max(0.0, min(1.0, self.ema_alpha))
            self._ema += a * (li - self._ema)

        z = self._ema - self.calib["rest_li"]
        s = (z - self.calib["mid_rel"]) * self.calib["orientation"]
        mg = self.margin()
        if s >= mg:
            d = -1                     # 左手
        elif s <= -mg:
            d = 1                      # 右手
        else:
            d = 0
        self._last = {
            "ok": True,
            "dir": d,
            "score": round(s, 4),
            "li": round(li, 4),
            "li_alpha": round(lat["alpha"], 4) if lat.get("alpha") is not None else None,
            "li_beta": round(lat["beta"], 4) if lat.get("beta") is not None else None,
            "ema": round(self._ema, 4),
            "margin": round(mg, 4),
            "calibrated": self.calibrated,
            "orientation": self.calib["orientation"],
        }
        return self.state

    def info(self) -> dict:
        return {"calibrated": self.calibrated, **self.calib,
                "margin": round(self.margin(), 4)}
