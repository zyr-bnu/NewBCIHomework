"""BDF 离线探针：不启动游戏，只看信号本身。

用途有三个，按重要程度排：

1. **确认文件能读对**——通道名、采样率、时长、幅值范围。读到 -8388608 这类
   数字说明比例因子不对，后面的分析全是垃圾。
2. **量出自己的 EI 区间**——这是新手最容易搞错的一步。归一化器的
   `ei_rest` / `ei_focus` 是「你这颗头」的锚点，不是通用常数。拿一段
   60 s 静息 + 90 s 专注的录音跑一遍，本工具直接给出建议值。
3. **看专注度曲线形状**——如果分数长期贴 0 或贴 100，说明锚点或滤波带
   不合适，此时进游戏只会得到「一直没反应」或「一直能掷骰」。

    python -m backend.tools.probe_bdf --path data/rest_focus.bdf
    python -m backend.tools.probe_bdf --path data/rest_focus.bdf --rest 60
    python -m backend.tools.probe_bdf --path data/rest_focus.bdf --rest 60 --csv out.csv

`--rest 60` 表示「前 60 秒是静息段」，工具会用静息段与其余段的中位数
分别建议 `ei_rest` 与 `ei_focus`。
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time

import numpy as np

from ..acquisition.bdf_replay import BdfFile
from ..acquisition.base import Frame
from ..processing.processor import SignalProcessor


# --------------------------------------------------------------------------- #
# 分析本体（生成器 make_test_bdf 也复用它，所以不打印、只返回数据）
# --------------------------------------------------------------------------- #
def analyze(path: str, max_seconds: float | None = None,
            on_sample=None) -> dict:
    """跑完整信号链，返回元信息与逐样本结果。

    rows 每项为 (t, score, ei, sqi)；坏窗的 ei 是 nan。
    """
    bdf = BdfFile(path)
    if not bdf.data_idx:
        bdf.close()
        raise RuntimeError("没有可分析的脑电通道（只剩 annotation）")

    meta = {
        "path": path,
        "version": bdf.version,
        "n_signals": bdf.n_signals,
        "labels": list(bdf.labels),
        "data_idx": list(bdf.data_idx),
        "fs": bdf.fs,
        "record_duration": bdf.record_duration,
        "n_records": bdf.n_records,
        "duration": bdf.duration,
        "channels": [
            {
                "label": bdf.labels[i],
                "phys_min": float(bdf.phys_min[i]),
                "phys_max": float(bdf.phys_max[i]),
                "dig_min": float(bdf.dig_min[i]),
                "dig_max": float(bdf.dig_max[i]),
                "spr": bdf.samples_per_record[i],
            }
            for i in bdf.data_idx
        ],
    }

    proc = SignalProcessor({})
    labels = [bdf.labels[i] for i in bdf.data_idx]
    rows: list[tuple[float, float, float, float]] = []
    t_cursor = 0.0
    n_records = 0
    peak = 0.0

    try:
        for block in bdf.iter_records():
            if block.size == 0 or block.shape[1] == 0:
                break
            frame = Frame(t0=t_cursor, fs=bdf.fs, channels=block, labels=labels)
            t_cursor += bdf.record_duration
            n_records += 1

            sample = proc.push(frame)
            if sample is not None:
                rows.append((sample.t, sample.a, sample.ei, sample.sqi))
                if on_sample is not None:
                    on_sample(sample)

            peak = max(peak, float(np.max(np.abs(block))))
            if max_seconds and t_cursor >= max_seconds:
                break
    finally:
        bdf.close()

    return {"meta": meta, "rows": rows, "peak": peak, "n_records": n_records,
            "t_total": t_cursor}


def anchor_stats(rows: list[tuple[float, float, float, float]],
                 rest_s: float) -> dict | None:
    """按「前 rest_s 秒为静息」切分，给出锚点建议。样本不足返回 None。"""
    if not rows:
        return None
    ts = np.array([r[0] for r in rows])
    ee = np.array([r[2] for r in rows])
    ok = np.isfinite(ee)
    rest_v = ee[ok & (ts < rest_s)]
    foc_v = ee[ok & (ts >= rest_s)]
    if rest_v.size < 8 or foc_v.size < 8:
        return None
    return {
        "ei_rest": float(np.median(rest_v)),
        "ei_focus": float(np.median(foc_v)),
        "sd_rest": float(np.std(rest_v)),
        "sd_focus": float(np.std(foc_v)),
        "n_rest": int(rest_v.size),
        "n_focus": int(foc_v.size),
    }


# --------------------------------------------------------------------------- #
def dump_header(meta: dict) -> None:
    print("=" * 70)
    print("文件信息")
    print("=" * 70)
    print(f"  路径      {meta['path']}")
    print(f"  版本      {meta['version'] or '(空)'}")
    print(f"  通道数    {meta['n_signals']}（参与分析的 {len(meta['data_idx'])} 个）")
    print(f"  通道名    {', '.join(meta['labels']) or '(无)'}")
    print(f"  采样率    {meta['fs']:.1f} Hz")
    nrec = meta["n_records"]
    print(f"  记录时长  {meta['record_duration']:.3f} s/记录 × "
          f"{nrec if nrec > 0 else '未知'} 条")
    dur = meta["duration"]
    print(f"  总时长    {'未知' if nrec <= 0 else f'{dur:.1f} s'}")

    print()
    print("  通道量程（用来核对比例因子有没有读错）：")
    for ch in meta["channels"]:
        print(f"    {ch['label']:<10} phys [{ch['phys_min']:>10.2f}, {ch['phys_max']:>10.2f}] µV"
              f"   dig [{ch['dig_min']:>10.0f}, {ch['dig_max']:>10.0f}]"
              f"   {ch['spr']} 样本/记录")
    print()


def run(path: str, rest_s: float | None, csv_path: str | None,
        max_seconds: float | None) -> int:
    t_start = time.monotonic()

    print("=" * 70)
    print("逐段计算（每 1 秒一行）")
    print("=" * 70)
    print(f"  {'t(s)':>7}  {'专注度':>7}  {'EI':>8}  {'SQI':>6}  备注")
    print("  " + "-" * 56)

    def show(sample) -> None:
        shown[0] += 1
        if shown[0] % 4 != 0:            # 4 Hz 更新 → 每 4 个样本打一行 ≈ 1 s
            return
        ei = sample.ei
        note = ""
        if not np.isfinite(ei):
            note = "坏窗（伪迹 / 电极脱落）"
        elif sample.a <= 1.0:
            note = "贴底：ei_rest 可能偏低"
        elif sample.a >= 99.0:
            note = "贴顶：ei_focus 可能偏高"
        ei_txt = "   ---  " if not np.isfinite(ei) else f"{ei:8.3f}"
        print(f"  {sample.t:7.2f}  {sample.a:7.2f}  {ei_txt}  {sample.sqi:6.1f}  {note}")

    shown = [0]
    try:
        res = analyze(path, max_seconds=max_seconds, on_sample=show)
    except Exception as exc:                       # noqa: BLE001
        print(f"\n读取失败：{exc}")
        return 1

    dump_header(res["meta"])
    rows = res["rows"]

    if not rows:
        print("\n没有产出任何样本。常见原因：录音太短（< 1 s）、采样率读成 0、"
              "通道全被判为伪迹。")
        return 1

    ts = np.array([r[0] for r in rows])
    aa = np.array([r[1] for r in rows])
    ee = np.array([r[2] for r in rows])
    qq = np.array([r[3] for r in rows])
    ok = np.isfinite(ee)

    print()
    print("=" * 70)
    print("统计")
    print("=" * 70)
    print(f"  有效样本      {ok.sum()} / {len(rows)}（{ok.sum() / len(rows):.0%}）")
    print(f"  专注度        均值 {aa.mean():5.1f}  最低 {aa.min():5.1f}  最高 {aa.max():5.1f}")
    print(f"  SQI          均值 {qq.mean():5.1f}")
    if ok.any():
        print(f"  EI           均值 {ee[ok].mean():+.3f}  "
              f"范围 [{ee[ok].min():+.3f}, {ee[ok].max():+.3f}]")
    print(f"  原始幅值峰值  {res['peak']:.1f} µV（JL-EEG-NF-I 标称噪声 ≤5 µVpp，"
          f"峰值上千说明有运动伪迹或没接好）")
    print(f"  解析耗时      {time.monotonic() - t_start:.1f} s"
          f"（{res['n_records']} 条记录，离线播放故远快于实时）")

    # ---------------- 锚点建议 ----------------
    print()
    print("=" * 70)
    print("锚点建议")
    print("=" * 70)

    if rest_s is None:
        print("  未指定 --rest，跳过。若要量锚点，请用「前 N 秒静息」的方式重录并加 --rest N。")
        print(f"  例如：python -m backend.tools.probe_bdf --path {path} --rest 60")
    else:
        st = anchor_stats(rows, rest_s)
        if st is None:
            print(f"  静息段 / 专注段的有效样本各需 ≥8 个，当前不足。")
            print("  把 --rest 改小，或录长一点。")
        else:
            gap = st["ei_focus"] - st["ei_rest"]
            print(f"  静息段（0 – {rest_s:.0f}s）  EI 中位数 {st['ei_rest']:+.3f}  "
                  f"标准差 {st['sd_rest']:.3f}  （{st['n_rest']} 样本）")
            print(f"  专注段（{rest_s:.0f}s 之后）  EI 中位数 {st['ei_focus']:+.3f}  "
                  f"标准差 {st['sd_focus']:.3f}  （{st['n_focus']} 样本）")
            print(f"  两者差距 {gap:+.3f}")
            print()

            if gap < 0.15:
                print("  ⚠ 差距过小。可能原因：受试者没真正进入专注状态、导联位置偏、")
                print("    或者这段录音里任务太难/太简单。建议重录，或先只做 BDF 回放验证")
                print("    整条链路，锚点暂时用默认值。")
                print()
                print("    若坚持使用，建议值如下（仍是当前最优估计）：")
            else:
                print("  差距合理，可直接使用下面这组值。")

            print("  把这两个数填进 backend/config/default.json 的 processing 段：")
            print()
            print('    "processing": {')
            print(f'        "ei_rest":  {st["ei_rest"]:.2f},')
            print(f'        "ei_focus": {st["ei_focus"]:.2f},')
            print(f'        "sd_rest":  {max(st["sd_rest"], 0.05):.2f},')
            print(f'        "sd_focus": {max(st["sd_focus"], 0.05):.2f}')
            print("    }")
            print()
            print("  改完重启服务即可生效（归一化器在启动时按配置构造）。")
            print("  不想动默认文件就写进 backend/config/local.json 做覆盖：")
            print()
            print('    {"processing": {"ei_rest": %.2f, "ei_focus": %.2f}}'
                  % (st["ei_rest"], st["ei_focus"]))

    # ---------------- 导出 ----------------
    if csv_path:
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["t_s", "score", "ei", "sqi"])
            for t, a, e, q in rows:
                w.writerow([f"{t:.3f}", f"{a:.3f}",
                            "" if not np.isfinite(e) else f"{e:.4f}", f"{q:.1f}"])
        print()
        print(f"逐样本数据已写入 {csv_path}（{len(rows)} 行），可用 Excel 画曲线。")

    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="BDF 离线探针：读文件、算 EI、给锚点建议")
    ap.add_argument("--path", required=True, help="BDF 文件路径")
    ap.add_argument("--rest", type=float, default=None,
                    help="前 N 秒视为静息段；给出后会输出 ei_rest / ei_focus 建议值")
    ap.add_argument("--csv", default=None, help="把逐样本结果导出为 CSV")
    ap.add_argument("--max-seconds", type=float, default=None, help="只分析前 N 秒")
    args = ap.parse_args()
    sys.exit(run(args.path, args.rest, args.csv, args.max_seconds))


if __name__ == "__main__":
    main()
