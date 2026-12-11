"""HID 设备探测工具。

用途：确认「设备在不在」、「数据通不通」、「各导信号什么样」。

    python -m backend.tools.probe_hid                  # 只枚举
    python -m backend.tools.probe_hid --read 0x1234 0x5678   # 打印原始报告十六进制
    python -m backend.tools.probe_hid --decode         # 用已破解的协议解 5 秒，看各导统计

`--read` 只把原始字节打出来，不做解析——适合遇到新固件时从零对照。
`--decode` 走 `acquisition.hid_device` 里的正式解析器，用来判断信号质不质量。
"""

from __future__ import annotations

import argparse
import sys
import time

KEYWORDS = ("eeg", "jl", "杰联", "neuro", "bio", "feedback", "mind")


def list_devices() -> int:
    print("=" * 68)
    print("HID 设备枚举")
    print("=" * 68)

    try:
        import hid  # type: ignore
    except ImportError:
        print("未安装 hidapi。安装后再来：")
        print("    pip install hidapi")
        print()
        print("没有 hidapi 也可以先看系统层面的设备列表：")
        print("    Windows: 设备管理器 → 人体学输入设备（HID）")
        print("    或者用 USBPcap + Wireshark 直接抓官方服务端的通信")
        return 1

    try:
        devices = hid.enumerate()
    except Exception as exc:                      # noqa: BLE001
        print(f"枚举失败：{exc}")
        return 1

    if not devices:
        print("没有枚举到任何 HID 设备。检查放大器是否已上电、USB 是否插好。")
        return 1

    hits = []
    seen = set()
    for d in devices:
        vid = d.get("vendor_id") or 0
        pid = d.get("product_id") or 0
        name = " ".join(str(x) for x in (
            d.get("manufacturer_string"), d.get("product_string"),
            d.get("product_string"), d.get("path"),
        ) if x)
        key = (vid, pid, d.get("product_string"))
        if key in seen:
            continue
        seen.add(key)

        suspect = any(k in name.lower() for k in KEYWORDS)
        mark = "  ← 疑似" if suspect else ""
        if suspect:
            hits.append((vid, pid, d.get("product_string")))

        print(f"  VID={vid:#06x}  PID={pid:#06x}  "
              f"{d.get('manufacturer_string') or '-':<18} "
              f"{d.get('product_string') or '-':<26}{mark}")

    print()
    if hits:
        print("疑似目标设备：")
        for vid, pid, name in hits:
            print(f"  {name}  →  VID={vid:#06x} PID={pid:#06x}")
        print()
        print("下一步：")
        print(f"  1. 用官方服务端连上设备，Wireshark(USBPcap) 抓包")
        print(f"  2. 从抓包里导出 HID Report Descriptor")
        print(f"  3. 运行  python -m backend.tools.probe_hid --read "
              f"{hits[0][0]:#06x} {hits[0][1]:#06x}")
        print("  4. 对照两者，补全 hid_device.py 的 _frame_from_buffer()")
    else:
        print("没有匹配到明显带 EEG/杰联 字样的设备。")
        print("可以按 VID/PID 自己筛：设备管理器 → 属性 → 详细信息 → 硬件 ID。")
    return 0


def read_raw(vid: int, pid: int, seconds: float = 10.0) -> int:
    try:
        import hid  # type: ignore
    except ImportError:
        print("需要 hidapi：pip install hidapi")
        return 1

    print(f"尝试打开 VID={vid:#06x} PID={pid:#06x}，读取 {seconds:.0f} 秒原始报告…")
    dev = hid.device()
    try:
        dev.open(vid, pid)
    except Exception as exc:                      # noqa: BLE001
        print(f"打开失败：{exc}")
        print("常见原因：官方服务端还占着设备（它可能以独占方式打开），先把它关掉；")
        print("           或者放大器没上电 / USB 线不支持数据传输。")
        return 1

    dev.set_nonblocking(1)
    t0 = time.monotonic()
    n = 0
    try:
        while time.monotonic() - t0 < seconds:
            report = dev.read(64, timeout_ms=50)
            if not report:
                continue
            n += 1
            if n <= 12:
                print(f"  #{n:02d} len={len(report):2d}  " + " ".join(f"{b:02x}" for b in report[:32]))
            time.sleep(0.001)
    finally:
        dev.close()

    print(f"共收到 {n} 个报告。")
    if n == 0:
        print("一个报告都没收到——设备可能在等控制指令（start/stop）才会往外推数据，")
        print("这正是需要抓官方服务端通信的原因。")
    else:
        print("把上面的字节序列和抓包结果对照，就能定位包头、样本位深和通道排列。")
    return 0


def decode_stream(seconds: float = 5.0) -> int:
    """用正式解析器读一段，打印各导统计，判断信号质量。"""
    import numpy as np

    from ..acquisition.hid_device import CHANNELS, FS, JLEegHidAdapter

    a = JLEegHidAdapter()
    print(f"连接 VID={a.vid:#06x} PID={a.pid:#06x}，解码 {seconds:.0f} 秒…")
    try:
        a.open()
    except Exception as exc:                      # noqa: BLE001
        print(f"失败：{exc}")
        return 1

    rows = []
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < seconds:
            f = a.poll()
            if f is None:
                time.sleep(0.005)
                continue
            rows.append(f.channels)
    finally:
        a.close()

    if not rows:
        print("没解出任何样本。")
        return 1

    x = np.concatenate(rows, axis=1)              # (8, n)
    dur = x.shape[1] / FS
    print(f"\n解出 {x.shape[1]} 个样本 / {dur:.2f} s  "
          f"→ {x.shape[1]/dur:.0f} Hz   丢帧 {a.stats['dropped_frames']}  "
          f"校验错 {a.stats['bad_checksum']}")
    print("\n  导联      均值       标准差      峰峰值    最大绝对值")
    for i, name in enumerate(CHANNELS):
        col = x[i]
        print(f"  {name:<6}{col.mean():>10.1f}{col.std():>11.1f}"
              f"{np.ptp(col):>12.1f}{np.abs(col).max():>12.1f}")
    print("\n提示：均值接近 ±7487 µV 或峰峰值接近 0 → 该导贴轨/脱落；"
          "50 Hz 含量高 → 电极悬空（用 calibrate_live watch 看细节）。")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="JL-EEG-NF-I HID 探测")
    ap.add_argument("--read", nargs=2, metavar=("VID", "PID"), help="尝试读取原始报告，十六进制或十进制")
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--decode", action="store_true", help="用已知协议解码并打印各导统计")
    args = ap.parse_args()

    if args.decode:
        sys.exit(decode_stream(args.seconds))
    if args.read:
        vid, pid = (int(x, 0) for x in args.read)
        sys.exit(read_raw(vid, pid, args.seconds))
    sys.exit(list_devices())


if __name__ == "__main__":
    main()
