"""检定记录（SQLite）。

只有一个目的：把每一次检定落盘，事后能回答「这个玩家到底是哪一项拖后腿」。
棋局本身不需要数据库——棋盘状态在内存里就够了，所以默认关闭。

表结构刻意保持扁平，方便直接喂给 pandas：

    rolls(ts, round_no, turn_no, player, dice, p, q, d, s, r,
          duration, th_enter, th_exit, fatigue, overload, void_reason)

另有同目录的 `rolls_<时间>.jsonl` 存三类 SQLite 放不下的东西：每次检定的
a 曲线（`curve`，0.25 s 一点）、未形成有效检定的尝试（`kind="void"`）、
小游戏的试次级明细（`kind="minigame"`，含起步尝试与每次想象是否达成）。
划分原则：能直接 GROUP BY 的进表，要看形状的进 jsonl。

用法：
    from backend.storage.recorder import Recorder
    rec = Recorder("storage/focus-monopoly.db")
    rec.log_roll(...)
    rec.close()

    python -m backend.storage.recorder      # 打印汇总
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS rolls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL    NOT NULL,
    round_no    INTEGER,
    turn_no     INTEGER,
    player      TEXT,
    dice        INTEGER,
    p           REAL,
    q           REAL,
    d           REAL,
    s           REAL,
    r           REAL,
    duration    REAL,
    th_enter    REAL,
    th_exit     REAL,
    fatigue     REAL,
    overload    INTEGER DEFAULT 0,
    void_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_rolls_player ON rolls(player);
CREATE TABLE IF NOT EXISTS minigames (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            REAL    NOT NULL,
    round_no      INTEGER,
    turn_no       INTEGER,
    player        TEXT,
    kind          TEXT,
    source        TEXT,
    won           INTEGER,
    reward        INTEGER,
    duration      REAL,
    trials        INTEGER,
    hits          INTEGER,
    misses        INTEGER,
    launch_tries  INTEGER,
    launch_s      REAL,
    crash         INTEGER DEFAULT 0,
    message       TEXT
);
CREATE INDEX IF NOT EXISTS idx_mg_player ON minigames(player);
"""


class Recorder:
    def __init__(self, path: str):
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        # 明细轨迹：SQLite 只放能直接统计的标量，曲线（每次检定 ~50 点 a）和
        # 未形成有效检定的尝试放这里，一次进程一个文件，行式 JSON 方便 pandas。
        self.trace_path = os.path.join(
            d, "rolls_%s.jsonl" % time.strftime("%Y%m%d_%H%M%S"))

    # ------------------------------------------------------------------
    def _append_trace(self, rec: dict) -> None:
        try:
            with open(self.trace_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:                          # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def log_roll(self, *, player: str, dice: int, result: dict,
                 round_no: int = 0, turn_no: int = 0,
                 th_enter: float = 0.0, th_exit: float = 0.0,
                 fatigue: float = 0.0,
                 curve: Optional[list] = None) -> None:
        ts = time.time()
        self.conn.execute(
            "INSERT INTO rolls (ts, round_no, turn_no, player, dice, p, q, d, s, r,"
            " duration, th_enter, th_exit, fatigue, overload, void_reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ts, round_no, turn_no, player, int(dice),
                result.get("p"), result.get("q"), result.get("d"),
                result.get("s"), result.get("r"), result.get("duration"),
                th_enter, th_exit, fatigue,
                1 if result.get("overload") else 0,
                result.get("reason"),
            ),
        )
        self.conn.commit()
        self._append_trace({
            "kind": "roll", "ts": ts, "round_no": round_no, "turn_no": turn_no,
            "player": player, "dice": int(dice),
            "p": result.get("p"), "q": result.get("q"), "d": result.get("d"),
            "s": result.get("s"), "r": result.get("r"),
            "duration": result.get("duration"),
            "a_last": result.get("a_last"),
            "n_valid": result.get("n_valid"),
            "valid_ratio": result.get("valid_ratio"),
            "overload": bool(result.get("overload")),
            "th_enter": th_enter, "th_exit": th_exit, "fatigue": fatigue,
            "reason": result.get("reason"),
            "curve": curve or [],
        })

    # ------------------------------------------------------------------
    def log_minigame(self, *, kind: str, won: bool, reward: int = 0,
                     duration: float = 0.0, trials: int = 0, hits: int = 0,
                     misses: int = 0, launch_tries: int = 0, launch_s: float = 0.0,
                     crash: bool = False, source: str = "", message: str = "",
                     player: str = "", round_no: int = 0, turn_no: int = 0,
                     detail: Optional[dict] = None) -> None:
        """小游戏结算落盘。

        和 rolls 一样分两层：标量进表（能直接 GROUP BY），试次级明细进 jsonl。
        小游戏是唯一同时有「胜负」和「过程」的事件——只存胜负的话，事后没法
        回答「是起步失败太多次，还是巡航期反应不过来」。
        """
        ts = time.time()
        self.conn.execute(
            "INSERT INTO minigames (ts, round_no, turn_no, player, kind, source,"
            " won, reward, duration, trials, hits, misses, launch_tries, launch_s,"
            " crash, message) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, round_no, turn_no, player, kind, source, 1 if won else 0,
             int(reward), float(duration), int(trials), int(hits), int(misses),
             int(launch_tries), float(launch_s), 1 if crash else 0, message),
        )
        self.conn.commit()
        self._append_trace({
            "kind": "minigame", "ts": ts, "round_no": round_no,
            "turn_no": turn_no, "player": player, "game": kind,
            "source": source, "won": bool(won), "reward": int(reward),
            "duration": float(duration), "trials": int(trials),
            "hits": int(hits), "misses": int(misses),
            "launch_tries": int(launch_tries), "launch_s": float(launch_s),
            "crash": bool(crash), "message": message,
            "detail": detail or {},
        })

    # ------------------------------------------------------------------
    def log_void(self, *, player: str, reason: str,
                 round_no: int = 0, turn_no: int = 0,
                 detail: Optional[dict] = None) -> None:
        """没形成有效检定的那一次也要留痕。

        否则事后只看到「第 6/7 回合没有记录」，分不清是没轮到、信号作废，
        还是保持时间不够——而这三种在实验里是完全不同的结论。
        """
        self._append_trace({
            "kind": "void", "ts": time.time(), "round_no": round_no,
            "turn_no": turn_no, "player": player, "reason": reason,
            "detail": detail or {},
        })

    # ------------------------------------------------------------------
    def summary(self, player: Optional[str] = None) -> list[dict]:
        sql = ("SELECT player, COUNT(*) n, ROUND(AVG(p),3) p, ROUND(AVG(q),3) q,"
               " ROUND(AVG(d),3) d, ROUND(AVG(s),3) s, ROUND(AVG(r),3) r,"
               " ROUND(AVG(dice),2) dice FROM rolls")
        args: tuple = ()
        if player:
            sql += " WHERE player = ?"
            args = (player,)
        sql += " GROUP BY player ORDER BY n DESC"
        cur = self.conn.execute(sql, args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:                          # noqa: BLE001
            pass


def main() -> None:
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "storage", "focus-monopoly.db")
    if not os.path.exists(path):
        print(f"还没有记录文件：{path}")
        print("在 config/default.json 里把 storage.enabled 设为 true 后跑一局即可生成。")
        return
    rec = Recorder(path)
    rows = rec.summary()
    if not rows:
        print("暂无记录。")
        rec.close()
        return
    print(f"{'玩家':<10}{'次数':>5}{'P':>7}{'Q':>7}{'D':>7}{'S':>7}{'R':>7}{'骰点':>7}")
    print("-" * 57)
    for r in rows:
        print(f"{r['player']:<10}{r['n']:>5}{r['p']:>7}{r['q']:>7}"
              f"{r['d']:>7}{r['s']:>7}{r['r']:>7}{r['dice']:>7}")
    rec.close()


if __name__ == "__main__":
    main()
