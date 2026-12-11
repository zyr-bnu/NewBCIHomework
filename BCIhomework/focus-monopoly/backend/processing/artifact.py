"""伪迹检测。

这是整个项目最容易被低估的一环：额区的高频功率在咬牙、眨眼时会暴涨，
而高频功率正是「专注」指标的分子。不处理的话，游戏会奖励咬牙。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy import signal as sps

from . import trapz


@dataclass
class ArtifactReport:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    amp_ratio: float = 0.0      # 幅值超限样本比例
    slope_ratio: float = 0.0    # 斜率超限比例
    line_ratio: float = 0.0     # 50 Hz 功率占比
    flat_ratio: float = 0.0     # 平线通道比例
    hf_ratio: float = 0.0       # 30–45 Hz 占总功率比（肌电）

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "amp_ratio": round(self.amp_ratio, 3),
            "line_ratio": round(self.line_ratio, 3),
            "flat_ratio": round(self.flat_ratio, 3),
            "hf_ratio": round(self.hf_ratio, 3),
        }


def detect(win: np.ndarray, fs: float, cfg: dict | None = None) -> ArtifactReport:
    """win 形状 (n_ch, n_samples)，返回伪迹报告。"""
    cfg = cfg or {}
    amp_thr = float(cfg.get("amp_uv", 100.0))
    slope_thr = float(cfg.get("slope_uv_per_ms", 20.0))
    line_thr = float(cfg.get("line_ratio_max", 0.30))
    hf_thr = float(cfg.get("hf_ratio_max", 0.35))
    flat_var = float(cfg.get("flat_var_uv2", 1.0))
    line_f = float(cfg.get("line_freq", 50.0))

    rep = ArtifactReport(ok=True)
    if win.size == 0:
        rep.ok = False
        rep.reasons.append("empty")
        return rep

    over = np.abs(win) > amp_thr
    rep.amp_ratio = float(over.mean())
    if rep.amp_ratio > 0.02:
        rep.ok = False
        rep.reasons.append("amplitude")

    dt_ms = 1000.0 / fs
    slope = np.abs(np.diff(win, axis=1)) / max(dt_ms, 1e-6)
    rep.slope_ratio = float((slope > slope_thr).mean()) if slope.size else 0.0
    if rep.slope_ratio > 0.01:
        rep.ok = False
        rep.reasons.append("slope")

    flat = float((np.var(win, axis=1) < flat_var).mean())
    rep.flat_ratio = flat
    if flat > 0.0:
        rep.ok = False
        rep.reasons.append("flat_channel")

    # 工频与高频占比：取通道平均谱
    n = win.shape[1]
    nperseg = int(min(n, max(64, fs)))
    freqs, pxx = sps.welch(win.mean(axis=0), fs=fs, nperseg=nperseg,
                           noverlap=nperseg // 2, window="hann")
    total = float(trapz(pxx, freqs)) + 1e-12

    line_mask = (freqs >= line_f - 1.5) & (freqs <= line_f + 1.5)
    rep.line_ratio = float(trapz(pxx[line_mask], freqs[line_mask])) / total if line_mask.any() else 0.0
    if rep.line_ratio > line_thr:
        rep.ok = False
        rep.reasons.append("line_noise")

    hf_mask = (freqs >= 30) & (freqs <= 45)
    rep.hf_ratio = float(trapz(pxx[hf_mask], freqs[hf_mask])) / total if hf_mask.any() else 0.0
    if rep.hf_ratio > hf_thr:
        rep.ok = False
        rep.reasons.append("muscle")

    return rep
