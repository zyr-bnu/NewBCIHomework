"""BDF 回放适配器。

为什么先做这条路径
------------------
JL-EEG-NF-I 走 USB HID 传输，说明书未公开报告描述符，直读需要抓包逆向；
但它的「EEG 软件终端-服务端」提供保存功能，落盘为 **BDF** 格式。
因此最现实的接入顺序是：

  1. 用官方服务端录一段 BDF（受试者做几次「专注—放松」即可）
  2. 本适配器读取并回放，跑通整条信号链与游戏
  3. 再回头做 HID 直读，只替换采集层，上层零改动

这也正好验证了设计文档 17.2 节的双轨可退原则。

BDF 格式要点（EDF+ 的 24 位变体）
--------------------------------
- 固定头 256 字节，每通道另有 256 字节信号头
- 24 位小端有符号整数，范围 -8388608 ~ 8388607
- 物理值换算：phys = (dig - dig_min) * (phys_max - phys_min) / (dig_max - dig_min) + phys_min
"""

from __future__ import annotations

import os
import time
from typing import Iterator, Optional

import numpy as np

from .base import DeviceAdapter, DeviceError, Frame


# --------------------------------------------------------------------------- #
# BDF 解析
# --------------------------------------------------------------------------- #
class BdfFile:
    """只读 BDF/EDF 文件。"""

    def __init__(self, path: str):
        if not os.path.exists(path):
            raise DeviceError(f"BDF 文件不存在: {path}")
        self.path = path
        self._fh = open(path, "rb")
        self._parse_header()

    def _parse_header(self) -> None:
        head = self._fh.read(256)
        if len(head) < 256:
            raise DeviceError("BDF 头部不完整")

        self.version = head[0:8].decode("ascii", "ignore").strip()
        self.n_signals = int(head[252:256].decode("ascii", "ignore").strip() or 0)
        self.header_bytes = int(head[184:192].decode("ascii", "ignore").strip() or 0)
        self.n_records = int(head[236:244].decode("ascii", "ignore").strip() or -1)
        self.record_duration = float(head[244:252].decode("ascii", "ignore").strip() or 1.0)

        ns = self.n_signals
        if ns <= 0:
            raise DeviceError("BDF 通道数为 0")

        # 主头 256 字节之后才是信号头，必须再读一次（早期版本从主头里切，
        # 永远切到空，导致任何文件都报「信号头不完整」）
        buf = self._fh.read(ns * 256)
        if len(buf) < ns * 256:
            raise DeviceError(
                f"BDF 信号头不完整：需要 {ns * 256} 字节，实际只有 {len(buf)} 字节"
            )

        # EDF/BDF 的信号头是「按字段跨通道连续」存放的：先放全部通道的 label
        # （16×ns 字节），再放全部通道的 transducer（80×ns 字节），依此类推。
        # 不是「每个通道一整块 256 字节」。早期版本按后者解析，自己生成的文件
        # 能读通，但真机（以及 mne、EDFlib）产出的文件会读出乱码通道名和错误
        # 比例因子——所以这里按标准偏移量取。
        _LAYOUT = (
            ("label", 0, 16),
            ("transducer", 16, 80),
            ("phys_dim", 96, 8),
            ("phys_min", 104, 8),
            ("phys_max", 112, 8),
            ("dig_min", 120, 8),
            ("dig_max", 128, 8),
            ("prefilter", 136, 80),
            ("n_samples", 216, 8),
            ("reserved", 224, 32),
        )
        blocks: dict[str, int] = {}
        pos = 0
        for fname, _off, width in _LAYOUT:
            blocks[fname] = pos
            pos += width * ns

        def field(fname: str, i: int) -> str:
            _name, _off, width = next(x for x in _LAYOUT if x[0] == fname)
            start = blocks[fname] + i * width
            return buf[start:start + width].decode("ascii", "ignore").strip()

        self.labels = [field("label", i) for i in range(ns)]
        self.phys_min = np.array([float(field("phys_min", i) or 0) for i in range(ns)])
        self.phys_max = np.array([float(field("phys_max", i) or 0) for i in range(ns)])
        self.dig_min = np.array([float(field("dig_min", i) or 0) for i in range(ns)])
        self.dig_max = np.array([float(field("dig_max", i) or 0) for i in range(ns)])
        self.samples_per_record = [int(float(field("n_samples", i) or 0)) for i in range(ns)]

        self.total_per_record = sum(self.samples_per_record)
        self.record_bytes = self.total_per_record * 3

        # 取样率（同一记录内各通道样本数应一致，BDF 允许不等，这里取众数）
        counts = [c for c in self.samples_per_record if c > 0]
        self.samples_per_channel_record = int(np.bincount(counts).argmax()) if counts else 0
        self.fs = self.samples_per_channel_record / self.record_duration if self.record_duration else 0.0

        # 标注通道不含脑电，剔除
        self.data_idx = [i for i, lb in enumerate(self.labels) if "annotation" not in lb.lower()]

        self._fh.seek(self.header_bytes or (256 + ns * 256))

    @property
    def duration(self) -> float:
        if self.n_records > 0:
            return self.n_records * self.record_duration
        return float("inf")

    def iter_records(self) -> Iterator[np.ndarray]:
        """逐记录产出物理量数组，形状 (n_data_channels, samples_per_record)。"""
        ns = self.n_signals
        offset = 0
        while True:
            block = self._fh.read(self.record_bytes)
            if len(block) < self.record_bytes:
                return
            raw = np.frombuffer(block, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
            dig = raw[:, 0] | (raw[:, 1] << 8) | (raw[:, 2] << 16)
            dig = np.where(dig >= (1 << 23), dig - (1 << 24), dig)  # 符号扩展

            out = []
            pos = 0
            for i in range(ns):
                n = self.samples_per_record[i]
                seg = dig[pos:pos + n].astype(np.float64)
                pos += n
                if i not in self.data_idx:
                    continue
                span = self.dig_max[i] - self.dig_min[i]
                scale = (self.phys_max[i] - self.phys_min[i]) / span if span else 1.0
                out.append((seg - self.dig_min[i]) * scale + self.phys_min[i])
            offset += 1
            yield np.vstack(out) if out else np.zeros((0, self.samples_per_channel_record))

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 回放适配器
# --------------------------------------------------------------------------- #
class BdfReplayAdapter(DeviceAdapter):
    """按真实时间节奏回放 BDF 记录。"""

    name = "replay:bdf"
    kind = "raw"

    def __init__(self, path: str, speed: float = 1.0, loop: bool = True,
                 channel_subset: Optional[list[str]] = None):
        self.path = path
        self.speed = max(0.1, float(speed))
        self.loop = loop
        self.channel_subset = channel_subset
        self._bdf: Optional[BdfFile] = None
        self._open = False
        self._next_due = 0.0
        self._clock0 = 0.0
        self._cursor = 0

    def open(self) -> None:
        self._bdf = BdfFile(self.path)
        if self.channel_subset:
            keep = [i for i, lb in enumerate(self._bdf.labels) if lb in self.channel_subset]
            if keep:
                self._bdf.data_idx = keep
        self._gen = self._bdf.iter_records()
        self._open = True
        self._clock0 = time.monotonic()
        self._next_due = self._clock0
        self._cursor = 0

    def close(self) -> None:
        self._open = False
        if self._bdf:
            self._bdf.close()

    @property
    def fs(self) -> float:
        return self._bdf.fs if self._bdf else 0.0

    @property
    def labels(self) -> list[str]:
        return self._bdf.labels if self._bdf else []

    def poll(self) -> Optional[Frame]:
        if not self._open or self._bdf is None:
            return None
        now = time.monotonic()
        if now < self._next_due:
            return None

        try:
            block = next(self._gen)
        except StopIteration:
            if not self.loop:
                self._open = False
                return None
            self._bdf._fh.seek(self._bdf.header_bytes or 256)
            self._gen = self._bdf.iter_records()
            self._cursor = 0
            try:
                block = next(self._gen)
            except StopIteration:
                self._open = False
                return None

        dur = self._bdf.record_duration / self.speed
        self._next_due = now + dur
        t0 = now - (self._bdf.record_duration / self.speed)

        labels = [self._bdf.labels[i] for i in self._bdf.data_idx]
        self._cursor += 1
        return Frame(t0=t0, fs=self._bdf.fs, channels=block, labels=labels)
