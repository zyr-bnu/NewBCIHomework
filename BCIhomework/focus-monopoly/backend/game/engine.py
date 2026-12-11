"""回合引擎：棋盘状态的唯一权威。

放在服务端而非前端，原因很直接：骰点由脑机判定决定，如果判定在前端做，
打开浏览器控制台改个变量就能一直掷 6。同理，小游戏的胜负与奖金也在
服务端结算。

**阶段（phase）**
    SETUP           还没开局：等玩家在介绍弹窗里选完回合数
    AWAIT_ROLL      等当前玩家掷骰（人类走 FSM，AI 直接随机）
    AWAIT_BUY       落在无主地块，等「买入 / 放弃」
    AWAIT_UPGRADE   落在自己的地块且未满级，等「升级 / 不升级」
    AWAIT_MINIGAME  落在小游戏格，等「接受 / 放弃」
    MINIGAME        小游戏进行中（由 Session 驱动，引擎只等结果）
    AWAIT_SELL      现金不足，等玩家变卖地产
    END_TURN        本回合已结算
    GAME_OVER       第 10 回合已结束

**胜负**
第 10 回合结束后按总资产排名，而不是破产淘汰。这一条改变了整个游戏的
策略重心：破产淘汰是生存博弈，最优解是保守攒钱；总资产排名是投资博弈，
最优解是把钱投出去——因为现金不增值，地产会（通过观光费）增值。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from . import ai as ai_mod
from . import economy
from .board import BOARD, GO_SALARY, JAIL_POS, LEN, START_CASH, board_payload
from .cards import FATE

COLORS = ["#2F6FEB", "#E0653B", "#3E9E62", "#B05BC4"]

PHASE_SETUP = "SETUP"
PHASE_ROLL = "AWAIT_ROLL"
PHASE_BUY = "AWAIT_BUY"
PHASE_UPGRADE = "AWAIT_UPGRADE"
PHASE_MINIGAME = "AWAIT_MINIGAME"
PHASE_PLAYING = "MINIGAME"
PHASE_SELL = "AWAIT_SELL"
PHASE_END = "END_TURN"
PHASE_OVER = "GAME_OVER"


@dataclass
class Player:
    pid: int
    name: str
    is_ai: bool = False
    style: str = "balanced"
    cash: int = START_CASH
    pos: int = 0
    # idx -> {"level": 1..3, "invested": 已付升级费}
    props: dict = field(default_factory=dict)
    skip_turns: int = 0          # 被酒店/被抓走暂停的回合数
    alive: bool = True
    color: str = "#2F6FEB"

    def to_dict(self):
        return {
            "pid": self.pid, "name": self.name, "isAi": self.is_ai,
            "cash": self.cash, "pos": self.pos, "alive": self.alive,
            "skipTurns": self.skip_turns, "color": self.color,
            "propCount": len(self.props),
            "totalAsset": economy.total_asset(self),
            "netWorth": economy.total_asset(self),
            "props": {str(k): {"level": int(v.get("level", 1)),
                               "invested": int(v.get("invested", 0))}
                      for k, v in self.props.items()},
        }


class GameEngine:
    def __init__(self, cfg: dict | None = None, seed: int | None = None,
                 n_ai: int = 2, difficulty: str = "normal"):
        self.cfg = cfg or {}
        self.rng = random.Random(seed)
        self.players = [Player(0, "你", False, color=COLORS[0])]
        names = ["AI-阿尔法", "AI-贝塔", "AI-伽马"]
        styles = ["balanced", "aggressive", "conservative"]
        for i in range(max(0, min(3, n_ai))):
            self.players.append(Player(i + 1, names[i % 3], True, styles[i % 3],
                                       color=COLORS[(i + 1) % 4]))

        factor = {"easy": 0.85, "normal": 1.0, "hard": 1.2}.get(difficulty, 1.0)
        for p in self.players[1:]:
            p.cash = int(START_CASH * factor)

        self.max_rounds = int(self.cfg.get("max_rounds", 10))
        self.turn_idx = 0
        self.round = 1
        self.turn_no = 0
        self.phase = PHASE_SETUP       # 开局前先等玩家选回合数（见 start_game）
        self.dice = 0
        self.pending: dict | None = None
        self.payment: dict | None = None      # AWAIT_SELL 的待付账单
        self.active_minigame: str | None = None
        self.rest_pending: int = 0
        self.winner: int | None = None
        self.ranking: list[dict] = []
        self.last_roll: dict | None = None
        self.last_wheel: dict | None = None
        self.last_card: dict | None = None
        self.last_pay: dict | None = None
        self.log: list[dict] = []
        self._seq = 0
        self._fate = list(range(len(FATE)))
        self.rng.shuffle(self._fate)

    # ------------------------------------------------------------------ 开局
    def start_game(self, rounds: int | None = None) -> bool:
        """离开 SETUP，正式开始。

        回合数由玩家在开局弹窗里手动输入（10–99）：它同时决定"什么时候结算"
        和界面上的 ROUND x/y。放在 SETUP 之后的理由很实际——构造函数里
        不该有副作用，重开一局时才能干净地回到同样的等待状态。
        """
        if self.phase != PHASE_SETUP:
            return False
        if rounds:
            self.max_rounds = max(10, min(99, int(rounds)))
        self.phase = PHASE_ROLL
        self.log_line(f"对局开始，共 {self.max_rounds} 回合，每人 ¥{START_CASH} 起始资金，"
                      f"结束时总资产最多者获胜", pid=-1)
        self._announce_turn()
        return True

    def _announce_turn(self) -> None:
        """轮到玩家时报一句"该你了"。

        只对人类说：AI 的回合由它自己的"掷出 / 到达"开场，多加一行反而吵。
        事件栏一次只显示一条、每条停留一秒，这句话是玩家唯一能确认
        "可以动手了"的信号——不看按钮也该知道轮到自己。
        """
        p = self.current
        if p.is_ai:
            return
        self.log_line(f"{p.name}的新回合开始，请开始掷骰", "ok", pid=p.pid)

    # ------------------------------------------------------------------ 工具
    @property
    def current(self) -> Player:
        return self.players[self.turn_idx]

    def log_line(self, text: str, kind: str = "info", pid: int | None = None):
        """记一条日志。

        `pid` 是这条事件的行动者：前端用它给单行事件栏上色，让「谁在动」
        和棋盘上的棋子颜色对上。默认取当前轮到的玩家——绝大多数事件确实
        就发生在当前回合的玩家身上；少数例外（跳过某人的回合、破产结算、
        对局开始）显式传入，`-1` 表示与具体玩家无关。
        """
        self._seq += 1
        actor = self.turn_idx if pid is None else pid
        self.log.append({"seq": self._seq, "text": text, "kind": kind,
                         "pid": int(actor), "r": int(self.round)})
        if len(self.log) > 160:
            del self.log[:60]

    @property
    def log_seq(self) -> int:
        """至今产生过的事件总数（含已被裁掉的历史）。

        用 `len(log)` 判"这一步新增了几条"是不成立的——`log` 会被裁到 160 条，
        裁剪一次差值就错成负数。服务端拿这个数给 AI 的出招节奏配速。
        """
        return self._seq

    def owner_of(self, idx: int) -> Player | None:
        for p in self.players:
            if idx in p.props:
                return p
        return None

    def alive_players(self) -> list[Player]:
        return [p for p in self.players if p.alive]

    def player_by_pid(self, pid: int | None) -> Player | None:
        if pid is None:
            return None
        for p in self.players:
            if p.pid == pid:
                return p
        return None

    # ------------------------------------------------------------------ 掷骰
    def apply_roll(self, dice: int, detail: dict | None = None) -> list[dict]:
        if self.phase != PHASE_ROLL or self.winner is not None:
            return []

        p = self.current
        dice = max(1, min(6, int(dice)))
        self.dice = dice
        self.pending = None
        self.payment = None
        self.last_roll = dict(detail or {})
        self.last_roll["dice"] = dice
        self.log_line(f"{p.name} 掷出 {dice} 点", "roll")

        self._move_steps(p, dice)
        return []

    # ------------------------------------------------------------------ 移动
    def _move_steps(self, p: Player, steps: int):
        start = p.pos
        p.pos = (p.pos + steps) % LEN
        wrapped = p.pos < start
        if wrapped or (p.pos == 0 and steps > 0):
            p.cash += GO_SALARY
            self.log_line(f"{p.name} 经过起点，领取 ¥{GO_SALARY}", "money")
        self.log_line(f"{p.name} 移动 {steps} 格")
        self._land(p)

    def _move_to(self, p: Player, idx: int):
        p.pos = int(idx) % LEN
        self.log_line(f"{p.name} 被移到「{BOARD[p.pos].name}」")
        self._land(p)

    # ------------------------------------------------------------------ 落点
    def _land(self, p: Player):
        """结算落点。

        每条日志都以"{谁} 到达「哪」"开头：事件栏一次只显示一行，
        不写名字的话玩家只看到"「恭王府」无主，可买入"，却不知道是谁在买。
        """
        sq = BOARD[p.pos]
        self.phase = PHASE_END       # 默认无事；下面任何分支可以改写

        if sq.purchasable:
            owner = self.owner_of(sq.idx)
            if owner is None:
                if p.cash >= sq.price:
                    self.pending = {"type": "buy", "idx": sq.idx, "price": sq.price,
                                    "name": sq.name, "kind": sq.kind,
                                    "rent": sq.rents[0] if sq.rents else 0}
                    self.phase = PHASE_BUY
                    self.log_line(f"{p.name} 到达「{sq.name}」，无主，售价 ¥{sq.price}")
                else:
                    self.log_line(f"{p.name} 到达「{sq.name}」，售价 ¥{sq.price}，现金不足")
            elif owner.pid == p.pid:
                if sq.kind != "property":
                    self.log_line(f"{p.name} 到达自己的「{sq.name}」，自用不付费")
                    return
                lv = int(p.props[sq.idx].get("level", 1))
                if lv >= economy.MAX_LEVEL:
                    self.log_line(f"{p.name} 到达自己的「{sq.name}」，已到三级")
                    return
                fee = economy.upgrade_fee(sq, lv)
                if p.cash < fee:
                    self.log_line(f"{p.name} 到达自己的「{sq.name}」，"
                                  f"升级需 ¥{fee}，现金不足")
                    return
                self.pending = {
                    "type": "upgrade", "idx": sq.idx, "name": sq.name,
                    "level": lv, "cost": fee,
                    "rentNow": economy.rent_of(sq, lv),
                    "rentNext": economy.rent_of(sq, lv + 1),
                }
                self.phase = PHASE_UPGRADE
                self.log_line(f"{p.name} 到达自己的「{sq.name}」，"
                              f"可升级至 L{lv + 1}，费用 ¥{fee}")
            else:
                if sq.kind == "property":
                    lv = int(owner.props[sq.idx].get("level", 1))
                    rent = economy.rent_of(sq, lv)
                    self.log_line(f"{p.name} 到达「{sq.name}」，属 {owner.name}"
                                  f"（L{lv}），观光费 ¥{rent}")
                    self._pay(p, rent, owner, f"{sq.name} 观光费（L{lv}）")
                else:
                    res = economy.wheel_spin(sq.kind, self.rng.randrange(economy.SECTORS))
                    self._wheel(p, owner, sq, res)
            return

        if sq.kind == "fate":
            self._draw(p)
            return

        if sq.kind == "minigame":
            kind = sq.game or "race"
            title = "运动想象赛车" if kind == "race" else "专注力拔河"
            self.pending = {"type": "minigame", "idx": sq.idx, "game": kind,
                            "title": title, "reward": self._minigame_reward()}
            self.phase = PHASE_MINIGAME
            self.log_line(f"{p.name} 到达小游戏格：{title}"
                          f"（奖金 ¥{self._minigame_reward()}，失败无惩罚）")
            return

        if sq.kind == "gotojail":
            p.pos = JAIL_POS
            p.skip_turns += 2
            self.log_line(f"{p.name} 被送进监狱（格 {JAIL_POS}），暂停 2 回合", "danger")
            return

        if sq.kind == "free":
            self.log_line(f"{p.name} 停在免费停车，本回合无事发生")
            self.rest_pending = 40
            return

        if sq.kind == "jail":
            self.log_line(f"{p.name} 只是来探监，无事发生")
            return

        if sq.kind == "go":
            self.log_line(f"{p.name} 停在起点")
            return

    def _wheel(self, visitor: Player, owner: Player, sq, res: dict) -> None:
        self.last_wheel = {
            "id": self._seq + 1, "name": sq.name, "kind": res["kind"],
            "sector": res["sector"], "label": res["label"],
            "amount": res["amount"], "free": res["free"],
            "owner": owner.name, "visitor": visitor.name,
            "pid": visitor.pid,          # 前端据此判断要不要弹转盘
            "pause": res.get("pause", 0),
        }
        self.log_line(f"{visitor.name} 在「{sq.name}」转盘：{res['label']}", "card")
        if res["free"]:
            self.log_line(f"{visitor.name} 免单，无需支付")
            return
        if res.get("pause"):
            visitor.skip_turns += int(res["pause"])
            self.log_line(f"{visitor.name} 在酒店入住 {res['pause']} 天，"
                          f"暂停 {res['pause']} 回合", "warn")
        self._pay(visitor, res["amount"], owner, f"{sq.name} 转盘（{res['label']}）")

    # ------------------------------------------------------------------ 命运
    def _draw(self, p: Player) -> None:
        i = self._fate.pop(0)
        self._fate.append(i)
        card = FATE[i]
        eff = card["effect"]
        kind = eff["kind"]
        self.last_card = {
            "id": self._seq + 1, "cardId": card["id"], "text": card["text"],
            "kind": kind, "delta": eff.get("delta", 0),
            "turns": eff.get("turns", 0), "player": p.name,
            "pid": p.pid,                # 前端据此判断要不要弹命运卡
        }
        self.log_line(f"{p.name} 抽到命运：{card['text']}", "card")

        if kind == "cash":
            delta = int(eff.get("delta", 0))
            if delta >= 0:
                p.cash += delta
                self.log_line(f"收入 ¥{delta}", "money")
            else:
                self._pay(p, -delta, None, card["text"])
        elif kind == "jail":
            p.pos = JAIL_POS
            turns = int(eff.get("turns", 1))
            p.skip_turns += turns
            self.log_line(f"{p.name} 被送进监狱（格 {JAIL_POS}），暂停 {turns} 回合", "danger")
        elif kind == "pause":
            turns = int(eff.get("turns", 1))
            p.skip_turns += turns
            self.log_line(f"{p.name} 暂停 {turns} 回合（原地不动）", "warn")

    # ------------------------------------------------------------------ 金钱
    def _record_pay(self, payer: Player, to: Player | None, amount: int, reason: str):
        self.last_pay = {
            "id": self._seq + 1, "fromPid": payer.pid, "from": payer.name,
            "toPid": to.pid if to is not None else None,
            "to": to.name if to is not None else "银行",
            "amount": int(amount), "reason": reason,
        }

    def _pay(self, payer: Player, amount: int, to: Player | None, reason: str) -> bool:
        amount = int(amount)
        if amount <= 0:
            return True
        if payer.cash >= amount:
            payer.cash -= amount
            if to is not None and to.alive:
                to.cash += amount
            self._record_pay(payer, to, amount, reason)
            if to is not None:
                self.log_line(f"{payer.name} 支付 ¥{amount} 给 {to.name}（{reason}）", "money")
            else:
                self.log_line(f"{payer.name} 支付 ¥{amount}（{reason}）", "money")
            return True

        if payer.is_ai:
            self._auto_sell(payer, amount)
            if payer.cash >= amount:
                payer.cash -= amount
                if to is not None and to.alive:
                    to.cash += amount
                self._record_pay(payer, to, amount, reason)
                self.log_line(f"{payer.name} 变卖后支付 ¥{amount}（{reason}）", "money")
                return True
            self._bankrupt(payer, to)
            return True

        # 人类玩家：进入变卖阶段，由前端弹窗逐块卖出
        self.payment = {"need": amount, "amount": amount,
                        "toPid": to.pid if to is not None else None,
                        "reason": reason}
        self.phase = PHASE_SELL
        self.log_line(f"{payer.name} 现金不足（需 ¥{amount}，现有 ¥{payer.cash}），请变卖地产", "warn")
        return False

    def _auto_sell(self, p: Player, need: int) -> int:
        """AI 缺钱时的变卖：先卖便宜的、等级低的，尽量保住高收益地块。"""
        got = 0
        order = sorted(p.props.keys(),
                       key=lambda i: (int(p.props[i].get("level", 1)), BOARD[i].price))
        for idx in order:
            if p.cash >= need:
                break
            got += self._sell_one(p, idx)
        return got

    def _sell_one(self, p: Player, idx: int) -> int:
        sq = BOARD[idx]
        value = economy.sell_value(sq)
        p.cash += value
        p.props.pop(idx, None)
        self.log_line(f"{p.name} 变卖「{sq.name}」，得 ¥{value}（地价 {int(economy.SELL_RATE * 100)}%，"
                      f"升级费不返还）", "money")
        return value

    def _bankrupt(self, p: Player, creditor: Player | None) -> None:
        p.alive = False
        p.cash = 0
        for idx in list(p.props.keys()):
            p.props.pop(idx, None)
        self.log_line(f"{p.name} 破产出局，地产收归银行变为无主", "danger", pid=p.pid)
        self.payment = None
        self.pending = None
        self.phase = PHASE_END
        self.check_over()

    # ------------------------------------------------------------------ 玩家动作
    def buy(self) -> bool:
        if self.phase != PHASE_BUY or not self.pending:
            return False
        idx = int(self.pending["idx"])
        sq = BOARD[idx]
        p = self.current
        if p.cash < sq.price:
            return False
        p.cash -= sq.price
        p.props[idx] = {"level": 1, "invested": 0}
        self.log_line(f"{p.name} 买入「{sq.name}」，支付 ¥{sq.price}", "money")
        self.pending = None
        self.phase = PHASE_END
        return True

    def decline(self) -> None:
        if self.phase != PHASE_BUY or not self.pending:
            return
        idx = int(self.pending["idx"])
        self.log_line(f"{self.current.name} 放弃购买「{BOARD[idx].name}」")
        self.pending = None
        self.phase = PHASE_END

    def upgrade(self) -> bool:
        if self.phase != PHASE_UPGRADE or not self.pending:
            return False
        idx = int(self.pending["idx"])
        p = self.current
        ok, why = economy.can_upgrade(p, idx)
        if not ok:
            self.log_line(f"无法升级：{why}")
            return False
        sq = BOARD[idx]
        lv = int(p.props[idx].get("level", 1))
        fee = economy.upgrade_fee(sq, lv)
        p.cash -= fee
        p.props[idx]["level"] = lv + 1
        p.props[idx]["invested"] = int(p.props[idx].get("invested", 0)) + fee
        self.log_line(f"{p.name} 将「{sq.name}」升级至 L{lv + 1}，支付 ¥{fee}；"
                      f"观光费 {economy.rent_of(sq, lv)} → {economy.rent_of(sq, lv + 1)}", "money")
        self.pending = None
        self.phase = PHASE_END
        return True

    def skip_upgrade(self) -> None:
        if self.phase != PHASE_UPGRADE:
            return
        idx = int(self.pending["idx"]) if self.pending else None
        if idx is not None:
            self.log_line(f"{self.current.name} 暂不升级「{BOARD[idx].name}」")
        self.pending = None
        self.phase = PHASE_END

    def accept_minigame(self) -> str | None:
        if self.phase != PHASE_MINIGAME or not self.pending:
            return None
        self.active_minigame = str(self.pending.get("game", "race"))
        self.phase = PHASE_PLAYING
        self.log_line(f"{self.current.name} 接受小游戏挑战")
        return self.active_minigame

    def decline_minigame(self) -> None:
        if self.phase != PHASE_MINIGAME:
            return
        self.log_line(f"{self.current.name} 放弃小游戏（无惩罚）")
        self.pending = None
        self.active_minigame = None
        self.phase = PHASE_END

    def _minigame_reward(self) -> int:
        mg = self.cfg.get("minigame", {}) or {}
        return int(mg.get("reward", 300))

    def finish_minigame(self, won: bool, reward: int, message: str = "") -> None:
        p = self.current
        reward = int(reward) if won else 0
        if reward:
            p.cash += reward
        label = "成功" if won else "失败"
        extra = f"，奖金 ¥{reward}" if reward else "，无奖金"
        self.log_line(f"{p.name} 小游戏{label}{extra}" + (f"（{message}）" if message else ""),
                      "money" if won else "info")
        self.active_minigame = None
        self.pending = None
        self.phase = PHASE_END

    def sell(self, idx: int) -> bool:
        if self.phase != PHASE_SELL or not self.payment:
            return False
        p = self.current
        if idx not in p.props:
            return False
        self._sell_one(p, idx)
        need = int(self.payment["need"])
        # 够付就结账；已经卖光还是不够，也没必要让玩家再点一次「结账」
        if p.cash >= need or not p.props:
            self._settle_payment()
        return True

    def end_sell(self) -> None:
        """放弃继续变卖：够付就付，不够就破产。"""
        if self.phase != PHASE_SELL:
            return
        self._settle_payment()

    def _settle_payment(self) -> None:
        bill = self.payment or {}
        self.payment = None
        p = self.current
        amount = int(bill.get("amount", 0))
        to = self.player_by_pid(bill.get("toPid"))
        if p.cash >= amount:
            p.cash -= amount
            if to is not None and to.alive:
                to.cash += amount
            self._record_pay(p, to, amount, bill.get("reason", "支付"))
            self.log_line(f"{p.name} 支付 ¥{amount}"
                          + (f" 给 {to.name}" if to else "")
                          + f"（{bill.get('reason', '支付')}）", "money")
            self.phase = PHASE_END
        else:
            self._bankrupt(p, to)

    def take_rest(self) -> int:
        v = self.rest_pending
        self.rest_pending = 0
        return v

    # ------------------------------------------------------------------ 回合推进
    def end_turn(self) -> None:
        if self.phase != PHASE_END or self.winner is not None:
            return
        self.turn_no += 1
        self.pending = None
        self.payment = None
        self.active_minigame = None
        self._advance_turn()

    def _advance_turn(self) -> None:
        total = len(self.players)
        guard = 0
        while guard < total * 4:
            guard += 1
            nxt = (self.turn_idx + 1) % total
            if nxt == 0:
                self.round += 1
            self.turn_idx = nxt
            q = self.players[nxt]
            if not q.alive:
                continue
            if q.skip_turns > 0:
                q.skip_turns -= 1
                self.log_line(f"{q.name} 在酒店休息，跳过本回合"
                              f"（还剩 {q.skip_turns} 回合）", "warn", pid=q.pid)
                continue
            break

        if self.round > self.max_rounds:
            self.finish_by_wealth()
            return
        if len(self.alive_players()) <= 1:
            self.check_over()
            return
        self.phase = PHASE_ROLL
        self._announce_turn()

    def finish_by_wealth(self) -> None:
        alive = self.alive_players() or self.players
        ranked = sorted(alive, key=lambda p: (economy.total_asset(p), p.cash, len(p.props)),
                        reverse=True)
        self.ranking = [
            {"pid": p.pid, "name": p.name, "cash": p.cash,
             "props": len(p.props), "totalAsset": economy.total_asset(p)}
            for p in ranked
        ]
        best = ranked[0]
        self.winner = best.pid
        self.phase = PHASE_OVER
        self.round = min(self.round, self.max_rounds)     # 展示用：不显示「第 11/10 回合」
        self.log_line(f"第 {self.max_rounds} 回合结束，{best.name} 以总资产 "
                      f"¥{economy.total_asset(best)} 位列第一", "danger", pid=-1)

    def check_over(self) -> None:
        alive = self.alive_players()
        if len(alive) <= 1:
            self.winner = alive[0].pid if alive else -1
            self.phase = PHASE_OVER
            self.ranking = [{"pid": p.pid, "name": p.name, "cash": p.cash,
                             "props": len(p.props), "totalAsset": economy.total_asset(p)}
                            for p in sorted(alive, key=lambda x: economy.total_asset(x),
                                            reverse=True)]
            self.log_line(f"对局结束，{alive[0].name if alive else '无人'} 获胜", "danger", pid=-1)

    # ------------------------------------------------------------------ AI
    def is_ai_turn(self) -> bool:
        if self.phase == PHASE_SETUP or self.phase == PHASE_OVER:
            return False
        return self.current.is_ai and self.winner is None

    def ai_act(self) -> str:
        """执行一步 AI 行为，返回动作名，供服务端做节流。"""
        p = self.current
        if self.winner is not None or not p.is_ai:
            return "idle"

        if self.phase == PHASE_ROLL:
            self.apply_roll(self.rng.randint(1, 6), {"source": "ai"})
            return "roll"

        if self.phase == PHASE_BUY and self.pending:
            idx = int(self.pending["idx"])
            if ai_mod.should_buy(p, BOARD[idx], p.style):
                self.buy()
                return "buy"
            self.decline()
            return "decline"

        if self.phase == PHASE_UPGRADE and self.pending:
            idx = int(self.pending["idx"])
            fee = int(self.pending.get("cost", 0))
            cfg = ai_mod.STYLES.get(p.style, ai_mod.STYLES["balanced"])
            if (p.cash >= fee * cfg["upgrade"]
                    and p.cash - fee >= cfg["reserve"]
                    and ai_mod.choose_upgrade(p, p.style) is not None):
                self.upgrade()
                return "upgrade"
            self.skip_upgrade()
            return "skip_upgrade"

        if self.phase == PHASE_MINIGAME:
            # AI 没有脑机，用一次均匀骰模拟挑战（设计 4.8）
            won = self.rng.randint(1, 6) >= 4
            self.finish_minigame(won, self._minigame_reward(),
                                 "AI 无脑机，掷骰判定")
            return "minigame"

        if self.phase == PHASE_SELL:
            self.end_sell()
            return "sell"

        if self.phase == PHASE_END:
            self.end_turn()
            return "end"

        return "idle"

    # ------------------------------------------------------------------ 快照
    def snapshot(self) -> dict:
        cur = self.current
        return {
            "round": self.round,
            "maxRounds": self.max_rounds,
            "turnNo": self.turn_no,
            "phase": self.phase,
            "dice": self.dice,
            "current": cur.pid,
            "pending": self.pending,
            "payment": self.payment,
            "winner": self.winner,
            "ranking": self.ranking,
            "players": [p.to_dict() for p in self.players],
            # 事件栏一次只显示一条，这里给 8 条只是留个缓冲；
            # 完整记录走 GET /api/log，不塞进 10 Hz 的 SSE 快照里
            "log": self.log[-8:],
            "lastRoll": self.last_roll,
            "lastWheel": self.last_wheel,
            "lastCard": self.last_card,
            "lastPay": self.last_pay,
            "board": board_payload(),
        }
