"""模拟厂商软件的「数据转发」发送端（无设备时自测用）。

它按 MultiDevice.exe 的格式组帧，然后像厂商软件那样**主动连到**接收端：

    0x55 | 序号 | 0x01 | 24 | 8 导 × 3 字节（24 位） | 校验和

用途有两个：
  1. 没有放大器时验证接收端/游戏能不能跑通（`--seconds 30` 边跑边玩）
  2. 回归测试：`backend.tests.test_forward` 直接复用 encode_frames()

示例：
    python -m backend.tools.fake_forward --port 20000 --seconds 30
    python -m backend.tools.fake_forward --proto udp --byteorder big
"""

from __future__ import annotations

import argparse
import socket
import sys
import time
from typing import Iterable, Iterator

import numpy as np

from ..acquisition.forward import FRAME_HEAD, FRAME_SAMPLE_TYPE, HEADER_LEN, SAMPLE_TYPES
from ..acquisition.forward import _decode_counts
from ..acquisition.hid_device import CHANNELS, FS, SCALE_UV


def encode_frames(vals_uv: np.ndarray,
                  byteorder: str = "little",
                  scale: float = SCALE_UV,
                  seq0: int = 0,
                  skip: Iterable[int] = (),
                  bad: Iterable[int] = ()) -> Iterator[bytes]:
    """把 (n, nch) 的微伏值编成 29 字节帧序列。

    skip: 这些下标的帧不发送（用来模拟丢帧，序号会跳）
    bad : 这些下标的帧故意写错校验和
    """
    skip = set(skip)
    bad = set(bad)
    seq = int(seq0) & 0xFF
    for i in range(vals_uv.shape[0]):
        dig = np.clip(np.round(vals_uv[i] / scale), -(1 << 23), (1 << 23) - 1).astype(np.int64)
        dig = np.where(dig < 0, dig + (1 << 24), dig)
        out = bytearray()
        out.append(FRAME_HEAD)
        out.append(seq)
        out.append(FRAME_SAMPLE_TYPE)
        out.append(len(dig) * 3)
        for v in dig:
            v = int(v)
            if byteorder == "little":
                out += bytes((v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF))
            else:
                out += bytes(((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF))
        csum = sum(out) & 0xFF
        if i in bad:
            csum ^= 0xFF
        out.append(csum)
        if i not in skip:
            yield bytes(out)
        seq = (seq + 1) & 0xFF


def synth_uv(n: int, fs: float, nch: int = len(CHANNELS),
             hz: float = 10.0, amp_uv: float = 20.0, seed: int = 7) -> np.ndarray:
    """合成一段像脑电的信号：α + β + 少量 θ/噪声 + 每导不同的直流偏置。

    只放一根 10 Hz 正弦时 EI = ln(β/α+θ) 会掉到 -4.8，分数一路压到 0，
    拿它演示会像「坏了」。真实静息脑电的 β 功率约为 α 的一半，所以这里
    按 α:β ≈ 1:0.75（幅度）配比，并让 β 幅度缓慢起伏，分数才会在 40–65
    之间自然浮动。
    """
    rng = np.random.default_rng(seed)
    t = np.arange(n) / fs
    base = amp_uv * np.sin(2 * np.pi * hz * t)
    beta_amp = 0.75 * amp_uv * (1.0 + 0.35 * np.sin(2 * np.pi * 0.08 * t))
    beta = beta_amp * np.sin(2 * np.pi * 20.0 * t)
    theta = 0.15 * amp_uv * np.sin(2 * np.pi * 5.5 * t + 0.7)
    x = np.empty((n, nch))
    for c in range(nch):
        gain = 0.7 + 0.1 * c
        ph = 0.35 * c
        x[:, c] = (gain * (base + beta * np.cos(ph) + theta)
                   + rng.normal(0, 2.0, n) + (c - 3.5) * 3.0)
    return x


class Sender:
    """按实时节奏把帧发出去；proto=tcp 时先连上（模拟厂商软件是客户端）。"""

    def __init__(self, port: int, proto: str = "tcp", host: str = "127.0.0.1",
                 byteorder: str = "little", fs: float = FS, chunk: int = 1):
        self.port = int(port)
        self.host = host
        self.proto = proto
        self.byteorder = byteorder
        self.fs = float(fs)
        self.chunk = max(1, int(chunk))
        self._sock = None

    def connect(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if self.proto == "udp":
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.connect((self.host, self.port))
                else:
                    s = socket.create_connection((self.host, self.port), timeout=1.0)
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._sock = s
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def send_frames(self, frames: Iterator[bytes], realtime: bool = True,
                    split: int = 0) -> int:
        """发送帧；split>0 时每次只写 split 字节（模拟 TCP 拆包）。"""
        assert self._sock is not None
        n = 0
        per = 1.0 / self.fs        # 每帧的发送间隔（按帧计，不按批计）
        t_next = time.monotonic()
        buf = bytearray()
        frame_len = HEADER_LEN + 24 + 1
        for fr in frames:
            buf += fr
            n += 1
            if len(buf) >= self.chunk * frame_len or not realtime:
                if split > 0:
                    for i in range(0, len(buf), split):
                        self._sock.sendall(buf[i:i + split])
                else:
                    self._sock.sendall(bytes(buf))
                buf.clear()
            if realtime:
                t_next += per
                d = t_next - time.monotonic()
                if d > 0:
                    time.sleep(d)
        if buf:
            self._sock.sendall(bytes(buf))
        return n

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fake_forward",
                                 description="模拟厂商软件的数据转发发送端（无设备自测）")
    ap.add_argument("--port", type=int, default=20000)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--proto", default="tcp", choices=["tcp", "udp"])
    ap.add_argument("--byteorder", default="little", choices=["little", "big"])
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--fs", type=float, default=FS)
    ap.add_argument("--amp", type=float, default=20.0, help="α 幅度（µV）")
    ap.add_argument("--hz", type=float, default=10.0)
    ap.add_argument("--chunk", type=int, default=20, help="每次 send 含几帧")
    ap.add_argument("--split", type=int, default=0, help=">0 时按该字节数拆开写（测拆包）")
    args = ap.parse_args(argv)

    s = Sender(args.port, args.proto, args.host, args.byteorder, args.fs, args.chunk)
    try:
        s.connect(timeout=5.0)
    except OSError as exc:
        print(f"✗ 连不上 {args.host}:{args.port}（{exc}）\n"
              "  先启动接收端：python -m backend.tools.probe_forward --port "
              f"{args.port}")
        return 2

    n = int(args.seconds * args.fs)
    print(f"→ {args.proto}://{args.host}:{args.port}  发 {n} 帧（{args.seconds:.0f} s，"
          f"{args.byteorder} 字节序），Ctrl+C 停止", flush=True)
    vals = synth_uv(max(1, n), args.fs, amp_uv=args.amp, hz=args.hz)
    t0 = time.monotonic()
    try:
        s.send_frames(encode_frames(vals, args.byteorder), realtime=True, split=args.split)
    except KeyboardInterrupt:
        pass
    finally:
        s.close()
    print(f"发完 {n} 帧，用时 {time.monotonic() - t0:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
