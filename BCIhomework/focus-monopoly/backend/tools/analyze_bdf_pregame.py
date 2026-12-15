"""用厂商软件的 BDF 做开局前基线分析（静息 / 运动想象 / 专注）。

为什么需要这个工具
------------------
走 HID 直读时，设备归本程序管，厂商软件开着就可能把设备切到阻抗检测模式。
如果实验要求必须用厂商软件留档，就只能「先录、后分析」，而 `probe_bdf` 只会按
「前 N 秒是静息」切两段，拿不到运动想象的 ERD 和偏侧化。
（厂商软件若能发 LSL，就不必这样串行：用 `probe_lsl` + `run.py --mode lsl` 可同时跑。）

本工具把厂商 BDF 按段切开，跑完整的信号链，然后调用
`backend.bci.pregame.summarize()`——**和游戏内基线是同一个判据函数**。
同一段数据在两条路径上给出不同的合格结论，报告里是没法自圆其说的。

典型用法（按提示顺序录：静息 60 s → 想象左手 60 s → 想象右手 60 s → 心算 90 s）:

    python -m backend.tools.analyze_bdf_pregame --path data/vendor.bdf ^
        --rest 60 --mi 60 --focus 90

录的时候多了一段准备时间就加 `--guide`；只录了静息和专注就把 `--mi` 设 0。
确认结论可用后加 `--write-anchors` 把锚点写进 `backend/config/local.json`。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

from ..acquisition.bdf_replay import BdfFile
from ..acquisition.base import Frame
from ..bci.pregame import summarize
from ..processing.processor import SignalProcessor
from .. import settings

LOCAL_CFG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "config", "local.json")


def _build_segments(args) -> list[tuple[str, float, float]]:
    """返回 [(段名, 起点, 终点)]，按录制顺序累加。"""
    plan: list[tuple[str, float]] = [("guide", args.guide), ("rest", args.rest)]
    if args.mi > 0:
        plan += [("mi_left", args.mi), ("mi_right", args.mi)]
    plan.append(("focus", args.focus))

    out, acc = [], 0.0
    for name, dur in plan:
        if dur > 0:
            out.append((name, acc, acc + dur))
        acc += max(0.0, dur)
    return out


def _which_segment(t: float, segs: list[tuple[str, float, float]]) -> tuple[str, float] | None:
    for name, a, b in segs:
        if a <= t < b:
            return name, a
    return None


def analyze(path: str, args) -> tuple[dict, dict]:
    """返回 (meta, result)。result 与游戏内基线同构。"""
    bdf = BdfFile(path)
    if not bdf.data_idx:
        bdf.close()
        raise RuntimeError("没有可分析的脑电通道（只剩 annotation）")

    labels = [bdf.labels[i] for i in bdf.data_idx]
    cfg = settings.load()
    proc_cfg = {k: v for k, v in cfg.get("processing", {}).items() if not k.startswith("_")}
    proc = SignalProcessor(proc_cfg or {})

    meta = {
        "path": path,
        "labels": labels,
        "fs": bdf.fs,
        "duration": bdf.duration if bdf.n_records > 0 else None,
        "n_records": bdf.n_records,
        "primary_used": [],
    }

    segs = _build_segments(args)
    total_need = segs[-1][2] if segs else 0.0

    ei: dict[str, list[float]] = {"rest": [], "focus": []}
    nan: dict[str, int] = {"rest": 0, "focus": 0}
    bands: dict[str, dict] = {"rest": {}, "mi_left": {}, "mi_right": {}}
    counts: dict[str, int] = {s[0]: 0 for s in segs}

    t_cursor = 0.0
    try:
        for block in bdf.iter_records():
            if block.size == 0 or block.shape[1] == 0:
                break
            frame = Frame(t0=t_cursor, fs=bdf.fs, channels=block, labels=labels)
            t_cursor += bdf.record_duration

            sample = proc.push(frame)
            if sample is None:
                continue
            hit = _which_segment(sample.t, segs)
            if hit is None:
                if sample.t >= total_need:
                    break
                continue
            stage, seg_start = hit
            counts[stage] = counts.get(stage, 0) + 1

            # 与游戏内一致：每段开头丢掉适应期（换姿势、极化未稳）
            if stage in ("guide",) or (sample.t - seg_start) < args.warmup:
                continue
            if stage in ("rest", "focus"):
                e = float(sample.ei)
                if e == e:
                    ei[stage].append(e)
                else:
                    nan[stage] += 1
            for ch, bp in (sample.ch_bands or {}).items():
                d = bands.setdefault(stage, {}).setdefault(
                    ch.upper(), {"alpha": [], "beta": []})
                for b in ("alpha", "beta"):
                    d[b].append(float(bp.get(b, 0.0)))
    finally:
        bdf.close()

    if not proc.primary_used:
        raise RuntimeError(
            "没找到 F3/F4：文件的通道名为 " + ", ".join(labels) + "。"
            "确认厂商软件导出的是脑电通道，而不是只剩 annotation。")

    meta["primary_used"] = list(proc.primary_used)
    mi_cfg = cfg.get("mi", {}) or {}
    result = summarize(ei["rest"], ei["focus"], nan["rest"], nan["focus"],
                       bands, raw=True,
                       w_alpha=float(mi_cfg.get("w_alpha", 0.5)),
                       w_beta=float(mi_cfg.get("w_beta", 0.5)))
    result["counts"] = counts
    result["coverage"] = {
        "needed_s": round(total_need, 1),
        "file_s": round(t_cursor, 1),
        "enough": t_cursor + 1e-6 >= total_need,
    }
    return meta, result


def _fmt_mi(res: dict, has_mi: bool) -> None:
    print()
    print("=" * 70)
    print("运动想象（C3/C4 的 μ 抑制）")
    print("=" * 70)
    if not has_mi:
        print("  录制里没有运动想象段（--mi 0），本节跳过。")
        print("  要评估「这一路信号能不能分辨你在想什么」，必须补录：")
        print("    静息 60 s → 想象左手 40 s → 想象右手 40 s → 心算 60 s")
        return

    mi = res.get("mi") or {}
    print(f"  {'':<10}{'C3 α':>8}{'C4 α':>8}{'C3 β':>8}{'C4 β':>8}"
          f"{'LI(α)':>8}{'d':>7}   判定")
    for hand, label in (("left", "想象左手"), ("right", "想象右手")):
        b = mi.get(hand) or {}
        mark = "✓ 有反应" if b.get("reacted") else "✗ 反应弱"
        print(f"  {label:<10}{b.get('C3_alpha', 0):>7.1f}%{b.get('C4_alpha', 0):>7.1f}%"
              f"{b.get('C3_beta', 0):>7.1f}%{b.get('C4_beta', 0):>7.1f}%"
              f"{b.get('LI_alpha', 0):>8.2f}{b.get('d', 0):>7.2f}   {mark}")

    left = mi.get("left") or {}
    right = mi.get("right") or {}
    print()
    print("  方向自检（对侧应该掉得更多）：")
    print(f"    想象左手 → 对侧 C4 α 抑制 {left.get('C4_alpha', 0):+.1f}%，"
          f"同侧 C3 {left.get('C3_alpha', 0):+.1f}%   LI={left.get('LI_alpha', 0):+.2f}")
    print(f"    想象右手 → 对侧 C3 α 抑制 {right.get('C3_alpha', 0):+.1f}%，"
          f"同侧 C4 {right.get('C4_alpha', 0):+.1f}%   LI={right.get('LI_alpha', 0):+.2f}")
    if (left.get("LI_alpha", 0) < 0) and (right.get("LI_alpha", 0) > 0):
        print("    ⚠ 两次的偏侧化方向都反了：先查 C3/C4 是不是插反、参考有没有接对。")
    elif left.get("LI_alpha", 0) > 0 and right.get("LI_alpha", 0) < 0:
        print("    ✓ 方向正确（左手看 C4、右手看 C3，符合对侧支配）")


def write_anchors(res: dict) -> str:
    """只写 processing 段，保留 local.json 里其他配置。"""
    cur = {}
    if os.path.exists(LOCAL_CFG):
        with open(LOCAL_CFG, "r", encoding="utf-8") as f:
            cur = json.load(f)
    proc = cur.setdefault("processing", {})
    a = res["anchors"]
    proc.update({
        "ei_rest": a["rest"],
        "ei_focus": a["focus"],
        "sd_rest": res["sd_rest"],
        "sd_focus": res["sd_focus"],
    })
    with open(LOCAL_CFG, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return LOCAL_CFG


def run(args) -> int:
    print("=" * 70)
    print("厂商 BDF 基线分析")
    print("=" * 70)
    print(f"  文件   {args.path}")

    try:
        meta, res = analyze(args.path, args)
    except Exception as exc:                       # noqa: BLE001
        print(f"\n✗ 分析失败：{exc}")
        return 1

    print(f"  通道   {', '.join(meta['labels'])}")
    dur_txt = "未知" if meta["duration"] is None else f"{meta['duration']:.1f} s"
    print(f"  采样率 {meta['fs']:.0f} Hz    时长 {dur_txt}")
    print(f"  EI 主通道 {', '.join(meta['primary_used'])}")

    cov = res["coverage"]
    if not cov["enough"]:
        print(f"\n  ⚠ 文件只有 {cov['file_s']:.0f} s，按参数需要 {cov['needed_s']:.0f} s。")
        print("    后面几段会没数据，结论不可信。核对 --guide/--rest/--mi/--focus。")

    if res.get("windows", {}).get("rest", 0) < 5 or res["windows"].get("focus", 0) < 5:
        print(f"\n✗ {res.get('verdict')}")
        print(f"  {res.get('detail', '')}")
        return 1

    print()
    print("=" * 70)
    print("专注度锚点")
    print("=" * 70)
    print(f"  静息   EI 中位数 {res['ei_rest']:+.3f}   段内 sd {res['sd_rest']:.3f}"
          f"   （{res['windows']['rest']} 个有效窗）")
    print(f"  专注   EI 中位数 {res['ei_focus']:+.3f}   段内 sd {res['sd_focus']:.3f}"
          f"   （{res['windows']['focus']} 个有效窗）")
    print(f"  差距   {res['gap']:+.3f}      信噪比 {res['ratio']:.2f}"
          f"（>1.0 可用，>1.5 良好）")
    print(f"  伪迹   静息段/专注段坏窗占比最高 {res['artifact_ratio']:.0%}")

    _fmt_mi(res, args.mi > 0)

    print()
    print("=" * 70)
    print("结论")
    print("=" * 70)
    print(f"  {res['verdict']}")
    anc = res.get("anchors")
    if anc:
        print(f"  建议锚点  ei_rest = {anc['rest']:+.3f}   "
              f"ei_focus = {anc['focus']:+.3f}")
    else:
        print("  未给出锚点：静息/专注方向不对或区分度不足，不能拿来定标尺。")

    if args.write_anchors or args.force_anchors:
        if res.get("ok") and anc:
            p = write_anchors(res)
            print(f"\n  ✓ 已写入 {p}")
            print("    重启游戏服务后生效。")
        elif args.force_anchors and anc:
            p = write_anchors(res)
            print(f"\n  ⚠ 已强制写入不合格锚点：{p}")
            print("    报告里必须注明基线质量不达标。")
        else:
            print("\n  ✗ 结论不合格，未写入锚点。")
            print("    确要强制写入，加 --force-anchors（报告里必须注明这是不合格基线）。")
    else:
        print("\n  加 --write-anchors 可把这两个数写进 local.json。")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"file": args.path, "meta": meta, "result": res},
                      f, ensure_ascii=False, indent=2)
        print(f"\n  完整结果已写入 {args.json}")

    return 0 if res.get("ok") else 2


def main() -> None:
    ap = argparse.ArgumentParser(
        description="按段分析厂商软件录的 BDF：静息 / 运动想象 / 专注")
    ap.add_argument("--path", required=True, help="厂商软件导出的 BDF 路径")
    ap.add_argument("--guide", type=float, default=0.0,
                    help="开头准备段秒数，默认 0（多数厂商录制没有）")
    ap.add_argument("--rest", type=float, default=60.0, help="静息段秒数，默认 60")
    ap.add_argument("--mi", type=float, default=40.0,
                    help="每只手运动想象的秒数，默认 40；设 0 表示没录这一段")
    ap.add_argument("--focus", type=float, default=60.0, help="心算/专注段秒数，默认 60")
    ap.add_argument("--warmup", type=float, default=3.0,
                    help="每段开头丢弃的适应期秒数，默认 3（与游戏内一致）")
    ap.add_argument("--write-anchors", action="store_true",
                    help="结论合格时写入 backend/config/local.json")
    ap.add_argument("--force-anchors", action="store_true",
                    help="结论不合格也写入（不建议）")
    ap.add_argument("--json", default=None, help="把完整结果另存为 JSON")
    args = ap.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
