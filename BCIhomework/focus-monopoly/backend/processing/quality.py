"""信号质量指数 SQI（0–100）。

SQI 不只是用来丢坏数据，更重要的是在界面上诚实地告诉玩家「现在信号不好」。
让玩家以为自己突然不专注了，比让他知道电极松了要糟糕得多。
"""

from __future__ import annotations

from .artifact import ArtifactReport


def compute_sqi(rep: ArtifactReport) -> float:
    i_amp = min(1.0, rep.amp_ratio / 0.05)
    i_line = min(1.0, rep.line_ratio / 0.30)
    i_flat = min(1.0, rep.flat_ratio / 0.25)
    i_hf = min(1.0, rep.hf_ratio / 0.45)
    i_slope = min(1.0, rep.slope_ratio / 0.02)

    sqi = 100.0 - 35 * i_amp - 25 * i_line - 20 * i_flat - 10 * i_hf - 10 * i_slope
    return float(max(0.0, min(100.0, sqi)))


SQI_UNUSABLE = 40.0


def is_usable(sqi: float) -> bool:
    return sqi >= SQI_UNUSABLE
