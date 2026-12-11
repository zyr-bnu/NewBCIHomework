"""JL-EEG-NF-I 直读适配器（USB HID，已实测打通）。

实测结论（2026-12-04，设备 VID=0x0483 PID=0x5750，序列号 207333725856）
---------------------------------------------------------------------
Windows 侧枚举信息：

    UsagePage = 0xFF00 (vendor defined)   Usage = 0x0001
    InputReportByteLength  = 65   → 64 字节载荷，无 Report ID
    OutputReportByteLength = 65   → 64 字节载荷（下发指令通道）
    FeatureReportByteLength= 0    → 没有 Feature 报告

报告描述符是「64 × 8 位裸字节数组」，不含任何字段语义，因此帧格式
是从真实数据流反推出来的（实测 20000 帧零丢帧，校验通过率 >99%）：

    每个 64 字节报告 = 2 × 29 字节数据帧 + 6 字节补 0

    数据帧（29 字节）：
        offset  0      0x55            帧同步头
        offset  1      seq             序号，逐帧 +1，回绕 255→0
        offset  2      0x01            帧类型（0x01 = 8 通道采样）
        offset  3      0x18 (=24)      载荷字节数
        offset  4..27  24 × uint8      8 通道 × 24 位有符号小端
        offset 28      checksum        sum(bytes[0..27]) & 0xFF

采样率实测 2000.0 Hz（每 1 ms 一个报告，每报告 2 帧），与厂商 BDF
的 2000 Hz 完全一致。

幅值换算与 BDF 一致：厂商 BDF 头里 phys = ±7487.270 µV 对应
dig = ±8388608，即 1 计数 = 0.000892578 µV。HID 里的 24 位整数就是
BDF 里的数字量，因此直接乘该系数即得微伏。

通道顺序按说明书：A1、A2、F3、F4、C3、C4、O1、O2（A1/A2 为耳夹参考）。
注意厂商 BDF 是 9 导（多一个 Cz-AVG 且做了平均参考），HID 直读拿到的是
8 导原始信号，重参考由 processing.preprocess.re_reference 完成——这比
BDF 的 -AVG 版本更原始，也更适合自己算 EI。
"""

from __future__ import annotations

import time
from typing import Optional

import numpy as np

from .base import DeviceAdapter, DeviceError, Frame

# 说明书标称的通道顺序（实测帧长 24 字节 = 8 通道 × 3 字节，与该顺序一致）
CHANNELS = ["A1", "A2", "F3", "F4", "C3", "C4", "O1", "O2"]

# 已实测的默认设备（STMicroelectronics 自定义 HID）
DEFAULT_VID = 0x0483
DEFAULT_PID = 0x5750

# 这些厂商的「厂商自定义 HID」不是脑电放大器（触摸板 / 罗技鼠标 / 主板 ITE 控制器），
# 在候选列表里排掉，免得出错时把人引到错误设备上。
IGNORE_VIDS = {0x093A, 0x046D, 0x0B05}

# 实测采样率
FS = 2000.0

# 24 位满量程 → 微伏。取自厂商 BDF 头：14974.541 µV / 16777215 计数
SCALE_UV = 14974.541 / 16777215.0

REPORT_LEN = 64
FRAME_HEAD = 0x55
FRAME_TYPE_SAMPLE = 0x01
SAMPLE_BYTES = 24
FRAME_LEN = 4 + SAMPLE_BYTES + 1          # 4 字节头 + 载荷 + 1 字节校验


def _checksum_ok(body: bytes, csum: int) -> bool:
    return (sum(body) & 0xFF) == csum


class JLEegHidAdapter(DeviceAdapter):
    """USB HID 直读，输出 raw Frame（µV，8 通道，2000 Hz）。"""

    name = "hid:JL-EEG-NF-I"
    kind = "raw"

    def __init__(self, vid: Optional[int] = None, pid: Optional[int] = None,
                 scale_uv: float = SCALE_UV, flush_samples: int = 100,
                 channels: Optional[list[str]] = None):
        self.vid = vid if vid is not None else DEFAULT_VID
        self.pid = pid if pid is not None else DEFAULT_PID
        self.scale_uv = float(scale_uv)
        self.flush_samples = max(1, int(flush_samples))
        self.channel_names = list(channels or CHANNELS)

        self._dev = None
        self._open = False
        self._buf = bytearray()
        self._pending: list[np.ndarray] = []
        self._n_pending = 0
        self._last_seq: Optional[int] = None
        self._dropped = 0
        self._bad_checksum = 0
        self._reports = 0
        self._t_open = 0.0

    # ---- 枚举 ----
    @staticmethod
    def enumerate_devices() -> list[dict]:
        """列出本机 HID 设备，帮助定位放大器的 VID/PID。"""
        try:
            import hid  # type: ignore
        except ImportError as exc:
            raise DeviceError(
                "缺少 hidapi 依赖。请执行：pip install hidapi，"
                "或在 Windows 上使用 `py -m pip install hidapi`。"
            ) from exc
        out = []
        for d in hid.enumerate():
            out.append({
                "vendor_id": d.get("vendor_id"),
                "product_id": d.get("product_id"),
                "manufacturer": d.get("manufacturer_string"),
                "product": d.get("product_string"),
                "path": d.get("path"),
                "usage_page": d.get("usage_page"),
                "usage": d.get("usage"),
            })
        return out

    @staticmethod
    def detect() -> list[tuple[int, int]]:
        """按「厂商自定义 HID（UsagePage 0xFF00）」粗筛候选设备。

        触摸板 / 鼠标 / 主板控制器也会报 0xFF00，这里按已知 VID 排掉，
        免得把「按厂商自定义 HID 筛出的候选」变成误导。
        """
        try:
            import hid  # type: ignore
        except ImportError:
            return []
        hits = []
        for d in hid.enumerate():
            if d.get("usage_page") != 0xFF00 or d.get("usage") != 0x0001:
                continue
            vid, pid = d.get("vendor_id"), d.get("product_id")
            if not vid or not pid or vid in IGNORE_VIDS:
                continue
            if (vid, pid) not in hits:
                hits.append((vid, pid))
        return [(int(v), int(p)) for v, p in hits]

    # ---- DeviceAdapter ----
    def open(self) -> None:
        try:
            import hid  # type: ignore
        except ImportError as exc:
            raise DeviceError("缺少 hidapi 依赖，请先 pip install hidapi") from exc

        self._dev = hid.device()
        try:
            self._dev.open(self.vid, self.pid)
        except Exception as exc:  # noqa: BLE001
            # 区分「系统根本没认到」和「认到了但打不开」，两者的处理完全不同
            try:
                present = any(
                    d.get("vendor_id") == self.vid and d.get("product_id") == self.pid
                    for d in hid.enumerate()
                )
            except Exception:  # noqa: BLE001
                present = False

            if present:
                raise DeviceError(
                    f"设备在系统里（VID={self.vid:#06x}, PID={self.pid:#06x}），但打不开。\n"
                    "  多半被别的程序占着——把厂商软件（MultiDevice / 脑电生物反馈）"
                    "完全退出再试。\n"
                    f"  底层错误：{exc}"
                ) from exc

            others = self.detect()
            tail = ""
            if others:
                tail = ("；本机还有其他厂商自定义 HID（不是这台放大器，别当它）：" +
                        "、".join(f"{v:#06x}:{p:#06x}" for v, p in others))
            raise DeviceError(
                f"系统里找不到 VID={self.vid:#06x} PID={self.pid:#06x} 的设备{tail}。\n"
                "  1) USB 线插在放大器上（只插帽子排线不算）\n"
                "  2) 放大器电源灯亮\n"
                "  3) 换个 USB 口重插，等 3 秒再试"
            ) from exc

        self._dev.set_nonblocking(1)
        self._open = True
        self._buf.clear()
        self._pending.clear()
        self._n_pending = 0
        self._last_seq = None
        self._t_open = time.monotonic()

        # 设备持续推流；若 2 秒内一个包都没有，说明它没有在采集
        deadline = time.monotonic() + 2.0
        got = 0
        while time.monotonic() < deadline and got == 0:
            rep = self._dev.read(REPORT_LEN, timeout_ms=100)
            if rep:
                got = 1
                self._ingest(bytes(rep))
        if got == 0:
            self.close()
            raise DeviceError(
                "设备已打开但 2 秒内没有收到任何数据。\n"
                "说明放大器没有进入采集状态：先打开厂商服务端并开始一次阻抗检测/采集，"
                "再切到 hid 模式；或确认设备处于上电且已开始推流的正常状态。"
            )

    def close(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
        self._dev = None
        self._open = False

    @property
    def stats(self) -> dict:
        return {
            "reports": self._reports,
            "dropped_frames": self._dropped,
            "bad_checksum": self._bad_checksum,
            "buffered_samples": self._n_pending,
        }

    # ---- 解析 ----
    def _ingest(self, report: bytes) -> None:
        """把一条 64 字节报告里的数据帧解出来，追加到待发缓冲。"""
        self._reports += 1
        self._buf += report
        buf = self._buf
        i = 0
        n = len(buf)

        while i + FRAME_LEN <= n:
            if buf[i] != FRAME_HEAD:
                i += 1
                continue
            if buf[i + 2] != FRAME_TYPE_SAMPLE or buf[i + 3] != SAMPLE_BYTES:
                i += 1
                continue
            body = bytes(buf[i:i + FRAME_LEN - 1])
            if not _checksum_ok(body, buf[i + FRAME_LEN - 1]):
                self._bad_checksum += 1
                i += 1
                continue

            seq = buf[i + 1]
            if self._last_seq is not None:
                step = (seq - self._last_seq) % 256
                if step != 1:
                    self._dropped += max(0, step - 1)
            self._last_seq = seq

            payload = body[4:4 + SAMPLE_BYTES]
            vals = np.frombuffer(payload, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
            dig = vals[:, 0] | (vals[:, 1] << 8) | (vals[:, 2] << 16)
            dig = np.where(dig >= (1 << 23), dig - (1 << 24), dig)
            self._pending.append(dig.astype(np.float64))
            self._n_pending += 1
            i += FRAME_LEN

        # 丢掉已消费部分；保留半帧等下次拼接
        if i:
            del buf[:i]

    def poll(self) -> Optional[Frame]:
        if not self._open or self._dev is None:
            return None

        # 一次把可用报告全部读出来（非阻塞），避免积压
        for _ in range(64):
            rep = self._dev.read(REPORT_LEN, timeout_ms=0)
            if not rep:
                break
            self._ingest(bytes(rep))

        if self._n_pending < self.flush_samples:
            return None

        mat = np.vstack(self._pending).T          # (8, n)
        n_samples = mat.shape[1]
        self._pending.clear()
        self._n_pending = 0

        if mat.shape[0] != len(self.channel_names):
            raise DeviceError(
                f"通道数不匹配：解出 {mat.shape[0]} 导，期望 {len(self.channel_names)} 导。"
            )

        return Frame(
            t0=time.monotonic() - n_samples / FS,
            fs=FS,
            channels=mat * self.scale_uv,          # 计数 → µV
            labels=list(self.channel_names),
        )
