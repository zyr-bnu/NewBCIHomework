"""配置装载。

默认值在 config/default.json；若存在 config/local.json，按层级深度合并覆盖，
方便调参而不改仓库文件。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any

_HERE = os.path.dirname(os.path.abspath(__file__))
_CFG_DIR = os.path.join(_HERE, "config")


def _merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path: str | None = None) -> dict:
    with open(os.path.join(_CFG_DIR, "default.json"), "r", encoding="utf-8") as f:
        cfg: dict[str, Any] = json.load(f)

    candidates = [path] if path else [os.path.join(_CFG_DIR, "local.json")]
    for c in candidates:
        if c and os.path.exists(c):
            with open(c, "r", encoding="utf-8") as f:
                _merge(cfg, json.load(f))
    return copy.deepcopy(cfg)


def update_local(updates: dict, path: str | None = None) -> str:
    """把改动合并进 local.json（不存在就新建），返回文件路径。

    基线锚点这类「本机实测」参数必须落盘：只改内存的话，进程一重启
    又回到默认值，玩家会以为标定没生效。
    """
    p = path or os.path.join(_CFG_DIR, "local.json")
    cur: dict[str, Any] = {}
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            try:
                cur = json.load(f)
            except json.JSONDecodeError:
                cur = {}
    _merge(cur, updates)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return p
