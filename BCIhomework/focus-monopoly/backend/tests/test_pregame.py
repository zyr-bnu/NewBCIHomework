"""开局前基线的算法自检（不需要设备）。

用**已知抑制量**的合成样本走一遍完整状态机，验证：
  - 阶段推进与时长
  - EI 锚点、差距、信噪比
  - 运动想象 ERD 的方向（左手 → C4 掉得多）与偏侧化符号
  - 判定阈值能给出 ok=True

    python -m backend.tests.test_pregame
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sys
import tempfile

from ..acquisition.base import AttentionSample
from ..bci import pregame as pregame_mod
from ..bci.pregame import Pregame, summarize

CFG = {"guide_s": 0.4, "rest_s": 3.0, "pause_s": 0.6, "mi_s": 3.0,
       "focus_s": 3.0, "warmup_s": 0.5}
DT = 0.05


def _run():
    rng = random.Random(7)
    pg = Pregame(CFG, raw=True)
    pg.start()
    seen: list[str] = []
    pause_dirty = 0                    # 休息段被写入分析数据的次数（应为 0）

    def sample(ei: float, mu_c3: float, mu_c4: float) -> AttentionSample:
        return AttentionSample(
            t=0.0, a=50.0, sqi=95.0, ei=ei + rng.gauss(0, 0.08),
            ch_bands={
                "C3": {"alpha": mu_c3 * rng.gauss(1.0, 0.05), "beta": 40 * rng.gauss(1.0, 0.05)},
                "C4": {"alpha": mu_c4 * rng.gauss(1.0, 0.05), "beta": 40 * rng.gauss(1.0, 0.05)},
            })

    for _ in range(20000):
        if pg.stage == "done":
            break
        if not seen or seen[-1] != pg.stage:
            seen.append(pg.stage)
        if pg.stage == "rest":
            s = sample(-3.0, 100, 100)
        elif pg.stage == "mi_left":
            s = sample(-3.0, 96, 80)          # 对侧 C4 抑制 20%，同侧 4%
        elif pg.stage == "mi_right":
            s = sample(-3.0, 80, 96)
        elif pg.stage == "focus":
            s = sample(-1.0, 100, 100)
        else:
            s = sample(-3.0, 100, 100)
        st = pg.stage
        n0 = len(pg._ei["rest"]) + len(pg._ei["focus"])
        pg.add(s)
        if st.startswith("pause") and len(pg._ei["rest"]) + len(pg._ei["focus"]) != n0:
            pause_dirty += 1
        pg.tick(DT)
    return pg, seen, pause_dirty


def main() -> int:
    # 报告落盘改到临时目录，测试不在真实 data/ 里留垃圾报告。
    tmp = tempfile.mkdtemp(prefix="pregame_test_")
    old_dir = pregame_mod.DATA_DIR
    pregame_mod.DATA_DIR = tmp
    try:
        return _checks()
    finally:
        pregame_mod.DATA_DIR = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def _checks() -> int:
    pg, seen, pause_dirty = _run()
    r = pg.result or {}
    fails = []

    def chk(name: str, cond: bool, got) -> None:
        print(f"{'✓' if cond else '✗'} {name}: {got}")
        if not cond:
            fails.append(name)

    chk("阶段序列（含 3 段休息）", seen == pg.seq, " → ".join(seen))
    chk("休息段不采数据", pause_dirty == 0, f"写入 {pause_dirty} 次")
    chk("总时长 = 各段之和", abs(pg.total_s - sum(pg.dur.values())) < 1e-9,
        f"{pg.total_s:.1f}s / {len(pg.seq)} 步")
    chk("阶段走完", bool(r), r.get("verdict"))
    chk("EI 锚点方向", r.get("ei_rest", 0) < r.get("ei_focus", 0),
        (r.get("ei_rest"), r.get("ei_focus")))
    chk("信噪比 > 5", r.get("ratio", 0) > 5, r.get("ratio"))

    mi = r.get("mi") or {}
    left, right = mi.get("left") or {}, mi.get("right") or {}
    chk("左手 C4 抑制≈20%", abs(left.get("C4_alpha", 0) - 20) < 3, left.get("C4_alpha"))
    chk("右手 C3 抑制≈20%", abs(right.get("C3_alpha", 0) - 20) < 3, right.get("C3_alpha"))
    chk("左手 LI > 0", left.get("LI_alpha", 0) > 0.2, left.get("LI_alpha"))
    chk("右手 LI < 0", right.get("LI_alpha", 0) < -0.2, right.get("LI_alpha"))
    chk("两手都判有反应", bool(left.get("reacted")) and bool(right.get("reacted")),
        (left.get("reacted"), right.get("reacted")))
    dec = r.get("mi_decoder") or {}
    chk("MI 解码校准就绪", bool(dec.get("ready")), dec.get("reason") or "ready")
    chk("MI 校准方向：左手偏侧 > 0 > 右手偏侧",
        dec.get("left_rel", 0) > 0 > dec.get("right_rel", 0),
        (dec.get("left_rel"), dec.get("right_rel")))
    chk("总体可用", bool(r.get("ok")), r.get("ok"))

    # 通过的基线要落盘，顶层 ok=true、带锚点。
    rep = r.get("report") or ""
    fp = os.path.join(pregame_mod.DATA_DIR, rep)
    saved = {}
    if rep and os.path.exists(fp):
        with open(fp, encoding="utf-8") as f:
            saved = json.load(f)
    chk("通过基线已落盘", bool(saved), rep or "(无 report 字段)")
    chk("通过报告顶层 ok=true", saved.get("ok") is True, saved.get("ok"))
    chk("通过报告带锚点", bool((saved.get("result") or {}).get("anchors")),
        (saved.get("result") or {}).get("anchors"))

    # 反向基线（专注段 EI 反而低于静息段）：必须判失败且不给可用锚点，
    # 否则用 abs(gap) 造出锚点套上去就是「越专注分越低」。
    rev = summarize([-0.5] * 20, [-0.7] * 20, 0, 0, {}, raw=True)
    chk("EI 反向 → ok=False", rev.get("ok") is False, rev.get("ok"))
    chk("EI 反向 → gap<0", rev.get("gap", 0) < 0, rev.get("gap"))
    chk("EI 反向 → 不给锚点", rev.get("anchors") is None, rev.get("anchors"))
    chk("EI 反向 → 结论点明方向", "方向相反" in str(rev.get("verdict")),
        rev.get("verdict"))

    # 失败的基线同样要有文件记录：报告存在、顶层 ok=false、anchors=null，
    # 但不会产生可用锚点（是否写回 local.json 由 app._apply_pregame 再拦一道）。
    bad = Pregame(CFG, raw=True)
    bad._ei = {"rest": [-0.5] * 20, "focus": [-0.7] * 20}
    bad._finalize()
    br = bad.result or {}
    brev = br.get("report") or ""
    bfp = os.path.join(pregame_mod.DATA_DIR, brev)
    bsaved = {}
    if brev and os.path.exists(bfp):
        with open(bfp, encoding="utf-8") as f:
            bsaved = json.load(f)
    chk("失败基线已落盘", bool(bsaved), brev or "(无 report 字段)")
    chk("失败报告顶层 ok=false", bsaved.get("ok") is False, bsaved.get("ok"))
    chk("失败报告 verdict 写明原因", "方向相反" in str(bsaved.get("verdict")),
        bsaved.get("verdict"))
    chk("失败报告 anchors=null",
        (bsaved.get("result") or {}).get("anchors") is None,
        (bsaved.get("result") or {}).get("anchors"))
    chk("失败基线 result.ok=False", br.get("ok") is False, br.get("ok"))

    print(f"\n{'全部通过' if not fails else '失败：' + '、'.join(fails)}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
