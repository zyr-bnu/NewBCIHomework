"""真实设备工具：接触质量监视 + 现场标定。

两个模式
--------
1) watch —— 涂导电膏时用。每 0.5 s 刷新一次各导联的直流偏置、50 Hz 工频
   幅度和峰峰值，直接告诉你哪一路还没接触好。

       python -m backend.tools.calibrate_live watch

2) run   —— 电极全部合格后做标定。按「静息 60 s → 专注 90 s」采集，
   算出 EI 锚点写进 backend/config/local.json。

       python -m backend.tools.calibrate_live run --rest 60 --focus 90

判定口径（2026-12-04 修订）
--------------------------
**判据必须放在程序自己的滤波链之后。** 之前的版本直接拿未滤波的 50 Hz
幅度和直流偏置做门槛，结果把接得好好的导联全判成「差」——因为：

- 直流偏置是电极半电池电位，3 mV 量级完全正常，而处理链 0.5 Hz 高通
  会整个滤掉，它不影响 EI，不能当接触判据；
- 原始 50 Hz 幅度反映的是共模干扰（接地/参考问题），处理链里有 Q=30 的
  50 Hz 陷波，实际进 EI 的残余只剩 <1 µV，也不该用原始值卡人。

现在的口径：先跑一遍与 SignalProcessor 相同的滤波（0.5–45 Hz + 50 Hz 陷波），
再看滤波后的幅度与残余工频：

- |直流| > 6500 µV   → 贴轨（接近满量程，电极脱落/极化）
- 滤波后 rms < 1 µV  → 无信号（这一路根本没接通，或电极被短路/桥接）
- 残余 50 Hz > 10 µV 或 rms > 60 µV → 差
- 残余 50 Hz > 4 µV 或 rms > 25 µV  → 中
- 其余              → 好

参考量级：正常清醒 EEG 滤波后 5–40 µV rms。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import deque

import numpy as np

from ..acquisition.base import Frame
from ..acquisition.hid_device import CHANNELS, FS, JLEegHidAdapter
from ..processing.preprocess import StreamingFilter
from ..processing.processor import SignalProcessor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL_CFG = os.path.join(ROOT, "config", "local.json")

FULL_SCALE_UV = 7487.27

# EI 实际只用这两路，接触门槛也只卡这两路；其余导联只做参考显示
PRIMARY = ["F3", "F4"]


# --------------------------------------------------------------------------- #
# 采集封装：环形缓冲用于显示，Frame 用于喂处理链
# --------------------------------------------------------------------------- #
class LiveStream:
    """环形缓冲里存的是**滤波后**的信号；原始信号另存一份用于看直流偏置。

    这样 watch/baseline 的判定与 SignalProcessor 看到的信号完全一致，
    不会出现「原始 50 Hz 很大 → 判差，其实滤波后根本不影响 EI」的误伤。
    """

    def __init__(self, flush_samples: int = 100, filtered: bool = True):
        self.adapter = JLEegHidAdapter(flush_samples=flush_samples)
        self.keep = int(FS * 2)
        self.ring: deque[np.ndarray] = deque(maxlen=self.keep)      # 滤波后
        self.raw_ring: deque[np.ndarray] = deque(maxlen=self.keep)  # 原始
        self.filter = StreamingFilter(FS, low=0.5, high=45.0, notch=50.0) if filtered else None
        self.n_total = 0

    def open(self) -> None:
        self.adapter.open()

    def close(self) -> None:
        self.adapter.close()

    def pull(self, timeout_s: float = 0.0) -> list[Frame]:
        """取出所有已到达的 Frame，同时更新环形缓冲。"""
        out: list[Frame] = []
        deadline = time.monotonic() + timeout_s
        while True:
            f = self.adapter.poll()
            if f is not None:
                out.append(f)
                for i in range(f.n_samples):
                    self.raw_ring.append(f.channels[:, i])
                y = self.filter.apply(f.channels) if self.filter is not None else f.channels
                for i in range(y.shape[1]):
                    self.ring.append(y[:, i])
                self.n_total += f.n_samples
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.002)
        return out

    @staticmethod
    def _tail(ring: deque, seconds: float) -> np.ndarray | None:
        n = int(seconds * FS)
        if len(ring) < n:
            return None
        return np.array(list(ring)[-n:]).T        # (8, n)

    def window(self, seconds: float) -> np.ndarray | None:
        return self._tail(self.ring, seconds)

    def raw_window(self, seconds: float) -> np.ndarray | None:
        return self._tail(self.raw_ring, seconds)


# --------------------------------------------------------------------------- #
# watch
# --------------------------------------------------------------------------- #
def _hz_amp(x: np.ndarray, fs: float, hz: float) -> np.ndarray:
    """各通道在 hz 处的正弦幅度（µV）。"""
    n = x.shape[1]
    w = np.hanning(n)
    spec = np.fft.rfft(x * w, axis=1)
    freqs = np.fft.rfftfreq(n, 1.0 / fs)
    k = int(np.argmin(np.abs(freqs - hz)))
    return 2.0 * np.abs(spec[:, k]) / w.sum()


def _grade(dc: float, rms: float, res50: float, clip: float) -> str:
    """按**滤波后**的幅度判接触。

    dc    : 原始直流偏置（只看是否贴轨，正常几 mV 不影响 EI）
    rms   : 滤波后 1 s 的 rms（µV）
    res50 : 滤波后残余 50 Hz 幅度（µV）
    clip  : 原始样本里顶到满量程的比例
    """
    if clip > 0.01:
        # 削顶不是「某一路接触差」：多路同时削顶，基本就是参考/GND 回路断了，
        # 放大器输入悬空后直流漂到满量程。补导电膏没用。
        return "饱和"
    if abs(dc) > 6500:
        return "贴轨"
    if rms < 1.0:
        return "无信号"
    if res50 > 10.0 or rms > 60.0:
        return "差"
    if res50 > 4.0 or rms > 25.0:
        return "中"
    return "好"


# 判定为可用的等级；其余（饱和 / 贴轨 / 无信号 / 差）都要先处理
OK_GRADES = ("好", "中")

HINTS = {
    "饱和": "多路一起顶到满量程：先确认厂商软件的「阻抗检测」已退出；都排除了再看参考/GND 与帽子排线",
    "贴轨": "接近满量程：电极脱落或极化未稳",
    "无信号": "这一路完全没有电信号：电极没贴上 / 引线没插到底 / 该孔位坏了",
    "差": "噪声太大：补导电膏，先接好 GND 再逐导揉开",
    "中": "勉强可用，50 Hz 或幅度偏高",
}


def _metrics(st: "LiveStream"):
    """跑满 1 s 窗口后返回 (原始直流, 滤波rms, 残余50Hz, 削顶比例)。"""
    win = st.window(1.0)
    raw = st.raw_window(1.0)
    if win is None or raw is None:
        return None
    clip = float(np.mean(np.abs(raw) >= FULL_SCALE_UV * 0.999))
    return (raw.mean(axis=1),
            np.sqrt((win ** 2).mean(axis=1)),
            _hz_amp(win, FS, 50.0),
            np.full(raw.shape[0], clip))


def _diagnose(st: "LiveStream", seconds: float = 2.0) -> str | None:
    """开流后先看两秒，区分两种都会被误读成「采样率偏低」的故障。

      - 帧序号跳变（丢帧）→ 报告被另一个进程分走了；
      - 帧序号连续但速率低 → 设备自己在另一种模式（阻抗检测），是设备端行为。

    分不清就会给错建议：前者要退厂商软件，后者也是，但原因完全不同，
    而且前者补导电膏完全没用。
    """
    s0 = st.adapter.stats
    n0 = st.n_total
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        st.pull(timeout_s=0.05)
    dt = max(1e-6, time.monotonic() - t0)

    s1 = st.adapter.stats
    got = 2 * (s1["reports"] - s0["reports"])          # 每个报告 2 帧
    lost = s1["dropped_frames"] - s0["dropped_frames"]
    total = got + lost
    lost_ratio = (lost / total) if total else 0.0
    rate = (st.n_total - n0) / dt

    if lost_ratio > 0.05:
        # 只描述「观测到什么」，不臆测 Windows 内部怎么分发报告——
        # 早期版本在这里断言「HID 报告只投递给一个句柄」，实际没能证实。
        return (f"⚠ 丢帧 {lost_ratio:.0%}（{lost} 帧 / {dt:.0f}s，帧序号不连续）。\n"
                "  这一路数据已经不完整了。按可能性依次排查：\n"
                "    1) 有别的程序也在读这台设备（厂商软件开着最常见）\n"
                "    2) 厂商软件在做阻抗检测，设备切了模式又切回来\n"
                "    3) USB 线/口不稳（换口、换线、别接 hub）\n"
                "  先完全退出厂商软件再跑一次；仍丢就看第 3 条。")

    if abs(rate - FS) / FS > 0.10:
        return (f"⚠ 实测采样率 {rate:.0f} Hz，标称 {FS:.0f} Hz，但帧序号连续——没丢包。\n"
                "  是设备自己被切到了另一种模式，最常见是厂商软件的「阻抗检测 / 通路检测」：\n"
                "  那个模式会向前端注入测试电流（信号顶到满量程）并把速率切走，\n"
                "  所以它显示的「阻抗良好」和这里读到的数据不能同时成立。\n"
                "  退出阻抗检测（或直接关掉厂商软件）后再跑。")
    return None


def _open_stream(st: "LiveStream") -> bool:
    """打开设备；失败时把原因说清楚（异常里已经带了照做就能修的步骤）。"""
    print(f"连接设备 VID={st.adapter.vid:#06x} PID={st.adapter.pid:#06x} …", flush=True)
    try:
        st.open()
    except Exception as exc:  # noqa: BLE001
        print(flush=True)
        print(f"✗ 打不开设备：{exc}", flush=True)
        print(flush=True)
        return False
    return True


def _enable_ansi() -> bool:
    """打开 Windows 控制台的 VT 转义支持，失败返回 False。

    老 conhost（Win8 及以前、或某些精简终端）默认不解析 \\033[H\\033[J，
    不处理的话持续监视会变成一屏一屏往下滚，看不出「实时」。
    """
    if os.name != "nt":
        return True
    try:
        import ctypes

        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)                     # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        if not mode.value & 0x0004:                 # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            if not k.SetConsoleMode(h, mode.value | 0x0004):
                return False
        return True
    except Exception:                               # noqa: BLE001
        return False


def cmd_watch(args) -> int:
    st = LiveStream()
    if not _open_stream(st):
        return 2
    print(f"已连接：{len(CHANNELS)} 导 @ {FS:.0f} Hz。每 0.5 s 刷新，Ctrl+C 退出。\n")
    print("判定看的是「程序滤波后」的信号（0.5–45 Hz + 50 Hz 陷波），")
    print("原始直流/原始 50 Hz 只作参考，不参与判定。\n")

    warn = _diagnose(st)
    if warn:
        print(warn + "\n", flush=True)

    t0 = time.monotonic()
    interactive = sys.stdout.isatty()
    clear = interactive and _enable_ansi() and not args.once
    prev_stats = st.adapter.stats
    try:
        while True:
            st.pull(timeout_s=0.5)
            m = _metrics(st)
            if m is None:
                continue
            dc, rms, res50, clip = m

            # 丢帧率：判断「有没有别的程序在抢这个设备」。厂商软件哪怕只是
            # 开着不采，也会分走一批报告；这里能当场看出来，不用等采样率跑偏。
            cur = st.adapter.stats
            got = 2 * (cur["reports"] - prev_stats["reports"])
            lost = cur["dropped_frames"] - prev_stats["dropped_frames"]
            prev_stats = cur
            loss = lost / max(1, got + lost)

            lines = [f"t={time.monotonic()-t0:6.1f}s  样本 {st.n_total:>7d}"
                     f"  帧率 {st.n_total/max(1e-6,time.monotonic()-t0):6.0f} Hz"
                     f"  丢帧 {loss:4.0%}" + ("  ⚠ 有别的程序在抢" if loss > 0.05 else "")]
            lines.append("  导联     直流(µV)   幅度(µV)  残余50   判定")
            bad = 0
            grades: dict[str, str] = {}
            for i, name in enumerate(CHANNELS):
                g = _grade(dc[i], rms[i], res50[i], clip[i])
                grades[name] = g
                if g not in OK_GRADES:
                    bad += 1
                mark = " *" if name in PRIMARY else "  "
                lines.append(f"  {name:<6}{dc[i]:>10.1f}{rms[i]:>10.2f}"
                             f"{res50[i]:>9.1f}     {g}{mark}")
            pri = [f"{n}:{grades[n]}" for n in PRIMARY]
            lines.append(f"  —— 不合格导联 {bad}/{len(CHANNELS)}"
                         f"   （* 为 EI 主通道：{'、'.join(pri)}）")
            if not args.once:
                lines.append("  Ctrl+C 退出")
            if args.once:
                print("\n".join(lines))
                print()
                pri_bad = [n for n in PRIMARY if grades[n] not in OK_GRADES]
                if not pri_bad:
                    print("✓ F3/F4 都可用 —— 可以开基线测量了。")
                    if bad:
                        print(f"  其余 {bad} 导偏差，EI 只用 F3/F4，不影响。")
                    print()
                    print("下一步：双击「启动专注力大富翁.bat」")
                    print("  → 填回合数 → 点「开始基线测量」→ 五步走完 → 进对局")
                    return 0
                print(f"✗ EI 主通道不可用：{'、'.join(f'{n}={grades[n]}' for n in pri_bad)}")
                for n in pri_bad:
                    print(f"  {n}：{HINTS.get(grades[n], '先处理接触')}")
                if len(pri_bad) < len(PRIMARY):
                    print("  若这一路确实修不好，可用单导继续：在 focus-monopoly 目录下跑")
                    print("    python -m backend.tools.calibrate_live baseline --single")
                return 3
            if clear:
                sys.stdout.write("\033[H\033[J")
            sys.stdout.write("\n".join(lines) + "\n\n")
            sys.stdout.flush()
    except KeyboardInterrupt:
        print("\n已退出监视。")
    finally:
        st.close()
    return 0


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def _merge_local(updates: dict) -> None:
    cur = {}
    if os.path.exists(LOCAL_CFG):
        with open(LOCAL_CFG, "r", encoding="utf-8") as f:
            cur = json.load(f)
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(cur.get(k), dict):
            cur[k].update(v)
        else:
            cur[k] = v
    with open(LOCAL_CFG, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
        f.write("\n")


def cmd_run(args) -> int:
    from .. import settings
    cfg = settings.load()
    proc_cfg = {"primary_channels": ["F3", "F4"]}
    proc_cfg.update({k: v for k, v in cfg["processing"].items() if not k.startswith("_")})
    proc = SignalProcessor(proc_cfg)

    st = LiveStream()
    print(f"连接设备 VID={st.adapter.vid:#06x} PID={st.adapter.pid:#06x} …")
    st.open()
    print("已连接。\n")

    plan = [
        ("静息", args.rest, "闭眼、放松、不要动。别咬牙、别咽口水。"),
        ("专注", args.focus, "连续做有难度的心算（如 3 位数连减 7 并默念结果）。"),
    ]
    results: dict[str, dict] = {}

    try:
        for label, secs, hint in plan:
            print(f"\n=== {label}阶段 {secs:.0f} 秒 ===")
            print(f"    {hint}")
            input("    准备好后按回车开始…")
            proc.reset()
            st.ring.clear()

            t0 = time.monotonic()
            eis: list[float] = []
            skipped = 0
            last_ui = -1.0
            while True:
                elapsed = time.monotonic() - t0
                if elapsed >= secs:
                    break
                frames = st.pull(timeout_s=0.02)
                for fr in frames:
                    s = proc.push(fr)
                    if s is None:
                        continue
                    if elapsed < args.skip:
                        skipped += 1
                    elif s.ei == s.ei:               # 过滤 nan
                        eis.append(s.ei)
                if elapsed - last_ui >= 0.5:
                    last_ui = elapsed
                    bar = "█" * int(30 * min(1.0, elapsed / secs))
                    sys.stdout.write(f"\r  {elapsed:5.1f}/{secs:.0f}s |{bar:<30}|"
                                     f" 有效窗 {len(eis):>3d} ")
                    sys.stdout.flush()
                time.sleep(0.01)
            print()

            if not eis:
                print(f"  ✗ {label}阶段没有任何有效窗：电极接触不合格，"
                      f"先跑 watch 把导联调好再来。")
                return 2
            arr = np.array(eis)
            results[label] = {
                "median": float(np.median(arr)),
                "sd": float(np.std(arr)),
                "n": len(eis),
                "skipped": skipped,
            }
            print(f"  中位数 {np.median(arr):+.3f}   标准差 {np.std(arr):.3f}   "
                  f"有效窗 {len(eis)}")
    finally:
        st.close()

    rest, focus = results.get("静息"), results.get("专注")
    if not rest or not focus:
        print("缺少阶段数据，未写入配置。")
        return 2

    gap = focus["median"] - rest["median"]
    noise = max(rest["sd"], focus["sd"], 0.05)
    ratio = gap / noise

    print("\n=== 结果")
    print(f"  静息 EI  {rest['median']:+.3f}  (sd {rest['sd']:.3f}, n={rest['n']})")
    print(f"  专注 EI  {focus['median']:+.3f}  (sd {focus['sd']:.3f}, n={focus['n']})")
    print(f"  差距     {gap:+.3f}")
    print(f"  信噪比   {ratio:.2f}   (>1.5 可用, >2.5 良好)")

    margin = max(0.15, 0.35 * abs(gap))
    ei_rest = rest["median"] - margin
    ei_focus = focus["median"] + margin
    _merge_local({
        "processing": {
            "ei_rest": round(ei_rest, 3),
            "ei_focus": round(ei_focus, 3),
            "sd_rest": round(max(rest["sd"], 0.05), 3),
            "sd_focus": round(max(focus["sd"], 0.05), 3),
        }
    })
    print(f"\n已写入 {LOCAL_CFG}")
    print(f"  ei_rest = {ei_rest:+.3f}   ei_focus = {ei_focus:+.3f}  (margin {margin:.3f})")

    if ratio < 1.0:
        print("\n⚠ 差距小于段内波动，这份标定不可靠：")
        print("  - 专注段要真的难（心算有唯一答案，能默念出来）")
        print("  - 静息段要真的松（闭眼、不动）")
        print("  - 仍不行就先看 50 Hz 与贴轨导联")
    return 0


# --------------------------------------------------------------------------- #
# baseline：接触体检 → 静息/专注 → 写锚点，一条命令走完
# --------------------------------------------------------------------------- #
def _screen(st: "LiveStream", seconds: float = 3.0):
    """采集 seconds 秒，返回 [(导联, 直流, 滤波后rms, 残余50Hz, 判定)]。"""
    st.ring.clear()
    st.raw_ring.clear()
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        st.pull(timeout_s=0.1)
    m = _metrics(st)
    if m is None:
        return None
    dc, rms, res50, clip = m
    return [(name, float(dc[i]), float(rms[i]), float(res50[i]),
             _grade(dc[i], rms[i], res50[i], clip[i])) for i, name in enumerate(CHANNELS)]


def _collect(st: "LiveStream", proc: SignalProcessor, label: str,
             secs: float, skip: float, hint: str):
    """跑一个阶段并返回 {median, sd, n}；没有一个有效窗时返回 None。"""
    print(f"\n=== {label}阶段 {secs:.0f} 秒 ===", flush=True)
    print(f"    {hint}", flush=True)
    proc.reset()
    st.ring.clear()
    t0 = time.monotonic()
    eis: list = []
    last_ui = -1.0
    while True:
        elapsed = time.monotonic() - t0
        if elapsed >= secs:
            break
        for fr in st.pull(timeout_s=0.02):
            s = proc.push(fr)
            if s is None:
                continue
            if elapsed >= skip and s.ei == s.ei:      # 过滤 nan，丢弃段首适应期
                eis.append(s.ei)
        if elapsed - last_ui >= 3.0:
            last_ui = elapsed
            print(f"    {elapsed:5.1f}/{secs:.0f}s   有效窗 {len(eis):>3d}", flush=True)
        time.sleep(0.01)
    if not eis:
        print("    ✗ 这一段没有任何有效窗（全被判伪迹），本阶段作废", flush=True)
        return None
    arr = np.array(eis)
    return {"median": float(np.median(arr)), "sd": float(np.std(arr)), "n": len(eis)}


def cmd_baseline(args) -> int:
    from .. import settings
    from ..processing.normalize import Normalizer

    cfg = settings.load()

    st = LiveStream()
    if not _open_stream(st):
        return 2
    print("已连接。先测采样率，再做 3 秒接触体检（按滤波后的信号判）。\n", flush=True)

    try:
        warn = _diagnose(st)
        if warn:
            print(warn, flush=True)
            if not args.force:
                return 3

        rows = _screen(st, 3.0)
        if not rows:
            print("✗ 采不到数据：检查 USB 线、放大器是否开机。", flush=True)
            return 2

        print("  导联     直流(µV)   幅度(µV)  残余50   判定", flush=True)
        grades: dict[str, str] = {}
        for name, dc, rms, res50, g in rows:
            grades[name] = g
            mark = " *" if name in PRIMARY else "  "
            print(f"  {name:<6}{dc:>10.1f}{rms:>10.2f}{res50:>9.1f}     {g}{mark}", flush=True)

        pri_ok = [n for n in PRIMARY if grades[n] in OK_GRADES]
        pri_bad = [(n, grades[n]) for n in PRIMARY if n not in pri_ok]
        others_bad = [(n, g) for n, g in grades.items()
                      if n not in PRIMARY and g not in OK_GRADES]
        print(f"  —— EI 主通道 {'/'.join(PRIMARY)}："
              f"{'、'.join(f'{n}={grades[n]}' for n in PRIMARY)}", flush=True)
        if others_bad:
            print(f"     其余导联待处理（不影响 EI）："
                  f"{'、'.join(f'{n}={g}' for n, g in others_bad)}", flush=True)

        if not pri_ok and not args.force:
            print("\n✗ 主通道都不可用，不开始采集。", flush=True)
            for n, g in pri_bad:
                print(f"  {n}：{g} —— {HINTS.get(g, '先处理接触')}", flush=True)
            if any(g == "饱和" for _, g in pri_bad):
                print("  多路一起饱和时先别动电极：把帽子排线拔下来重插到底，"
                      "确认参考/GND 电极贴在皮肤上，再复查。", flush=True)
            print("  确要强采可加 --force（结果不可靠，只适合演示）。", flush=True)
            return 3

        if len(pri_ok) == 1 and not (args.single or args.force):
            good, bad = pri_ok[0], pri_bad[0] if pri_bad else None
            print(f"\n⚠ {bad[0]} 不可用（{bad[1]}），只有 {good} 是好的。", flush=True)
            print(f"  可以用单导 {good} 继续（EI 仍成立，只是信噪比比双导低），"
                  f"但要显式确认：", flush=True)
            print(f"      python -m backend.tools.calibrate_live baseline --single", flush=True)
            print(f"  或者先花一分钟把 {bad[0]} 弄好，再来跑双导。", flush=True)
            return 3

        primary = pri_ok if pri_ok else PRIMARY[:1]
        if len(primary) < len(PRIMARY):
            print(f"\n⚠ 单导模式：EI 只用 {primary[0]}，标定与实验都按单导记录。", flush=True)

        if pri_bad and args.force:
            print(f"  ⚠ --force 忽略主通道问题：{'、'.join(f'{n}={g}' for n, g in pri_bad)}", flush=True)

        proc_cfg = {"primary_channels": primary}
        proc_cfg.update({k: v for k, v in cfg["processing"].items() if not k.startswith("_")})
        proc = SignalProcessor(proc_cfg)
        print(f"  处理链主通道：{'、'.join(primary)}", flush=True)

        print(f"\n接下来不要碰电极。{args.wait:.0f} 秒后开始静息。", flush=True)
        for i in range(int(args.wait), 0, -1):
            print(f"  倒计时 {i}", flush=True)
            time.sleep(1.0)

        rest = _collect(st, proc, "静息", args.rest, args.skip,
                        "闭眼、放松、不动；别咬牙、别咽口水、别想事情。")
        if rest is None:
            return 4
        print(f"    静息 EI 中位 {rest['median']:+.3f}   sd {rest['sd']:.3f}   n={rest['n']}", flush=True)

        focus = _collect(st, proc, "专注", args.focus, args.skip,
                         "连续心算：三位数连减 7，并把每一步结果默念出来。")
        if focus is None:
            return 4
        print(f"    专注 EI 中位 {focus['median']:+.3f}   sd {focus['sd']:.3f}   n={focus['n']}", flush=True)
    finally:
        st.close()

    gap = focus["median"] - rest["median"]
    noise = max(rest["sd"], focus["sd"], 0.05)
    ratio = gap / noise
    margin = max(0.15, 0.35 * abs(gap))
    ei_rest = rest["median"] - margin
    ei_focus = focus["median"] + margin

    print("\n=== 结果", flush=True)
    print(f"  静息 EI {rest['median']:+.3f}   专注 EI {focus['median']:+.3f}   差距 {gap:+.3f}", flush=True)
    print(f"  信噪比 {ratio:.2f}   (>1.5 可用, >2.5 良好)", flush=True)

    nz = Normalizer(ei_rest=ei_rest, ei_focus=ei_focus,
                    sd_rest=max(rest["sd"], 0.05), sd_focus=max(focus["sd"], 0.05))
    print(f"  折算分数：静息 {nz.to_score(rest['median']):.0f} 分 / "
          f"专注 {nz.to_score(focus['median']):.0f} 分   (目标 40 / 75)", flush=True)

    _merge_local({
        "processing": {
            "primary_channels": primary,
            "ei_rest": round(ei_rest, 3),
            "ei_focus": round(ei_focus, 3),
            "sd_rest": round(max(rest["sd"], 0.05), 3),
            "sd_focus": round(max(focus["sd"], 0.05), 3),
        }
    })
    print(f"\n已写入 {LOCAL_CFG}", flush=True)
    print(f"  主通道 = {'、'.join(primary)}", flush=True)
    print(f"  ei_rest = {ei_rest:+.3f}   ei_focus = {ei_focus:+.3f}   (margin {margin:.3f})", flush=True)

    if ratio < 1.0:
        print("\n⚠ 差距小于段内波动，这份锚点不可靠：专注任务要更难、静息要更松。", flush=True)
        return 5
    print("\n✓ 标定完成。重新启动 run.py 即生效。", flush=True)
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="真实设备：接触监视 / 现场标定")
    sub = ap.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("watch", help="接触质量监视")
    w.add_argument("--once", action="store_true", help="只打印一屏就退出")
    w.set_defaults(func=cmd_watch)

    r = sub.add_parser("run", help="静息+专注标定并写入 local.json")
    r.add_argument("--rest", type=float, default=60.0)
    r.add_argument("--focus", type=float, default=90.0)
    r.add_argument("--skip", type=float, default=10.0, help="每段开头丢弃的适应期")
    r.set_defaults(func=cmd_run)

    b = sub.add_parser("baseline", help="体检 + 基线采集 + 写锚点（一条命令）")
    b.add_argument("--rest", type=float, default=60.0)
    b.add_argument("--focus", type=float, default=90.0)
    b.add_argument("--skip", type=float, default=10.0, help="每段开头丢弃的适应期")
    b.add_argument("--wait", type=float, default=5.0, help="体检通过后倒计时秒数")
    b.add_argument("--force", action="store_true", help="接触不合格也继续（不建议）")
    b.add_argument("--single", action="store_true",
                   help="只有一路主通道可用时，明确同意用单导继续")
    b.set_defaults(func=cmd_baseline)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
