"""直读放大器并落盘为标准 BDF —— 不经过厂商软件。

为什么需要它：游戏只存派生指标（EI 曲线、分数、锚点），不存原始波形。
要做数据存档，或者把数据丢进 EEGLAB / MNE / Brainstorm 复算，就得自己录。

用法：
    python -m backend.tools.record_live                  # Ctrl+C 结束
    python -m backend.tools.record_live --seconds 120
    python -m backend.tools.record_live --out data/rest.bdf --csv

产物（默认落在 focus-monopoly/data/）：
    raw_<时间戳>.bdf   标准 BDF，8 导 @ 2000 Hz，单位 µV
    raw_<时间戳>.txt   采集摘要：时长、实测采样率、丢帧、各导 rms 与削顶比例

录之前先确认厂商软件已退出——它还在读同一个 HID 时，这一路可能开始丢帧，
文件里就出现空洞。摘要里的「丢帧率」超过 5% 就说明这份数据不要用。
（要两边同时跑，改用 probe_lsl 走 LSL 订阅，那种模式不碰设备。）
"""

from __future__ import annotations

import argparse
import os
import time
from datetime import datetime

import numpy as np

from ..acquisition.hid_device import CHANNELS, FS, SCALE_UV
from .calibrate_live import LiveStream, _diagnose, _open_stream
from .make_test_bdf import write_bdf

# 24 位满量程（±7487.27 µV）。BDF 头的量程必须照这个写，
# 写小了（比如合成数据用的 ±200）会把整段信号削平在轨上。
FULL_SCALE_UV = 8388607.0 * SCALE_UV

PROJ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(PROJ, "data")


def _summary(sig: np.ndarray, meta: dict) -> str:
    rms = np.sqrt((sig ** 2).mean(axis=1))
    clip = (np.abs(sig) >= FULL_SCALE_UV * 0.999).mean(axis=1)
    got, lost = int(meta["got"]), int(meta["lost"])
    rate_line = f"丢帧      {lost} 帧（收到 {got} 帧"
    if lost or got:
        rate_line += f"，丢帧率 {lost / max(1, got + lost):.1%}"
    rate_line += "）"

    lines = [
        "JL-EEG-NF-I 采集摘要",
        f"文件      {meta['path']}",
        f"开始      {meta['started']}",
        f"时长      {meta['duration']:.1f} s（{sig.shape[1]} 样本）",
        f"采样率    {meta['rate']:.0f} Hz（标称 {FS:.0f}）",
        rate_line,
        "",
        "  导联      rms(µV)   削顶比例",
    ]
    for i, name in enumerate(CHANNELS):
        lines.append(f"  {name:<8}{rms[i]:>9.2f}{clip[i]:>10.2%}")
    return "\n".join(lines)


def save_bdf(out: str, sig: np.ndarray, meta: dict) -> str:
    """写 BDF + 同名摘要 txt，返回摘要文本。"""
    write_bdf(out, sig, list(CHANNELS), FS,
              phys_min=-FULL_SCALE_UV, phys_max=FULL_SCALE_UV)
    text = _summary(sig, dict(meta, path=out))
    with open(os.path.splitext(out)[0] + ".txt", "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return text


def _verify(out: str, sig: np.ndarray) -> str:
    """把刚写的文件读回来逐导核对。

    量程写错时不是整份都坏，而是**只有超量程的那几路被削平**（比如把
    ±7487 写成 ±200，只有直流大的导联会贴在 ±200 上）。所以必须全通道比，
    只比首通道会漏掉。
    """
    from ..acquisition.bdf_replay import BdfFile

    try:
        bdf = BdfFile(out)
    except Exception as exc:  # noqa: BLE001
        return f"✗ 读回失败：{exc}"

    try:
        head = (f"读回校验：{bdf.n_signals} 导 @ {bdf.fs:.0f} Hz，"
                f"{bdf.duration:.1f} s，{'/'.join(bdf.labels)}")
        blk = next(bdf.iter_records(), None)
        if blk is None:
            return head + "\n  ✗ 文件里没有数据记录"

        m = min(blk.shape[0], sig.shape[0])
        n = min(blk.shape[1], sig.shape[1])
        if m <= 0 or n <= 0:
            return head

        r_file = np.sqrt((blk[:m, :n] ** 2).mean(axis=1))
        r_src = np.sqrt((sig[:m, :n].astype(np.float64) ** 2).mean(axis=1))
        off = []
        for i in range(m):
            if r_src[i] > 1e-6 and abs(r_file[i] - r_src[i]) / r_src[i] > 0.02:
                off.append(f"{CHANNELS[i] if i < len(CHANNELS) else i}"
                           f"（文件 {r_file[i]:.1f} / 源 {r_src[i]:.1f} µV）")
        if off:
            return (head + "\n  ⚠ 这些导联的幅度对不上，量程可能写错："
                    + "、".join(off))
        return head + f"\n  ✓ {m} 导幅度一致"
    finally:
        bdf.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="直读采集并落盘 BDF（不依赖厂商软件）")
    ap.add_argument("--seconds", type=float, default=0.0, help="采集秒数；0 = 按 Ctrl+C 停")
    ap.add_argument("--out", default="", help="输出 .bdf 路径")
    ap.add_argument("--csv", action="store_true", help="另存一份 CSV（体积很大）")
    ap.add_argument("--force", action="store_true", help="数据流异常也继续（不建议）")
    args = ap.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = args.out or os.path.join(DATA_DIR, f"raw_{ts}.bdf")

    st = LiveStream()
    if not _open_stream(st):
        return 2

    warn = _diagnose(st)
    if warn:
        print("\n" + warn + "\n", flush=True)
        if not args.force:
            st.close()
            print("✗ 没开始采集。确认厂商软件完全退出后重跑；确要录可加 --force。", flush=True)
            return 3
        print("（--force：照录，摘要里会标出丢帧）\n", flush=True)

    print("开始采集：" + (f"{args.seconds:.0f} 秒" if args.seconds > 0 else "按 Ctrl+C 结束"))
    print("  现在不要碰电极、不要说话。\n", flush=True)

    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    s0 = dict(st.adapter.stats)
    n0 = st.n_total
    t0 = time.monotonic()
    last_ui = -1.0
    idle_since: float | None = None
    chunks: list[np.ndarray] = []

    try:
        while True:
            el = time.monotonic() - t0
            if args.seconds > 0 and el >= args.seconds:
                break

            got = st.pull(timeout_s=0.05)
            for f in got:
                chunks.append(f.channels)

            if got:
                idle_since = None
            elif idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since > 5.0:
                print("\n✗ 5 秒没有新数据，提前结束。", flush=True)
                break

            if el - last_ui >= 1.0:
                last_ui = el
                tail = f"/{args.seconds:.0f}s" if args.seconds > 0 else ""
                print(f"  {el:6.1f}{tail}  样本 {st.n_total - n0:>8d}", end="\r", flush=True)
    except KeyboardInterrupt:
        print("\n手动停止。", flush=True)

    dt = max(1e-6, time.monotonic() - t0)
    s1 = dict(st.adapter.stats)
    st.close()

    if not chunks:
        print("\n✗ 没采到数据，不写文件。", flush=True)
        return 4

    sig = np.concatenate(chunks, axis=1).astype(np.float32)
    step = int(FS)
    n_use = (sig.shape[1] // step) * step
    if sig.shape[1] % step:
        print(f"\n  尾部 {sig.shape[1] % step} 个样本不满 1 s，BDF 会丢掉（可忽略）", flush=True)
    if n_use == 0:
        print("✗ 不足 1 秒，写不成 BDF。", flush=True)
        return 4
    sig = sig[:, :n_use]

    meta = {
        "started": started,
        "duration": sig.shape[1] / FS,
        "rate": (st.n_total - n0) / dt,
        "lost": s1.get("dropped_frames", 0) - s0.get("dropped_frames", 0),
        "got": 2 * (s1.get("reports", 0) - s0.get("reports", 0)),
    }
    text = save_bdf(out, sig, meta)
    print("\n" + text, flush=True)
    print("\n" + _verify(out, sig), flush=True)

    if args.csv:
        csv_path = os.path.splitext(out)[0] + ".csv"
        arr = np.column_stack([np.arange(sig.shape[1]) / FS, sig.T])
        np.savetxt(csv_path, arr, fmt="%.3f", delimiter=",",
                   header="t," + ",".join(CHANNELS), comments="")
        print(f"\nCSV 已写出：{csv_path}（{os.path.getsize(csv_path) / 1e6:.1f} MB）", flush=True)

    print(f"\n✓ 完成：{out}", flush=True)
    print("  可用 EEGLAB / MNE 打开；或 "
          f"python -m backend.tools.probe_bdf --path \"{out}\"", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
