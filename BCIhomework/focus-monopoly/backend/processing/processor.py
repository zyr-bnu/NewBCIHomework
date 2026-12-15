"""信号处理管线编排：Frame → AttentionSample。

窗口 1.0 s，步长 0.25 s（4 Hz 更新），与设计文档 18.1 一致。
"""

from __future__ import annotations

from typing import Optional

import numpy as np

from ..acquisition.base import AttentionSample, Frame
from . import artifact, features, quality
from .normalize import Normalizer
from .preprocess import StreamingFilter, canon_label, re_reference


def _median3(seq: list[float]) -> float:
    if not seq:
        return 0.0
    xs = sorted(seq[-3:])
    return float(xs[len(xs) // 2])


# 保留旧名字给可能的外部引用；实现统一放在 preprocess.canon_label
_canon_label = canon_label

# 参考导联（乳突/耳垂）。在线平均参考只减这几路；QC 与回退选道也排除它们。
REF_NAMES = frozenset(("a1", "a2", "m1", "m2"))

# 参考导贴到放大器满量程附近（约 ±7487 µV）时绝不能拿来当平均参考。
REF_RAIL_UV = 7000.0


def _hz50_amp(data: np.ndarray, fs: float, f0: float = 50.0) -> np.ndarray:
    """每通道在 f0 处的正弦幅度（µV）。"""
    from scipy import signal as sps

    n = data.shape[1]
    nper = int(min(n, max(256, fs)))
    f, p = sps.welch(data, fs=fs, nperseg=nper, noverlap=nper // 2,
                     axis=1, window="hann")
    k = int(np.argmin(np.abs(f - f0)))
    return 2.0 * np.sqrt(p[:, k] * (f[1] - f[0]))


def judge_reference(data: np.ndarray, labels: list[str], fs: float,
                    ratio: float = 3.0, floor_uv: float = 5.0):
    """判断参考电极是否脏到不能用平均参考。返回 (可用, 参考幅度, 脑电幅度)。

    平均参考的隐含前提是「参考导只拾共模」。参考电极接触不良时它会拾到比
    脑电导大一个量级的工频，此时减参考等于把工频**注入**每个通道——
    真机实测：raw 里 A2 的 50 Hz 达 1177 µV，而 F3 只有 68 µV；
    重参考后 F3 的 50 Hz 涨到 817 µV，line_ratio 从 0.01 变成 0.51，
    伪迹检测把每个窗口都判成坏窗，EI 永远算不出来。

    判据用「倍率 + 绝对下限」：只靠倍率，全通道都很干净时会被底噪比值误伤。
    50 Hz 必须逐路看：A1/A2 是两个耳夹，只脏一只时它的一半仍会通过平均参考
    注入每个通道；取平均会把这个故障稀释一半。另外参考导贴轨或宽带幅度
    远大于脑电导，也不能拿来减。
    """
    ref_idx = [i for i, lb in enumerate(labels) if _canon_label(lb) in REF_NAMES]
    eeg_idx = [i for i in range(len(labels)) if i not in ref_idx]
    if not ref_idx or not eeg_idx:
        return True, 0.0, 0.0
    amp = _hz50_amp(data, fs)
    ref_amps = [float(v) for v in amp[ref_idx]]
    ref_amp = float(max(ref_amps))
    eeg_amp = float(np.median(amp[eeg_idx]))
    dirty = any(a > ratio * max(eeg_amp, 1e-9) and a > floor_uv
                for a in ref_amps)
    if not dirty:
        ref_data = data[ref_idx, :]
        rail = float(np.mean(np.abs(ref_data) >= REF_RAIL_UV)) > 0.01
        ref_rms = float(np.max(np.std(ref_data, axis=1)))
        eeg_rms = float(np.median(np.std(data[eeg_idx, :], axis=1)))
        dirty = rail or (ref_rms > 10.0 * max(eeg_rms, 1e-9) and ref_rms > 50.0)
    return (not dirty), ref_amp, eeg_amp


class SignalProcessor:
    def __init__(self, cfg: dict | None = None, normalizer: Optional[Normalizer] = None):
        cfg = cfg or {}
        self.cfg = cfg
        self.window_s = float(cfg.get("window_s", 1.0))
        self.step_s = float(cfg.get("step_s", 0.25))
        self.ema_alpha = float(cfg.get("ema_alpha", 0.25))
        self.max_step = float(cfg.get("max_step_score", 8.0))
        self.primary = cfg.get("primary_channels", ["F3", "F4"])
        # 运动想象看的导联：C3 覆盖右手、C4 覆盖左手（对侧支配）
        self.mi_channels = cfg.get("mi_channels", ["C3", "C4"])
        self.artifact_cfg = cfg.get("artifact", {})
        # 在线平均参考：auto（默认，按参考电极质量自动决定）/ on / off
        self.ref_mode = str(cfg.get("reference", "auto")).strip().lower()
        if self.ref_mode not in ("auto", "on", "off"):
            self.ref_mode = "auto"
        self._ref_use: Optional[bool] = None
        self._ref_probe: list[np.ndarray] = []
        self.ref_note = ""

        # 滤波参数：配置文件里两种写法都认（band_lo / band_low、notch / line_freq），
        # 免得改了 config 却不生效
        self.band_low = float(cfg.get("band_low", cfg.get("band_lo", 0.5)))
        self.band_high = float(cfg.get("band_high", cfg.get("band_hi", 45.0)))
        self.line_freq = float(cfg.get("line_freq", cfg.get("notch", 50.0)))

        # 归一化锚点同样从配置读，否则 config 里的 ei_rest / ei_focus 改了也不生效
        if normalizer is not None:
            self.normalizer = normalizer
        else:
            self.normalizer = Normalizer(
                ei_rest=float(cfg.get("ei_rest", -1.20)),
                ei_focus=float(cfg.get("ei_focus", 0.20)),
                sd_rest=float(cfg.get("sd_rest", 0.25)),
                sd_focus=float(cfg.get("sd_focus", 0.20)),
            )
        self.filter: Optional[StreamingFilter] = None
        self.labels: list[str] = []
        self._buf = np.zeros((0, 0))
        self._since = 0
        self._win_n = 0
        self._step_n = 0
        self._ema: Optional[float] = None
        self._recent: list[float] = []
        self._last_a = 50.0
        self._idx: list[int] = []
        self._qc_idx: list[int] = []
        self.primary_used: list[str] = []
        self._mi_idx: dict[str, int] = {}

    # ------------------------------------------------------------------
    def _ensure(self, frame: Frame) -> None:
        if self.filter is not None:
            return
        self.labels = list(frame.labels) if frame.labels else [f"CH{i}" for i in range(frame.channels.shape[0])]
        self.filter = StreamingFilter(frame.fs, **{
            k: v for k, v in {
                "low": self.band_low,
                "high": self.band_high,
                "notch": self.line_freq,
            }.items()
        })
        self._win_n = int(round(self.window_s * frame.fs))
        self._step_n = int(round(self.step_s * frame.fs))
        self._buf = np.zeros((frame.channels.shape[0], 0))
        # 换了数据源/通道表，参考质量要重新判
        self._ref_use = None
        self._ref_probe = []

        # 通道名要归一再比对：厂商 BDF 常写成 F3-AVG / F3-REF / f3，精确匹配会全部落空，
        # 落空后静默退化成"全部通道"（连 A1/A2/Cz 一起平均），EI 会被耳夹道稀释。
        want = [canon_label(p) for p in self.primary]
        canon = [canon_label(lb) for lb in self.labels]
        first: dict[str, int] = {}
        for i, name in enumerate(canon):
            first.setdefault(name, i)
        picks = [first[w] for w in want if w in first]
        # 找不到 F3/F4 时退到「全部脑电导」，但要先排除 A1/A2/M1/M2：
        # 重参考后参考导近似平线，混进平均会把 EI 稀释。
        eeg_idx = [i for i, c in enumerate(canon) if c not in REF_NAMES]
        self._idx = picks if picks else (eeg_idx if eeg_idx else list(range(len(self.labels))))
        self.primary_used = [self.labels[i] for i in self._idx] if picks else []

        # 伪迹/质量只看「真正的脑电导」。
        # re_reference 把 A1/A2 自身也减成了 (A1-A2)/2，方差趋近 0；若把它们算进
        # flat_channel，任何 raw 数据流（HID 直读或厂商转发）都会每个窗口都被判成
        # 平线坏窗，EI 永远算不出来、专注度永远停在初始值 50。
        qc = eeg_idx
        self._qc_idx = qc if qc else list(range(len(self.labels)))

        # 运动想象导联：同样走名字归一，避免 BDF 的 -AVG 后缀匹配不到
        self._mi_idx = {canon_label(name): first[canon_label(name)]
                        for name in self.mi_channels
                        if canon_label(name) in first}

    def reset(self) -> None:
        self.filter = None
        self._buf = np.zeros((0, 0))
        self._since = 0
        self._ema = None
        self._recent = []
        self.primary_used = []
        self._qc_idx = []
        self._mi_idx = {}
        self._ref_use = None
        self._ref_probe = []

    # ------------------------------------------------------------------
    def _ref_decision(self, x: np.ndarray, fs: float) -> Optional[bool]:
        """这一帧要不要做平均参考。auto 模式用开头 2 秒的数据判一次就不再变。

        返回 None 表示「还在攒判定数据」：调用方必须丢掉这段数据，
        不能先把未重参考的窗发出去（会把参考导的工频/漂移带进头两秒）。
        """
        if self.ref_mode == "on":
            return True
        if self.ref_mode == "off":
            return False
        if self._ref_use is not None:
            return self._ref_use

        self._ref_probe.append(np.array(x, dtype=float))
        have = sum(a.shape[1] for a in self._ref_probe)
        if have < int(2.0 * fs):
            return None

        data = np.concatenate(self._ref_probe, axis=1)
        ok, ref_amp, eeg_amp = judge_reference(data, self.labels, fs)
        self._ref_use = ok
        self._ref_probe = []
        if not ok:
            self.ref_note = (
                f"参考电极（A1/A2）拾到的 50 Hz 是脑电导的 "
                f"{ref_amp / max(eeg_amp, 1e-9):.0f} 倍（{ref_amp:.0f} vs {eeg_amp:.0f} µV），"
                "已跳过平均参考——减它会把工频注入所有通道。先补 A1/A2 的膏；"
                "不做重参考不影响 EI，它只用频率比值"
            )
            print(f"[processor] {self.ref_note}", flush=True)
        return ok

    # ------------------------------------------------------------------
    def push(self, frame: Frame) -> Optional[AttentionSample]:
        self._ensure(frame)
        assert self.filter is not None

        # auto 判定参考电极的 2 秒内不出窗；脏的时候不做平均参考（原因见 judge_reference）
        use_ref = self._ref_decision(frame.channels, frame.fs)
        if use_ref is None:
            return None
        x = re_reference(frame.channels, self.labels) if use_ref else frame.channels

        y = self.filter.apply(x)

        self._buf = np.concatenate([self._buf, y], axis=1) if self._buf.size else y
        self._since += y.shape[1]

        if self._buf.shape[1] < self._win_n:
            return None
        if self._since < self._step_n:
            return None
        self._since = 0

        win = self._buf[:, -self._win_n:]
        if self._buf.shape[1] > self._win_n * 3:
            self._buf = self._buf[:, -self._win_n * 2:]

        rep = artifact.detect(win[self._qc_idx, :] if self._qc_idx else win,
                              frame.fs, self.artifact_cfg)
        sqi = quality.compute_sqi(rep)
        t = frame.t0 + frame.duration

        if not rep.ok:
            # 坏窗不参与计分，专注度保持上一有效值
            return AttentionSample(t=t, a=self._last_a, sqi=sqi, bands={}, ei=float("nan"))

        sub = win[self._idx, :]
        powers = features.average_bands(sub, frame.fs)
        ei = features.engagement_index(powers)

        # 运动想象用：只算 C3/C4 两路的全频带，窗口 1 s、4 Hz 更新，
        # 每窗多两次 Welch，开销可以忽略。
        ch_bands: dict[str, dict] = {}
        for name, i in self._mi_idx.items():
            if i < win.shape[0]:
                ch_bands[name.upper()] = features.band_powers(win[i], frame.fs)
        raw = self.normalizer.to_score(ei)

        self._recent.append(raw)
        med = _median3(self._recent)
        self._ema = med if self._ema is None else self._ema + self.ema_alpha * (med - self._ema)

        # 限幅：单步变化不超过 max_step，避免单窗异常导致指标跳变
        if self._recent and abs(self._ema - self._last_a) > self.max_step:
            self._ema = self._last_a + np.sign(self._ema - self._last_a) * self.max_step

        a = float(max(0.0, min(100.0, self._ema)))
        self._last_a = a

        return AttentionSample(t=t, a=a, sqi=sqi,
                               bands={k: round(v, 3) for k, v in powers.items()},
                               ei=float(ei), ch_bands=ch_bands)

    # ------------------------------------------------------------------
    def feed_ei(self, ei: float) -> float:
        """校准用：直接把 EI 喂进归一化器。"""
        return self.normalizer.to_score(ei)
