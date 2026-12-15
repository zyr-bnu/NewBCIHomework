"""运动想象（MI）解码自检（不需要设备）。

验证三件事：
  - 偏侧比方向：左手想象 C4 被抑制 → ln(C3/C4) 上升 → 解码为左手(-1)；
    右手想象 C3 被抑制 → ln(C3/C4) 下降 → 解码为右手(+1)
  - 基线校准：rest / mi_left / mi_right 三段功率学出静息偏置与方向；
    即使 C3/C4 接反导致 LI 反向，校准后仍能按「左手模式」判对
  - 赛车 EEG 路径：只认 MI 解码方向，不再看专注度 a；低 SQI 不计入

    python -m backend.tests.test_mi
"""

from __future__ import annotations

import json

from .. import minigames
from ..bci.mi import MIDecoder, band_laterality, calibrate_from_bands, combine_li


def _bands(c3: float, c4: float, beta_scale: float = 1.0) -> dict:
    return {
        "C3": {"alpha": c3, "beta": c3 * beta_scale},
        "C4": {"alpha": c4, "beta": c4 * beta_scale},
    }


def _calib_bands(left_drop: float = 0.20, right_drop: float = 0.20,
                 n: int = 20) -> dict:
    """合成基线：左手段 C4 掉 left_drop，右手段 C3 掉 right_drop。"""
    out: dict = {}
    for stage, c3, c4 in (
        ("rest", 100.0, 100.0),
        ("mi_left", 100.0, 100.0 * (1.0 - left_drop)),
        ("mi_right", 100.0 * (1.0 - right_drop), 100.0),
    ):
        out[stage] = {
            "C3": {"alpha": [c3] * n, "beta": [c3 * 0.8] * n},
            "C4": {"alpha": [c4] * n, "beta": [c4 * 0.8] * n},
        }
    return out


def _race_eeg_run(seed: int, mi_mode: str, sqi: float = 95.0,
                  a_val: float = 50.0, seconds: float = 45.0):
    """mi_mode: match（按提示方向）/ opposite（反着来）/ none（无解码）。"""
    cfg = {"win_s": 20.0, "reward": 300}
    g = minigames.make("race", cfg, seed=seed)
    g.start("eeg")
    dt, steps = 1 / 20, 0
    while not g.finished and steps < int(seconds / dt):
        steps += 1
        phase_dir = g.prompt_dir if g.phase in (
            "prompt", "imagery", "launch_prompt", "launch_imagery") else 0
        if mi_mode == "match":
            d = phase_dir
        elif mi_mode == "opposite":
            d = -phase_dir
        else:
            d = 0
        obs = {
            "source": "eeg", "a": a_val, "sqi": sqi,
            "mi": {"ok": mi_mode != "none", "dir": d,
                   "score": 0.3 if d else 0.0},
        }
        g.tick(dt, obs)
    return g


def run() -> list[str]:
    out: list[str] = []

    # 1. 偏侧比方向
    lat_l = band_laterality(_bands(100.0, 80.0))
    lat_r = band_laterality(_bands(80.0, 100.0))
    assert lat_l and lat_l["alpha"] > 0, f"左手 LI 应为正: {lat_l}"
    assert lat_r and lat_r["alpha"] < 0, f"右手 LI 应为负: {lat_r}"
    assert combine_li(lat_l) > 0 and combine_li(lat_r) < 0
    assert band_laterality({"C3": {"alpha": 1.0, "beta": 1.0}}) is None
    assert band_laterality({}) is None
    out.append("偏侧比 ln(C3/C4)：左手抑制 C4 → 正，右手抑制 C3 → 负")

    # 2. 基线校准
    cal = calibrate_from_bands(_calib_bands())
    assert cal.get("ready"), f"校准失败: {cal}"
    assert cal["orientation"] == 1, cal
    assert cal["left_rel"] > 0.15 and cal["right_rel"] < -0.15, cal
    assert abs(cal["mid_rel"]) < 0.03, cal
    out.append(f"基线校准：rest_li={cal['rest_li']} 左偏 {cal['left_rel']:+.2f} "
               f"右偏 {cal['right_rel']:+.2f} orientation={cal['orientation']}")

    # 3. 在线解码（已校准）
    dec = MIDecoder({"calib": cal})
    s_l = dec.update(_bands(100.0, 80.0))
    assert s_l["ok"] and s_l["dir"] == -1, s_l
    dec.reset()
    s_r = dec.update(_bands(80.0, 100.0))
    assert s_r["ok"] and s_r["dir"] == 1, s_r
    # 静息（两侧对称）不应被判成任何一只手
    dec.reset()
    s_0 = dec.update(_bands(100.0, 100.0))
    assert s_0["ok"] and s_0["dir"] == 0, s_0
    out.append("校准后在线解码：左手 -1 / 右手 +1 / 静息 0")

    # 4. C3/C4 接反：基线方向学成 -1，仍能按「左手模式」判对
    swapped = _calib_bands()
    # 把左右手对应的通道表现互换（模拟 C3/C4 插反）
    swapped["mi_left"], swapped["mi_right"] = (
        {"C3": {"alpha": [80.0] * 20, "beta": [64.0] * 20},
         "C4": {"alpha": [100.0] * 20, "beta": [80.0] * 20}},
        {"C3": {"alpha": [100.0] * 20, "beta": [80.0] * 20},
         "C4": {"alpha": [80.0] * 20, "beta": [64.0] * 20}},
    )
    cal2 = calibrate_from_bands(swapped)
    assert cal2.get("ready") and cal2["orientation"] == -1, cal2
    d2 = MIDecoder({"calib": cal2})
    a2 = d2.update(_bands(80.0, 100.0))          # 接反后左手表现为 C3 被抑制
    assert a2["dir"] == -1, a2
    out.append("C3/C4 接反：校准方向翻转为 -1，左手仍解码为 -1")

    # 5. 缺导联不误触发
    d3 = MIDecoder({"calib": cal})
    s3 = d3.update({"C3": {"alpha": 100.0, "beta": 80.0}})
    assert not s3["ok"] and s3["dir"] == 0, s3
    out.append("缺 C4：ok=False，dir=0")

    # 6. 基线样本不足时明确返回未就绪
    short = _calib_bands(n=3)
    cal3 = calibrate_from_bands(short)
    assert not cal3.get("ready"), cal3
    out.append("基线窗口不足：ready=False（不静默用假校准）")

    # 7. 赛车 EEG：只认 MI 方向，不看专注度 a
    g_match = _race_eeg_run(11, "match", a_val=0.0)
    assert g_match.finished and g_match.won, g_match.message
    assert g_match.started and g_match.launch_tries == 1, (
        g_match.started, g_match.launch_tries)
    assert g_match.trial_log and g_match.trial_log[0]["mi_score"] is not None
    out.append(f"赛车 EEG（a=0，MI 匹配）：起步成功并获胜 hits={g_match.hits}")

    g_opp = _race_eeg_run(12, "opposite", a_val=100.0, seconds=20.0)
    assert not g_opp.started and g_opp.launch_tries >= 2, (
        g_opp.started, g_opp.launch_tries)
    out.append("赛车 EEG（a=100，MI 反向）：起步失败可重来，专注度再高也没用")

    g_low = _race_eeg_run(13, "match", sqi=15.0, seconds=20.0)
    assert not g_low.started, "低 SQI 不应计入想象成功"
    out.append("赛车 EEG（低 SQI）：解码窗不计入，起步不通过")

    g_none = _race_eeg_run(14, "none", seconds=20.0)
    assert not g_none.started, "无解码结果不应判定成功"
    out.append("赛车 EEG（无 MI 状态）：不判成功")

    # 8. JSON 可序列化（写入 local.json / 快照用）
    json.dumps(cal, ensure_ascii=False)
    json.dumps(g_match.summary(), ensure_ascii=False)
    out.append("校准结果与试次日志均可 JSON 序列化")

    return out


def main() -> None:
    try:
        lines = run()
    except AssertionError as e:
        print(f"FAIL: {e}")
        raise SystemExit(1)
    print("test_mi: 全部通过")
    for ln in lines:
        print("  -", ln)


if __name__ == "__main__":
    main()
