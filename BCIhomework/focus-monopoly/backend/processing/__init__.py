"""processing"""

from __future__ import annotations

import numpy as np

# NumPy 2.0 把 trapz 改名为 trapezoid，旧名直接删除（不是弃用警告）。
# 这一行同时兼容 1.x 与 2.x，避免「换个环境就 AttributeError」。
trapz = getattr(np, "trapezoid", None) or getattr(np, "trapz")

__all__ = ["trapz"]

