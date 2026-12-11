"""生成一段符合 EDF/BDF 标准的人工脑电，用来在没有真机时打通 BDF 路径。

它解决的是一个很具体的尴尬：设备还没通，但整条「读文件 → 滤波 → 算 EI →
归一化 → 状态机 → 游戏」的链路必须现在就能验证。这个工具产出的是**标准格式**
的 BDF（不是自造格式），因此：

- 官方服务端以后录出的真实 BDF，走的是同一条解析路径
- 如果真实文件读不出来，问题一定在解析器或文件本身，而不是「格式不一样」

波形设计：静息段 α 强、β 弱；专注段 α 被抑制、β 增强。
这样 β/(α+θ) 单调上升，EI 会从负值走到接近 0，正好覆盖默认锚点区间。

    python -m backend.tools.make_test_bdf
    python -m backend.tools.make_test_bdf --rest 60 --focus 90 --out data/x.bdf
"""

from __future__ import annotations

import argparse
import os
import json
import sys

import numpy as np

CHANNELS = ["A1", "A2", "F3", "F4", "C3", "C4", "O1", "O2"]
FS = 256
PHYS_MIN, PHYS_MAX = -200.0, 200.0
DIG_MIN, DIG_MAX = -8388608.0, 8388607.0


# --------------------------------------------------------------------------- #
def _pad(text: str, width: int) -> bytes:
    return text.encode("ascii")[:width].ljust(width, b" ")


def _num(value: float, width: int) -> bytes:
    # EDF 用右对齐定宽数字；整数不要带小数点
    s = f"{value:.0f}" if float(value).is_integer() else f"{value}"
    return s.encode("ascii")[:width].rjust(width, b" ")


def write_bdf(path: str, signals: np.ndarray, labels: list[str], fs: float,
              record_s: float = 1.0,
              phys_min: float | None = None,
              phys_max: float | None = None) -> None:
    """signals: (n_channels, n_samples)，单位 µV。

    phys_min/max 是这条记录的量程，必须覆盖数据的实际幅度：
    合成信号给 ±200 µV，真实放大器是 ±7487.27 µV（24 位满量程）。
    量程给小了，所有超出部分会被 clip 在轨上——数据看起来"没报错"，但其实废了。
    """
    pmin = PHYS_MIN if phys_min is None else float(phys_min)
    pmax = PHYS_MAX if phys_max is None else float(phys_max)
    ns = len(labels)
    n_total = signals.shape[1]
    spr = int(round(fs * record_s))              # samples per record per channel
    n_records = n_total // spr
    if n_records <= 0:
        raise ValueError("数据不足一条记录")

    header_bytes = 256 * (ns + 1)

    main = bytearray()
    main += _pad("0", 8)                          # version
    main += _pad("X X X X", 80)                   # patient
    main += _pad("Startdate X X X X", 80)         # recording
    main += _pad("01.01.26", 8)
    main += _pad("00.00.00", 8)
    main += _num(header_bytes, 8)
    main += b" " * 44                             # reserved
    main += _num(n_records, 8)
    main += _num(record_s, 8)
    main += _num(ns, 4)
    assert len(main) == 256, len(main)

    def field_block(values: list[bytes], width: int) -> bytes:
        out = bytearray()
        for v in values:
            out += v[:width].ljust(width, b" ")
        return bytes(out)

    sig = bytearray()
    sig += field_block([_pad(lb, 16) for lb in labels], 16)
    sig += field_block([_pad("AgAgCl electrode", 80) for _ in labels], 80)
    sig += field_block([_pad("uV", 8) for _ in labels], 8)
    sig += field_block([_num(pmin, 8) for _ in labels], 8)
    sig += field_block([_num(pmax, 8) for _ in labels], 8)
    sig += field_block([_num(DIG_MIN, 8) for _ in labels], 8)
    sig += field_block([_num(DIG_MAX, 8) for _ in labels], 8)
    sig += field_block([_pad("HP:1Hz LP:100Hz N:50Hz", 80) for _ in labels], 80)
    sig += field_block([_num(spr, 8) for _ in labels], 8)
    sig += field_block([_pad("", 32) for _ in labels], 32)
    assert len(sig) == 256 * ns, len(sig)

    scale = (DIG_MAX - DIG_MIN) / (pmax - pmin)
    with open(path, "wb") as fh:
        fh.write(bytes(main))
        fh.write(bytes(sig))
        for r in range(n_records):
            chunk = signals[:, r * spr:(r + 1) * spr]
            for c in range(ns):
                dig = np.clip(np.rint((chunk[c] - pmin) * scale + DIG_MIN),
                              DIG_MIN, DIG_MAX).astype(np.int32)
                u = (dig & 0xFFFFFF).astype(np.uint32)
                tri = np.empty((spr, 3), dtype=np.uint8)
                tri[:, 0] = (u & 0xFF).astype(np.uint8)
                tri[:, 1] = ((u >> 8) & 0xFF).astype(np.uint8)
                tri[:, 2] = ((u >> 16) & 0xFF).astype(np.uint8)
                fh.write(tri.tobytes())


# --------------------------------------------------------------------------- #
def synth(rest_s: float, focus_s: float, ramp_s: float = 2.0, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(round((rest_s + focus_s) * FS))
    t = np.arange(n) / FS

    # 0 → 1 的过渡曲线，模拟「闭眼放松 → 开始做题」
    x = np.clip((t - rest_s) / max(1e-6, ramp_s), 0.0, 1.0)
    w = x * x * (3 - 2 * x)                       # smoothstep

    alpha_amp = 40.0 - 18.0 * w                   # α 被抑制
    beta_amp = 9.0 + 7.0 * w                      # β 增强
    theta_amp = np.full(n, 14.0)                  # θ 基本不变

    out = np.zeros((len(CHANNELS), n))
    for ci in range(len(CHANNELS)):
        ph = rng.uniform(0, 2 * np.pi, size=6)
        sig = (
            alpha_amp * np.sin(2 * np.pi * 10.0 * t + ph[0])
            + beta_amp * np.sin(2 * np.pi * 20.0 * t + ph[1])
            + theta_amp * np.sin(2 * np.pi * 5.0 * t + ph[2])
            + 5.0 * np.sin(2 * np.pi * 1.2 * t + ph[3])          # 慢漂移
            + 1.5 * np.sin(2 * np.pi * 50.0 * t + ph[4])         # 残余工频
            + rng.normal(0.0, 3.0, n)                            # 白噪声
        )
        out[ci] = sig
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="生成测试用 BDF（静息 + 专注）")
    ap.add_argument("--out", default=os.path.join("data", "test_rest_focus.bdf"))
    ap.add_argument("--rest", type=float, default=60.0)
    ap.add_argument("--focus", type=float, default=90.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--config-out", default=None,
                    help="同时生成配套配置（默认 <out>.config.json）")
    ap.add_argument("--no-config", action="store_true", help="不生成配套配置")
    args = ap.parse_args()

    parent = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(parent, exist_ok=True)

    sig = synth(args.rest, args.focus, seed=args.seed)
    write_bdf(args.out, sig, CHANNELS, FS)

    size = os.path.getsize(args.out)
    total = args.rest + args.focus
    print(f"已生成 {args.out}")
    print(f"  {len(CHANNELS)} 通道 × {FS} Hz × {total:.0f} s"
          f"（{int(total)} 条记录，{size / 1024 / 1024:.2f} MB）")

    # 顺手把配套配置写好：合成信号的 EI 区间和默认锚点差得远，不调锚点
    # 进游戏只会「一直不亮」。这一步替新手省掉一次人工换算。
    if args.no_config:
        print()
        print("下一步：")
        print(f"  python -m backend.tools.probe_bdf --path {args.out} --rest {args.rest:.0f}")
        return

    from .probe_bdf import analyze, anchor_stats

    cfg_out = args.config_out or (args.out + ".config.json")
    res = analyze(args.out)
    st = anchor_stats(res["rows"], args.rest)

    cfg: dict = {
        "_note": "由 make_test_bdf 生成：BDF 回放 + 按合成信号拟合的锚点",
        "device": {
            "mode": "bdf",
            "bdf_path": os.path.abspath(args.out),
            "bdf_speed": 1.0,
        },
    }
    if st:
        cfg["processing"] = {
            "ei_rest": round(st["ei_rest"], 3),
            "ei_focus": round(st["ei_focus"], 3),
            "sd_rest": round(max(st["sd_rest"], 0.05), 3),
            "sd_focus": round(max(st["sd_focus"], 0.05), 3),
        }

    with open(cfg_out, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)

    print(f"已生成配套配置 {cfg_out}")
    if st:
        print(f"  锚点 ei_rest={st['ei_rest']:+.3f}  ei_focus={st['ei_focus']:+.3f}"
              f"（差距 {st['ei_focus'] - st['ei_rest']:+.3f}）")
    else:
        print("  样本不足，未写入锚点（沿用默认值）")
    print()
    print("跑起来：")
    print(f"  python run.py --config {cfg_out}")


if __name__ == "__main__":
    sys.exit(main())
