"""专注力大富翁 —— 服务端（仅标准库）。

架构位置对应设计文档 3.2 节。本文件是「服务端」这一层的全部实现：

    采集适配器 ──▶ FSM ──▶ 计分 ──▶ 回合引擎
         │                             │
         └────────── 快照 ──SSE────────┘──▶ 浏览器

三条工程约束
------------
1. 棋盘的唯一权威在服务端。骰点由脑机判定产生，如果判定放在前端，
   打开控制台改个变量就能一直掷 6。
2. 所有状态变更只在 tick 线程里发生。HTTP 线程只往命令队列投递，
   不做任何直接修改——否则一次点击就可能和状态机推进交错。
3. 零第三方依赖。只有 raw 设备路径（BDF / 真实放大器）需要 numpy，
   index 设备路径（模拟器）纯标准库即可跑。

对外接口
--------
    GET  /                    前端页面
    GET  /api/board           静态棋盘数据（只在载入时取一次）
    GET  /api/state           一次性快照
    GET  /api/events          SSE 快照流
    POST /api/hold            空格按下 / 松开
    POST /api/mg              小游戏输入（方向键 / 空格）
    POST /api/mg_source       小游戏操作切换（eeg / keys：对局中可随时换键盘）
    POST /api/abort           主动放弃本次检定
    POST /api/action          买入 / 升级 / 变卖 / 接受小游戏 / 结束回合
    POST /api/start           开局（带所选回合数；fixed=true 用固定标准先玩）
    GET  /api/log             完整对局记录（事件栏旁边的「全部记录」用）
    POST /api/calibrate       开始 / 取消校准
    POST /api/pregame         开局前基线：开始 / 跳过
    POST /api/poor_contact    模拟电极接触不良
    POST /api/reset           重开一局
"""

from __future__ import annotations

import json
import math
import os
import queue
import threading
import time
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from . import minigames, settings
from .acquisition.base import AttentionProvider, DeviceError
from .acquisition.simulator import SpaceHoldSimulator
from .bci import thresholds as th
from .bci.calibrate import Calibrator, Stage
from .bci.adaptive import AdaptiveThresholds
from .bci.fatigue import Fatigue
from .bci.fsm import Phase as FsmPhase
from .bci.fsm import RollFSM
from .bci.mi import MIDecoder
from .bci.pregame import Pregame
from .game.board import board_payload
from .game.engine import PHASE_PLAYING, GameEngine

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND = os.path.join(ROOT, "frontend")
BOARD_PAYLOAD = board_payload()

CURVE_WINDOW_S = 15.0


def _clean(d: dict) -> dict:
    """剥掉配置里的说明字段，只留可用参数。"""
    return {k: v for k, v in d.items() if not k.startswith("_")}


class Session:
    """一局游戏 + 一条信号链路的运行态。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.cmds: queue.Queue = queue.Queue()
        self.snapshot: dict = {}
        self.version = 0
        self.running = True

        self.tick_hz = int(cfg["server"].get("tick_hz", 20))
        self.sse_hz = int(cfg["server"].get("sse_hz", 10))
        self.ai_delay = float(cfg["game"].get("ai_delay_s", 0.9))
        # 事件栏一条停留多久。AI 的节奏按它配速，两边必须是同一个数，
        # 否则前端还没播完、后端已经跑到下一个玩家了。
        self.event_hold = float(cfg["game"].get("event_hold_s", 1.0))
        # 上一局选的回合数：重开时作为默认值带回开局弹窗
        self.max_rounds_pref = int(cfg["game"].get("max_rounds", 10))

        self.fatigue = Fatigue(**_clean(cfg["fatigue"]))
        # 运动想象解码器（赛车用）：喂 processor 的 C3/C4 频带功率。
        # 校准参数由基线写入 local.json 的 mi.calib；没有校准时用生理默认方向。
        self.mi_decoder = MIDecoder(_clean(cfg.get("mi", {}) or {}))
        self.mi_state: dict = self.mi_decoder.state
        # 阈值是固定的：基线跑完定一次（见 bci/thresholds.py），整局不再变动。
        # 有 local.json 里固化的 fixed_* 就沿用，否则按锚点比例算出默认那一对。
        self.base_enter, self.base_exit = th.resolve(cfg)
        self.fsm = RollFSM(cfg, self.base_enter, self.base_exit)

        # 自适应阈值（见 bci/adaptive.py）。默认关闭；打开后行为回到「按最近
        # 分布实时重算」，只适合自己玩，不适合做实验。
        self.adapt = self._make_adaptive(cfg)
        self.adapt_enter = self.base_enter
        self.adapt_exit = self.base_exit
        self._adapt_announced = False
        # 这对阈值从哪来：fixed（local.json 固化）/ baseline（本次基线）/ default
        self._th_source = "fixed" if (cfg["thresholds"].get("fixed_enter") is not None
                                      and cfg["thresholds"].get("fixed_exit") is not None) \
            else ("default" if self.adapt is None else "adaptive")

        ccal = cfg["calibration"]
        self.calib_cfg = ccal
        self.calibrator = Calibrator(
            rest_s=float(ccal["rest_s"]),
            focus_s=float(ccal["focus_s"]),
            skip_head_s=float(ccal["skip_head_s"]),
        )
        self._calib_applied = True

        self.provider, self.device_name, self.device_warning = self._make_device(cfg)
        self.adapter = self.provider.adapter

        # 开局前基线：静息 → 运动想象（左/右）→ 专注。
        # 模拟源会把时长缩到 1/4，只验证流程；真实设备才产出锚点。
        self.pregame = Pregame(_clean(cfg.get("pregame", {}) or {}),
                               raw=getattr(self.adapter, "kind", "index") == "raw",
                               mi_cfg=_clean(cfg.get("mi", {}) or {}))
        self._pg_applied = True

        # 本次进程内真正跑完并通过质量闸门的基线。阈值只能由它决定——
        # local.json 里残留的 fixed_* 是上一局的值，不能悄悄当成这一局的。
        self._baseline: Optional[dict] = None
        # 固定标准先玩：不依赖基线，锚点与阈值取 fixed_standard 配置；
        # 只对当前这一局生效，重做基线成功或重置后自动清除。
        self._fixed_play = False
        self._mg_logged = False

        self.a = 35.0
        self.sqi = 96.0
        self.ei = float("nan")
        self._stuck_t0 = None
        self._stuck_warned = False
        # 「开始掷骰」是一次显式的武装动作：点之前状态机不动，点之后才开始记录。
        # 这样计量条的出现时机由玩家决定（设计 2.2 / 5.2），而不是「一越线就开打」。
        self.armed = False
        self.armed_t0 = 0.0
        self.t_idle = float(cfg["fsm"].get("t_idle_s", 8.0))
        self.curve: deque = deque(maxlen=1600)
        self.events: deque = deque(maxlen=24)
        self._seq = 0
        self.last_result: Optional[dict] = None
        self.ai_timer = 0.0
        # AI 出下一步之前要等的秒数：每次动作产生几条事件就等几个 event_hold，
        # 让服务端的出招节奏和前端「一条停一秒」的播报节奏对齐（见 _pump_ai）
        self.ai_wait = self.ai_delay
        self.started = time.monotonic()
        self._t_prev = time.monotonic()
        self._last_sample_t = time.monotonic()
        self._stall_warned = False
        # 丢帧监视：真实设备下持续丢帧，基本只有「另一个程序也在读这个 HID」一种解释
        self._drop_t = 0.0
        self._drop_reports0 = 0
        self._drop_frames0 = 0
        self._drop_warned = False

        # 小游戏：引擎只负责「什么时候开始 / 什么时候结算」，玩法本身
        # 由 backend/minigames 里的对象驱动，两边通过 phase 交接。
        self.mg_cfg = _clean(cfg.get("minigame", {}) or {})
        self.fixed_cfg = dict(cfg.get("fixed_standard", {}) or {})
        self.minigame: Optional[minigames.MiniGame] = None
        self.mg_source = "eeg" if getattr(self.provider.adapter, "kind", "index") == "raw" else "keys"
        # 键盘按住状态独立于设备适配器：真机（raw）没有 set_holding，
        # 但小游戏切键盘时仍要能用空格操作（拔河）。
        self.key_holding = False

        self.engine = self._new_engine()

        self.recorder = None
        st = cfg.get("storage", {})
        if st.get("enabled"):
            try:
                from .storage.recorder import Recorder
                path = st.get("path", "storage/focus-monopoly.db")
                if not os.path.isabs(path):
                    path = os.path.join(ROOT, path)
                self.recorder = Recorder(path)
            except Exception:                 # noqa: BLE001
                traceback.print_exc()

        if ccal.get("enabled"):
            self.calibrator.start()
            self._calib_applied = False

        if self.device_warning:
            self.toast(self.device_warning, "warn")
        if getattr(self.adapter, "kind", "index") == "raw":
            self.toast(f"数据源：{self.device_name}（专注度由脑电实时计算，无需按键）", "info")
        else:
            self.toast(f"数据源：{self.device_name}（按住空格蓄力，达到阈值开始检定）", "info")

    # ------------------------------------------------------------------ 装配
    def _new_engine(self) -> GameEngine:
        g = _clean(self.cfg["game"])
        g["max_rounds"] = int(self.max_rounds_pref)
        g["minigame"] = {"reward": int(self.mg_cfg.get("reward", 300))}
        return GameEngine(g, seed=None,
                          n_ai=int(g.get("n_ai", 2)),
                          difficulty=g.get("difficulty", "normal"))

    def _mg_config(self, kind: str) -> dict:
        """取某个小游戏的参数：顶层 reward 兜底，kind 子表覆盖。"""
        base = dict(self.mg_cfg)
        sub = dict(base.pop(kind, {}) or {})
        sub.setdefault("reward", int(base.get("reward", 300)))
        return sub

    def _make_device(self, cfg: dict):
        dev = cfg["device"]
        mode = str(dev.get("mode", "simulator")).lower()
        warn = ""

        if mode == "bdf":
            try:
                from .acquisition.bdf_replay import BdfReplayAdapter
                from .processing.processor import SignalProcessor
                path = dev.get("bdf_path")
                if not path or not os.path.exists(path):
                    raise DeviceError(f"BDF 文件不存在：{path}")
                adapter = BdfReplayAdapter(path, speed=float(dev.get("bdf_speed", 1.0)))
                proc_cfg = {"primary_channels": ["F3", "F4"]}
                proc_cfg.update(_clean(cfg["processing"]))
                provider = AttentionProvider(adapter, SignalProcessor(proc_cfg))
                provider.open()                            # 打开文件并挂上回放时钟
                return provider, adapter.name, warn
            except Exception as exc:                      # noqa: BLE001
                warn = f"BDF 回放不可用（{exc}），已回退到模拟源"
                mode = "simulator"

        if mode == "hid":
            try:
                from .acquisition.hid_device import JLEegHidAdapter
                from .processing.processor import SignalProcessor

                def _hex(v):
                    if v is None or v == "":
                        return None
                    return int(v, 0) if isinstance(v, str) else int(v)

                adapter = JLEegHidAdapter(vid=_hex(dev.get("hid_vid")),
                                          pid=_hex(dev.get("hid_pid")),
                                          scale_uv=float(dev.get("hid_scale_uv", 0.000892578)),
                                          flush_samples=int(dev.get("hid_flush_samples", 100)))
                proc_cfg = {"primary_channels": ["F3", "F4"]}
                proc_cfg.update(_clean(cfg["processing"]))
                provider = AttentionProvider(adapter, SignalProcessor(proc_cfg))
                provider.open()                            # 枚举失败在这里抛
                return provider, adapter.name, warn
            except Exception as exc:                      # noqa: BLE001
                warn = f"真实设备未接通（{exc}），已回退到模拟源"
                mode = "simulator"

        if mode == "forward":
            # 厂商软件主界面「数据转发」：填 127.0.0.1 + 端口，它把设备原始帧主动推过来。
            # 本程序只监听，不配置设备、不做阻抗检测，所以两边可以同时开着。
            try:
                from .acquisition.forward import ForwardAdapter
                from .processing.processor import SignalProcessor

                adapter = ForwardAdapter(
                    proto=str(dev.get("forward_proto", "auto")),
                    host=str(dev.get("forward_host", "127.0.0.1")),
                    port=int(dev.get("forward_port", 20000)),
                    fs=float(dev.get("forward_fs", 2000.0)),
                    scale_uv=float(dev.get("forward_scale_uv", 0.000892578)),
                    byteorder=str(dev.get("forward_byteorder", "auto")),
                    flush_samples=int(dev.get("forward_flush_samples", 100)),
                    connect_wait_s=float(dev.get("forward_wait_s", 25.0)))
                proc_cfg = {"primary_channels": ["F3", "F4"]}
                proc_cfg.update(_clean(cfg["processing"]))
                provider = AttentionProvider(adapter, SignalProcessor(proc_cfg))
                provider.open()                            # 等转发数据，收不到在这里抛
                warn = adapter.label_note
                if getattr(adapter, "byteorder_conf", 1.0) < 0.2:
                    # 字节序没法从数据自证时，照样出数，但必须让人知道这是「按默认处理」
                    extra = (f"字节序只能按 {adapter.byteorder} 处理（信号太平，判断不了）；"
                             "若波形明显不对，先查接触质量")
                    warn = f"{warn}；{extra}" if warn else extra
                return provider, adapter.name, warn
            except Exception as exc:                      # noqa: BLE001
                warn = f"数据转发未接通（{exc}），已回退到模拟源"
                mode = "simulator"

        if mode == "lsl":
            # 厂商软件继续持有放大器并发流，本项目只做订阅端：
            # 不碰设备状态，所以两边可以同时开（游戏 + 录制 + EEGLAB 都能收）。
            try:
                from .acquisition.lsl_stream import LslEegAdapter
                from .processing.processor import SignalProcessor

                adapter = LslEegAdapter(
                    stream_name=dev.get("lsl_name"),
                    stream_type=dev.get("lsl_type", "EEG"),
                    resolve_timeout=float(dev.get("lsl_timeout_s", 5.0)),
                    flush_samples=int(dev.get("lsl_flush_samples", 100)),
                    unit=str(dev.get("lsl_unit", "uV")))
                proc_cfg = {"primary_channels": ["F3", "F4"]}
                proc_cfg.update(_clean(cfg["processing"]))
                provider = AttentionProvider(adapter, SignalProcessor(proc_cfg))
                provider.open()                            # 找不到流在这里抛
                if not getattr(adapter, "labels_ok", True):
                    # 通道名缺失时 processor 会退化成「全通道平均」，
                    # 照样能算 EI，但已经不是额区指标了——不能悄悄发生
                    warn = ("这个 LSL 流没给通道名，EI 会退化成全通道平均"
                            "（不是 F3/F4 额区指标），结论里必须注明")
                return provider, adapter.name, warn
            except Exception as exc:                      # noqa: BLE001
                warn = f"LSL 流未接通（{exc}），已回退到模拟源"
                mode = "simulator"

        adapter = SpaceHoldSimulator(seed=cfg["device"].get("simulator_seed"), cfg=cfg)
        provider = AttentionProvider(adapter)
        provider.open()
        return provider, adapter.name, warn

    # ------------------------------------------------------------------ 事件
    def toast(self, text: str, kind: str = "info") -> None:
        self._seq += 1
        self.events.append({"seq": self._seq, "text": text, "kind": kind,
                            "t": round(time.monotonic() - self.started, 1)})

    # ------------------------------------------------------------------ 主循环
    def run(self) -> None:
        period = 1.0 / max(1, self.tick_hz)
        nxt = time.monotonic()
        while self.running:
            now = time.monotonic()
            if now < nxt:
                time.sleep(min(0.008, nxt - now))
                continue
            nxt += period
            if nxt < now - period:
                nxt = now + period            # 落后太多就重新对齐，不追帧
            try:
                self.tick()
            except Exception:                 # noqa: BLE001
                traceback.print_exc()

    def stop(self) -> None:
        self.running = False
        try:
            self.provider.close()
        except Exception:                     # noqa: BLE001
            pass

    def tick(self) -> None:
        now = time.monotonic()
        dt = min(0.25, max(0.0, now - self._t_prev))
        self._t_prev = now

        with self.lock:
            self._drain_commands()

            # 基线计时走 tick 的心跳，而不是跟着样本走：数据源一旦停流
            # （BDF 放完、USB 掉线），跟样本计时会把界面永远卡在当前阶段。
            if self.pregame.active:
                self.pregame.tick(dt)

            sample = self.provider.poll()
            if sample is not None:
                self._on_sample(sample, dt)
            else:
                self._check_stall(now)
            self._watch_dropped(now)

            if self.pregame.stage == "done" and not self._pg_applied:
                self._apply_pregame()

            self._pump_minigame(dt)
            self._pump_ai(dt)
            self._publish(now)

    # ------------------------------------------------------------------ 采样
    def _on_sample(self, s, dt: float) -> None:
        self._last_sample_t = time.monotonic()
        self._stall_warned = False
        self.a = float(s.a)
        self.sqi = float(s.sqi)
        self.ei = float(getattr(s, "ei", float("nan")))
        self.curve.append((s.t, self.a))

        # 运动想象解码：每个样本都喂 C3/C4 频带功率，状态随快照下发。
        # 放在基线分支之前，基线期间也在更新 EMA，但校准只在基线完成后写入。
        self.mi_state = self.mi_decoder.update(getattr(s, "ch_bands", None) or {})

        # 基线测量期间，状态机完全不动：这几分钟的所有样本只喂给基线
        if self.pregame.active:
            self.pregame.add(s)
            return

        self._watch_anchor_stuck()

        if self.calibrator.stage in (Stage.REST, Stage.FOCUS):
            self.calibrator.tick(dt)
            self.calibrator.add(self.a)
            if self.calibrator.stage == Stage.DONE and not self._calib_applied:
                self._apply_calibration()
            return

        if not self._fsm_active():
            if self.fsm.phase != FsmPhase.IDLE:
                self.fsm.reset()
            self.armed = False
            return

        # 自适应阈值的样本：闲着和检定中都要收。只看闲着的不行——坐着不动
        # 时分布太窄，P80 与 P45 只差一两分；真正要量的是「用力能到多高、
        # 松开能回多低」这个跨度，检定中的样本正好提供后半段。
        if self.adapt is not None:
            self.adapt.add(s.t, self.a, s.sqi >= self.fsm.sqi_min,
                           effort=(self.fsm.phase == FsmPhase.ROLLING))

        # 武装之前不推进状态机：玩家可能还在读界面
        if not self.armed:
            if self.fsm.phase != FsmPhase.IDLE:
                self.fsm.reset()
            return

        # 兜底：点了「开始掷骰」却一直不起伏，说明玩家没在配合（或在发呆骗超时）。
        # 8 秒后自动收摊，本次不消耗回合。用墙钟计时，理由同 _watch_anchor_stuck。
        if (self.fsm.phase == FsmPhase.IDLE
                and time.monotonic() - self.armed_t0 > self.t_idle):
            self.armed = False
            self.fsm.reset()
            fn = getattr(self.adapter, "set_holding", None)
            if callable(fn):
                fn(False)
            self.toast(f"{self.t_idle:.0f} 秒内未越过 θ进，本次掷骰未开始（不消耗回合）", "warn")
            return

        th_e, th_x = self._thresholds_live()
        self.fsm.set_thresholds(th_e, th_x)

        if self.fsm.phase == FsmPhase.ROLLING and s.sqi >= self.fsm.sqi_min:
            q = max(0.0, min(1.0, (self.a - th_x) / max(1e-6, 100.0 - th_x)))
            self.fatigue.add_focus(dt, q)

        self._apply_events(self.fsm.update(s.t, self.a, s.sqi))

    def _check_stall(self, now: float) -> None:
        """数据源停流提醒。

        基线期间尤其致命：界面在倒计时，实际一个样本都没进来，量出来的
        「静息」是空的。与其让人对着走完的进度条困惑，不如直接说。
        """
        if not self.pregame.active or self._stall_warned:
            return
        if now - self._last_sample_t < 3.0:
            return
        self._stall_warned = True
        self.toast("数据源 3 秒没有新样本：基线在空转，检查 USB / 回放文件是否结束", "warn")

    def _watch_dropped(self, now: float) -> None:
        """持续丢数据时提醒：这一路已经不完整了。

        注意这里**不再**断言「HID 报告被两个程序分掉」——那条说法没有证据，
        而且与实测相反：那次 8 导一起顶到满量程、速率掉到 1560 Hz，
        帧序号却是零跳变、零校验错，说明我们一帧没丢，是设备自己被切了模式
        （阻抗检测会往输入端注入测试电流）。两种情况必须分开：

          丢帧率高        → 数据真的在少（别的程序在抢 / 发布端或网络在丢）
          不丢帧但幅度怪  → 别去补导电膏，先查设备模式

        本函数只管前者；后者交给接触判据与基线体检。
        """
        st = getattr(self.adapter, "stats", None)
        if not isinstance(st, dict):
            return
        if now - self._drop_t < 10.0:
            return

        rep, drop = int(st.get("reports", 0)), int(st.get("dropped_frames", 0))
        if self._drop_t == 0.0:                    # 第一轮只记基线
            self._drop_t, self._drop_reports0, self._drop_frames0 = now, rep, drop
            return

        d_rep, d_drop = rep - self._drop_reports0, drop - self._drop_frames0
        self._drop_t, self._drop_reports0, self._drop_frames0 = now, rep, drop

        if "drop_ratio" in st:
            # LSL 侧样本本身就是帧，比例由适配器按时间戳缺口算好
            ratio = float(st["drop_ratio"])
        else:
            total = 2 * d_rep + d_drop             # HID 一条 64 字节报告含 2 帧
            if total < 200:                        # 窗口太短不判，避开开流瞬间
                return
            ratio = d_drop / total if total > 0 else 0.0

        if ratio > 0.05 and not self._drop_warned:
            self._drop_warned = True
            self.toast(f"丢数据 {ratio:.0%}：这一路已不完整（可能有别的程序在读同一设备，"
                       f"或发布端/网络在丢包）。关掉其它占用者后重启本程序", "warn")

    def _watch_anchor_stuck(self) -> None:
        """raw 设备下专注度长期贴 0 或 100，几乎一定是 EI 锚点没标定。

        这时玩家看到的是"游戏坏了"，而真正的原因藏在配置里两个数字上。
        与其让人对着不动的进度条猜，不如直接说出来，并给出该填什么。

        计时用墙钟而不是累加 tick 的 dt：处理层每 0.25 s 才产出一个样本，
        按 dt 累加会把 10 秒拖成 50 秒；也不能用样本时间戳——BDF 快放时
        样本时间跑得比墙钟快。
        """
        if getattr(self.adapter, "kind", "index") != "raw":
            return
        a = self.a
        if not (a <= 1.0 or a >= 99.0):
            self._stuck_t0 = None
            return
        now = time.monotonic()
        if self._stuck_t0 is None:
            self._stuck_t0 = now
            return
        if now - self._stuck_t0 < 10.0 or self._stuck_warned:
            return
        self._stuck_warned = True
        edge = "0" if a <= 1.0 else "100"
        ei_txt = "—" if not math.isfinite(self.ei) else f"{self.ei:+.2f}"
        hint = "ei_rest 偏高" if a <= 1.0 else "ei_focus 偏低"
        self.toast(
            f"专注度连续 10 秒贴在 {edge} 分（原始 EI≈{ei_txt}），{hint}——"
            f"请用 python -m backend.tools.probe_bdf --rest 60 量出锚点，"
            f"写进 backend/config/local.json 的 processing.ei_rest / ei_focus",
            "warn",
        )

    def _fsm_active(self) -> bool:
        g = self.engine
        if g.winner is not None:
            return False
        if g.phase != "AWAIT_ROLL":
            return False
        return not g.current.is_ai

    def _apply_calibration(self) -> None:
        r = self.calibrator.result or {}
        self.base_enter = float(r.get("th_enter", self.base_enter))
        self.base_exit = float(r.get("th_exit", self.base_exit))
        self._calib_applied = True
        self.fsm.reset()
        q = "宽容模式（调节幅度偏小）" if r.get("quality") == "lenient" else "校准通过"
        self.toast(f"校准完成，{q}：θ_enter={self.base_enter:.0f}，θ_exit={self.base_exit:.0f}", "ok")

    def _apply_pregame(self) -> None:
        """基线跑完：把锚点装回处理链，并落盘到 local.json。

        锚点只在 raw 路径下有意义——模拟源没有 EI，只有人造的 0–100，
        硬套会把归一化器推到无意义的位置，所以模拟模式只报流程完成。
        """
        self._pg_applied = True
        r = self.pregame.result or {}
        # 任何一条不通过都意味着「本次没有可用基线」，必须把上一局的作废，
        # 否则后面开局会拿着一套旧锚点当新基线用。
        self._baseline = None
        self._fixed_play = False
        if not r or r.get("mode") != "raw":
            self.toast("基线流程结束（模拟源，未写入锚点）", "warn")
            return

        anchors = r.get("anchors") or {}
        # 必须同时满足：伪迹不过半（quality_ok）且 EI 真的可分（ok）。
        # 只看 quality_ok 会把「两者都偏弱」的基线也当成合格写进阈值。
        if not anchors or not r.get("quality_ok", False) or not r.get("ok", False):
            self.mi_decoder.set_calibration(None)
            self.mi_state = self.mi_decoder.state
            try:
                settings.update_local({"mi": {"calib": None}})
            except Exception:                 # noqa: BLE001
                traceback.print_exc()
            rep = r.get("report")
            self.toast(f"基线未通过：{r.get('verdict', '信号不足')}"
                       f"{'（记录已保存 ' + rep + '）' if rep else ''}；"
                       f"可重做基线，或用「固定标准」先玩（未校准）", "warn")
            return

        ei_rest = float(anchors["rest"])
        ei_focus = float(anchors["focus"])
        sd_rest = float(r.get("sd_rest", 0.25))
        sd_focus = float(r.get("sd_focus", 0.20))

        try:
            from .processing.normalize import Normalizer
            proc = getattr(self.provider, "processor", None)
            if proc is not None:
                proc.normalizer = Normalizer(ei_rest=ei_rest, ei_focus=ei_focus,
                                             sd_rest=sd_rest, sd_focus=sd_focus)
            settings.update_local({"processing": {
                "ei_rest": round(ei_rest, 3),
                "ei_focus": round(ei_focus, 3),
                "sd_rest": round(sd_rest, 3),
                "sd_focus": round(sd_focus, 3),
            }})
        except Exception:                     # noqa: BLE001
            traceback.print_exc()
            self.toast("锚点写入失败，本次对局沿用旧锚点", "warn")
            return

        # 阈值就在这一刻定死：锚点装进归一化器之后，40/75 这条标尺才代表
        # 这个人，此时取比例才有意义。写回 local.json，重开一局也不再变。
        try:
            th_e, th_x = th.from_baseline(self.cfg)
            self.base_enter, self.base_exit = th_e, th_x
            self.adapt_enter, self.adapt_exit = th_e, th_x
            self.fsm.set_thresholds(th_e, th_x)
            settings.update_local({"thresholds": {"fixed_enter": th_e,
                                                  "fixed_exit": th_x}})
            self._th_source = "baseline"
            # 记下「这一对阈值是哪一次基线量的」：开局闸门要看它，state 也要
            # 把它和年龄一起报出来，界面上才能显示「基线 · 2 分钟前」。
            self._baseline = {
                "at": time.time(),
                "enter": th_e,
                "exit": th_x,
                "ei_rest": ei_rest,
                "ei_focus": ei_focus,
                "ratio": float(r.get("ratio", 0.0) or 0.0),
                "used": 0,
            }
            self.toast(f"阈值已按本次基线固定：θ进 {th_e:.0f} · θ出 {th_x:.0f}"
                       f"（整局不再变动）", "ok")
        except Exception:                     # noqa: BLE001
            traceback.print_exc()

        # 运动想象解码校准：静息偏置与左右手方向同样只认当次基线
        dec = r.get("mi_decoder") or {}
        try:
            if dec.get("ready"):
                self.mi_decoder.set_calibration(dec)
                settings.update_local({"mi": {"calib": dec}})
                self.toast(
                    f"运动想象解码已校准：左 {dec['left_rel']:+.2f} / "
                    f"右 {dec['right_rel']:+.2f}（C3/C4 μ+β）", "ok")
            else:
                self.mi_decoder.set_calibration(None)
                settings.update_local({"mi": {"calib": None}})
                why = {"weak_mi_response": "左右手反应不足",
                       "small_separation": "左右手偏侧比分不开",
                       "insufficient_windows": "基线样本不足"}.get(
                           str(dec.get("reason", "")), "校准不可用")
                self.toast(f"运动想象校准未写入（{why}）：赛车 EEG 解码退回默认方向，"
                           f"也可在赛车中切键盘", "warn")
            self.mi_state = self.mi_decoder.state
        except Exception:                     # noqa: BLE001
            traceback.print_exc()

        mi = r.get("mi") or {}
        left = (mi.get("left") or {}).get("LI_alpha")
        right = (mi.get("right") or {}).get("LI_alpha")
        extra = ""
        if left is not None and right is not None:
            extra = f"；运动想象 LI 左 {left:+.2f} / 右 {right:+.2f}"
        self.toast(f"基线完成：EI 静息 {ei_rest:+.2f} → 专注 {ei_focus:+.2f}"
                   f"（信噪比 {r.get('ratio', 0):.1f}）{extra}", "ok")

    # ------------------------------------------------------------------ 武装
    def _arm(self) -> None:
        """点「开始掷骰」：进入记录状态。"""
        if not self._fsm_active() or self.armed:
            return
        self.armed = True
        self.armed_t0 = time.monotonic()
        self.fsm.reset()
        raw = getattr(self.adapter, "kind", "index") == "raw"
        fn = getattr(self.adapter, "set_holding", None)
        if callable(fn) and not raw:
            fn(True)          # 键盘/模拟源：点按钮等价于按住不放
            self.toast("开始记录：按住不放，越久骰点越高；点「落骰」结束", "ok")
        else:
            self.toast("开始记录：把专注度推到 θ进 以上并保持", "ok")

    def _disarm(self) -> None:
        """点「落骰」：松开保持，让状态机自然结算。

        注意这里**不能**调 abort——abort 会把骰点直接记成 1，而「落骰」
        在语义上等于键盘路径的"松开按键"：专注度掉下去、跌破 θ出、驻留
        0.6 秒后按四分量正常结算。鼠标玩家和键盘玩家必须拿到同一套判定，
        否则只用鼠标的人永远掷出 1 点。
        """
        if not self.armed:
            return
        fn = getattr(self.adapter, "set_holding", None)
        if callable(fn):
            fn(False)
        if self.fsm.phase == FsmPhase.ROLLING:
            return                      # 等 a 跌破 θ出 后由 _on_roll 收尾
        self.armed = False
        self.fsm.reset()
        self.toast("已取消本次掷骰（不消耗回合）", "warn")

    def _abort(self) -> None:
        """点「放弃」/ 按 Esc：明确放弃，骰点记 1。"""
        if not self.armed:
            return
        fn = getattr(self.adapter, "set_holding", None)
        if callable(fn):
            fn(False)
        if self.fsm.phase == FsmPhase.ROLLING:
            self._apply_events(self.fsm.abort(time.monotonic()))
        else:
            self.armed = False
            self.fsm.reset()
            self.toast("已取消本次掷骰（不消耗回合）", "warn")

    # ------------------------------------------------------------------ 自适应阈值
    @staticmethod
    def _make_adaptive(cfg: dict) -> Optional["AdaptiveThresholds"]:
        t = cfg.get("thresholds", {})          # 注意别用 th，th 是 bci.thresholds 的别名
        if not t.get("adaptive"):
            return None
        return AdaptiveThresholds(
            window_s=float(t.get("adapt_window_s", 45.0)),
            enter_pct=float(t.get("adapt_enter_pct", 80.0)),
            exit_pct=float(t.get("adapt_exit_pct", 45.0)),
            min_gap=float(t.get("adapt_min_gap", 8.0)),
            max_gap=float(t.get("adapt_max_gap", 14.0)),
            min_samples=int(t.get("adapt_min_samples", 60)),
            effort_min=int(t.get("adapt_effort_min", 20)),
            lo=float(t.get("adapt_lo", 25.0)),
            hi=float(t.get("adapt_hi", 97.0)),
        )

    def _thresholds_live(self) -> tuple[float, float]:
        """当前该用的 (θ进, θ出)：自适应值 + 疲劳抬升。

        只在 IDLE 更新自适应值，检定中沿用上一次的结果——否则一次检定里的
        上升段会把 θ进 自己推高，越玩越难起手。自适应还没攒够样本时退回
        配置里的 base 阈值，行为与没开这个功能一致。
        """
        if self.adapt is None:
            return self.fatigue.apply(self.base_enter, self.base_exit)

        if self.fsm.phase == FsmPhase.IDLE:
            got = self.adapt.compute()
            if got is not None and got != (self.adapt_enter, self.adapt_exit):
                self.adapt_enter, self.adapt_exit = got
                if not self._adapt_announced:
                    self._adapt_announced = True
                    self.toast(f"已按你的实测分布接管阈值：θ进 {got[0]:.0f}、"
                               f"θ出 {got[1]:.0f}", "info")
        return self.fatigue.apply(self.adapt_enter, self.adapt_exit)

    # ------------------------------------------------------------------ 状态机事件
    def _apply_events(self, events: list[dict]) -> None:
        for ev in events:
            ty = ev.get("type")
            if ty == "roll_start":
                self.toast("检定开始：保持住", "ok")
            elif ty == "roll_warning":
                left = max(0.0, self.fsm.t_max - ev["elapsed"])
                self.toast(f"已保持 {ev['elapsed']:.1f} 秒，再过 {left:.1f} 秒将强制落骰并封顶 5 点", "warn")
            elif ty == "roll_void":
                self.toast(f"信号质量不足（有效率 {ev['valid_ratio']:.0%}），本次检定作废，不消耗回合", "warn")
                self._rec_void(ev, "signal")
            elif ty == "roll_result":
                self._on_roll(ev)

    def _on_roll(self, ev: dict) -> None:
        self.last_result = ev
        self.armed = False
        reason = ev.get("reason")

        if reason in ("too_short", "no_valid_sample"):
            self.toast("专注保持不足 3 秒，未形成有效检定（不消耗回合）", "warn")
            self._rec_void(ev, reason)
            return
        if not ev.get("ok") and reason != "aborted":
            self._rec_void(ev, reason or "not_ok")
            return

        dice = int(ev.get("dice", 1))
        if ev.get("overload"):
            self.toast(f"超过 {self.fsm.t_max:.0f} 秒上限，骰点封顶为 {dice}", "warn")
        if reason == "aborted":
            self.toast("已放弃本次检定，骰点记 1", "warn")

        detail = {
            "source": "bci",
            "p": ev.get("p", 0.0), "q": ev.get("q", 0.0), "d": ev.get("d", 0.0),
            "s": ev.get("s", 0.0), "r": ev.get("r", 0.0),
            "duration": ev.get("duration", 0.0),
            "label": (ev.get("diagnosis") or {}).get("label", ""),
            "th_enter": ev.get("th_enter"), "th_exit": ev.get("th_exit"),
        }
        self.engine.apply_roll(dice, detail)

        if self.recorder is not None:
            try:
                self.recorder.log_roll(
                    player=self.engine.current.name, dice=dice, result=ev,
                    round_no=self.engine.round, turn_no=self.engine.turn_no,
                    th_enter=self.fsm.th_enter, th_exit=self.fsm.th_exit,
                    fatigue=self.fatigue.level,
                    curve=ev.get("curve"),
                )
            except Exception:                 # noqa: BLE001
                traceback.print_exc()

    def _rec_void(self, ev: dict, reason: str) -> None:
        """把「没形成检定」的那一次也落到 jsonl（进不了 rolls 表）。"""
        if self.recorder is None:
            return
        try:
            self.recorder.log_void(
                player=self.engine.current.name, reason=reason,
                round_no=self.engine.round, turn_no=self.engine.turn_no,
                detail={"p": ev.get("p"), "d": ev.get("d"), "s": ev.get("s"),
                        "r": ev.get("r"), "duration": ev.get("duration"),
                        "valid_ratio": ev.get("valid_ratio"),
                        "th_enter": self.fsm.th_enter,
                        "th_exit": self.fsm.th_exit,
                        "phase": self.fsm.phase.value},
            )
        except Exception:                     # noqa: BLE001
            traceback.print_exc()

    # ------------------------------------------------------------------ 小游戏
    def _pump_minigame(self, dt: float) -> None:
        """把 tick 的心跳转给小游戏。

        小游戏自己不知道脑机是什么：它只拿到 source 和一个已经归一化好的
        观测。设备路径给 `a`（0–100），键盘路径给 `hold`。这条边界让两个
        玩法在没有放大器时也能完整跑通。
        """
        g = self.engine
        if g.phase != PHASE_PLAYING:
            return
        mg = self.minigame
        if mg is None:
            g.finish_minigame(False, 0, "小游戏未初始化")
            return
        if mg.finished:
            # 先取回合信息再 finish：结算会把当前玩家推进到下一位，
            # 那时候再读 g.current 就记到别人头上了。
            who, rnd, turn = g.current.name, g.round, g.turn_no
            g.finish_minigame(mg.won, mg.reward, mg.message)
            kind = "ok" if mg.won else "info"
            self.toast(mg.message or ("小游戏成功" if mg.won else "小游戏失败"), kind)
            self._log_minigame(mg, player=who, round_no=rnd, turn_no=turn)
            return

        obs = {
            "source": self.mg_source,
            "a": self.a,
            "sqi": self.sqi,
            "hold": bool(self.key_holding or getattr(self.adapter, "holding", False)),
            "mi": self.mi_state,              # 运动想象解码方向与证据分数（赛车用）
            "a_ref": float(self.fsm.th_enter if self.fsm.th_enter else self.base_enter),
        }
        try:
            mg.tick(dt, obs)
        except Exception:                     # noqa: BLE001
            traceback.print_exc()
            g.finish_minigame(False, 0, "小游戏异常结束")

    def _log_minigame(self, mg, *, player: str = "", round_no: int = 0,
                      turn_no: int = 0) -> None:
        """小游戏结算落盘：标量进 minigames 表，试次明细进 jsonl。"""
        if self.recorder is None or self._mg_logged:
            return
        self._mg_logged = True
        detail: dict = {}
        fn = getattr(mg, "summary", None)
        if callable(fn):
            try:
                detail = fn()
            except Exception:                 # noqa: BLE001
                traceback.print_exc()
        try:
            self.recorder.log_minigame(
                kind=mg.kind, won=mg.won, reward=mg.reward,
                duration=mg.t, trials=int(getattr(mg, "trials", 0) or 0),
                hits=int(getattr(mg, "hits", 0) or 0),
                misses=int(getattr(mg, "misses", 0) or 0),
                launch_tries=int(detail.get("launch_tries", 0) or 0),
                launch_s=float(detail.get("launch_s", 0.0) or 0.0),
                crash=bool(getattr(mg, "crash", False)),
                source=mg.source, message=mg.message, player=player,
                round_no=round_no, turn_no=turn_no, detail=detail,
            )
        except Exception:                     # noqa: BLE001
            traceback.print_exc()

    def _start_minigame(self, kind: str) -> None:
        try:
            cfg = self._mg_config(kind)
            seed = int(time.monotonic() * 1000) & 0x7FFFFFFF
            self.minigame = minigames.make(kind, cfg, seed=seed)
            self._mg_logged = False
            if kind == "race":
                self.mi_decoder.reset()      # 每次挑战从干净的 LI 滑动平均起步
                self.mi_state = self.mi_decoder.state
            self.minigame.start(self.mg_source)
        except Exception:                     # noqa: BLE001
            traceback.print_exc()
            self.minigame = None
            self.engine.finish_minigame(False, 0, "小游戏启动失败")

    # ------------------------------------------------------------------ AI
    def _pump_ai(self, dt: float) -> None:
        g = self.engine
        if g.winner is not None or not g.is_ai_turn():
            self.ai_timer = 0.0
            self.ai_wait = self.ai_delay
            return
        self.ai_timer += dt
        if self.ai_timer < self.ai_wait:
            return
        self.ai_timer = 0.0

        before = g.log_seq
        act = g.ai_act()
        if act == "end":
            self._after_end_turn()

        # 这一步吐出几条事件，就等几个「一秒」再走下一步。
        # AI 一步常常连抛三条（掷出 → 移动 → 到达），若只按 ai_delay 走，
        # 事件栏会积压成流水账、玩家一个也读不完；按事件数配速之后，
        # 每条事件都能独占整秒——这也是设计说明书里"事件逐个滚动出现"的实现。
        fresh = max(0, g.log_seq - before)
        self.ai_wait = max(self.ai_delay, fresh * self.event_hold)

    def _after_end_turn(self) -> None:
        rest = self.engine.take_rest()
        if rest:
            before = self.fatigue.level
            self.fatigue.rest(rest)
            if before - self.fatigue.level >= 1:
                self.toast(f"本回合休息，疲劳 −{before - self.fatigue.level:.0f}", "ok")

    # ------------------------------------------------------------------ 指令
    def _drain_commands(self) -> None:
        for _ in range(32):
            try:
                cmd = self.cmds.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle(cmd)
            except Exception:                 # noqa: BLE001
                traceback.print_exc()

    def _handle(self, cmd: dict) -> None:
        op = cmd.get("op")

        if op == "hold":
            on = bool(cmd.get("holding"))
            self.key_holding = on
            fn = getattr(self.adapter, "set_holding", None)
            if callable(fn):
                fn(on)

        elif op == "mg":
            mg = self.minigame
            if mg is not None and not mg.finished:
                mg.command(dict(cmd.get("cmd") or {}))

        elif op == "mg_source":
            src = str(cmd.get("source", "") or "").lower()
            if src not in ("eeg", "keys"):
                return
            self.mg_source = src
            mg = self.minigame
            if mg is not None and not mg.finished:
                mg.source = src
            self.toast("小游戏输入已切换为键盘操作" if src == "keys"
                       else "小游戏输入已切换为脑机解码", "info")

        elif op == "arm":
            self._arm()

        elif op == "disarm":
            self._disarm()

        elif op == "abort":
            self._abort()

        elif op == "poor_contact":
            fn = getattr(self.adapter, "inject_poor_contact", None)
            if callable(fn):
                fn(float(cmd.get("seconds", 2.0)))
                self.toast("已注入 2 秒电极接触不良", "warn")
            else:
                self.toast("当前数据源不支持接触不良注入", "warn")

        elif op == "pregame":
            if cmd.get("action") == "start":
                if self.pregame.active:
                    self.toast("基线测量已经在跑，跟着屏幕提示做完", "warn")
                    return
                self.pregame.start()
                self._pg_applied = False
                self._fixed_play = False
                self.armed = False
                self.fsm.reset()
                self.toast("基线测量开始：静息 → 运动想象 → 心算，全程别说话", "ok")
            else:
                self.pregame.skip()
                self._pg_applied = True
                self.toast("已跳过基线测量，锚点沿用上一次的", "warn")

        elif op == "calibrate":
            if cmd.get("action") == "start":
                self.calibrator.start()
                self._calib_applied = False
                self.fsm.reset()
                self.toast("校准开始：先静息 8 秒（不要按空格），再专注 10 秒", "ok")
            else:
                self.calibrator = Calibrator(
                    rest_s=float(self.calib_cfg["rest_s"]),
                    focus_s=float(self.calib_cfg["focus_s"]),
                    skip_head_s=float(self.calib_cfg["skip_head_s"]),
                )
                self._calib_applied = True
                self.fsm.reset()
                self.toast("已取消校准，沿用当前阈值", "info")

        elif op == "action":
            self._game_action(cmd)

        elif op == "start_game":
            self._start_game(cmd.get("rounds"), fixed=bool(cmd.get("fixed")))

        elif op == "reset":
            self._reset()

    def _baseline_gate(self) -> tuple[bool, str]:
        """开局闸门：真机模式必须用「本次基线」算出的阈值。

        为什么要有这道闸门：归一化锚点和阈值都是从基线来的，跳过基线就等于
        拿别人的标尺量自己。模拟/键盘源没有 EI，套上来只会让人没法演示，
        所以直接放行。
        """
        if getattr(self.adapter, "kind", "index") != "raw":
            return True, ""
        th = self.cfg.get("thresholds", {}) or {}
        if not th.get("require_baseline", True):
            return True, ""
        if self._fixed_play:
            return True, ""
        b = self._baseline
        if b is None:
            return False, ("真机模式要求先做基线：阈值必须由本次基线决定。"
                           "点「开始基线测量」走完流程再开局。")
        if b.get("used", 0) >= 1 and not th.get("reuse_baseline_across_games", False):
            return False, ("上一局的基线已经用完。每局都要一套当次基线，"
                           "请重做一次再开局（或把 reuse_baseline_across_games 改成 true）")
        return True, ""

    def _baseline_state(self) -> dict:
        b = self._baseline
        th = self.cfg.get("thresholds", {}) or {}
        raw = getattr(self.adapter, "kind", "index") == "raw"
        required = bool(raw and th.get("require_baseline", True))
        reuse = bool(th.get("reuse_baseline_across_games", False))
        if b is None:
            if self._fixed_play:
                f = self.fixed_cfg
                return {
                    "ready": True, "required": required, "mode": "fixed",
                    "fixed": True, "at": None, "age_s": None,
                    "enter": float(f.get("enter", 62.4)),
                    "exit": float(f.get("exit", 56.8)),
                    "used": 0, "reuse": reuse,
                }
            return {"ready": False, "required": required, "mode": "none",
                    "fixed": False, "at": None, "age_s": None,
                    "enter": None, "exit": None, "used": 0,
                    "reuse": reuse}
        return {
            "ready": bool(reuse or b.get("used", 0) < 1),
            "required": required,
            "mode": "baseline", "fixed": False,
            "at": round(b["at"], 1),
            "age_s": round(max(0.0, time.time() - b["at"]), 1),
            "enter": b["enter"], "exit": b["exit"],
            "used": int(b.get("used", 0)),
            "reuse": reuse,
        }

    def _apply_fixed_standard(self) -> None:
        """基线未通过时用固定标准先玩（未校准，只在本局内存生效）。"""
        f = self.fixed_cfg
        ei_rest = float(f.get("ei_rest", -1.2))
        ei_focus = float(f.get("ei_focus", 0.2))
        sd_rest = float(f.get("sd_rest", 0.25))
        sd_focus = float(f.get("sd_focus", 0.2))
        enter = float(f.get("enter", 62.4))
        exit_ = float(f.get("exit", 56.8))
        try:
            from .processing.normalize import Normalizer
            proc = getattr(self.provider, "processor", None)
            if proc is not None:
                proc.normalizer = Normalizer(ei_rest=ei_rest, ei_focus=ei_focus,
                                             sd_rest=sd_rest, sd_focus=sd_focus)
        except Exception:                     # noqa: BLE001
            traceback.print_exc()
        self.base_enter, self.base_exit = enter, exit_
        self.adapt_enter, self.adapt_exit = enter, exit_
        self.fsm.set_thresholds(enter, exit_)
        self._th_source = "fixed_standard"
        self._fixed_play = True
        self._baseline = None
        self.mi_decoder.set_calibration(None)
        self.mi_state = self.mi_decoder.state
        self.toast(f"已切到固定标准（未校准）：θ进 {enter:.0f} · θ出 {exit_:.0f}。"
                   f"本局可用键盘玩小游戏，建议之后再重做一次基线", "warn")

    def _start_game(self, rounds, fixed: bool = False) -> None:
        """开局：确定回合数并离开 SETUP。回合数由玩家手输，10–99。"""
        if self.pregame.active:
            self.toast("基线测量还没做完，先跟着屏幕走完再开局", "warn")
            return
        if fixed:
            self._apply_fixed_standard()
        ok, why = self._baseline_gate()
        if not ok:
            self.toast(why, "warn")
            return
        try:
            n = int(rounds) if rounds else self.max_rounds_pref
        except (TypeError, ValueError):
            n = self.max_rounds_pref
        n = max(10, min(99, n))
        if not self.engine.start_game(n):
            return                    # 已经在进行中，忽略重复点击
        if self._baseline is not None:
            self._baseline["used"] = int(self._baseline.get("used", 0)) + 1
        self.max_rounds_pref = n
        self.minigame = None
        self._mg_logged = False
        self.armed = False
        self.fsm.reset()
        self.ai_timer = 0.0
        self.ai_wait = self.ai_delay
        self.toast(f"第 1/{n} 回合，你先手——点「开始掷骰」", "ok")

    def _game_action(self, cmd: dict) -> None:
        g = self.engine
        if g.winner is not None or g.current.is_ai:
            return
        a = cmd.get("type")
        if a == "buy":
            g.buy()
        elif a == "decline":
            g.decline()
        elif a == "upgrade":
            g.upgrade()
        elif a == "skip_upgrade":
            g.skip_upgrade()
        elif a == "minigame_accept":
            kind = g.accept_minigame()
            if kind:
                self._start_minigame(kind)
        elif a == "minigame_decline":
            g.decline_minigame()
        elif a == "sell":
            g.sell(int(cmd.get("idx", -1)))
        elif a == "end_sell":
            g.end_sell()
        elif a == "end_turn":
            g.end_turn()
            self._after_end_turn()

    def _reset(self) -> None:
        self.engine = self._new_engine()
        self.minigame = None
        self._mg_logged = False
        self._fixed_play = False
        self.key_holding = False
        self.armed = False
        self.fatigue = Fatigue(**_clean(self.cfg["fatigue"]))
        # 阈值仍是「锚点 × 比例」的函数，锚点没变，算出来的数自然一致；
        # 但开局闸门会要求重做一次基线（除非 reuse_baseline_across_games）。
        self.base_enter, self.base_exit = th.resolve(self.cfg)
        self.fsm = RollFSM(self.cfg, self.base_enter, self.base_exit)
        self.adapt = self._make_adaptive(self.cfg)
        self.adapt_enter = self.base_enter
        self.adapt_exit = self.base_exit
        self._adapt_announced = False
        self.calibrator = Calibrator(
            rest_s=float(self.calib_cfg["rest_s"]),
            focus_s=float(self.calib_cfg["focus_s"]),
            skip_head_s=float(self.calib_cfg["skip_head_s"]),
        )
        self._calib_applied = True
        self.last_result = None
        self.pregame.skip("新的一局：基线已重置")
        self._pg_applied = True
        # 「再来一局」也是新的一局：默认要求重做基线，阈值必须来自当次基线。
        # 想一次基线连跑几局，把 reuse_baseline_across_games 改成 true。
        if not self.cfg["thresholds"].get("reuse_baseline_across_games", False):
            self._baseline = None
        self.curve.clear()
        self.ai_timer = 0.0
        self.ai_wait = self.ai_delay
        fn = getattr(self.adapter, "reset", None)
        if callable(fn):
            fn()
        self.toast("新的一局：选好回合数就可以开始", "info")

    # ------------------------------------------------------------------ 快照
    def _publish(self, now: float) -> None:
        g = self.engine.snapshot()
        g.pop("board", None)

        curve = [[round(t - now, 2), round(a, 1)]
                 for t, a in self.curve if t >= now - CURVE_WINDOW_S]

        self.snapshot = {
            "version": self.version,
            "ts": round(now - self.started, 2),
            "device": {"name": self.device_name, "kind": self.adapter.kind},
            "eeg": {
                "a": round(self.a, 1),
                "sqi": round(self.sqi, 1),
                "ei": None if not math.isfinite(self.ei) else round(self.ei, 3),
                "holding": bool(getattr(self.adapter, "holding", False)),
                "curve": curve,
            },
            "bci": {
                **self.fsm.live(),
                "fatigue": self.fatigue.to_dict(),
                "calib": self.calibrator.to_dict(),
                "adapt": (self.adapt.to_dict() if self.adapt is not None else None),
                "th_source": self._th_source,     # baseline / fixed / default / adaptive
                "baseline": self._baseline_state(),
                "mi": self.mi_state,
                "mi_decoder": self.mi_decoder.info(),
                "last": self.last_result,
                "active": self._fsm_active(),
                "armed": self.armed,
            },
            "game": g,
            "minigame": self.minigame.to_dict() if self.minigame is not None else None,
            "pregame": self.pregame.to_dict(),
            "events": list(self.events)[-6:],
        }
        self.version += 1


# ---------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "FocusMonopoly/1.0"
    session: Session = None            # type: ignore[assignment]

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # ---- 响应工具 ----
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: str, ctype: str) -> None:
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self._json({"error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---- GET ----
    def do_GET(self):
        p = self.path.split("?", 1)[0]
        s = self.session
        if p in ("/", "/index.html"):
            return self._file(os.path.join(FRONTEND, "index.html"), "text/html; charset=utf-8")
        if p == "/api/board":
            return self._json({"board": BOARD_PAYLOAD})
        if p == "/api/state":
            return self._json(s.snapshot or {"version": 0})
        if p == "/api/events":
            return self._sse()
        if p == "/api/log":
            with s.lock:
                return self._json({
                    "log": list(s.engine.log),
                    "phase": s.engine.phase,
                    "round": s.engine.round,
                    "maxRounds": s.engine.max_rounds,
                    "players": [{"pid": x.pid, "name": x.name, "color": x.color}
                                for x in s.engine.players],
                })
        if p == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self._json({"error": "not found"}, 404)

    def _sse(self) -> None:
        s = self.session
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        last = -1
        period = 1.0 / max(1, s.sse_hz)
        try:
            while s.running:
                snap = s.snapshot
                ver = snap.get("version", 0)
                if ver != last:
                    self.wfile.write(b"data: " + json.dumps(snap, ensure_ascii=False).encode("utf-8") + b"\n\n")
                    self.wfile.flush()
                    last = ver
                time.sleep(period)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    # ---- POST ----
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            body = {}
        if not isinstance(body, dict):
            body = {}

        p = self.path.split("?", 1)[0]
        s = self.session

        if p == "/api/hold":
            s.cmds.put({"op": "hold", "holding": bool(body.get("holding"))})
        elif p == "/api/arm":
            s.cmds.put({"op": "arm" if body.get("on", True) else "disarm"})
        elif p == "/api/mg":
            s.cmds.put({"op": "mg", "cmd": body if isinstance(body, dict) else {}})
        elif p == "/api/mg_source":
            s.cmds.put({"op": "mg_source", "source": body.get("source", "")})
        elif p == "/api/abort":
            s.cmds.put({"op": "abort"})
        elif p == "/api/action":
            s.cmds.put({"op": "action", "type": body.get("type"), "idx": body.get("idx")})
        elif p == "/api/start":
            s.cmds.put({"op": "start_game", "rounds": body.get("rounds"),
                        "fixed": bool(body.get("fixed"))})
        elif p == "/api/calibrate":
            s.cmds.put({"op": "calibrate", "action": body.get("action", "start")})
        elif p == "/api/pregame":
            s.cmds.put({"op": "pregame", "action": body.get("action", "start")})
        elif p == "/api/poor_contact":
            s.cmds.put({"op": "poor_contact", "seconds": body.get("seconds", 2.0)})
        elif p == "/api/reset":
            s.cmds.put({"op": "reset"})
        else:
            return self._json({"error": "not found"}, 404)

        self._json({"ok": True})

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()


# ---------------------------------------------------------------------- 入口
def _instance_on(host: str, port: int) -> Optional[str]:
    """该端口上是否已经跑着一个**本程序**的实例？是则返回它的数据源名。

    Windows 的 SO_REUSEADDR 允许第二个进程绑定同一个端口，http.server 默认就开着它。
    于是一连点几下启动脚本，会得到好几个"都以为自己在服务"的进程：
    浏览器连上哪个不确定，而真正拿到转发端口的可能恰恰不是浏览器那个 ——
    现场表现就是"设备明明在转发，页面却显示模拟源"，极难自查。
    所以启动前先问一次：已经有人占着 8777，就明确报错，让人先关掉旧窗口。
    """
    import http.client
    try:
        conn = http.client.HTTPConnection(host, port, timeout=0.8)
        conn.request("GET", "/api/state")
        resp = conn.getresponse()
        body = resp.read(8192)
        conn.close()
    except Exception:
        return None
    if resp.status != 200:
        return None
    try:
        js = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return None
    dev = js.get("device")
    if not isinstance(dev, dict) or "pregame" not in js:
        return None
    return str(dev.get("name") or "unknown")


def serve(cfg: Optional[dict] = None, open_browser: bool = True) -> None:
    cfg = cfg or settings.load()

    host = str(cfg["server"].get("host", "127.0.0.1"))
    port0 = int(cfg["server"].get("port", 8777))

    # 先抢网页端口，再开设备适配器。
    # 顺序很重要：反过来的话，重复启动的窗口会先把转发端口绑走，
    # 于是"第二个窗口显示模拟源"，而数据其实进了另一个看不见的进程。
    httpd = None
    for port in range(port0, port0 + 12):
        who = _instance_on(host, port)
        if who is not None:
            raise SystemExit(
                f"端口 {port} 上已经有一个本程序在运行（数据源 {who}）。\n"
                "  同一个端口不能再开第二个：Windows 允许两个进程绑同一端口，\n"
                "  但只有一个能收到转发数据，浏览器连上哪个也不确定。\n"
                "  请先关掉那个窗口（或结束它的 python 进程）再启动这一次。")
        try:
            httpd = ThreadingHTTPServer((host, port), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        raise SystemExit(f"端口 {port0}..{port0 + 11} 均被占用，请修改 config/default.json")
    httpd.daemon_threads = True

    session = Session(cfg)
    Handler.session = session

    threading.Thread(target=session.run, daemon=True).start()

    url = f"http://{host}:{port}/"
    print("=" * 62)
    print("  专注力大富翁 · demo")
    print(f"  数据源   {session.device_name}")
    print(f"  地址     {url}")
    print("  操作     按住空格 = 保持专注，松开 = 落骰")
    print("=" * 62)

    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        session.stop()
        httpd.server_close()


if __name__ == "__main__":
    serve()
