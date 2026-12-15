"""固定阈值的自检（不需要设备）。

跑法：
    python -m backend.tests.test_thresholds

要盯住的是三件事，任何一件错了，整局的数据都会失去可比性：
  - 阈值只由基线（锚点标尺）决定，且**一局之内不动**
  - 「松下来」必须能跌破出口——旧值 50 分低于静息水平，物理上做不到
  - 同样的表现现在应该拿到更高的点数（Q 以 75 记满分 + 放宽的骰点切点）
"""

from __future__ import annotations

import numpy as np

from ..bci import thresholds as th
from ..bci.fatigue import Fatigue
from ..bci.fsm import Phase as FsmPhase
from ..bci.fsm import RollFSM
from ..bci.scoring import compute
from ..processing.normalize import FOCUS_SCORE, REST_SCORE, Normalizer

CFG = {
    "fsm": {"dwell_in_s": 0.75, "dwell_out_s": 0.6, "t_min_s": 3.0,
            "t_max_s": 12.0, "t_warn_s": 9.0, "t_cool_s": 1.5,
            "sqi_min": 40.0, "sigma_ref": 10.0, "q_hi": 75.0,
            "dice_cuts": [0.12, 0.26, 0.42, 0.58, 0.74]},
    "thresholds": {"adaptive": False, "from_pregame": True,
                   "pg_exit_at": 0.48, "pg_enter_at": 0.64,
                   "fixed_enter": None, "fixed_exit": None,
                   "default_enter": 62.4, "default_exit": 56.8},
    "fatigue": {"gain": 0.0, "decay_per_turn": 0.0, "th_gain": 0.0, "exit_gain": 0.0},
}


def _trace(a_level: float, seconds: float = 10.0, sd: float = 0.8,
           dt: float = 0.1) -> list[tuple[float, float, bool]]:
    rng = np.random.default_rng(11)
    n = int(seconds / dt)
    return [(i * dt, float(a_level + rng.normal(0, sd)), True) for i in range(n)]


def run() -> list[str]:
    out: list[str] = []

    # 1. 基线 → 阈值：落在锚点标尺的固定比例上
    en, ex = th.from_baseline(CFG)
    assert abs(en - 62.4) < 0.05 and abs(ex - 56.8) < 0.05, f"{en} / {ex}"
    assert 4.0 <= en - ex <= 20.0, f"迟滞带 {en - ex:.1f} 不合理"
    out.append(f"基线阈值 θ进 {en} / θ出 {ex}，带宽 {en - ex:.1f}")

    # 2. 出口必须高于静息锚点：静息实测中位数就在 40 分上方一点，
    #    出口若低于它，玩家再放松也跌不破——旧值 50 的真正病根
    assert ex > REST_SCORE + 5.0, f"θ出 {ex} 离静息太近，松下来跌不破"
    assert en < FOCUS_SCORE, f"θ进 {en} 高过专注锚点，起手要拼命"
    out.append(f"θ出比静息锚点高 {ex - REST_SCORE:.1f} 分，θ进比专注锚点低 "
               f"{FOCUS_SCORE - en:.1f} 分")

    # 3. 夹取：比例写极端了也不能让带宽塌成 0 或飞到天上
    for e_at, x_at in ((0.99, 0.99), (0.0, 1.0), (0.64, 0.60)):
        cfg = {"thresholds": {"pg_exit_at": x_at, "pg_enter_at": e_at}}
        en2, ex2 = th.from_baseline(cfg)
        assert en2 - ex2 >= th.BAND_LO - 1e-6, f"{e_at}/{x_at} → 带宽 {en2 - ex2:.2f}"
        assert en2 - ex2 <= th.BAND_HI + 1e-6, f"{e_at}/{x_at} → 带宽 {en2 - ex2:.2f}"
        assert REST_SCORE < ex2 < en2 < 100.0, f"{e_at}/{x_at} → {en2}/{ex2}"
    out.append("极端比例被夹在带宽 4–20 之间")

    # 4. local.json 里固化过的值优先（重开一局不必重测）
    cfg = {**CFG, "thresholds": {**CFG["thresholds"],
                                 "fixed_enter": 64.0, "fixed_exit": 57.5}}
    assert th.resolve(cfg) == (64.0, 57.5), th.resolve(cfg)
    assert th.resolve(CFG) == (62.4, 56.8), th.resolve(CFG)
    out.append("fixed_* 优先于比例默认值")

    # 5. Q 以专注锚点记满分：a 贴在 75 时 q 应该到 1.0
    buf = _trace(75.0, 8.0, sd=0.5)
    r = compute(buf, 0.0, 8.0, 8.0, 62.4, 56.8, 3.0, 12.0, 10.0,
                q_hi=75.0, cuts=CFG["fsm"]["dice_cuts"])
    assert r["q"] > 0.95, f"q {r['q']} 没到 1"
    out.append(f"a=75 时 q={r['q']:.2f}，p={r['p']:.2f}，骰点 {r['dice']}")

    # 6. 同样的表现，现在比旧口径（q 除以 100−θ出、切点 0.15..0.78）高
    old = compute(buf, 0.0, 8.0, 8.0, 62.4, 56.8, 3.0, 12.0, 10.0,
                  q_hi=100.0, cuts=(0.15, 0.30, 0.46, 0.62, 0.78))
    assert r["p"] > old["p"] and r["dice"] > old["dice"], f"{r['p']} vs {old['p']}"
    out.append(f"同一段信号：新 p={r['p']:.2f}/{r['dice']} 点，"
               f"旧 p={old['p']:.2f}/{old['dice']} 点")

    # 7. 弱表现不该被抬高：贴着出口的水平只能拿低点
    weak = _trace(58.0, 4.0, sd=2.5)
    rw = compute(weak, 0.0, 4.0, 4.0, 62.4, 56.8, 3.0, 12.0, 10.0,
                 q_hi=75.0, cuts=CFG["fsm"]["dice_cuts"])
    assert rw["dice"] <= 3, f"弱表现给了 {rw['dice']} 点"
    out.append(f"a≈58、只保持 4 s：p={rw['p']:.2f}，骰点 {rw['dice']}")

    # 8. 疲劳不再抬门槛（th_gain=0）：整局阈值恒定
    fat = Fatigue(**CFG["fatigue"])
    fat.level = 100.0
    assert fat.apply(62.4, 56.8) == (62.4, 56.8), fat.apply(62.4, 56.8)
    out.append("满疲劳下阈值不移动（已固定）")

    # 9. 状态机自己不改阈值：喂一段起伏，全程恒定
    fsm = RollFSM(CFG, 62.4, 56.8)
    seen = set()
    t = 0.0
    rng = np.random.default_rng(3)
    for i in range(600):                     # 60 秒：反复起落
        t += 0.1
        base = 70.0 if (i // 60) % 2 == 0 else 55.0
        fsm.update(t, float(base + rng.normal(0, 1.5)), 95.0)
        seen.add((round(fsm.th_enter, 3), round(fsm.th_exit, 3)))
    assert seen == {(62.4, 56.8)}, f"阈值中途变了：{seen}"
    out.append(f"60 秒内阈值始终 ({fsm.th_enter}, {fsm.th_exit})")

    # 10. 归一化锚点标尺本身没变：静息→40、专注→75
    nz = Normalizer(ei_rest=-1.0, ei_focus=-0.4)
    assert abs(nz.to_score(-1.0) - REST_SCORE) < 1e-6
    assert abs(nz.to_score(-0.4) - FOCUS_SCORE) < 1e-6
    out.append("归一化锚点仍为 静息 40 / 专注 75")

    # 11. 反向锚点会让「越专注分越低」：必须被拒绝并回落默认标称锚点
    bad = Normalizer(ei_rest=-0.5, ei_focus=-0.7)
    assert bad.ei_focus - bad.ei_rest >= 0.05, (bad.ei_rest, bad.ei_focus)
    assert not bad.calibrated
    assert bad.to_score(-1.2) < bad.to_score(0.2), "反向锚点未被拒绝"
    lo, hi = bad.to_score(-1.5), bad.to_score(0.5)
    assert hi > lo, f"分数未随 EI 上升：{lo} → {hi}"
    out.append(f"反向锚点被拒：回落默认 {bad.ei_rest}/{bad.ei_focus}，分数单调递增")

    return out


def main() -> None:
    try:
        lines = run()
    except AssertionError as e:
        print(f"FAIL: {e}")
        raise SystemExit(1)
    print("test_thresholds: 全部通过")
    for ln in lines:
        print("  -", ln)


if __name__ == "__main__":
    main()
