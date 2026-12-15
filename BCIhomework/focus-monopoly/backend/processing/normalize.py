"""把无量纲的 EI 映射到稳定的 0–100 专注度。

映射采用「校准锚定的分段线性」：
- 静息锚点 → 40 分
- 专注锚点 → 75 分
- 高于专注锚点用指数饱和，避免「越用力分越高」的失控
- 低于静息锚点线性压到 0

选线性而非 logistic，是为了可解释性：玩家问「为什么这次低 5 分」，
能给出「β/(α+θ) 低了 0.12」这样的确定回答。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# 两条锚点在 0–100 上的落点。阈值（θ进 / θ出）就按这条线取比例，
# 所以基线一跑完，阈值也就固定下来了——中途不再随信号漂移。
REST_SCORE = 40.0
FOCUS_SCORE = 75.0

# 专注锚点必须真的高于静息锚点。合法基线经 summarize 写出的两个锚点之间
# 至少隔着两段 margin（>=0.30），这里用更宽松的 0.05 只挡「反向 / 挤成一点」
# 的坏值；一旦方向反了，to_score 就会变成「EI 越高分越低」。
MIN_ANCHOR_GAP = 0.05

DEFAULT_EI_REST = -1.20
DEFAULT_EI_FOCUS = 0.20


@dataclass
class Normalizer:
    ei_rest: float = DEFAULT_EI_REST
    ei_focus: float = DEFAULT_EI_FOCUS
    sd_rest: float = 0.25
    sd_focus: float = 0.20
    calibrated: bool = False

    def __post_init__(self) -> None:
        # 反向锚点（ei_focus <= ei_rest）会让「越专注分越低」。宁可回落
        # 默认标称锚点并标成未校准，也不能把反向标尺套到被试头上。
        if (not (math.isfinite(self.ei_rest) and math.isfinite(self.ei_focus))
                or self.ei_focus - self.ei_rest < MIN_ANCHOR_GAP):
            self.ei_rest, self.ei_focus = DEFAULT_EI_REST, DEFAULT_EI_FOCUS
            self.calibrated = False

    def to_score(self, ei: float) -> float:
        e_rest, e_focus = self.ei_rest, self.ei_focus
        if e_focus - e_rest < MIN_ANCHOR_GAP:
            e_focus = e_rest + MIN_ANCHOR_GAP

        if ei <= e_rest:
            span = max(2.0 * self.sd_rest, 0.05)
            a = REST_SCORE * (ei - (e_rest - span)) / span
        elif ei <= e_focus:
            a = REST_SCORE + (FOCUS_SCORE - REST_SCORE) * (ei - e_rest) / (e_focus - e_rest)
        else:
            k = max(2.0 * self.sd_focus, 0.05)
            a = FOCUS_SCORE + (100.0 - FOCUS_SCORE) * (1.0 - math.exp(-(ei - e_focus) / k))

        return float(max(0.0, min(100.0, a)))

    def to_dict(self) -> dict:
        return {
            "ei_rest": round(self.ei_rest, 4),
            "ei_focus": round(self.ei_focus, 4),
            "sd_rest": round(self.sd_rest, 4),
            "sd_focus": round(self.sd_focus, 4),
            "calibrated": self.calibrated,
        }
