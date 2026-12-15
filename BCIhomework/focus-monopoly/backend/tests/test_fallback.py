"""基线验收 + 固定标准回退 + 小游戏键盘切换的自检（不需要设备）。

覆盖：
  - 基线「两者都偏弱」时 `ok=False`，不能再被当成合格锚点写入
  - EI 强但 MI 弱时：基线可用，但 MI 校准必须标记为不可用（不写反向噪声）  - 固定标准模式：不依赖基线也能开局，阈值取 fixed_standard，不写 local.json
  - 小游戏中可切换 EEG / 键盘操作；真机（raw）下空格也能通过 key_holding 传给拔河

    python -m backend.tests.test_fallback
"""

from __future__ import annotations

from .. import minigames, settings
from ..app import Session
from ..bci.pregame import summarize


def _vals(x: float, n: int) -> list[float]:
    # 加 1% 交替扰动，让效应量 d 的分母非零（纯常数序列 pooled sd=0 会让 d=0）
    return [x * (1.0 + (0.01 if i % 2 else -0.01)) for i in range(n)]


def _bands(left_drop: float, right_drop: float, n: int = 20) -> dict:
    out = {}
    for stage, c3, c4 in (
        ("rest", 100.0, 100.0),
        ("mi_left", 100.0, 100.0 * (1.0 - left_drop)),
        ("mi_right", 100.0 * (1.0 - right_drop), 100.0),
    ):
        out[stage] = {
            "C3": {"alpha": _vals(c3, n), "beta": _vals(c3 * 0.8, n)},
            "C4": {"alpha": _vals(c4, n), "beta": _vals(c4 * 0.8, n)},
        }
    return out


def _session() -> Session:
    cfg = settings.load()
    cfg["device"]["mode"] = "simulator"
    cfg["storage"]["enabled"] = False
    cfg["thresholds"]["require_baseline"] = False
    return Session(cfg)


def run() -> list[str]:
    out: list[str] = []

    # 1. EI 与 MI 都偏弱：ok=False（即使伪迹合格）
    r1 = summarize([-1.0] * 20, [-0.98] * 20, 0, 0,
                   _bands(0.0, 0.0), raw=True)
    assert r1["quality_ok"] and not r1["ok"], r1
    assert r1["verdict"].startswith("两者都偏弱"), r1["verdict"]
    out.append(f"EI 与 MI 都偏弱（gap={r1['gap']}, ratio={r1['ratio']}）→ ok=False")

    # 2. EI 可分但 MI 弱：基线可用，MI 校准不 ready
    r2 = summarize([-1.0] * 20, [-0.2] * 20, 0, 0,
                   _bands(0.0, 0.0), raw=True)
    assert r2["ok"], r2
    assert not r2["mi_decoder"].get("ready"), r2["mi_decoder"]
    assert r2["mi_decoder"].get("reason") == "weak_mi_response", r2["mi_decoder"]
    out.append("EI 可用但 MI 无反应 → 基线 ok，MI 校准 ready=False")

    # 3. EI 与 MI 都可用：校准 ready
    r3 = summarize([-1.0] * 20, [-0.2] * 20, 0, 0,
                   _bands(0.2, 0.2), raw=True)
    assert r3["ok"] and r3["mi_decoder"].get("ready"), (r3["ok"], r3["mi_decoder"])
    out.append("EI 与 MI 都合格 → 基线 ok 且 MI 校准 ready=True")

    s = _session()
    try:
        # 4. 固定标准模式
        s._apply_fixed_standard()
        st = s._baseline_state()
        assert s._fixed_play and st["mode"] == "fixed" and st["ready"], st
        assert s.base_enter == 62.4 and s.base_exit == 56.8, (s.base_enter, s.base_exit)
        assert s._th_source == "fixed_standard", s._th_source
        assert not s.mi_decoder.calibrated
        out.append("固定标准：mode=fixed、θ 62.4/56.8、MI 解码未校准")

        # 5. 小游戏输入切换 + 键盘按住状态
        s._handle({"op": "mg_source", "source": "keys"})
        assert s.mg_source == "keys", s.mg_source
        m = minigames.make("race", {}, seed=3)
        m.start("eeg")
        s.minigame = m
        s._handle({"op": "mg_source", "source": "keys"})
        assert m.source == "keys", m.source
        s._handle({"op": "mg_source", "source": "eeg"})
        assert s.mg_source == "eeg" and m.source == "eeg"
        s._handle({"op": "hold", "holding": True})
        assert s.key_holding is True
        s._handle({"op": "hold", "holding": False})
        assert s.key_holding is False
        s.minigame = None
        out.append("小游戏可切 EEG / 键盘，key_holding 随空格状态更新")

        # 6. 基线失败不收锚点、清除旧 MI 校准；成功才写
        import backend.app as appmod
        orig = appmod.settings.update_local
        appmod.settings.update_local = lambda updates, path=None: "test-stub"
        try:
            s._fixed_play = True
            s.mi_decoder.set_calibration({"ready": True, "rest_li": 0.0,
                                          "left_rel": 0.1, "right_rel": -0.1,
                                          "mid_rel": 0.0, "half_sep": 0.1,
                                          "orientation": 1})
            s.pregame.result = {
                "mode": "raw", "ok": False, "quality_ok": True,
                "verdict": "两者都偏弱：先查接触，再重做",
                "anchors": {"rest": -1.0, "focus": -0.8},
                "mi_decoder": {"ready": True},
            }
            s._apply_pregame()
            assert s._baseline is None and not s._fixed_play
            assert not s.mi_decoder.calibrated, "失败基线后旧校准应清掉"
            out.append("基线 ok=False → 作废、清固定模式与旧 MI 校准")

            s.pregame.result = {
                "mode": "raw", "ok": True, "quality_ok": True, "verdict": "ok",
                "anchors": {"rest": -1.0, "focus": -0.2},
                "sd_rest": 0.2, "sd_focus": 0.2, "ratio": 4.0,
                "mi": {"left": {"LI_alpha": 0.2}, "right": {"LI_alpha": -0.2}},
                "mi_decoder": {"ready": True, "rest_li": 0.0, "left_rel": 0.1,
                               "right_rel": -0.1, "mid_rel": 0.0,
                               "half_sep": 0.1, "orientation": 1},
            }
            s._apply_pregame()
            assert s._baseline is not None and s.mi_decoder.calibrated
            assert s._th_source == "baseline"
            out.append("基线 ok=True → 写入锚点、阈值与 MI 校准")
        finally:
            appmod.settings.update_local = orig
    finally:
        s.stop()

    return out


def main() -> None:
    try:
        lines = run()
    except AssertionError as e:
        print(f"FAIL: {e}")
        raise SystemExit(1)
    print("test_fallback: 全部通过")
    for ln in lines:
        print("  -", ln)


if __name__ == "__main__":
    main()
