"""LSL 流查找 / 监视 / 落盘。

为什么需要这个工具
------------------
厂商软件开着的时候，放大器归它管，本程序不能直读（读到的会是被阻抗检测
注入电流顶满的垃圾）。但厂商软件把数据发布成 LSL 流之后，任何程序都能订阅，
于是「厂商软件管设备、游戏当消费者」成为可能。

先得回答三个问题才能把游戏接上去：流叫什么名字、有几个通道、采样率多少。
这个工具就是干这个的。

用法
----
  python -m backend.tools.probe_lsl                      # 列出网络上的所有流
  python -m backend.tools.probe_lsl --watch              # 订阅第一个 EEG 流，实时看接触
  python -m backend.tools.probe_lsl --watch --name "JL-EEG-NF-I"
  python -m backend.tools.probe_lsl --record 120 --name "JL-EEG-NF-I"
                                                        # 录 120 s 存成 BDF
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import deque

import numpy as np

from ..acquisition.base import DeviceError
from ..acquisition.lsl_stream import LslEegAdapter, _channel_labels, full_info
from .calibrate_live import (HINTS, OK_GRADES, PRIMARY, _enable_ansi, _grade,
                             _hz_amp)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(os.path.dirname(ROOT), "data")


# --------------------------------------------------------------------------- #
# 列出可用的流
# --------------------------------------------------------------------------- #
def cmd_list(args) -> int:
    try:
        import pylsl                                   # noqa: PLC0415
    except ImportError:
        print("✗ 缺少 pylsl，请先 pip install pylsl")
        return 2

    print(f"扫描 LSL 流（等待 {args.timeout:.0f} s）…\n", flush=True)
    infos = pylsl.resolve_streams(wait_time=args.timeout)

    if not infos:
        print("✗ 一个流都没找到。\n")
        print("  按顺序检查：")
        print("    1) 发布端确实在「传输 / 采集」，不是停在待机界面")
        print("    2) 厂商软件里如果有「LSL 输出」开关，要先打开")
        print("    3) 发布端在另一台机器上时，两台要在同一网段，且 Windows 防火墙")
        print("       放行了 Lab Streaming Layer（首次运行一般会弹窗询问）")
        print("    4) 有些软件只在「开始记录」时才发布流")
        return 3

    print(f"找到 {len(infos)} 个流：\n")
    print(f"  {'#':<3}{'名称':<26}{'类型':<12}{'通道':>6}{'采样率':>9}")
    print("  " + "-" * 62)
    for i, info in enumerate(infos):
        nch = int(info.channel_count())
        print(f"  {i:<3}{info.name()[:24]:<26}{info.type()[:10]:<12}"
              f"{nch:>6}{float(info.nominal_srate()):>8.0f}Hz")

    print("\n  各流通道名：")
    for info in infos:
        # 发现阶段的流信息不含 XML 描述，通道名要先建 inlet 才拿得到
        labels, from_stream = _channel_labels(full_info(info))
        shown = labels if len(labels) <= 20 else labels[:20] + ["…"]
        warn = "" if from_stream else "   ← 发布端没给通道名"
        print(f"    {info.name()}：{', '.join(shown)}{warn}")

    eeg = [i for i in infos if i.type().lower() in ("eeg", "brainwaves", "sig")]
    if eeg:
        target = eeg[0]
        print("\n" + "-" * 62)
        print(f"要把游戏接到「{target.name()}」，在 local.json 的 device 段里写：")
        print('    "mode": "lsl",')
        print(f'    "lsl_name": "{target.name()}",')
        print('    "lsl_unit": "uV"')
        print("  （lsl_unit 保持 uV；只有发布端明确用伏特时才改成 V）")
    else:
        print("\n  没有 type=EEG 的流。若上面某个流其实就是脑电，")
        print("  可以用 --type 指定它的类型，或直接 --name 精确点名。")
    return 0


# --------------------------------------------------------------------------- #
# 实时监视
# --------------------------------------------------------------------------- #
def _open(args, flush_samples: int = 100) -> LslEegAdapter:
    ap = LslEegAdapter(stream_name=args.name,
                       stream_type=args.type,
                       resolve_timeout=args.timeout,
                       flush_samples=flush_samples,
                       unit=args.unit)
    ap.open()
    return ap


def cmd_watch(args) -> int:
    from .. import settings                             # noqa: PLC0415
    from ..processing.preprocess import StreamingFilter  # noqa: PLC0415
    from ..processing.processor import SignalProcessor   # noqa: PLC0415

    cfg = settings.load()
    pcfg = {"primary_channels": ["F3", "F4"]}
    pcfg.update({k: v for k, v in cfg["processing"].items()
                 if not k.startswith("_")})
    proc = SignalProcessor(pcfg)

    try:
        ap = _open(args)
    except DeviceError as exc:
        print(f"✗ 订阅失败：{exc}", flush=True)
        return 2

    filt = StreamingFilter(ap.fs, low=proc.band_low, high=proc.band_high,
                          notch=proc.line_freq)
    keep = max(8, int(round(ap.fs * 2)))
    raw_ring: deque[np.ndarray] = deque(maxlen=keep)
    flt_ring: deque[np.ndarray] = deque(maxlen=keep)
    win_n = int(round(ap.fs))

    print(f"已订阅 {ap.stream_desc}", flush=True)
    print(f"通道：{', '.join(ap.labels)}", flush=True)
    if not ap.labels_ok:
        print("⚠ 这个流没给通道名（只有 ch1..chN）。游戏的 EI 认不出 F3/F4，"
              "会退化成全通道平均——结论仍能跑，但不是额区指标。", flush=True)
    print(f"单位：{ap.unit}；滤波 {proc.band_low:g}–{proc.band_high:g} Hz、"
          f"陷波 {proc.line_freq:g} Hz（与游戏内一致）", flush=True)
    if args.seconds:
        print(f"采 {args.seconds:.0f} s 后自动结束。\n", flush=True)
    else:
        print("Ctrl+C 退出。\n", flush=True)
    time.sleep(0.6)

    use_ansi = _enable_ansi()
    t0 = time.monotonic()
    last_draw = 0.0
    n0, t_rate = 0, time.monotonic()
    while True:
        frame = ap.poll()
        if frame is not None:
            raw = frame.channels
            raw_ring.extend(raw[:, k] for k in range(raw.shape[1]))
            f = filt.apply(raw)
            flt_ring.extend(f[:, k] for k in range(f.shape[1]))

        now = time.monotonic()
        if args.seconds and now - t0 >= args.seconds:
            break
        if now - last_draw < 0.5 or len(flt_ring) < win_n:
            time.sleep(0.02)
            continue
        last_draw = now

        flt = np.array(list(flt_ring)[-win_n:]).T          # (nch, win)
        raw = np.array(list(raw_ring)[-win_n:]).T
        dc = raw.mean(axis=1)
        rms = np.sqrt((flt ** 2).mean(axis=1))
        res50 = _hz_amp(flt, ap.fs, min(50.0, ap.fs * 0.45))

        dt = time.monotonic() - t_rate
        rate = (ap.stats["samples"] - n0) / dt if dt > 0 else 0.0
        n0, t_rate = ap.stats["samples"], time.monotonic()
        st = ap.stats

        lines = [f"t={time.monotonic() - t0:6.1f}s  样本 {st['samples']:>7d}"
                 f"  帧率 {rate:6.0f} Hz  丢样本 {st['drop_ratio']:.1%}"]
        lines.append("  导联     直流(µV)   幅度(µV)  残余50   判定")
        bad = 0
        for i, name in enumerate(ap.labels):
            g = _grade(dc[i], rms[i], res50[i], 0.0)
            if g not in OK_GRADES:
                bad += 1
            mark = " *" if name.split("-")[0].upper() in PRIMARY else "  "
            lines.append(f"  {name[:8]:<8}{dc[i]:>9.1f}{rms[i]:>10.2f}"
                         f"{res50[i]:>9.1f}     {g}{mark}")
        pri = {n: _grade(dc[ap.labels.index(n)], rms[ap.labels.index(n)],
                         res50[ap.labels.index(n)], 0.0)
               for n in PRIMARY if n in ap.labels}
        tail = f"  —— 不合格 {bad}/{len(ap.labels)}"
        if pri:
            tail += "   （* EI 主通道：" + "、".join(f"{k}:{v}" for k, v in pri.items()) + "）"
        else:
            tail += "   （流里没有 F3/F4 这类名字，EI 会用全部通道）"
        lines.append(tail)

        if use_ansi:
            sys.stdout.write("\033[H\033[J" + "\n".join(lines) + "\n")
        else:
            sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()

    ap.close()
    print(f"\n结束：共 {ap.stats['samples']} 样本，丢 {ap.stats['drop_ratio']:.1%}")
    return 0


# --------------------------------------------------------------------------- #
# 订阅并落盘
# --------------------------------------------------------------------------- #
def cmd_record(args) -> int:
    if not args.record:
        args.record = os.path.join(
            DATA_DIR, time.strftime("raw_lsl_%Y%m%d_%H%M%S.bdf"))
    out = args.record
    if not os.path.isabs(out):
        out = os.path.join(os.getcwd(), out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    try:
        ap = _open(args, flush_samples=200)
    except DeviceError as exc:
        print(f"✗ 订阅失败：{exc}", flush=True)
        return 2

    print(f"已订阅 {ap.stream_desc}")
    if not ap.labels_ok:
        print("⚠ 发布端没给通道名，BDF 里只能写 ch1..chN；后续按 F3/F4 选导会失效。")
    print(f"录 {args.seconds:.0f} s → {out}\n不要关发布端。", flush=True)

    cols: list[np.ndarray] = []
    total = 0
    t0 = time.monotonic()
    need = int(args.seconds * ap.fs)
    try:
        while total < need:
            frame = ap.poll()
            if frame is None:
                time.sleep(0.005)
                if time.monotonic() - t0 > args.seconds + 10:
                    print("✗ 超时：发布端可能停了", flush=True)
                    break
                continue
            cols.append(frame.channels)
            total += frame.n_samples
            if int(time.monotonic() - t0) % 5 == 0:
                sys.stdout.write(f"\r  {total / ap.fs:5.1f} / {args.seconds:.0f} s")
                sys.stdout.flush()
    finally:
        ap.close()
    print()

    if total < int(args.seconds * ap.fs * 0.5):
        print(f"✗ 只收到 {total / ap.fs:.1f} s，不足一半，不保存（数据不完整没有意义）")
        return 3

    sig = np.concatenate(cols, axis=1)[:, :need]
    peak = float(np.max(np.abs(sig))) if sig.size else 100.0
    # 量程要给足：BDF 里超出量程的部分会被 clip 且不报错
    lim = max(100.0, float(np.ceil(peak * 1.2 / 100.0) * 100.0))

    from .make_test_bdf import write_bdf                 # noqa: PLC0415
    from .record_live import _verify                     # noqa: PLC0415

    write_bdf(out, sig, ap.labels, ap.fs, phys_min=-lim, phys_max=lim)
    print(f"✓ 已保存 {out}")
    print(f"  {len(ap.labels)} 导 @ {ap.fs:.0f} Hz，{sig.shape[1] / ap.fs:.1f} s，"
          f"量程 ±{lim:.0f} µV，丢样本 {ap.stats['drop_ratio']:.1%}")
    print(_verify(out, sig))
    return 0


# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="probe_lsl",
        description="查找 / 监视 / 记录 LSL 流（厂商软件发布流时用这个接进项目）")
    ap.add_argument("--name", default=None, help="按流名精确匹配，如 JL-EEG-NF-I")
    ap.add_argument("--type", default="EEG",
                    help="按类型匹配（默认 EEG）；传空字符串表示不限类型")
    ap.add_argument("--timeout", type=float, default=5.0, help="搜索流的最长等待秒数")
    ap.add_argument("--unit", default="uV", help="发布端单位：uV / mV / V（默认 uV）")
    ap.add_argument("--watch", action="store_true", help="订阅并实时显示各导接触质量")
    ap.add_argument("--record", nargs="?", const="", default=None, metavar="文件",
                    help="订阅并保存为 BDF；不写路径则自动命名到 data/")
    ap.add_argument("--seconds", type=float, default=0.0, help="采集时长（秒）")
    args = ap.parse_args(argv)

    if args.record is not None:
        if args.seconds <= 0:
            args.seconds = 60.0
        return cmd_record(args)
    if args.watch:
        return cmd_watch(args)
    return cmd_list(args)


if __name__ == "__main__":
    sys.exit(main())
