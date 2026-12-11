"""设备适配层：统一接口定义。

上层（信号处理 / 状态机 / 游戏）只依赖本模块的接口，不关心数据来自
模拟源、BDF 回放还是真实的 JL-EEG-NF-I 放大器。
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np


@dataclass
class Frame:
    """一段原始脑电数据。

    channels 形状为 (n_channels, n_samples)，单位 µV。
    """

    t0: float                      # 首样本的单调时钟时间
    fs: float                      # 采样率 Hz
    channels: np.ndarray
    labels: list[str] = field(default_factory=list)

    @property
    def n_samples(self) -> int:
        return int(self.channels.shape[1])

    @property
    def duration(self) -> float:
        return self.n_samples / self.fs


@dataclass
class AttentionSample:
    """归一化后的专注度样本，供状态机直接消费。"""

    t: float          # 单调时钟
    a: float          # 专注度 0-100
    sqi: float = 100.0  # 信号质量 0-100
    bands: dict = field(default_factory=dict)  # 可选：频带功率，供调试面板使用
    ei: float = 0.0   # 归一化前的原始参与度指数，仅用于调参与排查
    # 可选：指定导联（默认 C3/C4）的频带功率。运动想象需要看
    # 感觉运动区的 μ(8-13)/β(13-30) 去同步，而 EI 只用额区，取不到这层。
    ch_bands: dict = field(default_factory=dict)


class DeviceAdapter(abc.ABC):
    """所有采集设备的统一接口。

    两种工作模式：
      - kind == "index"：设备自带算法，直接输出 0-100 专注度（如消费级头环）
      - kind == "raw"  ：输出原始多通道脑电，由 processing 层自行计算
    """

    name: str = "unknown"
    kind: str = "raw"

    @abc.abstractmethod
    def open(self) -> None:
        """建立连接。失败应抛出 DeviceError。"""

    @abc.abstractmethod
    def close(self) -> None:
        """释放资源，必须可重复调用。"""

    @abc.abstractmethod
    def poll(self) -> Optional[object]:
        """非阻塞读取。

        kind == "index" 时返回 AttentionSample 或 None；
        kind == "raw"   时返回 Frame 或 None。
        """

    @property
    def is_open(self) -> bool:
        return getattr(self, "_open", False)


class DeviceError(RuntimeError):
    """设备层错误，上层据此降级而不是崩溃。"""


class AttentionProvider:
    """把任意适配器包装成统一的专注度数据源。

    - index 型设备：直接透传，只补时间戳
    - raw 型设备：交出 Frame，由注入的 processor 计算专注度
    """

    def __init__(self, adapter: DeviceAdapter, processor=None, fallback_a: float = 40.0):
        self.adapter = adapter
        self.processor = processor
        self.fallback_a = fallback_a
        self._last_t = time.monotonic()

    def open(self) -> None:
        self.adapter.open()

    def close(self) -> None:
        self.adapter.close()

    def poll(self) -> Optional[AttentionSample]:
        now = time.monotonic()
        item = self.adapter.poll()
        if item is None:
            return None

        if self.adapter.kind == "index":
            s: AttentionSample = item  # type: ignore[assignment]
            if s.t <= 0:
                s.t = now
            return s

        # raw 路径
        frame: Frame = item  # type: ignore[assignment]
        if self.processor is None:
            raise DeviceError("raw 设备需要注入 processor")
        sample = self.processor.push(frame)
        return sample
