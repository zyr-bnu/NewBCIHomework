"""数据转发接收端：厂商软件把设备数据推到指定 IP:端口，我们做监听方。

为什么需要这条路
----------------
厂商软件（MultiDevice）主界面有「数据转发」：填一个 IP 和端口（1024–65534），
它就把**设备原始数据帧**原样写进那个 socket。它继续持有放大器、继续做阻抗检测，
我们只是另一个数据出口——不需要退出厂商软件，也不需要它支持 LSL。

这个协议不是猜的，是从 MultiDevice.exe 的 IL 里读出来的（v1.0.0）：

    转发点      SocketSvr::ParsePack / ComSvr::ParsePack
                if (packetType/len 命中数据帧) {
                    if (using_tcp_forward)
                        TCPClient_forward.GetStream().Write(packet, 0, packet.Length);
                    else
                        UDPClient_forward.Send(packet, packet.Length);
                }
    组包点      Calcusvr::SendMesage：
                [0]=0x55  [1]=0  [2]=type  [3..6]=长度(int32 LE)  [7..]=载荷  [末]=校验
    设备帧      HID 实测一致：4 字节头（0x55 / 序号 / 类型 / 1 字节长度）+ 载荷 + 1 字节校验，
                载荷 = 8 导 × 3 字节（24 位有符号）。

所以一帧是 29 字节：0x55 | seq | 0x01 | 24 | 8×3 字节 | checksum。
2000 帧/秒 = 2000 Hz（与 HID 直读、厂商 BDF 完全一致）。

字节序：程序里的 getValueSigned3(b2,b1,b0) 把 b2 当最高字节（大端），
但本项目 HID 直读（已用真实设备验证）按小端解。两者不可能同时成立，
所以这里**不写死**：先用约 1 秒数据比较两种字节序下信号的平滑度，
谁像脑电就用谁，并把判定依据记在 stats 里（byteorder_conf）。
真机上如果判定置信度低，界面会明说，不会假装没问题。

单位：24 位计数 × 0.000892578 = µV（与 HID / 厂商 BDF 同一量程 ±7487 µV）。
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections import deque
from typing import Optional

import numpy as np

from .base import DeviceAdapter, DeviceError, Frame
from .hid_device import CHANNELS as HID_CHANNELS
from .hid_device import FS as HID_FS
from .hid_device import SCALE_UV as HID_SCALE_UV

FRAME_HEAD = 0x55
FRAME_SAMPLE_TYPE = 0x01        # HID 实测：0x01 = 8 通道采样帧
FRAME_LEN_BYTES = 1            # 设备帧长度字段只有 1 字节（上限 127）
MAX_PAYLOAD = 255
# 0x55 + 序号 + 类型 + 长度（长度字段本身已经算在这 4 个字节里）
HEADER_LEN = 3 + FRAME_LEN_BYTES
BYTES_PER_SAMPLE = 24              # 8 导 × 3 字节

# 只接受这两类"样本帧"：0x01 是 HID 实测值；0x18 是某些固件把"24 字节"直接写进类型字段
SAMPLE_TYPES = (FRAME_SAMPLE_TYPE, 0x18)


def _claim_port(sock: socket.socket) -> None:
    """把这个 socket 的端口"独占"，别让第二个进程也能绑上。

    Windows 上 SO_REUSEADDR 的语义和 Linux 不一样：它允许**第二个进程**绑同一个
    IP:端口 并成功返回。后果是开了两个接收端，两个都打印"已连上"，
    但厂商软件的数据报只会进其中一个 —— 到底进了哪个不确定。
    现场表现就是"明明在转发，程序说没数据"，极难排查。

    所以 Windows 用 SO_EXCLUSIVEADDRUSE（第二个 bind 直接报 WSAEADDRINUSE，
    我们就能给出"端口已被另一个接收端占用"的明确提示）；其它平台沿用 SO_REUSEADDR。
    """
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _decode_counts(payload: bytes, nch: int, little: bool) -> np.ndarray:
    """把 nch×3 字节按 24 位有符号整数解出来，返回 (k, nch)。"""
    raw = np.frombuffer(payload, dtype=np.uint8)
    k = raw.size // (nch * 3)
    v = raw[:k * nch * 3].reshape(k, nch, 3).astype(np.int32)
    if little:
        dig = v[:, :, 0] | (v[:, :, 1] << 8) | (v[:, :, 2] << 16)
    else:
        dig = v[:, :, 2] | (v[:, :, 1] << 8) | (v[:, :, 0] << 16)
    return np.where(dig >= (1 << 23), dig - (1 << 24), dig)


def _smoothness(counts: np.ndarray) -> tuple[float, float]:
    """给一种字节序打分：(lag-1 相关, 幅度合理性)。

    真脑电在 2000 Hz 下相邻样本高度相关（lag-1 通常 > 0.9）；
    字节序错了就是字节乱序，接近白噪声（lag-1 ≈ 0），幅度还会大几十倍。
    """
    if counts.shape[0] < 64:
        return 0.0, 0.0
    x = counts.astype(np.float64) * HID_SCALE_UV          # µV
    lag = []
    for c in range(x.shape[1]):
        s = x[:, c]
        if np.std(s) < 1e-9:
            lag.append(0.0)
            continue
        a, b = s[:-1], s[1:]
        den = np.std(a) * np.std(b)
        lag.append(float(np.mean((a - a.mean()) * (b - b.mean())) / den) if den > 0 else 0.0)
    rms = np.sqrt((x ** 2).mean(axis=0))
    ok = np.mean((rms > 0.3) & (rms < 300.0))
    return float(np.mean(lag)), float(ok)


class ForwardAdapter(DeviceAdapter):
    """监听厂商软件的数据转发端口，解出 8 导原始脑电。"""

    name = "forward"
    kind = "raw"

    def __init__(self,
                 proto: str = "auto",
                 host: str = "127.0.0.1",
                 port: int = 20000,
                 fs: float = HID_FS,
                 scale_uv: float = HID_SCALE_UV,
                 channels: Optional[list[str]] = None,
                 byteorder: str = "auto",
                 flush_samples: int = 100,
                 connect_wait_s: float = 25.0,
                 detect_samples: int = 1500):
        self.proto_req = str(proto or "auto").strip().lower()
        if self.proto_req not in ("auto", "tcp", "udp"):
            raise DeviceError(f"forward_proto 只能是 auto/tcp/udp，收到 {proto!r}")
        self.host = str(host or "127.0.0.1")
        self.port = int(port)
        self.fs = float(fs)
        self.scale_uv = float(scale_uv)
        self.byteorder_req = str(byteorder or "auto").strip().lower()
        if self.byteorder_req not in ("auto", "little", "big"):
            raise DeviceError(f"forward_byteorder 只能是 auto/little/big，收到 {byteorder!r}")
        self.flush_samples = max(1, int(flush_samples))
        self.connect_wait_s = float(connect_wait_s)
        self.detect_samples = max(64, int(detect_samples))

        self.channel_names = list(channels or [])
        self.nch = len(self.channel_names) if self.channel_names else 0
        self.name = f"forward:{self.host}:{self.port}"

        # ---- 运行态 ----
        self._tcp: Optional[socket.socket] = None
        self._udp: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._peer = ""
        self.proto = ""                       # 实际用上的协议（tcp/udp）
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._rx_lock = threading.Lock()      # 解码状态只允许一个线程碰
        self._buf = bytearray()

        self._lock = threading.Lock()
        self._pending: deque[np.ndarray] = deque()
        self._n_pending = 0
        self._frames = 0
        self._samples = 0
        self._dropped = 0
        self._bad_checksum = 0
        self._resync = 0
        self._types: dict[int, int] = {}
        self._lens: dict[int, int] = {}
        self._last_seq: Optional[int] = None
        self._t_first = 0.0
        # 采样率只能按「真正收到数据的时间跨度」算：连上到出报告之间可能有一段空等，
        # 用那个窗口会把 2000 Hz 算成 2100+，第一份快照甚至会算成上亿。
        self._rx_t_first = 0.0
        self._rx_t_last = 0.0
        self._err: Optional[str] = None
        self.raw_sink = None                  # 可选：二进制转储（probe --dump 用）
        self.first_frame_hex = ""

        # ---- 字节序判定 ----
        self.byteorder = "" if self.byteorder_req == "auto" else self.byteorder_req
        self.byteorder_conf = 1.0 if self.byteorder else 0.0
        self._det_little: list[np.ndarray] = []
        self._det_big: list[np.ndarray] = []
        self._det_n = 0
        self._det_t0 = 0.0
        self._det_lock = threading.Lock()
        self._little = self.byteorder_req != "big"

        self.label_note = ""
        self._open = False

    # ---------------------------------------------------------------- 绑定
    def _bind(self) -> None:
        want_tcp = self.proto_req in ("auto", "tcp")
        want_udp = self.proto_req in ("auto", "udp")

        if want_tcp:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            _claim_port(s)
            try:
                s.bind((self.host, self.port))
                s.listen(4)
                s.settimeout(0.5)
            except OSError as exc:
                s.close()
                raise DeviceError(self._bind_error(exc, "TCP")) from exc
            self._tcp = s

        if want_udp:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _claim_port(u)
            try:
                u.bind((self.host, self.port))
                u.settimeout(0.5)
            except OSError as exc:
                u.close()
                if self._tcp is not None:
                    self._tcp.close()
                    self._tcp = None
                raise DeviceError(self._bind_error(exc, "UDP")) from exc
            self._udp = u

        if self.port == 0:                     # 测试用：取系统分配的真实端口
            got = []
            if self._tcp is not None:
                got.append(self._tcp.getsockname()[1])
            if self._udp is not None:
                got.append(self._udp.getsockname()[1])
            if got:
                self.port = got[0]
                self.name = f"forward:{self.host}:{self.port}"

    def _bind_error(self, exc: OSError, proto: str) -> str:
        busy = getattr(exc, "winerror", None) in (10048, 10013) or exc.errno in (48, 98, 10048)
        head = (f"监听 {self.host}:{self.port}（{proto}）失败：{exc}\n")
        if busy:
            return (head +
                    "  端口被别的程序占着。最常见的是：上一次的接收端/游戏还没关，\n"
                    "  或者 接收数据转发.bat 的窗口还开着。关掉它们，或在厂商软件里\n"
                    "  换一个端口（1024–65534），两边保持一致。")
        return (head +
                "  1) 换一个端口（1024–65534），厂商软件里也改成同一个\n"
                "  2) 确认没有别的程序占用这个端口：\n"
                f"     Get-NetTCPConnection -LocalPort {self.port}")

    def open(self) -> None:
        self._bind()

        if self._tcp is not None:
            self._threads.append(threading.Thread(
                target=self._tcp_accept_loop, name="fwd-tcp", daemon=True))
        if self._udp is not None:
            self._threads.append(threading.Thread(
                target=self._udp_loop, name="fwd-udp", daemon=True))
        for t in self._threads:
            t.start()

        self._open = True
        self._t_first = time.monotonic()
        deadline = time.monotonic() + self.connect_wait_s
        last_note = time.monotonic()
        while time.monotonic() < deadline:
            if self._err:
                break
            with self._lock:
                got = self._frames
            if got >= 5:
                break
            now = time.monotonic()
            if now - last_note >= 5.0:
                last_note = now
                left = max(0.0, deadline - now)
                print(f"  等待厂商软件连上 {self.host}:{self.port} … 还剩 {left:.0f} s",
                      flush=True)
            time.sleep(0.05)

        if self._err:
            err, self._err = self._err, None
            self.close()
            raise DeviceError(err)

        with self._lock:
            got = self._frames
        if got < 5:
            self.close()
            raise DeviceError(self._no_data_message())

        # 等字节序判定（最多再等 2 s）；拿不定就用小端（与 HID 直读一致）并说明
        t_wait = time.monotonic() + 2.0
        while time.monotonic() < t_wait and not self.byteorder:
            if self._err:
                break
            time.sleep(0.02)
        if not self.byteorder:
            self._decide_byteorder(final=True)

    def _no_data_message(self) -> str:
        proto = {"tcp": "TCP", "udp": "UDP"}.get(self.proto_req, "TCP/UDP")
        lines = [
            f"{self.connect_wait_s:.0f} 秒内没有任何数据到达 {self.host}:{self.port}（{proto}）。",
            "按顺序确认：",
            "  1) 厂商软件主界面 →「数据转发」，IP 填 127.0.0.1，端口与本程序一致",
            "     （端口取 1024–65534，两边必须是同一个数字）",
            "  2) 厂商软件已经「开始采集 / 开始阻抗检测」，不是停在待机界面",
            "  3) 点过转发开关后它仍显示已连接；重新点一次可以强制重连",
            "  4) 防火墙：首次监听时 Windows 会弹窗，必须允许；",
            f"     也可以先跑  接收数据转发.bat  看它是否能收到字节",
        ]
        return "\n".join(lines)

    def close(self) -> None:
        self._stop.set()
        for s in (self._conn, self._tcp, self._udp):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self._conn = self._tcp = self._udp = None
        self._threads.clear()
        self._open = False

    # ---------------------------------------------------------------- 线程
    def _tcp_accept_loop(self) -> None:
        assert self._tcp is not None
        while not self._stop.is_set():
            try:
                conn, addr = self._tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(0.5)
            old = self._conn
            self._conn = conn
            self._peer = f"{addr[0]}:{addr[1]}"
            self.proto = "tcp"
            if old is not None:
                # 厂商软件停止转发再开始会新建连接；旧连接留着只会产生半帧噪声
                try:
                    old.close()
                except OSError:
                    pass
            threading.Thread(target=self._tcp_read_loop, args=(conn,),
                             name="fwd-tcp-conn", daemon=True).start()

    def _tcp_read_loop(self, conn: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                data = conn.recv(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            self._on_bytes(data)
        try:
            conn.close()
        except OSError:
            pass

    def _udp_loop(self) -> None:
        assert self._udp is not None
        while not self._stop.is_set():
            try:
                data, addr = self._udp.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            if not self.proto:
                self.proto = "udp"
                self._peer = f"{addr[0]}:{addr[1]}"
            self._on_bytes(data)

    # ---------------------------------------------------------------- 解码
    def _on_bytes(self, data: bytes) -> None:
        if self.raw_sink is not None:
            try:
                self.raw_sink.write(data)
            except OSError:
                self.raw_sink = None
        with self._rx_lock:
            self._buf += data
            buf = self._buf
            while True:
                i = buf.find(FRAME_HEAD)
                if i < 0:
                    # 没有同步头：留 0 字节（0x55 可能刚好在末尾，但单字节无意义）
                    if buf:
                        self._resync += len(buf)
                        del buf[:]
                    return
                if i:
                    self._resync += i
                    del buf[:i]
                if len(buf) < HEADER_LEN:
                    return                       # 连帧头都没齐
                length = buf[3]
                total = HEADER_LEN + length + 1
                if length <= 0 or total > len(buf):
                    if length <= 0 or length > 127:
                        # 长度字段非法：这个 0x55 是数据里的巧合，跳过它重新找
                        self._resync += 1
                        del buf[:1]
                        continue
                    return                       # 帧还没收全，等下一批字节
                body = bytes(buf[:total - 1])
                if (sum(body) & 0xFF) != buf[total - 1]:
                    self._bad_checksum += 1
                    self._resync += 1
                    del buf[:1]
                    continue

                ftype = buf[2]
                seq = buf[1]
                payload = body[HEADER_LEN:]
                with self._lock:
                    self._types[ftype] = self._types.get(ftype, 0) + 1
                    if ftype in SAMPLE_TYPES:
                        self._lens[length] = self._lens.get(length, 0) + 1
                    if not self.first_frame_hex:
                        self.first_frame_hex = bytes(buf[:total]).hex(" ")
                del buf[:total]

                if ftype not in SAMPLE_TYPES:
                    continue
                self._on_frame(seq, payload)

    def _on_frame(self, seq: int, payload: bytes) -> None:
        if not self.nch:
            if len(payload) % 3:
                return
            self.nch = len(payload) // 3
            if not self.nch:
                return
            self.channel_names = (list(HID_CHANNELS) if self.nch == len(HID_CHANNELS)
                                  else [f"ch{i + 1}" for i in range(self.nch)])
            if self.nch == len(HID_CHANNELS):
                self.label_note = (
                    "转发流不带导联名，已按设备接线表假定 CH1..CH8 = "
                    "A1、A2、F3、F4、C3、C4、O1、O2。若专注时分数反而下降，先核对这个顺序")
            else:
                self.label_note = (
                    f"转发流里是 {self.nch} 导，认不出 F3/F4 的位置，"
                    "EI 会退化成全通道平均（不是额区指标），结论里必须注明")

        need = self.nch * 3
        if len(payload) % need:
            return
        k = len(payload) // need

        # 时间戳打在「帧到达」这一刻，而不是 _emit 那一刻：
        # 判字节序期间前 ~1500 帧只进检测缓冲，若等它们一次性 _emit，时间戳会挤成
        # 一个点，把整段窗口算短，2000 Hz 会被报成 2200+。
        now = time.monotonic()
        with self._lock:
            self._frames += 1
            if not self._rx_t_first:
                self._rx_t_first = now
            self._rx_t_last = now
            if self._last_seq is not None:
                step = (seq - self._last_seq) % 256
                if 1 < step <= 32:
                    self._dropped += step - 1
            self._last_seq = seq

        if self.byteorder:
            counts = _decode_counts(payload, self.nch, self._little)
            self._emit(counts)
            return

        # 判定期：两种字节序都留着，攒够样本再选
        with self._det_lock:
            self._det_little.append(_decode_counts(payload, self.nch, True))
            self._det_big.append(_decode_counts(payload, self.nch, False))
            self._det_n += k
            ready = self._det_n >= self.detect_samples
        if ready:
            self._decide_byteorder()

    def _decide_byteorder(self, final: bool = False) -> None:
        with self._det_lock:
            if self.byteorder:                     # 已经判过，不重复改写
                return
            if self._det_n == 0:
                if final:
                    self._little = True
                    self.byteorder = "little"
                    self.byteorder_conf = 0.0
                return

            little = np.vstack(self._det_little)
            big = np.vstack(self._det_big)
            self._det_little.clear()
            self._det_big.clear()
            self._det_n = 0

        lag_l, ok_l = _smoothness(little)
        lag_b, ok_b = _smoothness(big)

        # 先看幅度合理性，再看平滑度：幅度全离谱说明字节序错得离谱
        score_l = ok_l * 2.0 + lag_l
        score_b = ok_b * 2.0 + lag_b
        if abs(score_l - score_b) < 0.03:
            # 分不出来（电极没接、信号接近 0）：用 HID 已验证的小端，并标记低置信
            self._little = True
            self.byteorder_conf = 0.0
        else:
            self._little = score_l > score_b
            self.byteorder_conf = float(min(1.0, abs(score_l - score_b) / 1.5))
        self.byteorder = "little" if self._little else "big"

        self._emit(little if self._little else big)

        print(f"  字节序判定：{self.byteorder}（平滑度 小端 {lag_l:.2f}/{ok_l:.0%} "
              f"vs 大端 {lag_b:.2f}/{ok_b:.0%}，置信 {self.byteorder_conf:.0%}）",
              flush=True)

    def _emit(self, counts: np.ndarray) -> None:
        if counts.size == 0:
            return
        mat = counts.T * self.scale_uv            # (nch, k) µV
        with self._lock:
            self._pending.append(mat)
            self._n_pending += mat.shape[1]
            self._samples += mat.shape[1]

    # ---------------------------------------------------------------- 取数
    @property
    def stats(self) -> dict:
        with self._lock:
            total = self._samples + self._dropped
            return {
                "reports": self._frames,
                "samples": self._samples,
                "dropped_frames": self._dropped,
                "drop_ratio": (self._dropped / total) if total else 0.0,
                "bad_checksum": self._bad_checksum,
                "resync_bytes": self._resync,
                "types": dict(self._types),
                "lengths": dict(self._lens),
                "first_frame": self.first_frame_hex,
                "observed_rate": self._observed_rate(),
                "unit": "uV",
                "stream": self.stream_desc(),
                "labels_ok": self.nch == len(HID_CHANNELS),
                "proto": self.proto or self.proto_req,
                "peer": self._peer,
                "byteorder": self.byteorder or "?",
                "byteorder_conf": self.byteorder_conf,
            }

    def _observed_rate(self) -> float:
        """按首末样本的到达时刻估算速率。

        不足 0.3 s 的窗口一律返回 0（调用方显示为「窗口不足」），
        否则刚连上时的一份快照会算出个天文数字。
        """
        span = self._rx_t_last - self._rx_t_first
        if span < 0.3 or self._samples < 2:
            return 0.0
        return max(0.0, (self._samples - 1) / span)

    def stream_desc(self) -> str:
        proto = self.proto or self.proto_req
        peer = f"，对端 {self._peer}" if self._peer else ""
        return (f"{proto}://{self.host}:{self.port}（{self.nch or '?'} 导，"
                f"{self.fs:.0f} Hz 标称{peer}）")

    def poll(self) -> Optional[Frame]:
        if self._err:
            err, self._err = self._err, None
            raise DeviceError(err)
        if not self._open:
            return None

        with self._lock:
            if self._n_pending < self.flush_samples:
                return None
            parts = list(self._pending)
            self._pending.clear()
            self._n_pending = 0

        out = np.concatenate(parts, axis=1)
        ns = out.shape[1]
        if self.byteorder_conf == 0.0 and self.byteorder == "little" and ns:
            # 判定不了时也照样出数，但只提示一次
            if not getattr(self, "_warned_order", False):
                self._warned_order = True
                print("  ⚠ 无法从数据判断字节序（信号太平/电极没贴），已按小端处理；"
                      "若波形明显不对，请先检查接触，再看 --byteorder", flush=True)
        return Frame(
            t0=time.monotonic() - ns / self.fs,
            fs=self.fs,
            channels=out,
            labels=list(self.channel_names),
        )
