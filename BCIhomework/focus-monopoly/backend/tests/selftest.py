"""自检：不开浏览器、不等人敲键盘，把整条链路跑一遍。

    python -m backend.tests.selftest

覆盖九组：棋盘完整性、计分单调性、超时封顶、信号失效、经济规则、
开局与记录、回合引擎、整局可结束、两个小游戏。
"""

from __future__ import annotations

import math
import random
import sys

from .. import minigames, settings
from ..bci.fsm import Phase, RollFSM
from ..bci.scoring import WEIGHTS, compute
from ..game import economy
from ..game.board import (
    BOARD, FATE_IDS, GAS_IDS, GO_SALARY, HOTEL_IDS, JAIL_POS, LEN,
    PROPERTY_IDS, START_CASH,
)
from ..game.engine import GameEngine, Player

_TOTAL = 0
_FAIL = []


def check(cond, name, detail=""):
    global _TOTAL
    _TOTAL += 1
    if cond:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}  {detail}")
        _FAIL.append(name)


def section(title):
    print(f"\n{title}")


def near(a, b, tol=1e-6) -> bool:
    return abs(a - b) <= tol


# --------------------------------------------------------------------- 1 棋盘
def test_board():
    section("[1] 棋盘完整性")
    check(len(BOARD) == 28, "共 28 格（10×6 外圈）", f"实际 {len(BOARD)}")
    check(len(PROPERTY_IDS) == 15, "15 块景点", f"实际 {len(PROPERTY_IDS)}")
    check(len(GAS_IDS) == 2, "2 座加油站", f"实际 {len(GAS_IDS)}")
    check(len(HOTEL_IDS) == 2, "2 座酒店", f"实际 {len(HOTEL_IDS)}")
    check(len(FATE_IDS) == 3, "3 个命运格", f"实际 {len(FATE_IDS)}")
    mini = [s.idx for s in BOARD if s.kind == "minigame"]
    check(mini == [13, 24], "两个小游戏格在 13 / 24", str(mini))
    check([BOARD[i].game for i in mini] == ["race", "tug"],
          "13 号赛车、24 号拔河", str([BOARD[i].game for i in mini]))

    corners = {0: "go", 9: "jail", 14: "free", 23: "gotojail"}
    check(all(BOARD[i].kind == k for i, k in corners.items()),
          "四角分别为 起点/监狱/免费停车/入狱",
          str({i: BOARD[i].kind for i in corners}))

    prices = [s.price for s in BOARD if s.kind == "property"]
    check(all(b > a for a, b in zip(prices, prices[1:])),
          "景点价格沿路径单调递增", str(prices))
    check(prices[0] == 60 and prices[-1] == 400, "首尾价格为 60 / 400", str(prices[:1] + prices[-1:]))

    bad_rent = [s.name for s in BOARD if s.kind == "property"
                and s.rents != [round(s.price * .10), round(s.price * .25), round(s.price * .60)]]
    check(not bad_rent, "观光费 = 地价 × 10%/25%/60%", str(bad_rent))

    bad_up = [s.name for s in BOARD if s.kind == "property"
              and s.upgrade_cost != (round(s.price * .6), round(s.price * .9))]
    check(not bad_up, "升级费 = 地价 × 0.6 / 0.9", str(bad_up))

    dup = {s.name for s in BOARD
           if sum(1 for x in BOARD if x.name == s.name) > 1
           and s.kind not in ("fate", "minigame", "gas", "hotel")}
    check(not dup, "景点无重名", str(dup))

    check(all(len(s.rents) == 3 for s in BOARD if s.kind == "property"),
          "每块景点都是三档观光费")


# --------------------------------------------------------------------- 2 计分
def _run_roll(cfg, hold_s, ceil_max=88.0, ceil_sag=8.0, sag_time=30.0,
              noise=2.2, seed=7, poor_contact=None):
    c = dict(cfg)
    c["simulator"] = dict(c["simulator"], ceil_max=ceil_max, ceil_sag=ceil_sag,
                          sag_time=sag_time, noise_sd=noise)
    fsm = RollFSM(c, 60.0, 50.0)
    rng = random.Random(seed)
    a, hs, dt, t, holding = 35.0, 0.0, 0.05, 0.0, True

    while t < hold_s + 5:
        if t >= hold_s:
            holding = False
        if holding:
            hs += dt
            ceil = ceil_max - ceil_sag * min(1.0, hs / sag_time)
            a += (ceil - a) * (1 - math.exp(-dt / 0.45))
        else:
            a += (35.0 - a) * (1 - math.exp(-dt / 0.11))
        t += dt
        sqi = 25.0 if (poor_contact and poor_contact[0] <= t <= poor_contact[1]) else 96.0
        s = max(0.0, min(100.0, a + rng.gauss(0.0, noise)))
        for ev in fsm.update(t, s, sqi):
            if ev["type"] in ("roll_result", "roll_void"):
                return ev
    return None


def test_scoring(cfg):
    section("[2] 计分与骰点")
    check(near(sum(WEIGHTS.values()), 1.0, 1e-9), "四分量权重和为 1", str(WEIGHTS))

    short = _run_roll(cfg, 5.0)
    long_ = _run_roll(cfg, 12.0)
    check(short and short.get("ok"), "5 秒保持能形成有效检定")
    check(long_ and long_.get("ok"), "12 秒保持能形成有效检定")
    if short and long_ and short.get("ok") and long_.get("ok"):
        check(long_["dice"] >= short["dice"], "保持越久骰点不降低",
              f"5s→{short['dice']}, 12s→{long_['dice']}")
        check(long_["d"] > short["d"], "D 分量随保持时长上升",
              f"{short['d']} → {long_['d']}")
        check(1 <= short["dice"] <= 6, "骰点在 1-6 之间")

    tiny = _run_roll(cfg, 2.0)
    check(tiny and tiny.get("reason") == "too_short", "不足 3 秒判为 too_short",
          str(tiny and tiny.get("reason")))


def test_overload(cfg):
    section("[3] 超时封顶")
    r = _run_roll(cfg, 20.0)
    check(r is not None, "超长保持仍能落骰")
    if r and r.get("ok"):
        check(r["overload"], "标记为超时")
        check(r["dice"] <= 5, "超时骰点封顶为 5（不出 6）", f"dice={r['dice']}")
        check(abs(r["duration"] - 12.0) < 0.2, "时长被截到 T_max=12s", f"{r['duration']}")


def test_void(cfg):
    section("[4] 信号失效")
    r = _run_roll(cfg, 12.0, poor_contact=(3.0, 9.5))
    check(r is not None and r["type"] == "roll_void", "整段接触不良 → 检定作废",
          str(r and r["type"]))
    if r and r["type"] == "roll_void":
        check(r["valid_ratio"] < 0.6, "有效率低于 60%", f"{r['valid_ratio']}")


# --------------------------------------------------------------------- 5 经济
def test_economy():
    section("[5] 经济规则")
    p = Player(0, "测试", cash=2000)
    shichahai = BOARD[1]      # 60
    gugong = BOARD[27]        # 400

    check(economy.rent_of(shichahai, 1) == 6, "一级观光费 = 地价 10%")
    check(economy.rent_of(shichahai, 2) == 15, "二级观光费 = 地价 25%")
    check(economy.rent_of(shichahai, 3) == 36, "三级观光费 = 地价 60%")
    check(economy.rent_of(shichahai, 9) == 36, "等级越界时钳到三级")

    check(economy.upgrade_fee(shichahai, 1) == 36, "升二级费用 = 地价 0.6")
    check(economy.upgrade_fee(shichahai, 2) == 54, "升三级费用 = 地价 0.9")
    check(economy.upgrade_fee(shichahai, 3) == 0, "满级后升级费为 0")

    p.props[1] = {"level": 1, "invested": 0}
    ok, why = economy.can_upgrade(p, 1)
    check(ok, f"一级且现金充足可升级（{why or '满足条件'}）")
    p.props[1]["level"] = 3
    ok, _ = economy.can_upgrade(p, 1)
    check(not ok, "三级封顶后不可再升级")
    p.props[1]["level"] = 1

    p.cash = 10
    ok, _ = economy.can_upgrade(p, 1)
    check(not ok, "现金不足时不可升级")
    p.cash = 2000

    check(economy.sell_value(shichahai) == 48, "变卖所得 = 地价 80%")
    check(economy.sell_value(gugong) == 320, "变卖所得随价格缩放")

    # 总资产 = 现金 + 地价 + 已付升级费；升级费计入资产，观光费不计
    p.props = {1: {"level": 2, "invested": 36}}
    p.cash = 1000
    check(economy.total_asset(p) == 1000 + 60 + 36, "总资产 = 现金 + 地价 + 升级投入",
          str(economy.total_asset(p)))

    # 转盘
    g0 = economy.wheel_spin("gas", 0)
    g4 = economy.wheel_spin("gas", 4)
    g5 = economy.wheel_spin("gas", 5)
    check(g0["amount"] == 50 and g4["amount"] == 150, "加油站 ×1 / ×3 对应 50 / 150")
    check(g5["free"] and g5["amount"] == 0, "第 6 扇区免单")
    h4 = economy.wheel_spin("hotel", 4)
    h5 = economy.wheel_spin("hotel", 5)
    check(h4["amount"] == 180 and h4["pause"] == 3, "酒店 3 天 = 180 且暂停 3 回合")
    check(h5["free"] and h5["pause"] == 0, "今日客满不收费不暂停")

    gas_mean = sum(economy.wheel_spin("gas", s)["amount"] for s in range(6)) / 6
    check(abs(gas_mean - 75) < 1e-6, "加油站期望支出 ¥75", f"{gas_mean}")
    hotel_mean = sum(economy.wheel_spin("hotel", s)["amount"] for s in range(6)) / 6
    check(abs(hotel_mean - 90) < 1e-6, "酒店期望支出 ¥90", f"{hotel_mean}")


# --------------------------------------------------------------------- 6 引擎
def test_setup():
    section("[6] 开局与记录")
    eng = GameEngine({"max_rounds": 10}, seed=3, n_ai=2)
    check(eng.phase == "SETUP", "新建的引擎停在 SETUP，等玩家选回合数", eng.phase)
    check(eng.log == [], "开局前不写日志（弹窗还没确认）", str(len(eng.log)))

    eng.apply_roll(6)
    check(eng.phase == "SETUP" and eng.players[0].pos == 0,
          "SETUP 阶段掷骰无效（防止绕过开局弹窗）")
    check(not eng.is_ai_turn(), "SETUP 阶段 AI 不动")

    ok = eng.start_game(12)
    check(ok and eng.phase == "AWAIT_ROLL", "start_game 后进入掷骰阶段", eng.phase)
    check(eng.max_rounds == 12, "回合数按开局弹窗的输入生效", str(eng.max_rounds))
    check(len(eng.log) == 2 and eng.log[0]["pid"] == -1,
          "开局第一条与具体玩家无关（pid=-1）", str(eng.log))
    check("新回合开始" in eng.log[-1]["text"] and eng.log[-1]["pid"] == 0,
          "开局最后一条是「你的新回合开始，请开始掷骰」", eng.log[-1]["text"])
    check(not eng.start_game(11), "重复调用 start_game 会被忽略")

    # 「该你了」只对人类说：AI 的回合由它自己的"掷出/到达"开场，多一行反而吵
    quiet = GameEngine({"max_rounds": 10}, seed=9, n_ai=2)
    quiet.start_game(10)
    before = quiet.log_seq
    quiet.turn_idx = 1
    quiet._announce_turn()
    check(quiet.log_seq == before, "轮到 AI 时不发「新回合开始」播报",
          str(quiet.log_seq - before))
    quiet.turn_idx = 0
    quiet._announce_turn()
    check(quiet.log[-1]["text"].endswith("请开始掷骰") and quiet.log[-1]["kind"] == "ok",
          "轮到人类时发播报，kind=ok（事件栏按 ok/玩家色高亮）", str(quiet.log[-1]))

    # 回合数是手输的，越界要钳住，不能让 UI 的校验成为唯一防线
    lo = GameEngine({"max_rounds": 10}, seed=6, n_ai=1)
    lo.start_game(5)
    check(lo.max_rounds == 10, "小于 10 的输入钳到 10", str(lo.max_rounds))
    hi = GameEngine({"max_rounds": 10}, seed=7, n_ai=1)
    hi.start_game(300)
    check(hi.max_rounds == 99, "大于 99 的输入钳到 99", str(hi.max_rounds))

    # 落点事件必须写明「谁 到达 哪」：事件栏一次只显示一行，看不到上一句
    who = GameEngine({"max_rounds": 10}, seed=8, n_ai=2)
    who.start_game(10)
    who.turn_idx = 1
    ai = who.players[1]
    ai.pos = 0
    who._move_to(ai, 1)
    line = who.log[-1]["text"]
    check(ai.name in line and BOARD[1].name in line,
          "AI 的落点事件写明是谁到了哪块地", line)
    check(who.log[-1]["pid"] == ai.pid, "落点事件的行列者是该 AI", str(who.log[-1]))

    eng2 = GameEngine({"max_rounds": 10}, seed=4, n_ai=2)
    eng2.start_game()
    eng2.apply_roll(3)
    pids = [e["pid"] for e in eng2.log]
    kinds = {e["kind"] for e in eng2.log}
    check(all("pid" in e and "r" in e for e in eng2.log),
          "每条日志都带行动者与回合号")
    check(pids.count(0) >= 2 and pids[0] == -1,
          "玩家事件记在 0 号名下，开局那条不在任何人名下", str(pids))
    check("roll" in kinds, "掷骰日志的 kind 是 roll", str(kinds))

    # 跳过回合的日志应该记在被跳过的人名下，而不是当前行动者
    eng3 = GameEngine({"max_rounds": 10}, seed=5, n_ai=2)
    eng3.start_game()
    eng3.players[0].skip_turns = 1
    eng3.turn_idx = 2
    eng3.phase = "END_TURN"
    eng3.end_turn()
    last = eng3.log[-1]
    check(last["pid"] == 0, "「跳过本回合」记在被跳过的人名下", str(last))

    # AI 打完自己的回合交还给人类时，玩家得在事件栏里看到「该你了」
    adv = GameEngine({"max_rounds": 10}, seed=12, n_ai=1)
    adv.start_game(10)
    adv.turn_idx = len(adv.players) - 1
    adv.phase = "END_TURN"
    adv.end_turn()
    check(adv.turn_idx == 0 and "新回合开始" in adv.log[-1]["text"],
          "AI 结束回合后，事件栏收到「你的新回合开始」", adv.log[-1]["text"])

    # log_seq 是服务端给 AI 配速用的：log 会被裁到 160 条，
    # 用 len(log) 的差值算"这一步新增几条"会在裁剪时变成负数
    seq = GameEngine({"max_rounds": 10}, seed=10, n_ai=2)
    seq.start_game(10)
    n0 = seq.log_seq
    for i in range(200):
        seq.log_line(f"填充 {i}")
    check(seq.log_seq == n0 + 200 and len(seq.log) <= 160,
          "log_seq 统计累计条数，不受日志裁剪影响",
          f"seq={seq.log_seq} len={len(seq.log)}")


def test_engine():
    section("[7] 回合引擎")

    # 升级只能在自己的地块上触发
    eng = GameEngine({"max_rounds": 10}, seed=11, n_ai=1)
    p = eng.current
    p.props[1] = {"level": 1, "invested": 0}
    p.pos = 0
    eng._move_to(p, 1)
    check(eng.phase == "AWAIT_UPGRADE", "停在自己的景点 → 弹升级", eng.phase)
    check(eng.pending and eng.pending["cost"] == 36, "升级弹窗带费用")
    eng.upgrade()
    check(p.props[1]["level"] == 2 and p.props[1]["invested"] == 36,
          "升级后等级与投入都记账", str(p.props[1]))

    # 他人的地块收观光费
    eng2 = GameEngine({"max_rounds": 10}, seed=12, n_ai=1)
    a, b = eng2.players[0], eng2.players[1]
    a.props[27] = {"level": 3, "invested": 600}
    b.pos = 25
    eng2.turn_idx = 1
    eng2.phase = "AWAIT_ROLL"
    cash_a = a.cash
    eng2._move_to(b, 27)
    check(a.cash - cash_a == 240, "三级故宫观光费 240 付给所有者", str(a.cash - cash_a))

    # 现金不足 → 变卖阶段 → 卖掉后结清
    eng3 = GameEngine({"max_rounds": 10}, seed=13, n_ai=1)
    q = eng3.players[0]
    q.cash = 10
    q.props[27] = {"level": 1, "invested": 0}
    owner = eng3.players[1]
    ok = eng3._pay(q, 100, owner, "观光费")
    check(not ok and eng3.phase == "AWAIT_SELL", "现金不足进入变卖阶段", eng3.phase)
    before = owner.cash
    eng3.sell(27)
    check(27 not in q.props, "变卖后地块回到无主")
    check(owner.cash - before == 100, "变卖所得用于结清账单")
    check(eng3.phase == "END_TURN", "结清后回到 END_TURN", eng3.phase)

    # 破产：无资产可变卖时出局，地产收归银行
    eng4 = GameEngine({"max_rounds": 10}, seed=14, n_ai=1)
    r = eng4.players[0]
    r.cash = 0
    r.props[1] = {"level": 1, "invested": 0}
    ok = eng4._pay(r, 500, None, "巨额费用")
    check(not ok and eng4.phase == "AWAIT_SELL", "进入变卖阶段")
    eng4.sell(1)
    check(not r.alive, "卖光仍不够 → 破产出局")
    check(len(r.props) == 0, "破产后地产收归银行")

    # 酒店暂停回合：被暂停的玩家在自己那一轮被跳过
    eng5 = GameEngine({"max_rounds": 10}, seed=15, n_ai=2)
    v = eng5.players[0]
    v.skip_turns = 2
    eng5.turn_idx = 2
    eng5.phase = "END_TURN"
    eng5.end_turn()          # 本应轮到 0 号，但他被暂停，直接跳到 1 号
    check(eng5.turn_idx == 1, "被暂停的玩家被跳过", str(eng5.turn_idx))
    check(v.skip_turns == 1, "暂停回合数递减", str(v.skip_turns))

    # 暂停期满后回到正常轮转
    eng5.phase = "END_TURN"
    eng5.end_turn()          # 1 → 2
    eng5.phase = "END_TURN"
    eng5.end_turn()          # 2 → 0（还有 1 回合暂停，再跳）
    check(v.skip_turns == 0, "暂停期满后不再跳过", str(v.skip_turns))


def test_full_game():
    section("[8] 整局（10 回合总资产制）")
    eng = GameEngine({"max_rounds": 10}, seed=2026, n_ai=3, difficulty="normal")
    eng.start_game(10)

    guard = 0
    while eng.winner is None and guard < 20000:
        guard += 1
        act = eng.ai_act()
        if act == "idle":
            p = eng.current
            if eng.phase == "AWAIT_ROLL":
                eng.apply_roll(eng.rng.randint(1, 6))
            elif eng.phase == "AWAIT_BUY" and eng.pending:
                eng.buy() if eng.rng.random() < 0.7 else eng.decline()
            elif eng.phase == "AWAIT_UPGRADE":
                eng.upgrade() if eng.rng.random() < 0.6 else eng.skip_upgrade()
            elif eng.phase == "AWAIT_MINIGAME":
                eng.finish_minigame(eng.rng.random() < 0.5, 300)
            elif eng.phase == "AWAIT_SELL":
                eng.end_sell()
            elif eng.phase == "END_TURN":
                eng.end_turn()
            else:
                break

    check(eng.winner is not None, "对局能结束", f"guard={guard}")
    check(eng.round <= eng.max_rounds, "回合数不超过 10", f"round={eng.round}")
    check(all(p.cash >= 0 for p in eng.players), "没有出现负现金",
          str([p.cash for p in eng.players]))

    props = {}
    for p in eng.players:
        for i in p.props:
            props[i] = props.get(i, 0) + 1
    check(all(v == 1 for v in props.values()), "同一格不会被两人同时持有",
          str({k: v for k, v in props.items() if v > 1}))
    check(set(props).issubset(set(PROPERTY_IDS) | set(GAS_IDS) | set(HOTEL_IDS)),
          "只有可购买格会被持有")

    # 排名按总资产降序
    rank = eng.ranking
    if len(rank) >= 2:
        ok = all(rank[i]["totalAsset"] >= rank[i + 1]["totalAsset"]
                 for i in range(len(rank) - 1))
        check(ok, "结算排名按总资产降序", str([r["totalAsset"] for r in rank]))
        check(rank[0]["pid"] == eng.winner, "排名第一即胜者")
    check(eng.players[0].pos < LEN, "棋子位置在盘内")


# --------------------------------------------------------------------- 8 小游戏
def _run_race(seed, act, launch=True):
    cfg = {"win_s": 20.0, "reward": 300}
    if not launch:
        cfg["launch"] = False
    g = minigames.make("race", cfg, seed=seed)
    g.start("keys")
    dt, steps = 1 / 20, 0
    while not g.finished and steps < 20 * 45:
        steps += 1
        if act and g.phase in ("prompt", "imagery",
                               "launch_prompt", "launch_imagery"):
            g.command({"type": "lane", "dir": g.prompt_dir})
        g.tick(dt, {"source": "keys", "a": 50.0, "hold": False})
    return g


def _run_tug(seed, hold):
    t = minigames.make("tug", {"reward": 300}, seed=seed)
    t.start("keys")
    dt, steps = 1 / 20, 0
    while not t.finished and steps < 40 * 20:
        steps += 1
        t.tick(dt, {"source": "keys", "hold": hold})
    return t


def test_minigames():
    section("[9] 小游戏")
    g = _run_race(1, True)
    check(g.finished and g.won, "赛车：起步成功 + 照提示操作 → 坚持 20 秒胜利", g.message)
    check(g.reward == 300, "赛车胜利奖金 300", str(g.reward))
    check(g.started and g.launch_tries >= 1, "起步成功后才开始比赛",
          f"started={g.started}, tries={g.launch_tries}")
    check(g.hits >= 2, "至少完成 2 次有效想象", f"hits={g.hits}")

    idle = _run_race(2, False)
    check(not idle.finished and not idle.started,
          "赛车：起步一直失败 → 不计时、不算输、可反复重试", idle.message)
    check(idle.launch_tries >= 2, "起步失败可重来", f"tries={idle.launch_tries}")
    check(idle.t == 0.0, "起步没成功就不走比赛计时", f"t={idle.t}")
    check(idle.reward == 0, "赛车失败无奖金")

    crash = _run_race(5, True, launch=False)
    crash_launched = _run_race(6, False, launch=False)
    check(crash_launched.finished and not crash_launched.won,
          "赛车（关起步闸门）：完全不动 → 撞车失败", crash_launched.message)
    check(crash_launched.reward == 0, "赛车撞车无奖金")

    t = _run_tug(3, True)
    check(t.finished and t.won, "拔河：持续按空格 → 推过阈值并保持 5 秒", t.message)
    check(t.reward == 300, "拔河胜利奖金 300")

    t2 = _run_tug(4, False)
    check(t2.finished and not t2.won, "拔河：完全不操作 → 失败", t2.message)
    check(t2.t < 10, "不操作时很快被拉过底线（不拖沓）", f"t={t2.t:.1f}")

    # 脑机路径：放松（a 低于 θ进）应该能赢，紧张（a 高于 θ进）应该输
    def eeg(a_val):
        m = minigames.make("tug", {}, seed=9)
        m.start("eeg")
        dt, n = 1 / 20, 0
        while not m.finished and n < 40 * 20:
            n += 1
            m.tick(dt, {"source": "eeg", "a": a_val, "a_ref": 60.0})
        return m

    check(eeg(35.0).won, "拔河（脑机）：放松 a=35 → 胜利")
    check(not eeg(72.0).won, "拔河（脑机）：紧张 a=72 → 失败")

    reg = minigames.REGISTRY
    check(set(reg) == {"race", "tug"}, "两个玩法都注册在案", str(list(reg)))
    for k in reg:
        m = minigames.make(k)
        check(m.to_dict().get("kind") == k, f"{k} 快照带 kind 字段")


# --------------------------------------------------------------------- main
def main() -> None:
    cfg = settings.load()
    print("=" * 60)
    print("专注力大富翁 · 自检")
    print("=" * 60)

    test_board()
    test_scoring(cfg)
    test_overload(cfg)
    test_void(cfg)
    test_economy()
    test_setup()
    test_engine()
    test_full_game()
    test_minigames()

    print("\n" + "=" * 60)
    if _FAIL:
        print(f"失败 {len(_FAIL)}/{_TOTAL}：")
        for f in _FAIL:
            print("  -", f)
        sys.exit(1)
    print(f"全部通过（{_TOTAL} 项）")


if __name__ == "__main__":
    main()
