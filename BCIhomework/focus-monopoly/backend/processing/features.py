"""特征提取：频带功率与参与度指数。"""

from __future__ import annotations

import numpy as np
from scipy import signal as sps

from . import trapz

BANDS = {
    "delta": (1.0, 4.0),
    "theta": (4.0, 8.0),
    "alpha": (8.0, 13.0),
    "beta": (13.0, 30.0),
    "gamma": (30.0, 45.0),
}


def band_powers(win: np.ndarray, fs: float) -> dict[str, float]:
    """单通道一维窗口 → 各频带绝对功率。"""
    if win.size < 8:
        return {k: 0.0 for k in BANDS}

    nperseg = int(min(win.size, max(64, fs)))
    freqs, pxx = sps.welch(win, fs=fs, nperseg=nperseg, noverlap=nperseg // 2,
                           window="hann", detrend="constant")

    out = {}
    for name, (lo, hi) in BANDS.items():
        mask = (freqs >= lo) & (freqs < hi)
        out[name] = float(trapz(pxx[mask], freqs[mask])) if mask.any() else 0.0
    return out


def engagement_index(p: dict[str, float]) -> float:
    """Pope 参与度指数的对数形式：ln(β) − ln(α + θ)。

    取对数有两个作用：让分布更接近正态；抑制个体间绝对功率量级的差异。
    """
    beta = max(p.get("beta", 0.0), 1e-12)
    alpha = max(p.get("alpha", 0.0), 0.0)
    theta = max(p.get("theta", 0.0), 0.0)
    return float(np.log(beta) - np.log(alpha + theta + 1e-12))


def theta_beta_ratio(p: dict[str, float]) -> float:
    """θ/β 比值，与注意呈负相关。用于交叉验证 EI 的可信度。"""
    beta = max(p.get("beta", 0.0), 1e-12)
    return float(p.get("theta", 0.0) / beta)


def average_bands(win_multi: np.ndarray, fs: float) -> dict[str, float]:
    """多通道窗口 (n_ch, n) → 通道平均频带功率。"""
    acc = {k: 0.0 for k in BANDS}
    n = win_multi.shape[0]
    if n == 0:
        return acc
    for i in range(n):
        p = band_powers(win_multi[i], fs)
        for k in acc:
            acc[k] += p[k] / n
    return acc
