"""开局前的基线测量：静息 → 运动想象（左 / 右）→ 专注。

为什么放在开局前
----------------
游戏里的「专注度」是把原始 EI 线性折算到 0–100 的，折算要两个锚点
（静息时是多少、专注时是多少）。这两个数因人、因当天电极状态而变，
不在开局前量一次，进度条就是假的：要么一直贴 0，要么一动就到 100。

为什么要单独量运动想象
----------------------
EI 只用额区（F3/F4）的 β/(α+θ)，回答「此刻有多投入」；运动想象看的是
感觉运动区（C3/C4）的 μ(8–13)/β(13–30) 事件相关去同步（ERD），回答的是
「这一路信号能不能分辨出你在想什么」。

两件事必须分开量，否则会把「额区 β 高」误当成「想象成功」。而且 ERD 的
方向是对侧的：想象左手，右半球 C4 的 μ 节律掉得更多。这条方向性正好可以
当自检——如果反了，多半是 C3/C4 插反了，或者参考没接好。

判定口径
--------
- EI 信噪比 gap / 段内 sd：>1.5 可用，>2.5 良好
- 运动想象：对侧通道 μ 或 β 的抑制率 >5%、效应量 d >0.5 视为「有反应」
- 有效窗太少（伪迹率 >50%）时不出锚点，只报「信号不足」

本模块只用标准库：模拟源路径不需要 numpy，跟项目其余部分保持一致。
"""

from __future__ import annotations

import json
import math
import os
import statistics as stat
import time
from typing import Optional

from .mi import calibrate_from_bands

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # backend/
DATA_DIR = os.path.join(os.path.dirname(_ROOT), "data")

# 阶段序列。pause* 是**不采数据**的休息段。
# 为什么必须有：运动想象的 ERD 在被试停止想象后还会残留几十秒。左手想完
# 立刻切右手，C4 的 μ 抑制还没退，右手段的 C3/C4 对比就被系统性压低，
# 算出来的 LI 偏小甚至反向——看上去像「C3/C4 插反了」，其实是范式问题。
# 心算段同理：右手想象没退干净，额区 β 还高，ei_focus 会虚高。
SEQ = ["guide", "rest", "pause1", "mi_left", "pause2", "mi_right", "pause3", "focus"]
ANALYZED = ("rest", "mi_left", "mi_right", "focus")

# 每个阶段取哪一档时长（pause1/2/3 共用 pause_s）
DUR_KEY = {
    "guide": "guide",
    "rest": "rest",
    "pause1": "pause", "pause2": "pause", "pause3": "pause",
    "mi_left": "mi", "mi_right": "mi",
    "focus": "focus",
}

TEXT = {
    "guide": (
        "准备",
        "坐稳，双脚着地，手放腿上。接下来约 4 分钟：静息 → 运动想象（左、右）→ 心算，"
        "每两段之间会有一段休息，休息时什么都不用做。"
        "全程不要说话、不要咬牙、不要动头。",
    ),
    "pause1": (
        "休息",
        "放松，保持不动。下一步开始想象左手——先把手上的事情放掉。",
    ),
    "pause2": (
        "休息",
        "停下来，双手完全放松。刚才的想象会在脑电里残留几十秒，"
        "这一段就是等它退掉，否则右手的数据会被左手的余波污染。",
    ),
    "pause3": (
        "休息",
        "把减法停掉，深呼吸一次，睁开眼睛。下一步开始心算。",
    ),
    "rest": (
        "静息",
        "闭眼，放松，什么都不想。不用刻意控制呼吸，也别睡着。",
    ),
    "mi_left": (
        "运动想象 · 左手",
        "反复想象「左手握拳 → 松开」，一秒一次。只想象，手不要真的动，也不要绷紧。",
    ),
    "mi_right": (
        "运动想象 · 右手",
        "换成右手：反复想象「右手握拳 → 松开」，一秒一次。同样不要真的动。",
    ),
    "focus": (
        "专注",
        "睁眼，从 731 开始连续减 7，把每一步结果在心里默念出来：724、717、710……",
    ),
}


def _med(xs: list[float], default: float = 0.0) -> float:
    return float(stat.median(xs)) if xs else default


def _sd(xs: list[float]) -> float:
    return float(stat.pstdev(xs)) if len(xs) > 1 else 0.0


def _mean(xs: list[float]) -> float:
    return float(stat.fmean(xs)) if xs else 0.0


def summarize(rest_ei: list[float], focus_ei: list[float],
              rest_nan: int, focus_nan: int,
              bands: dict, raw: bool = True,
              w_alpha: float = 0.5, w_beta: float = 0.5) -> dict:
    """把「静息 / 专注 EI + 各段 C3C4 频带功率」算成一份基线结论。

    抽成纯函数是为了让 BDF 离线分析（`tools/analyze_bdf_pregame.py`）和
    游戏内基线用**同一套判据**。同一段数据在两条路径上给出不同的
    「合格 / 不合格」，比给不出结论更糟——报告里没法自圆其说。

    bands 结构：{stage: {channel: {"alpha": [..], "beta": [..]}}}，
    stage 取 rest / mi_left / mi_right。
    """
    if not raw:
        return {
            "mode": "sim", "ok": False,
            "verdict": "模拟源：仅验证了流程与计时，未产生任何锚点",
            "detail": "当前数据源不是真实设备（右上角应显示 forward:127.0.0.1:端口）。"
                      "双击「转发模式启动.bat 20000」重开，再重做基线才有真实锚点。",
            "windows": {"rest": len(rest_ei), "focus": len(focus_ei)},
        }

    def med(xs: list[float], default: float = 0.0) -> float:
        return float(stat.median(xs)) if xs else default

    n_rest = len(rest_ei) + rest_nan
    n_focus = len(focus_ei) + focus_nan
    bad_ratio = max(rest_nan / max(1, n_rest), focus_nan / max(1, n_focus))

    if len(rest_ei) < 5 or len(focus_ei) < 5:
        return {
            "mode": "raw", "ok": False,
            "verdict": "有效窗太少，没形成基线",
            "detail": f"静息 {len(rest_ei)} 窗、专注 {len(focus_ei)} 窗"
                      f"（伪迹窗占比 {bad_ratio:.0%}）。"
                      "先看接触质量：多路饱和多半是参考/GND 没接好。",
            "windows": {"rest": len(rest_ei), "focus": len(focus_ei)},
        }

    rest_med, rest_sd = med(rest_ei), _sd(rest_ei)
    focus_med, focus_sd = med(focus_ei), _sd(focus_ei)
    gap = focus_med - rest_med
    noise = max(rest_sd, focus_sd, 0.05)
    ratio = gap / noise
    # 方向必须对：专注段 EI 要高于静息段。gap<=0 时以前仍用 abs(gap) 造出
    # 「rest 锚点 < focus 锚点」的数值对，但两个中位数其实反着落位——套上去
    # 就是静息 80 分、心算 32 分，被试看到的正是「越专注越低」。这种基线
    # 必须判失败，并且不产出可用的 anchors。
    ei_ok = gap > 0.0 and ratio >= 1.0
    if ei_ok:
        margin = max(0.15, 0.35 * gap)
        anchors = {"rest": round(rest_med - margin, 3),
                   "focus": round(focus_med + margin, 3)}
    else:
        anchors = None

    def rest_power(ch: str, band: str) -> float:
        return med(bands.get("rest", {}).get(ch, {}).get(band, []))

    mi = {}
    for hand, s in (("left", "mi_left"), ("right", "mi_right")):
        block = {}
        for ch in ("C3", "C4"):
            for b in ("alpha", "beta"):
                p0 = rest_power(ch, b)
                p1 = med(bands.get(s, {}).get(ch, {}).get(b, []))
                block[f"{ch}_{b}"] = round(100.0 * (1.0 - p1 / p0), 1) if p0 > 0 else 0.0
        # 偏侧化：对侧抑制更强时为正
        for b in ("alpha", "beta"):
            c3 = block.get(f"C3_{b}", 0.0)
            c4 = block.get(f"C4_{b}", 0.0)
            block[f"LI_{b}"] = round((c4 - c3) / (abs(c3) + abs(c4) + 1e-9), 2)
        # 效应量：对侧导联 μ 的 log 功率差 / 合并标准差
        contra = "C4" if hand == "left" else "C3"
        r_logs = [math.log(max(v, 1e-12))
                  for v in bands.get("rest", {}).get(contra, {}).get("alpha", [])]
        m_logs = [math.log(max(v, 1e-12))
                  for v in bands.get(s, {}).get(contra, {}).get("alpha", [])]
        pooled = (math.sqrt((_sd(r_logs) ** 2 + _sd(m_logs) ** 2) / 2.0)
                  if r_logs and m_logs else 0.0)
        d = (_mean(r_logs) - _mean(m_logs)) / pooled if pooled > 1e-9 else 0.0
        block["contra"] = contra
        block["d"] = round(d, 2)
        block["reacted"] = bool(block.get(f"{contra}_alpha", 0.0) > 5.0 and d > 0.5)
        mi[hand] = block

    ei_ok = gap > 0.0 and ratio >= 1.0
    mi_ok = all(mi[h]["reacted"] for h in mi) if len(mi) == 2 else False
    q_ok = bad_ratio < 0.5

    # MI 校准再加一道门：只有左右手都出现对侧去同步、且两段偏侧比确实分得开，
    # 才把当次基线学到的方向交给赛车；否则明确标成不可用，不拿噪声定方向。
    decoder = calibrate_from_bands(bands, w_alpha=w_alpha, w_beta=w_beta)
    if decoder.get("ready"):
        if not mi_ok:
            decoder = {**decoder, "ready": False, "reason": "weak_mi_response"}
        elif float(decoder.get("half_sep", 0.0) or 0.0) < 0.03:
            decoder = {**decoder, "ready": False, "reason": "small_separation"}

    if not q_ok:
        verdict = "信号不足：伪迹窗过半，锚点不可用"
    elif gap <= 0.0:
        verdict = "EI 方向相反：专注段低于静息段（gap<0），不能定锚点"
    elif ei_ok and mi_ok:
        verdict = "基线可用：专注度可分，左右手运动想象都有对侧去同步"
    elif ei_ok:
        verdict = "专注度可用，运动想象反应弱（不影响游戏，但需在报告里注明）"
    elif mi_ok:
        verdict = "运动想象有反应，专注度区分度不足（重做静息/心算段）"
    else:
        verdict = "两者都偏弱：先查接触，再重做"

    return {
        "mode": "raw",
        "ok": bool(q_ok and ei_ok),
        "quality_ok": q_ok,
        "artifact_ratio": round(bad_ratio, 3),
        "windows": {"rest": len(rest_ei), "focus": len(focus_ei)},
        "ei_rest": round(rest_med, 3),
        "ei_focus": round(focus_med, 3),
        "sd_rest": round(max(rest_sd, 0.05), 3),
        "sd_focus": round(max(focus_sd, 0.05), 3),
        "gap": round(gap, 3),
        "ratio": round(ratio, 2),
        "anchors": anchors,
        "mi": mi,
        # 赛车 MI 解码校准：静息偏置 + 左右手相对偏侧，由同一段 C3/C4 功率算出
        "mi_decoder": decoder,
        "verdict": verdict,
    }


class Pregame:
    """基线测量的状态机 + 分析。由 Session.tick 驱动，线程安全性交给调用方。"""

    def __init__(self, cfg: Optional[dict] = None, raw: bool = True,
                 mi_cfg: Optional[dict] = None):
        c = dict(cfg or {})
        self.raw = bool(raw)
        # 与在线 MIDecoder 共用同一组频带权重：否则基线校准的 li 与
        # 游戏里实时解的 li 用的不是同一个合成量，阈值会整体错位。
        mi = dict(mi_cfg or {})
        self.w_alpha = float(mi.get("w_alpha", 0.5))
        self.w_beta = float(mi.get("w_beta", 0.5))
        # 真实设备用设计时长；模拟源缩到 1/4，只为把流程跑通。
        # 注意：模拟源读的是 demo_* 键——否则 local.json 里的真实时长会
        # 覆盖掉缩短值，没接设备时也要干等三分钟。
        d = ({"guide": 10.0, "rest": 40.0, "mi": 40.0, "focus": 60.0, "pause": 20.0}
             if self.raw else
             {"guide": 4.0, "rest": 8.0, "mi": 8.0, "focus": 10.0, "pause": 2.0})
        prefix = "" if self.raw else "demo_"
        for k in ("guide", "rest", "mi", "focus", "pause"):
            if f"{prefix}{k}_s" in c:
                d[k] = float(c[f"{prefix}{k}_s"])
        # pause_s=0 表示不要间隔段，退回原来连续切换的流程（步数回到 5）。
        self.pause_s = max(0.0, d["pause"])
        self.seq = (list(SEQ) if self.pause_s > 0
                    else [s for s in SEQ if not s.startswith("pause")])
        self.dur = {s: d[DUR_KEY[s]] for s in self.seq}
        self.total_s = sum(self.dur.values())
        # 每段开头丢掉适应期：刚换姿势时肌电、眼动、电极极化都还没稳
        self.warmup = float(c.get("warmup_s", 3.0 if self.raw else 1.0))

        self.stage = "idle"
        self.elapsed = 0.0
        self.started_at = 0.0
        self.skipped = False
        self.result: Optional[dict] = None
        self.message = ""

        self._ei: dict[str, list[float]] = {"rest": [], "focus": []}
        self._nan: dict[str, int] = {"rest": 0, "focus": 0}
        self._pb: dict[str, dict[str, dict[str, list[float]]]] = {
            s: {} for s in ANALYZED}

    # ------------------------------------------------------------------ 控制
    @property
    def active(self) -> bool:
        return self.stage in self.seq

    def start(self) -> None:
        self.stage = "guide"
        self.elapsed = 0.0
        self.started_at = time.monotonic()
        self.skipped = False
        self.result = None
        self.message = ""
        self._ei = {"rest": [], "focus": []}
        self._nan = {"rest": 0, "focus": 0}
        self._pb = {s: {} for s in ANALYZED}

    def skip(self, reason: str = "已跳过基线测量") -> None:
        self.stage = "idle"
        self.skipped = True
        self.elapsed = 0.0
        self.message = reason

    def tick(self, dt: float) -> None:
        if not self.active:
            return
        self.elapsed += dt
        if self.elapsed < self.dur[self.stage]:
            return
        i = self.seq.index(self.stage)
        if i + 1 >= len(self.seq):
            self._finalize()
            self.stage = "done"
            self.elapsed = 0.0
            return
        self.stage = self.seq[i + 1]
        self.elapsed = 0.0

    # ------------------------------------------------------------------ 采样
    def add(self, sample) -> None:
        if self.stage not in ANALYZED or self.elapsed < self.warmup:
            return
        s = self.stage
        if s in ("rest", "focus"):
            ei = float(getattr(sample, "ei", float("nan")))
            if ei == ei:                       # 排除 nan
                self._ei[s].append(ei)
            else:
                self._nan[s] += 1

        for ch, bands in (getattr(sample, "ch_bands", None) or {}).items():
            d = self._pb[s].setdefault(ch.upper(), {"alpha": [], "beta": []})
            for b in ("alpha", "beta"):
                d[b].append(float(bands.get(b, 0.0)))

    # ------------------------------------------------------------------ 分析
    def _finalize(self) -> None:
        if not self.raw:
            self.result = self._sim_result()
            self.message = "模拟源：流程已跑通，未写入锚点"
            return

        self.result = summarize(self._ei["rest"], self._ei["focus"],
                                self._nan["rest"], self._nan["focus"],
                                self._pb, raw=True,
                                w_alpha=self.w_alpha, w_beta=self.w_beta)
        self.message = self.result.get("verdict", "")

        # 无论通过与否都把完整结果落盘（data/pregame_<时间戳>.json）：
        # 失败记录也是实验证据（哪段没分开、伪迹多少、为什么重测），不能丢。
        # 是否可用看报告顶层的 ok 与 result.anchors：失败时 anchors=null，
        # 既不写回 local.json，也不会被下次开局沿用。
        self._write_report()
        if not self.result.get("ok") and self.result.get("verdict") == "有效窗太少，没形成基线":
            self.message = "基线失败：信号不足"

    def _sim_result(self) -> dict:
        return {
            "mode": "sim", "ok": False,
            "verdict": "模拟源：仅验证了流程与计时，未产生任何锚点",
            "detail": "当前数据源不是真实设备（右上角应显示 forward:127.0.0.1:端口）。"
                      "双击「转发模式启动.bat 20000」重开，再重做基线才有真实锚点。",
            "windows": {"rest": len(self._ei["rest"]), "focus": len(self._ei["focus"])},
        }

    def _write_report(self) -> None:
        """把完整结果落盘，报告里要引用具体数字（失败结果同样存档）。"""
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            p = os.path.join(DATA_DIR, time.strftime("pregame_%Y%m%d_%H%M%S.json"))
            r = self.result if isinstance(self.result, dict) else {}
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"created": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "ok": bool(r.get("ok")),
                           "verdict": r.get("verdict", ""),
                           "duration": self.dur, "warmup": self.warmup,
                           "result": self.result}, f, ensure_ascii=False, indent=2)
            if isinstance(self.result, dict):
                self.result["report"] = os.path.basename(p)
        except OSError:
            pass

    # ------------------------------------------------------------------ 快照
    def to_dict(self) -> dict:
        stage = self.stage
        label, hint = TEXT.get(stage, ("", ""))
        dur = self.dur.get(stage, 0.0)
        step = self.seq.index(stage) + 1 if stage in self.seq else 0
        return {
            "phase": stage,
            "label": label,
            "hint": hint,
            "elapsed": round(self.elapsed, 1),
            "duration": round(dur, 1),
            "progress": round(min(1.0, self.elapsed / dur), 3) if dur else 0.0,
            "step": step,
            "steps": len(self.seq),
            "total_s": round(self.total_s, 1),
            "pause_s": round(self.pause_s, 1),
            "active": self.active,
            "done": stage == "done",
            "skipped": self.skipped,
            "raw": self.raw,
            "message": self.message,
            "result": self.result,
        }
