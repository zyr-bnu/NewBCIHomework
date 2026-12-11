"""数据转发接收端的端到端自检（不需要真设备）。

跑法：
    python -m backend.tests.test_forward

覆盖的都是"会静默出错"的地方：
  - 24 位三字节的字节序（小端/大端/自动判定）
  - 校验和错误的帧不能进数据
  - TCP 拆包（一次读不到整帧）
  - 序号跳变 = 丢帧，要算进 drop_ratio
  - UDP 与 TCP 两条路
"""

from __future__ import annotations

import socket
import threading
import time

import numpy as np

from ..acquisition.forward import ForwardAdapter
from ..acquisition.hid_device import CHANNELS, FS, SCALE_UV
from ..tools.fake_forward import Sender, encode_frames, synth_uv

TOL = SCALE_UV * 1.5          # 24 位量化误差


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def run_case(*, proto="tcp", byteorder="auto", vals=None, n=400, fs=1000.0,
             skip=(), bad=(), split=0, chunk=10, send_byteorder="little",
             timeout=6.0):
    """起接收端 + 发送端，收满 n 个样本（或超时）后返回 (adapter, samples)。"""
    vals = synth_uv(n, fs) if vals is None else vals
    n = vals.shape[0]
    port = free_port()
    ap = ForwardAdapter(proto=proto, port=port, fs=fs, byteorder=byteorder,
                        flush_samples=1, connect_wait_s=5.0, detect_samples=200)
    err = {}

    def _send():
        try:
            s = Sender(port, proto, byteorder=send_byteorder, fs=fs, chunk=chunk)
            s.connect(timeout=5.0)
            s.send_frames(encode_frames(vals, send_byteorder, skip=skip, bad=bad),
                          realtime=True, split=split)
            s.close()
        except Exception as exc:                      # noqa: BLE001
            err["e"] = exc

    th = threading.Thread(target=_send, daemon=True)
    th.start()
    ap.open()
    th.join(timeout=timeout)

    frames = []
    total = 0
    t_end = time.monotonic() + 1.5
    while total < n - len(set(skip)) and time.monotonic() < t_end:
        f = ap.poll()
        if f is None:
            time.sleep(0.01)
            continue
        frames.append(f.channels)
        total += f.n_samples
    time.sleep(0.05)
    ap.close()
    if err:
        raise err["e"]
    out = np.concatenate(frames, axis=1) if frames else np.zeros((len(CHANNELS), 0))
    return ap, out


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name, fn):
        try:
            detail = fn() or ""
            results.append((name, True, detail))
        except AssertionError as exc:
            results.append((name, False, str(exc)))
        except Exception as exc:                      # noqa: BLE001
            results.append((name, False, f"{type(exc).__name__}: {exc}"))

    # 1. 小端逐值核对：用可预测的斜坡，任何一位错位都会露出来
    def t_little():
        vals = np.zeros((300, 8))
        for c in range(8):
            vals[:, c] = np.linspace(-50, 50, 300) + c * 5
        ap, out = run_case(vals=vals, byteorder="little", send_byteorder="little",
                           n=300)
        assert out.shape[1] >= 250, f"只收到 {out.shape[1]} 个样本"
        diff = np.abs(out[:, :250] - vals[:250].T)
        assert diff.max() < TOL, f"最大偏差 {diff.max():.4f} µV 超过量化误差"
        assert ap.stats["byteorder"] == "little"
        return f"{out.shape[1]} 样本，最大偏差 {diff.max():.4f} µV"

    # 2. 大端
    def t_big():
        vals = synth_uv(300, 1000.0)
        ap, out = run_case(vals=vals, byteorder="big", send_byteorder="big", n=300)
        assert out.shape[1] >= 250
        diff = np.abs(out[:, :250] - vals[:250].T)
        assert diff.max() < TOL, f"最大偏差 {diff.max():.4f} µV"
        return f"{out.shape[1]} 样本，最大偏差 {diff.max():.4f} µV"

    # 3. 自动判定：小端
    def t_auto_little():
        vals = synth_uv(600, 1000.0)
        ap, out = run_case(vals=vals, byteorder="auto", send_byteorder="little", n=600)
        assert ap.byteorder == "little", f"判成了 {ap.byteorder}"
        assert ap.byteorder_conf > 0.5, f"置信度只有 {ap.byteorder_conf:.0%}"
        return f"判为 little，置信 {ap.byteorder_conf:.0%}"

    # 4. 自动判定：大端
    def t_auto_big():
        vals = synth_uv(600, 1000.0)
        ap, out = run_case(vals=vals, byteorder="auto", send_byteorder="big", n=600)
        assert ap.byteorder == "big", f"判成了 {ap.byteorder}"
        return f"判为 big，置信 {ap.byteorder_conf:.0%}"

    # 5. TCP 拆包：每次只写 3 字节，一帧要跨 10 次读
    def t_split():
        vals = synth_uv(300, 1000.0)
        ap, out = run_case(vals=vals, byteorder="little", send_byteorder="little",
                           split=3, n=300)
        assert out.shape[1] >= 250, f"拆包后只收到 {out.shape[1]}"
        assert ap.stats["bad_checksum"] == 0, "拆包被误判成校验错"
        return f"{out.shape[1]} 样本，校验错 0"

    # 6. 校验和错误：坏帧必须丢掉，不能污染数据
    def t_checksum():
        vals = synth_uv(300, 1000.0)
        ap, out = run_case(vals=vals, byteorder="little", send_byteorder="little",
                           bad=(50, 51, 52), n=300)
        st = ap.stats
        assert st["bad_checksum"] >= 3, f"只记到 {st['bad_checksum']} 个坏帧"
        assert out.shape[1] < 300, "坏帧被当成好数据收下了"
        return f"坏帧 {st['bad_checksum']} 个，有效样本 {out.shape[1]}"

    # 7. 丢帧统计：序号跳 3
    def t_drop():
        vals = synth_uv(300, 1000.0)
        ap, out = run_case(vals=vals, byteorder="little", send_byteorder="little",
                           skip=(100, 101, 102), n=300)
        st = ap.stats
        assert st["dropped_frames"] == 3, f"丢帧记成 {st['dropped_frames']}"
        assert 0.0 < st["drop_ratio"] < 0.02
        return f"丢帧 {st['dropped_frames']}，比例 {st['drop_ratio']:.1%}"

    # 8. UDP
    def t_udp():
        vals = synth_uv(300, 1000.0)
        ap, out = run_case(vals=vals, proto="udp", byteorder="little",
                           send_byteorder="little", n=300)
        assert out.shape[1] >= 250, f"UDP 只收到 {out.shape[1]}"
        assert ap.proto == "udp"
        return f"UDP {out.shape[1]} 样本"

    # 9. 实测速率（adapter 自己算的 observed_rate，不能靠外面掐表）
    def t_rate():
        vals = synth_uv(500, 1000.0)
        t0 = time.monotonic()
        ap, out = run_case(vals=vals, byteorder="little", send_byteorder="little",
                           n=500, chunk=20)
        dt = time.monotonic() - t0
        rate = out.shape[1] / dt
        obs = ap.stats["observed_rate"]
        assert 800 < rate < 1200, f"实测 {rate:.0f}/s，离 1000 太远"
        assert 850 < obs < 1150, f"adapter 报的 {obs:.0f}/s 不对（首末样本窗口算法）"
        return f"{rate:.0f} 样本/s（adapter 报 {obs:.0f}）"

    check("小端逐值核对", t_little)
    check("大端逐值核对", t_big)
    check("自动判定（小端）", t_auto_little)
    check("自动判定（大端）", t_auto_big)
    check("TCP 拆包", t_split)
    check("校验和错误丢弃", t_checksum)
    check("丢帧统计", t_drop)
    check("UDP 通路", t_udp)
    check("实测速率", t_rate)

    print("\n数据转发接收端自检")
    print("=" * 58)
    bad = 0
    for name, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name:<16}{detail}")
        bad += 0 if ok else 1
    print("=" * 58)
    print(f"  结论：{'全部通过' if bad == 0 else f'{bad} 项失败'}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
