"""预处理：带通、陷波、重参考。

采用「流式因果滤波」而非离线 filtfilt——因为要边采边算，不能等整段数据。
代价是有固定群延迟（约 8 ms @ 4 阶 Butterworth, 250 Hz），可以接受。
"""

from __future__ import annotations

import numpy as np
from scipy import signal as sps


class StreamingFilter:
    """多通道 IIR 级联：带通 → 陷波，保持跨帧状态。"""

    def __init__(self, fs: float, low: float = 0.5, high: float = 45.0,
                 notch: float = 50.0, order: int = 4, notch_q: float = 30.0):
        self.fs = fs
        nyq = fs / 2.0
        hi = min(high / nyq, 0.95)
        lo = max(low / nyq, 0.001)
        self.sos_band = sps.butter(order, [lo, hi], btype="bandpass", output="sos")

        b, a = sps.iirnotch(w0=min(notch / nyq, 0.95), Q=notch_q) \
            if notch < nyq * 0.95 else (np.array([1.0]), np.array([1.0]))
        self.sos_notch = sps.tf2sos(b, a)

        self._zi_band = None
        self._zi_notch = None
        self.n_ch = 0

    def _init_state(self, n_ch: int) -> None:
        # sosfilt 沿 axis=1 滤波时，zi 的形状必须是 (n_sections, n_ch, 2)——
        # 写成 (n_sections, 2, n_ch) 会直接抛 ValueError，这是 raw 路径此前
        # 一直跑不通的原因。
        self.n_ch = n_ch
        self._zi_band = np.zeros((self.sos_band.shape[0], n_ch, 2))
        self._zi_notch = np.zeros((self.sos_notch.shape[0], n_ch, 2))

    def apply(self, x: np.ndarray) -> np.ndarray:
        """x 形状 (n_ch, n_samples) → 同形状滤波结果。"""
        if x.size == 0:
            return x
        if self._zi_band is None or self.n_ch != x.shape[0]:
            self._init_state(x.shape[0])

        y, self._zi_band = sps.sosfilt(self.sos_band, x, axis=1, zi=self._zi_band)
        y, self._zi_notch = sps.sosfilt(self.sos_notch, y, axis=1, zi=self._zi_notch)
        return y

    def reset(self) -> None:
        self._zi_band = None
        self._zi_notch = None


def re_reference(x: np.ndarray, labels: list[str],
                 ref_labels: tuple[str, ...] = ("A1", "A2")) -> np.ndarray:
    """乳突／耳垂平均参考。找不到参考道时原样返回。"""
    idx = [labels.index(lb) for lb in ref_labels if lb in labels]
    if not idx:
        return x
    ref = x[idx, :].mean(axis=0, keepdims=True)
    return x - ref


def downsample(x: np.ndarray, fs_in: float, fs_out: float) -> tuple[np.ndarray, float]:
    if fs_out >= fs_in:
        return x, fs_in
    factor = int(round(fs_in / fs_out))
    if factor <= 1:
        return x, fs_in
    return sps.decimate(x, factor, axis=1, ftype="iir", zero_phase=True), fs_in / factor
