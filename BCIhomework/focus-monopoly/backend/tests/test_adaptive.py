"""自适应阈值的自检（不需要设备）。

跑法：
    python -m backend.tests.test_adaptive

覆盖的都是会静默错判的地方：
  - 只在 IDLE 更新：检定中冻结，不能中途改判据
  - 还没有检定样本时用软模式，否则第一次掷骰可能根本够不着门槛
  - band 夹在 [min_gap, max_gap]，否则迟滞带消失或门槛被推到天上
  - 时间窗要真的裁掉旧样本，否则一局玩久了门槛永不更新
  - 样本不足时返回 None，让上层用 default_* 兜底
"""

from __future__ import annotations

import types

import numpy as np

from ..bci.adaptive import AdaptiveThresholds
from ..bci.fatigue import Fatigue
from ..bci.fsm import Phase as FsmPhase


def _feed(ad: AdaptiveThresholds, n: int, mu: float, sd: float,
          effort: bool = False, t0: float = 0.0, dt: float = 0.25) -> float:
    rng = np.random.default_rng(7)
    t = t0
    for _ in range(n):
        t += dt
        ad.add(t, float(rng.normal(mu, sd)), True, effort=effort)
    return t


def _cycle(ad: AdaptiveThresholds, t0: float, mu_idle: float, mu_eff: float,
           sd: float = 1.5) -> float:
    """按真实节奏喂一段：先松一会儿，检定 12 秒，再松一会儿。

    不能「先连着松 60 秒、再连着用力 30 秒」——45 秒的窗口只留最后一段，
    那等于把人当成一直在用力，P50 直接落在用力区。
    """
    t = _feed(ad, 60, mu_idle, sd, t0=t0)                      # 15 s 闲着
    t = _feed(ad, 48, mu_eff, sd * 1.5, effort=True, t0=t)     # 12 s 检定
    t = _feed(ad, 60, mu_idle, sd, t0=t)                       # 15 s 闲着
    return t


def main() -> int:
    results = []

    def check(name, fn):
        try:
            detail = fn() or ""
            results.append((name, True, detail))
        except AssertionError as exc:
            results.append((name, False, str(exc)))
        except Exception as exc:                      # noqa: BLE001
            results.append((name, False, f"{type(exc).__name__}: {exc}"))

    # 1. 样本不足 → None（上层必须退回 default_*）
    def t_not_enough():
        ad = AdaptiveThresholds(min_samples=100)
        _feed(ad, 40, 62.0, 2.0)
        assert ad.compute() is None, "样本只有 40 个却给出了阈值"
        return "40 个样本 → None"

    # 2. 软模式：还没检定过，只能按中位上下浮动
    def t_soft():
        ad = AdaptiveThresholds(min_samples=60)
        _feed(ad, 300, 62.0, 2.0)
        e, x = ad.compute()
        assert abs(e - 68.0) < 1.5, f"θ进 {e} 偏离 P50+6 太多"
        assert abs(x - 60.0) < 1.5, f"θ出 {x} 偏离 P50-2 太多"
        assert e - x >= 8.0, f"迟滞带只有 {e - x:.1f}"
        return f"θ进 {e} / θ出 {x}（P50≈62）"

    # 3. 百分位模式：闲着 62、检定 72，门槛应落在两者之间
    def t_percentile():
        ad = AdaptiveThresholds(min_samples=60, effort_min=20)
        _cycle(ad, 0.0, 62.0, 72.0)
        e, x = ad.compute()
        assert 58.0 <= x <= 66.0, f"θ出 {x} 不在松手可及的位置"
        assert 68.0 <= e <= 76.0, f"θ进 {e} 不在用力可及的位置"
        assert 8.0 <= e - x <= 14.0, f"带宽 {e - x:.1f} 越界"
        assert ad.to_dict()["mode"] == "percentile"
        return f"θ进 {e} / θ出 {x}，带宽 {e - x:.1f}"

    # 4. max_gap：用力段离得很远时，带宽不能被拉到天上
    def t_max_gap():
        ad = AdaptiveThresholds(min_samples=60, effort_min=20, max_gap=14.0)
        _cycle(ad, 0.0, 40.0, 95.0, sd=1.0)
        e, x = ad.compute()
        assert e - x <= 14.0 + 1e-6, f"带宽 {e - x:.1f} 超过 max_gap"
        assert e <= 60.0, f"θ进 被推到 {e}，人根本够不着"
        assert x >= 25.0, f"θ出 {x} 低于下限"
        return f"θ进 {e} / θ出 {x}，带宽被夹在 {e - x:.1f}"

    # 5. 时间窗：t 跳了 5 个窗口，旧样本必须被裁掉
    def t_window():
        ad = AdaptiveThresholds(min_samples=60, window_s=45.0)
        t = _feed(ad, 400, 62.0, 2.0)
        n_before = ad.n
        ad.add(t + 300.0, 62.0)
        assert ad.n < n_before / 5, f"窗口没裁：{n_before} → {ad.n}"
        return f"{n_before} → {ad.n} 个样本"

    # 6. 坏样本（sqi 不足）不入窗
    def t_bad_sample():
        ad = AdaptiveThresholds(min_samples=60)
        for i in range(50):
            ad.add(i * 0.25, 62.0, ok=False)
        assert ad.n == 0, f"坏样本进了窗口：{ad.n}"
        return "ok=False 全被丢掉"

    # 7. 接线：app._thresholds_live 在 ROLLING 时冻结、IDLE 时更新、只提示一次
    def t_wiring():
        from ..app import Session

        ad = AdaptiveThresholds(min_samples=60, effort_min=20)
        _cycle(ad, 0.0, 62.0, 72.0)

        toasts = []
        stub = types.SimpleNamespace(
            adapt=ad, adapt_enter=60.0, adapt_exit=50.0, _adapt_announced=False,
            base_enter=60.0, base_exit=50.0, fatigue=Fatigue(),
            fsm=types.SimpleNamespace(phase=FsmPhase.ROLLING),
            toast=lambda msg, kind="info": toasts.append(msg),
        )
        frozen = Session._thresholds_live(stub)
        assert frozen[0] < 65.0, f"ROLLING 时改了阈值：{frozen}"

        stub.fsm.phase = FsmPhase.IDLE
        first = Session._thresholds_live(stub)
        second = Session._thresholds_live(stub)
        assert first[0] > 65.0, f"IDLE 时没接管自适应值：{first}"
        assert first == second
        assert len(toasts) == 1, f"提示了 {len(toasts)} 次"
        return f"冻结 {frozen[0]:.0f} → 接管 {first[0]:.0f}/{first[1]:.0f}，提示 1 次"

    # 8. 关闭开关时必须与旧行为完全一致
    def t_off():
        from ..app import Session
        assert Session._make_adaptive({"thresholds": {}}) is None
        assert Session._make_adaptive(
            {"thresholds": {"adaptive": False}}) is None
        ad = Session._make_adaptive({"thresholds": {"adaptive": True}})
        assert isinstance(ad, AdaptiveThresholds)
        return "adaptive=false → None"

    check("样本不足返回 None", t_not_enough)
    check("软模式（未检定过）", t_soft)
    check("百分位模式", t_percentile)
    check("带宽上限 max_gap", t_max_gap)
    check("时间窗裁剪", t_window)
    check("坏样本不入窗", t_bad_sample)
    check("接线：冻结/接管/只提示一次", t_wiring)
    check("开关关闭时行为不变", t_off)

    print("\n自适应阈值自检")
    print("=" * 62)
    bad = 0
    for name, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name:<26}{detail}")
        bad += 0 if ok else 1
    print("=" * 62)
    print(f"  结论：{'全部通过' if bad == 0 else f'{bad} 项失败'}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
