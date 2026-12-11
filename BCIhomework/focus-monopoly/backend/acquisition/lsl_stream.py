"""LSL 采集适配器：把任何发布出来的脑电 LSL 流接进本项目。

为什么需要这条路
----------------
这台放大器的 HID 是「一个设备、一个状态机」。厂商软件要做阻抗检测，就得由它
配置设备（注入测试电流、切换采样率）；只要它在管设备，我们就不能同时直读——
我们读到的会是被测试电流顶满的量程。

LSL 是这类场景的标准解法：**厂商软件继续持有设备并发布流，本程序只做订阅端**。
订阅不会改变设备状态，所以两边可以长期共存。Lab Streaming Layer 本来就是为
「一次采集、多个消费者」设计的（游戏、EEGLAB、自己的分析脚本可以同时收）。

单位约定
--------
LSL 的 EEG 惯例是微伏（µV），本项目内部也统一用 µV，所以默认不做换算。
若发布端用的是伏特，配置里把 `lsl_unit` 设成 `"V"`（会乘 1e6）。

这里**故意不做单位自动猜测**：开路电极的幅度本来就只有 0.5 µV 量级，
自动判单位会把它误认成「伏特」再乘 1e6，把一个坏电极变成满量程的假信号。
猜错的代价比让人显式写一行配置高得多。
"""

from __future__ import annotations

import time
from typing import Optional

import numpy as np

from .base import DeviceAdapter, DeviceError, Frame

# 单位 → 换算到 µV 的倍数
_UNIT_SCALE = {"uv": 1.0, "µv": 1.0, "v": 1e6, "mv": 1e3}


def _unit_scale(unit: str) -> float:
    key = str(unit or "uV").strip().lower()
    if key not in _UNIT_SCALE:
        raise DeviceError(
            f"未知的 lsl_unit：{unit!r}；可用 uV / mV / V（LSL 的 EEG 惯例是 uV）")
    return _UNIT_SCALE[key]


def _channel_nodes(channels) -> list:
    """取出 <channels> 下的所有 <channel> 节点。

    pylsl 1.19 的 XMLElement 用 first_child()/next_sibling() 遍历，
    没有 child_count()（老教程里的写法在这里会 AttributeError）。
    两种写法都支持，谁在就用谁。
    """
    nodes: list = []
    if channels is None:
        return nodes

    if hasattr(channels, "first_child"):
        node = channels.first_child()
        guard = 0
        while node is not None and guard < 4096:
            try:
                name = node.name()
            except Exception:                          # noqa: BLE001
                break
            if not name:
                break
            if name == "channel":
                nodes.append(node)
            node = node.next_sibling()
            guard += 1
        return nodes

    if hasattr(channels, "child_count"):
        for i in range(channels.child_count("channel")):
            nodes.append(channels.child("channel", i))
    return nodes


def _channel_labels(info) -> tuple[list[str], bool]:
    """返回 (通道名, 是否真的来自发布端)。

    第二个值很重要：取不到时退回 ch1..chN，功能照跑，但 F3/F4 匹配不上，
    EI 会退化成「全部通道平均」。这个降级必须让人看见，不能悄悄发生。
    """
    n = int(info.channel_count())
    try:
        nodes = _channel_nodes(info.desc().child("channels"))
    except Exception:                                  # noqa: BLE001
        nodes = []

    if n > 0 and len(nodes) == n:
        labels: list[str] = []
        for i, node in enumerate(nodes):
            lab = ""
            try:
                lab = (node.child_value("label")
                       or node.child_value("name") or "").strip()
            except Exception:                          # noqa: BLE001
                lab = ""
            labels.append(lab or f"ch{i + 1}")
        return labels, True
    return [f"ch{i + 1}" for i in range(n)], False


def _describe(info) -> str:
    try:
        return (f"{info.name()!r}（type={info.type()}，{int(info.channel_count())} 导，"
                f"{float(info.nominal_srate()):.0f} Hz）")
    except Exception:                                  # noqa: BLE001
        return "<无法读取流信息>"


def full_info(info):
    """把 resolve_* 拿到的「短信息」换成带完整 XML 描述的流信息。

    liblsl 发现阶段只传核心字段（名字/类型/通道数/采样率），
    通道名在 XML 描述里，必须建立 inlet 之后通过 inlet.info() 才能拿到。
    这也是为什么「列出来的流没有通道名、订阅之后却有」。
    """
    try:
        import pylsl                                   # noqa: PLC0415

        inlet = pylsl.StreamInlet(info, recover=False)
        return inlet.info()
    except Exception:                                  # noqa: BLE001
        return info


class LslEegAdapter(DeviceAdapter):
    """订阅一个脑电 LSL 流，按固定样本数切帧交给处理链。"""

    name = "lsl"
    kind = "raw"

    def __init__(self,
                 stream_name: str | None = None,
                 stream_type: str = "EEG",
                 resolve_timeout: float = 5.0,
                 flush_samples: int = 100,
                 unit: str = "uV",
                 max_buflen: float = 0.0):
        self.stream_name = (stream_name or "").strip() or None
        self.stream_type = (stream_type or "").strip() or None
        self.resolve_timeout = float(resolve_timeout)
        self.flush_samples = max(1, int(flush_samples))
        self.unit = unit
        self.scale = _unit_scale(unit)
        # 0 = 用 pylsl 默认；>0 时限制缓冲秒数，避免长时间卡顿后一次性灌入
        self.max_buflen = float(max_buflen)

        self.fs = 0.0
        self.labels: list[str] = []
        self.labels_ok = False          # 通道名是否来自发布端（否则是 ch1..chN）
        self.stream_desc = ""

        self._inlet = None
        self._pending: list[np.ndarray] = []
        self._n_pending = 0
        self._open = False

        self._n_chunks = 0
        self._n_samples = 0
        self._lost = 0            # 由时间戳缺口推算出的丢失样本数
        self._last_ts: float | None = None
        self._rate_t0 = 0.0
        self._rate_n0 = 0

    # ---------------------------------------------------------------- 连接
    def _resolve(self) -> object:
        import pylsl                                  # noqa: PLC0415

        if self.stream_name:
            found = pylsl.resolve_byprop("name", self.stream_name,
                                         timeout=self.resolve_timeout)
            how = f"name={self.stream_name!r}"
        elif self.stream_type:
            found = pylsl.resolve_byprop("type", self.stream_type,
                                         timeout=self.resolve_timeout)
            how = f"type={self.stream_type!r}"
        else:
            found = pylsl.resolve_streams(wait_time=self.resolve_timeout)
            how = "任意类型"

        if found:
            # 同名流可能不止一个（比如两台放大器），固定取第一个并说明白
            return found[0]

        seen = pylsl.resolve_streams(wait_time=1.0)
        lines = [f"找不到 LSL 流（{how}，等待 {self.resolve_timeout:.0f} s）。"]
        if seen:
            lines.append("当前网络上已有的流：")
            lines.extend("  - " + _describe(i) for i in seen)
            lines.append("如果上面已经有你的脑电流，把它的名字填进配置的 lsl_name。")
        else:
            lines.append("当前网络上一个 LSL 流都没有。按顺序确认：")
            lines.append("  1) 发布端（厂商软件）已经「开始采集 / 开始传输」，不是停在待机界面")
            lines.append("  2) 发布端与本程序在同一台机器，或同一网段且没被防火墙拦")
            lines.append("  3) 双击 查找LSL流.bat 再扫一次")
        raise DeviceError("\n".join(lines))

    def open(self) -> None:
        try:
            import pylsl                              # noqa: PLC0415
        except ImportError as exc:
            raise DeviceError(
                "缺少 pylsl 依赖，请先 pip install pylsl") from exc

        info = self._resolve()
        kwargs = {"recover": True}
        if self.max_buflen > 0:
            kwargs["max_buflen"] = int(self.max_buflen)
        self._inlet = pylsl.StreamInlet(info, **kwargs)

        # resolve_* 拿到的是「短信息」，里面没有 XML 描述，通道名全是 ch1..chN；
        # 打开之后用 inlet.info() 取完整信息，才能读到发布端给的导联名。
        try:
            full = self._inlet.info()
        except Exception:                              # noqa: BLE001
            full = info

        self.fs = float(full.nominal_srate())
        if self.fs <= 0:
            raise DeviceError(
                f"这个流没有标称采样率（{_describe(full)}），无法切帧。"
                "请让发布端以固定采样率发布。")

        self.labels, self.labels_ok = _channel_labels(full)
        if not self.labels_ok:
            # 少数版本 inlet.info() 仍然只有核心字段，这时才再开一次 inlet 取完整描述。
            # 拿不到通道名也照样能跑，但 EI 会退化成全通道平均——
            # labels_ok 会把这件事一路传到界面上，不让它悄悄发生。
            alt = full_info(info)
            alt_labels, alt_ok = _channel_labels(alt)
            if alt_ok:
                full, self.labels, self.labels_ok = alt, alt_labels, True

        self.stream_desc = _describe(full)
        self.name = f"lsl:{full.name()}"

        self._pending.clear()
        self._n_pending = 0
        self._n_chunks = self._n_samples = self._lost = 0
        self._last_ts = None
        self._rate_t0 = time.monotonic()
        self._rate_n0 = 0
        self._open = True

    def close(self) -> None:
        # 注意：不能调 close_stream()——那是「请求发布端关闭」，会把厂商软件那边的流停掉。
        # StreamInlet 也没有 close()，释放引用由析构完成。
        self._inlet = None
        self._pending.clear()
        self._n_pending = 0
        self._open = False

    # ---------------------------------------------------------------- 取数
    @property
    def stats(self) -> dict:
        total = self._n_samples + self._lost
        return {
            "reports": self._n_chunks,
            "samples": self._n_samples,
            "dropped_frames": self._lost,
            # app 里的丢帧监视优先读这个键：LSL 的样本本身就是"帧"，
            # 不能套用 HID「一条报告含两帧」的算法
            "drop_ratio": (self._lost / total) if total > 0 else 0.0,
            "observed_rate": self._observed_rate(),
            "unit": "uV" if self.scale == 1.0 else f"x{self.scale:g}",
            "stream": self.stream_desc,
            "labels_ok": self.labels_ok,
        }

    def _observed_rate(self) -> float:
        dt = time.monotonic() - self._rate_t0
        if dt <= 1e-6:
            return 0.0
        return (self._n_samples - self._rate_n0) / dt

    def poll(self) -> Optional[Frame]:
        if not self._open or self._inlet is None:
            return None

        chunk, ts = self._inlet.pull_chunk(timeout=0.0, max_samples=1024)
        if not chunk:
            return None

        arr = np.asarray(chunk, dtype=float)           # (n, nch)
        n, nch = arr.shape
        if nch != len(self.labels):
            raise DeviceError(
                f"通道数变了：流里是 {nch} 导，打开时是 {len(self.labels)} 导。"
                "发布端可能改了配置，重启本程序。")

        self._n_chunks += 1
        self._n_samples += n

        # 用时间戳缺口估算丢样本：断线、被防火墙拦、发布端卡顿都会体现在这里。
        # 留 0.5 个样本的容差——时间戳本身有亚样本抖动，硬取整会把抖动
        # 一点点攒成「丢了几十个样本」的假警报。
        if ts:
            last = float(ts[-1])
            if self._last_ts is not None and last > self._last_ts:
                expected = (last - self._last_ts) * self.fs
                gap = expected - n
                if gap > 0.5:
                    self._lost += int(round(gap))
            self._last_ts = last

        mat = arr.T * self.scale                     # (nch, n)，单位 µV
        if self._n_pending == 0:
            self._pending = [mat]
        else:
            self._pending.append(mat)
        self._n_pending += n

        if self._n_pending < self.flush_samples:
            return None

        out = np.concatenate(self._pending, axis=1)
        self._pending.clear()
        self._n_pending = 0
        ns = out.shape[1]
        return Frame(
            t0=time.monotonic() - ns / self.fs,
            fs=self.fs,
            channels=out,
            labels=list(self.labels),
        )
