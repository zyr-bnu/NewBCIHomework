"""接收厂商软件的「数据转发」，看数据到底长什么样、质量如何、能不能落盘。

用法
----
  python -m backend.tools.probe_forward                     # 监听 20000，采 8 秒出报告
  python -m backend.tools.probe_forward --port 23456
  python -m backend.tools.probe_forward --watch             # 连续刷新各导接触（Ctrl+C 退出）
  python -m backend.tools.probe_forward --record 120        # 同时存 BDF
  python -m backend.tools.probe_forward --dump raw.bin      # 把收到的原始字节存下来

先决条件：厂商软件主界面 →「数据转发」，IP 填 127.0.0.1，端口与 --port 一致，
然后开始采集。这个工具是**监听方**，必须比厂商软件先开（或它重连一次）。

它先回答三个问题：连上了没有、帧格式对不对、信号质量怎么样。
帧格式（从 MultiDevice.exe 反汇编得到）：

    0x55 | 序号 | 类型(0x01) | 长度(1 字节, =24) | 8 导×3 字节(24 位) | 校验和
    29 字节一帧，2000 帧/秒；校验和 = 前面 28 字节之和的低 8 位。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import deque

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(os.path.dirname(ROOT), "data")

_SINK = None          # --dump 的原始字节文件句柄，由 main 打开


def _open(args):
    from ..acquisition.forward import ForwardAdapter

    kw = {} if args.scale is None else {"scale_uv": args.scale}
    ap = ForwardAdapter(proto=args.proto, host=args.host, port=args.port,
                        fs=args.fs, byteorder=args.byteorder,
                        flush_samples=50, connect_wait_s=args.timeout, **kw)
    ap.raw_sink = _SINK
    ap.open()
    return ap


def _summary(ap) -> None:
    st = ap.stats
    rate = st["observed_rate"]
    rate_s = f"实测 {rate:.0f} 样本/s" if rate else "采样窗口不足（<0.3 s）"
    print("\n" + "-" * 62)
    print(f"  接入      {st['proto'].upper()}  对端 {st['peer'] or '—'}")
    print(f"  帧        有效 {st['reports']} 帧 / 样本 {st['samples']}，"
          f"{rate_s}（标称 {ap.fs:.0f}）")
    print(f"  通道      {ap.nch} 导   {'、'.join(ap.channel_names)}")
    print(f"  字节序    {st['byteorder']}（置信 {st['byteorder_conf']:.0%}）")
    print(f"  完整性    丢帧 {st['dropped_frames']}（{st['drop_ratio']:.1%}），"
          f"校验错 {st['bad_checksum']}，重同步丢弃 {st['resync_bytes']} 字节")
    types = ", ".join(f"0x{t:02X}×{n}" for t, n in sorted(st["types"].items())) or "—"
    lens = ", ".join(f"{L}B×{n}" for L, n in sorted(st["lengths"].items())) or "—"
    print(f"  帧类型    {types}")
    print(f"  载荷长度  {lens}")
    if st["first_frame"]:
        print(f"  首帧      {st['first_frame']}")
    print("-" * 62)


def _table(ap, raw_ring, flt_ring):
    from .calibrate_live import OK_GRADES, PRIMARY, _grade, _hz_amp
    from ..processing.preprocess import canon_label

    fs = ap.fs
    win_n = int(round(fs))
    if len(raw_ring) < win_n or len(flt_ring) < win_n:
        return None
    raw = np.array(list(raw_ring)[-win_n:]).T
    flt = np.array(list(flt_ring)[-win_n:]).T
    dc = raw.mean(axis=1)
    rms = np.sqrt((flt ** 2).mean(axis=1))
    res50 = _hz_amp(flt, fs, min(50.0, fs * 0.45))

    lines = ["  导联     直流(µV)   幅度(µV)  残余50   判定"]
    bad = 0
    for i, name in enumerate(ap.channel_names):
        g = _grade(float(dc[i]), float(rms[i]), float(res50[i]), 0.0)
        if g not in OK_GRADES:
            bad += 1
        mark = " *" if canon_label(name).upper() in PRIMARY else "  "
        lines.append(f"  {name[:8]:<8}{dc[i]:>9.1f}{rms[i]:>10.2f}"
                     f"{res50[i]:>9.1f}     {g}{mark}")
    tail = f"  —— 不合格 {bad}/{len(ap.channel_names)}"
    if not any(canon_label(n).upper() in PRIMARY for n in ap.channel_names):
        tail += "   （流里没有 F3/F4，EI 会用全部通道）"
    lines.append(tail)

    # 参考导残余工频远大于脑电导 → 平均参考会把工频注入每个通道。
    # 真机实测 A2 的 raw 50 Hz 达 1177 µV，重参考后 F3 的 line_ratio 从 0.01
    # 涨到 0.51，每个窗口都被判成坏窗、EI 永远是 nan。游戏那边会自动跳过
    # 重参考并提示，但根子在这个电极。
    ref_i = [i for i, n in enumerate(ap.channel_names)
             if canon_label(n) in ("a1", "a2", "m1", "m2")]
    eeg_i = [i for i in range(len(ap.channel_names)) if i not in ref_i]
    if ref_i and eeg_i:
        # 逐路取最大而不是均值：A1/A2 是两个耳夹，只脏一只时均值会把故障稀释一半
        ref50 = float(np.max([res50[i] for i in ref_i]))
        eeg50 = float(np.median([res50[i] for i in eeg_i]))
        if ref50 > 3.0 * max(eeg50, 1e-9) and ref50 > 5.0:
            lines.append(f"  ⚠ 参考导残余 50 Hz {ref50:.1f} µV，是脑电导（{eeg50:.1f} µV）的 "
                         f"{ref50 / max(eeg50, 1e-9):.0f} 倍 —— 参考电极接触不良。")
            lines.append("    游戏会自动跳过平均参考（否则工频被注入每个通道、EI 算不出来），"
                         "但仍建议先补 A1/A2 的膏或换电极。")
    return lines


def _hints(ap) -> list[str]:
    from .calibrate_live import HINTS
    from ..processing.preprocess import canon_label

    st = ap.stats
    out = []
    if st["bad_checksum"] > max(5, st["reports"] * 0.01):
        out.append("校验错偏多：TCP 转发一般不会错，先怀疑同一端口有别的程序也在发包")
    if st["resync_bytes"] > max(64, st["samples"] * 0.05):
        out.append("重同步丢了很多字节：帧头对不上——确认厂商软件转发的是原始设备包，"
                   "而不是它自己的另一种格式")
    if st["drop_ratio"] > 0.01:
        out.append(f"丢帧 {st['drop_ratio']:.1%}：转发链路在丢数据"
                   f"（网络/无线放大器信号差，或厂商软件那边来不及写）")
    rate = st["observed_rate"]
    if rate and abs(rate - ap.fs) / ap.fs > 0.05:
        out.append(f"实测 {rate:.0f} 样本/s 与标称 {ap.fs:.0f} 差得较多："
                   "确认设备采样率，或把 --fs 改成实际值")
    if not any(canon_label(n).upper() in ("F3", "F4") for n in ap.channel_names):
        out.append("通道名里没有 F3/F4：EI 会退化成全通道平均，不是额区指标")
    return out


def cmd_watch(args) -> int:
    from ..processing.preprocess import StreamingFilter
    from .calibrate_live import HINTS, _enable_ansi

    ap = _open(args)
    _summary(ap)
    if ap.label_note:
        print("  ⚠ " + ap.label_note)

    filt = StreamingFilter(ap.fs, low=0.5, high=45.0, notch=50.0)
    keep = int(ap.fs * 2)
    raw_ring: deque = deque(maxlen=keep)
    flt_ring: deque = deque(maxlen=keep)

    print("\n  每 0.5 秒刷新一次；Ctrl+C 退出。")
    use_ansi = _enable_ansi()
    t0 = time.monotonic()
    last_draw = 0.0
    try:
        while True:
            f = ap.poll()
            if f is not None:
                for i in range(f.n_samples):
                    raw_ring.append(f.channels[:, i])
                y = filt.apply(f.channels)
                for i in range(y.shape[1]):
                    flt_ring.append(y[:, i])

            now = time.monotonic()
            if args.seconds and now - t0 >= args.seconds:
                break
            if now - last_draw < 0.5:
                time.sleep(0.01)
                continue
            last_draw = now
            lines = _table(ap, raw_ring, flt_ring)
            if lines is None:
                continue
            st = ap.stats
            rtxt = f"{st['observed_rate']:>5.0f}/s" if st["observed_rate"] else "    —/s"
            head = (f"t={now - t0:5.1f}s  样本 {st['samples']:>7d}  "
                    f"{rtxt}  丢帧 {st['drop_ratio']:.1%}  "
                    f"{st['proto'].upper()}")
            text = "\n".join([head] + lines)
            if use_ansi:
                sys.stdout.write("\033[H\033[J" + text + "\n")
            else:
                sys.stdout.write(text + "\n")
            sys.stdout.flush()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        ap.close()

    _summary(ap)
    for h in _hints(ap) or []:
        print("  ⚠ " + h)
    return 0


def cmd_record(args) -> int:
    ap = _open(args)
    _summary(ap)
    if ap.label_note:
        print("  ⚠ " + ap.label_note)

    out = args.record or os.path.join(DATA_DIR, time.strftime("raw_forward_%Y%m%d_%H%M%S.bdf"))
    if not os.path.isabs(out):
        out = os.path.join(os.getcwd(), out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    print(f"\n  录 {args.seconds:.0f} s → {out}")
    print("  录制期间不要关厂商软件，也不要停止转发。\n", flush=True)

    cols: list[np.ndarray] = []
    total = 0
    need = int(args.seconds * ap.fs)
    t0 = time.monotonic()
    try:
        while total < need:
            f = ap.poll()
            if f is None:
                time.sleep(0.005)
                if time.monotonic() - t0 > args.seconds + 15:
                    print("✗ 超时：转发停了", flush=True)
                    break
                continue
            cols.append(f.channels)
            total += f.n_samples
            if int(time.monotonic() - t0) % 5 == 0:
                sys.stdout.write(f"\r  {total / ap.fs:5.1f} / {args.seconds:.0f} s")
                sys.stdout.flush()
    finally:
        ap.close()
    print()

    if total < int(args.seconds * ap.fs * 0.5):
        print(f"✗ 只收到 {total / ap.fs:.1f} s，不足一半，不保存")
        return 3

    sig = np.concatenate(cols, axis=1)[:, :need]
    peak = float(np.max(np.abs(sig))) if sig.size else 100.0
    lim = max(100.0, float(np.ceil(peak * 1.2 / 100.0) * 100.0))

    from .make_test_bdf import write_bdf
    from .record_live import _verify

    write_bdf(out, sig, ap.channel_names, ap.fs, phys_min=-lim, phys_max=lim)
    print(f"✓ 已保存 {out}")
    print(f"  {len(ap.channel_names)} 导 @ {ap.fs:.0f} Hz，{sig.shape[1] / ap.fs:.1f} s，"
          f"量程 ±{lim:.0f} µV")
    print(_verify(out, sig))
    return 0


def cmd_probe(args) -> int:
    ap = _open(args)
    _summary(ap)
    if ap.label_note:
        print("  ⚠ " + ap.label_note)

    from ..processing.preprocess import StreamingFilter

    filt = StreamingFilter(ap.fs, low=0.5, high=45.0, notch=50.0)
    keep = int(ap.fs * 2)
    raw_ring: deque = deque(maxlen=keep)
    flt_ring: deque = deque(maxlen=keep)

    print(f"\n  采 {args.seconds:.0f} s 看接触质量……", flush=True)
    t0 = time.monotonic()
    while time.monotonic() - t0 < args.seconds:
        f = ap.poll()
        if f is None:
            time.sleep(0.01)
            continue
        for i in range(f.n_samples):
            raw_ring.append(f.channels[:, i])
        y = filt.apply(f.channels)
        for i in range(y.shape[1]):
            flt_ring.append(y[:, i])
    ap.close()

    lines = _table(ap, raw_ring, flt_ring)
    if lines is None:
        print("  ✗ 数据不足 1 秒，无法给接触判定")
    else:
        print("\n" + "\n".join(lines))
    _summary(ap)
    hints = _hints(ap)
    for h in hints:
        print("  ⚠ " + h)
    if not hints:
        print("  ✓ 帧格式、采样率、校验都正常，可以接到游戏里：")
        print("    双击 转发模式启动.bat，或命令行：")
        print(f"    python run.py --mode forward --fwd-port {ap.port}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="probe_forward",
        description="监听厂商软件的「数据转发」，检查帧格式与信号质量（数据源是它，不是我们）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    ap.add_argument("--port", type=int, default=20000, help="监听端口，与厂商软件里填的一致")
    ap.add_argument("--proto", default="auto", choices=["auto", "tcp", "udp"],
                    help="转发协议；默认 auto（TCP/UDP 同时监听）")
    ap.add_argument("--byteorder", default="auto", choices=["auto", "little", "big"],
                    help="24 位采样字节序；默认按信号自证")
    ap.add_argument("--fs", type=float, default=2000.0, help="标称采样率")
    ap.add_argument("--scale", type=float, default=None,
                    help="计数→µV 系数，默认与 HID 一致（0.000892578）")
    ap.add_argument("--timeout", type=float, default=30.0, help="等厂商软件连上的秒数")
    ap.add_argument("--seconds", type=float, default=8.0, help="采多久（watch 模式下为 0=一直跑）")
    ap.add_argument("--watch", action="store_true", help="连续刷新各导接触质量")
    ap.add_argument("--record", nargs="?", const="", default=None, metavar="文件",
                    help="边收边存 BDF；不给路径则自动命名到 data/")
    ap.add_argument("--dump", default=None, metavar="文件",
                    help="把收到的原始字节原样存下来（排查协议用）")
    args = ap.parse_args(argv)

    global _SINK
    sink = None
    if args.dump:
        path = args.dump if os.path.isabs(args.dump) else os.path.join(os.getcwd(), args.dump)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        sink = open(path, "wb")
        _SINK = sink
        print(f"  原始字节将转储到 {path}")

    try:
        if args.record is not None:
            if args.seconds <= 0:
                args.seconds = 60.0
            return cmd_record(args)
        if args.watch:
            if args.seconds <= 0:
                args.seconds = 0.0
            return cmd_watch(args)
        return cmd_probe(args)
    except Exception as exc:                       # noqa: BLE001
        print(f"✗ {exc}")
        return 2
    finally:
        if sink is not None:
            sink.close()


if __name__ == "__main__":
    sys.exit(main())
