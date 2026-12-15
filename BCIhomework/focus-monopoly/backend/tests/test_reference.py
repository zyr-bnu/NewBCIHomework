"""参考电极链路自检（不需要设备）。

覆盖：
  - 通道名归一（-AVG / REF / 小写）与 re_reference 的匹配
  - 乳突 M1/M2 与耳垂 A1/A2 的优先级
  - judge_reference 逐路判脏（只脏一只耳夹）、贴轨、宽带异常
  - SignalProcessor auto 判定期间不出窗、脏参考跳过重参考
  - 找不到 F3/F4 的回退不把参考导混进 EI
  - BDF 带 -AVG 后缀的通道名也能正确选道/出 C3/C4

    python -m backend.tests.test_reference
"""

from __future__ import annotations

import sys

import numpy as np

from ..acquisition.base import Frame
from ..processing.preprocess import canon_label, re_reference
from ..processing.processor import SignalProcessor, judge_reference

FAILS: list[str] = []


def chk(name: str, cond: bool, got=None) -> None:
    tail = "" if got is None or (isinstance(got, str) and got == "") else f": {got}"
    print(f"{'✓' if cond else '✗'} {name}{tail}")
    if not cond:
        FAILS.append(name)


def _sin(n: int, fs: float, comps: list[tuple[float, float]]) -> np.ndarray:
    t = np.arange(n) / fs
    out = np.zeros(n)
    for freq, amp in comps:
        out += amp * np.sin(2 * np.pi * freq * t)
    return out


def _band(rows: list[np.ndarray]) -> np.ndarray:
    return np.vstack(rows)


def test_names():
    print("\n[1] 通道名归一")
    cases = {
        "F3-AVG": "f3",
        "F3 REF": "f3",
        "c4_avg": "c4",
        "A1-AVG": "a1",
        " M2.REF ": "m2",
        "O2": "o2",
    }
    got = {k: canon_label(k) for k in cases}
    chk("AVG/REF/小写/空白都归一", all(got[k] == v for k, v in cases.items()), got)


def test_re_reference():
    print("\n[2] 重参考的通道匹配")
    x = np.arange(24.0).reshape(8, 3)
    plain = ["A1", "A2", "F3", "F4", "C3", "C4", "O1", "O2"]
    suffix = [f"{n}-AVG" for n in plain]
    lower = [n.lower() for n in plain]

    y_plain = re_reference(x, plain)
    y_suffix = re_reference(x, suffix)
    y_lower = re_reference(x, lower)

    expected_row2 = x[2] - 0.5 * (x[0] + x[1])
    chk("纯 A1/A2 被减去", np.allclose(y_plain[2], expected_row2), y_plain[2])
    chk("-AVG 后缀同样被减去", np.allclose(y_suffix, y_plain))
    chk("小写标签同样被减去", np.allclose(y_lower, y_plain))

    mastoid = ["M1", "M2", "F3", "F4", "C3", "C4", "O1", "O2"]
    y_m = re_reference(x, mastoid)
    chk("M1/M2 也能作为参考", np.allclose(y_m[2], expected_row2), y_m[2])

    both = ["M1", "M2", "A1", "A2", "F3", "F4", "C3", "C4"]
    y_both = re_reference(x, both)
    exp_both = x[4] - 0.5 * (x[2] + x[3])
    chk("同时有耳垂/乳突时优先 A1/A2", np.allclose(y_both[4], exp_both), y_both[4])

    no_ref = ["F3", "F4", "C3", "C4"]
    y_none = re_reference(x[:4] + 0.0, no_ref)
    chk("没有参考导时原样返回", np.array_equal(y_none, x[:4]))


def test_judge():
    print("\n[3] 参考质量判定")
    fs = 256.0
    n = int(2 * fs)
    eeg_rows = [_sin(n, fs, [(10, 20), (50, 20)]) for _ in range(6)]
    labels = ["A1", "A2", "F3", "F4", "C3", "C4", "O1", "O2"]

    clean = _band([_sin(n, fs, [(50, 20)]), _sin(n, fs, [(50, 20)])] + eeg_rows)
    ok, ref_amp, eeg_amp = judge_reference(clean, labels, fs)
    chk("干净参考可用", ok, (round(ref_amp, 1), round(eeg_amp, 1)))

    # 只脏一只耳夹：均值约 57.5（<3×20），但逐路最坏 95（>60）必须判脏
    dirty = _band([_sin(n, fs, [(50, 20)]), _sin(n, fs, [(50, 95)])] + eeg_rows)
    ok, ref_amp, eeg_amp = judge_reference(dirty, labels, fs)
    chk("只脏一只耳夹也能判出（逐路 max）", not ok and ref_amp > 3 * eeg_amp,
        (round(ref_amp, 1), round(eeg_amp, 1)))

    # 同样用带后缀/小写的标签时判定一致 → 与 re_reference 同一套匹配
    ok2, _, _ = judge_reference(dirty, [f"{x.lower()}-AVG" for x in labels], fs)
    chk("后缀/小写标签判定一致", not ok2)

    rail = _band([np.full(n, 7400.0), np.full(n, 7400.0)] + eeg_rows)
    ok, ref_amp, _ = judge_reference(rail, labels, fs)
    chk("参考导贴轨判脏", not ok, round(ref_amp, 1))

    rng = np.random.default_rng(3)
    noisy = _band([rng.normal(0, 800, n), rng.normal(0, 800, n)] + eeg_rows)
    ok, _, _ = judge_reference(noisy, labels, fs)
    chk("参考导宽带异常判脏", not ok)

    ok, _, _ = judge_reference(clean[2:], labels[2:], fs)
    chk("没有参考导时默认可用", ok)


def _frames(sig: np.ndarray, labels: list[str], fs: float = 256.0):
    n = sig.shape[1] // 256
    for i in range(n):
        yield Frame(t0=float(i), fs=fs, labels=labels,
                    channels=sig[:, i * 256:(i + 1) * 256])


def test_processor_clean_and_suffix():
    print("\n[4] SignalProcessor auto：干净参考 + -AVG 通道名")
    fs = 256.0
    n = 256 * 3
    common = _sin(n, fs, [(10, 30)])
    eeg = {
        "F3": common + _sin(n, fs, [(20, 8)]),
        "F4": common + _sin(n, fs, [(20, 8)]),
        "C3": common + _sin(n, fs, [(12, 6)]),
        "C4": common + _sin(n, fs, [(12, 6)]),
        "O1": common + _sin(n, fs, [(5, 4)]),
        "O2": common + _sin(n, fs, [(5, 4)]),
    }
    labels = [f"{x}-AVG" for x in
              ["A1", "A2", "F3", "F4", "C3", "C4", "O1", "O2"]]
    sig = _band([common, common] + [eeg[k] for k in
                                   ("F3", "F4", "C3", "C4", "O1", "O2")])

    proc = SignalProcessor({"reference": "auto", "primary_channels": ["F3", "F4"]})
    out = [proc.push(f) for f in _frames(sig, labels, fs)]
    chk("auto 判定首帧不出窗", out[0] is None)
    chk("判定为使用平均参考", proc._ref_use is True, proc.ref_note)
    chk("-AVG 标签仍选中 F3/F4", proc.primary_used == ["F3-AVG", "F4-AVG"],
        proc.primary_used)
    chk("-AVG 标签仍选中 C3/C4",
        proc._mi_idx == {"c3": 4, "c4": 5}, proc._mi_idx)
    chk("QC 排除 A1/A2", proc._qc_idx == [2, 3, 4, 5, 6, 7], proc._qc_idx)
    sample = next((x for x in out if x is not None), None)
    chk("判定后能出有效窗", sample is not None and sample.ei == sample.ei)
    chk("试次带 C3/C4 频带",
        sample is not None and set(sample.ch_bands) == {"C3", "C4"},
        None if sample is None else list(sample.ch_bands))


def test_processor_dirty():
    print("\n[5] SignalProcessor auto：脏参考跳过重参考")
    fs = 256.0
    n = 256 * 3
    labels = ["A1", "A2", "F3", "F4", "C3", "C4", "O1", "O2"]
    eeg_row = _sin(n, fs, [(10, 20), (50, 20)])
    sig = _band([
        _sin(n, fs, [(50, 20)]),
        _sin(n, fs, [(50, 120)]),
        eeg_row, eeg_row,
        _sin(n, fs, [(12, 6), (50, 20)]),
        _sin(n, fs, [(12, 6), (50, 20)]),
        eeg_row, eeg_row,
    ])
    proc = SignalProcessor({"reference": "auto", "primary_channels": ["F3", "F4"]})
    out = [proc.push(f) for f in _frames(sig, labels, fs)]
    chk("判定为跳过重参考", proc._ref_use is False)
    chk("日志说明跳过原因", "已跳过平均参考" in proc.ref_note, proc.ref_note)
    chk("跳过重参考仍能出窗且 EI 有效", any(
        x is not None and x.ei == x.ei for x in out))


def test_fallback_excludes_refs():
    print("\n[6] 找不到 F3/F4 时的回退")
    labels = ["A1", "A2", "X3", "X4", "X5", "X6", "O1", "O2"]
    proc = SignalProcessor({"reference": "off", "primary_channels": ["F3", "F4"]})
    sig = np.ones((8, 256), dtype=float)
    proc.push(Frame(t0=0.0, fs=256.0, channels=sig, labels=labels))
    chk("回退选道排除 A1/A2", proc._idx == [2, 3, 4, 5, 6, 7], proc._idx)
    chk("回退 QC 排除 A1/A2", proc._qc_idx == [2, 3, 4, 5, 6, 7], proc._qc_idx)


def main() -> int:
    test_names()
    test_re_reference()
    test_judge()
    test_processor_clean_and_suffix()
    test_processor_dirty()
    test_fallback_excludes_refs()
    print()
    if FAILS:
        print("失败：" + "、".join(FAILS))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
