"""运动想象赛车。

玩法
----
俯视图上看三条车道，小车在最下方。

1. **起步（launch）**：先做一次运动想象。成功后小车并入目标车道，计时才
   从 0 开始；失败不算输，可以重来。这样「正式比赛」的起点被统一到一次
   成功的想象上，20 秒的存活时间不会浪费在还没进入状态的前几秒。
2. **巡航（cruise）**：每次试次之间的空档，不生成新障碍，让上一辆驶离。
3. **试次**：提示「想象左手 / 右手」→ 想象期 → 小车移动一格 → 反馈。

障碍永远生成在「小车当前所在车道」，并且恰好在想象期结束后 0.25 秒抵达
车头。也就是说：**照提示做就不会撞**。这不是偷懒，而是把玩法收敛到「服从
指令」这一件事上——判据只有想象期内的调节量，若还让玩家自己选方向，就多
了一个游戏本身无法验证的自由度。

为什么障碍提前在 prompt 阶段就出现
----------------------------------
旧版是「想象期开始才生成障碍」，于是障碍从出现到抵达车头只有 2–4 秒，玩家
刚读完提示它已经贴脸，反馈上就是「来不及反应」。现在障碍在 prompt 阶段
（提示亮起的同一帧）就出现在屏幕顶端，下落时间 = prompt + 想象期 + 0.25 秒，
玩家有 4 秒以上看着它逼近；两个试次之间还有 interval_s 的空档。

关于「运动想象」的诚实说明
--------------------------
本项目没有实现左右手运动想象的二分类（那需要 CSP + LDA 与 20 次以上的
标定试次）。当前实现用的是**代理判据**：想象期内是否达成持续调节量。
有设备时看 1 − 专注度/100（相对 α 功率的归一化形式）是否在窗口内维持
足够比例；无设备时看方向键是否按对。这是可复现的降级方案，不是解码。
"""

from __future__ import annotations

from .base import MiniGame

LANES = 3
GRACE_S = 0.25          # 障碍比想象期晚到 0.25 秒，给移动动画留时间
PROMPT_S = 1.20         # 提示停留时长（旧版 0.9，读不完就得开始想象）
RESULT_S = 0.40
INTERVAL_S = 1.60       # 两次试次之间的空档：不生成障碍，让上一辆驶离
LAUNCH_IMAGERY_S = 3.0  # 起步那次想象期的固定长度


class RaceGame(MiniGame):
    kind = "race"
    title = "运动想象赛车"

    def __init__(self, cfg: dict | None = None, seed=None):
        super().__init__(cfg, seed)
        self.lanes = int(self.cfg.get("lanes", LANES))
        self.prompt_s = float(self.cfg.get("prompt_s", PROMPT_S))
        self.result_s = float(self.cfg.get("result_s", RESULT_S))
        self.interval_s = float(self.cfg.get("interval_s", INTERVAL_S))
        self.win_s = float(self.cfg.get("win_s", 20.0))
        self.duration = self.win_s
        self.reward_win = int(self.cfg.get("reward", 300))

        # 想象期时长区间（需求：2–4 秒）
        w = self.cfg.get("imagery_s", [2.0, 3.0])
        self.w_min, self.w_max = float(w[0]), float(w[1])

        # 起步：第一次运动想象成功才正式开始
        self.need_launch = bool(self.cfg.get("launch", True))
        self.launch_imagery_s = float(
            self.cfg.get("launch_imagery_s", LAUNCH_IMAGERY_S))

        # 装饰障碍默认关闭：屏幕上同时两个障碍是「太挤」的观感来源之一
        self.decor = bool(self.cfg.get("decor", False))

        # 代理判据参数：阈值与所需占比
        self.effort_th = float(self.cfg.get("effort_th", 0.50))
        self.effort_need = float(self.cfg.get("effort_need", 0.55))

        self.t = 0.0            # 起步之后的比赛用时（progress 用它）
        self.wall = 0.0         # 从点「接受挑战」起的真实耗时
        self.started = False
        self.launch_tries = 0
        self.launch_s = 0.0
        self.lane = self.lanes // 2
        self.phase = "launch_prompt"
        self.phase_left = self.prompt_s
        self.prompt_dir = 1
        self.target_lane = self.lane
        self.imagery_total = 0.0
        self.imagery_left = 0.0
        self.effort = 0.0
        self.key_dir = 0
        self.key_dir_ok = False
        self.feedback = ""
        self.obstacles: list[dict] = []
        self._oid = 0
        self.hits = 0
        self.misses = 0
        self.crash = False
        self.trial_log: list[dict] = []

    # ------------------------------------------------------------------ 生命周期
    def start(self, source: str = "keys") -> None:
        super().start(source)
        self.t = 0.0
        self.wall = 0.0
        self.started = not self.need_launch
        self.launch_tries = 0
        self.launch_s = 0.0
        self.lane = self.lanes // 2
        self.feedback = ""
        self.obstacles = []
        self.trials = 0
        self.hits = 0
        self.misses = 0
        self.crash = False
        self.trial_log = []
        if self.need_launch:
            self._begin_launch()
        else:
            self._begin_prompt()

    # ---- 起步 ----
    def _begin_launch(self) -> None:
        self.launch_tries += 1
        self.prompt_dir = self._choose_dir()
        self.target_lane = max(0, min(self.lanes - 1, self.lane + self.prompt_dir))
        self.phase = "launch_prompt"
        self.phase_left = self.prompt_s
        self.imagery_total = self.launch_imagery_s
        self.imagery_left = self.launch_imagery_s
        self.effort = 0.0
        self.key_dir = 0
        self.key_dir_ok = False
        self.feedback = ""

    def _begin_launch_imagery(self) -> None:
        self.phase = "launch_imagery"
        self.imagery_left = self.launch_imagery_s
        self.imagery_total = self.launch_imagery_s
        self.effort = 0.0
        self.key_dir = 0
        self.key_dir_ok = False

    def _end_launch(self) -> None:
        ok = self._effort_ok(self.launch_imagery_s)
        if ok:
            self.started = True
            self.lane = self.target_lane
            self.launch_s = self.wall
            self.feedback = "go"
            self.trial_log.append({
                "i": 0, "type": "launch", "dir": self.prompt_dir,
                "target": self.target_lane, "ok": True,
                "effort": round(self.effort / max(1e-6, self.launch_imagery_s), 3),
                "imagery_s": round(self.launch_imagery_s, 2),
                "tries": self.launch_tries, "wall": round(self.wall, 2),
            })
        else:
            self.feedback = "miss"
            self.trial_log.append({
                "i": 0, "type": "launch", "dir": self.prompt_dir,
                "target": self.target_lane, "ok": False,
                "effort": round(self.effort / max(1e-6, self.launch_imagery_s), 3),
                "imagery_s": round(self.launch_imagery_s, 2),
                "tries": self.launch_tries, "wall": round(self.wall, 2),
            })
        self.phase = "result"
        self.phase_left = self.result_s

    # ---- 正式试次 ----
    def _begin_prompt(self) -> None:
        self.trials += 1
        self.prompt_dir = self._choose_dir()
        self.target_lane = max(0, min(self.lanes - 1, self.lane + self.prompt_dir))
        self.phase = "prompt"
        self.phase_left = self.prompt_s
        self.feedback = ""

        # 先把想象期时长定下来，障碍才能在 prompt 第一帧就出现在画面上。
        span = max(0.1, self.w_max - self.w_min)
        self.imagery_total = self.w_min + self.rng.random() * span
        self._spawn(self.lane, self.prompt_s + self.imagery_total + GRACE_S)
        if self.decor:
            free = [i for i in range(self.lanes)
                    if i != self.lane and i != self.target_lane]
            if free:
                self._spawn(self.rng.choice(free),
                            self.prompt_s + self.imagery_total + GRACE_S + 1.1,
                            harmless=True)

    def _begin_imagery(self) -> None:
        self.imagery_left = self.imagery_total
        self.effort = 0.0
        self.key_dir = 0
        self.key_dir_ok = False
        self.phase = "imagery"

    def _choose_dir(self) -> int:
        if self.lane <= 0:
            return 1
        if self.lane >= self.lanes - 1:
            return -1
        return self.rng.choice([-1, 1])

    # ------------------------------------------------------------------ 推进
    def tick(self, dt: float, obs: dict) -> None:
        if self.finished:
            return
        dt = max(0.0, min(0.1, dt))
        self.source = obs.get("source", self.source)
        self.wall += dt
        if self.started:
            self.t += dt

        if self.started:
            self._move_obstacles(dt)
            if self.finished:
                return

        self.phase_left -= dt

        if self.phase == "launch_prompt":
            if self.phase_left <= 0:
                self._begin_launch_imagery()

        elif self.phase == "launch_imagery":
            self.imagery_left -= dt
            self._accrue_effort(dt, obs)
            if self.imagery_left <= 0:
                self._end_launch()

        elif self.phase == "prompt":
            if self.phase_left <= 0:
                self._begin_imagery()

        elif self.phase == "imagery":
            self.imagery_left -= dt
            self._accrue_effort(dt, obs)
            if self.imagery_left <= 0:
                self._end_imagery()

        elif self.phase == "result":
            if self.phase_left <= 0:
                if not self.started:
                    self._begin_launch()          # 起步失败：重来
                else:
                    self.phase = "cruise"          # 试次之间留空档
                    self.phase_left = self.interval_s

        elif self.phase == "cruise":
            if self.phase_left <= 0:
                self._begin_prompt()

        if self.started and self.t >= self.win_s and not self.finished:
            self._finish(True, self.reward_win, f"坚持 {self.win_s:.0f} 秒，挑战成功")

    def _accrue_effort(self, dt: float, obs: dict) -> None:
        if self.source == "eeg":
            pull = 1.0 - float(obs.get("a", 50.0)) / 100.0
            if pull >= self.effort_th:
                self.effort += dt
        else:
            if self.key_dir_ok:
                self.effort += dt          # 已按对方向，视为整段有效

    def _effort_ok(self, total: float) -> bool:
        if self.source == "eeg":
            return self.effort / max(1e-6, total) >= self.effort_need
        return self.key_dir_ok

    def _spawn(self, lane: int, dur: float, harmless: bool = False) -> None:
        self._oid += 1
        self.obstacles.append({"id": self._oid, "lane": int(lane), "y": 0.0,
                               "dur": max(0.4, float(dur)), "hit": False,
                               "harmless": bool(harmless)})

    def _move_obstacles(self, dt: float) -> None:
        alive = []
        for o in self.obstacles:
            o["y"] += dt / o["dur"]
            if o["y"] >= 1.0 and not o["hit"]:
                o["hit"] = True
                if o["lane"] == self.lane and not o.get("harmless"):
                    self.crash = True
                    self._finish(False, 0, "撞上障碍，挑战失败（无惩罚）")
                    return
            if o["y"] <= 1.2:
                alive.append(o)
        self.obstacles = alive

    def _end_imagery(self) -> None:
        ok = self._effort_ok(self.imagery_total)
        if ok:
            self.lane = self.target_lane
            self.hits += 1
            self.feedback = "ok"
        else:
            self.misses += 1
            self.feedback = "miss"

        self.trial_log.append({
            "i": self.trials, "type": "trial", "dir": self.prompt_dir,
            "target": self.target_lane, "ok": bool(ok),
            "effort": round(self.effort / max(1e-6, self.imagery_total), 3),
            "imagery_s": round(self.imagery_total, 2),
            "t": round(self.t, 2),
        })
        self.phase = "result"
        self.phase_left = self.result_s

    # ------------------------------------------------------------------ 指令
    def command(self, cmd: dict) -> None:
        if self.finished or cmd.get("type") != "lane":
            return
        d = int(cmd.get("dir", 0))
        if d not in (-1, 1):
            return
        self.key_dir = d
        # 提示阶段就允许输入：提示写得很直白（「想象左手」），要求玩家
        # 等到想象期再按只是多考一次手速，对玩法没有增益。
        if self.phase in ("prompt", "imagery", "launch_prompt", "launch_imagery") \
                and d == self.prompt_dir:
            self.key_dir_ok = True

    # ------------------------------------------------------------------ 快照
    def summary(self) -> dict:
        """给记录器用的整局明细（不随 state 每帧下发）。"""
        return {
            "kind": self.kind,
            "started": self.started,
            "launch_tries": self.launch_tries,
            "launch_s": round(self.launch_s, 2),
            "trials": self.trials,
            "hits": self.hits,
            "misses": self.misses,
            "acc": round(self.hits / self.trials, 3) if self.trials else None,
            "t": round(self.t, 2),
            "win_s": self.win_s,
            "interval_s": self.interval_s,
            "prompt_s": self.prompt_s,
            "crashed": self.crash,
            "trials_log": self.trial_log,
        }

    def to_dict(self) -> dict:
        d = super().to_dict()
        d.update({
            "lanes": self.lanes,
            "lane": self.lane,
            "phase": self.phase,
            "started": self.started,
            "launchTries": self.launch_tries,
            "launchS": round(self.launch_s, 2),
            "promptDir": self.prompt_dir if self.phase in (
                "prompt", "imagery", "launch_prompt", "launch_imagery") else 0,
            "phaseLeft": round(max(0.0, self.phase_left), 2),
            "imageryLeft": round(max(0.0, self.imagery_left), 2),
            "imageryTotal": round(self.imagery_total, 2),
            "effort": round(self.effort / self.imagery_total, 2) if self.imagery_total else 0.0,
            "feedback": self.feedback,
            "trials": self.trials,
            "hits": self.hits,
            "misses": self.misses,
            "crash": self.crash,
            "obstacles": [{"id": o["id"], "lane": o["lane"], "y": round(o["y"], 3)}
                          for o in self.obstacles],
        })
        return d
