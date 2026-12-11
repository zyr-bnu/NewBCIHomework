"""插线自检：一次看清「设备认到没有 / 授权在不在 / 有没有新录的 BDF」。

用法（必须用装了 hidapi 的解释器）：
    C:\\Users\\ROG\\.workbuddy\\binaries\\python\\envs\\bci\\Scripts\\python.exe 插线自检.py

判定依据：
  设备 —— HID 枚举结果减去下面 BASELINE 里的固有设备，多出来的就是新插的东西。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

# 插设备之前这台机器就有的 HID 设备（触摸板 / 罗技鼠标 / ITE 控制器）
BASELINE = {
    (0x093A, 0x3012),   # HIDI2C Device（触摸板）
    (0x046D, 0xB036),   # Logitech Pebble M350s
    (0x0B05, 0x19B6),   # ITE Device(8910)
    (0x0B05, 0x193B),   # ITE Device(8910)
}

SOFT_DIR = Path(r"D:\课件\脑机接口\脑电生物反馈软件\脑电生物反馈软件\王鹏宇修改")
KEY_DIR = SOFT_DIR / r"Server\3.训练软件"

BDF_ROOTS = [
    Path(r"D:\课件\脑机接口"),
    Path(r"D:\作业\脑机接口"),
    Path(os.path.expanduser("~\\Desktop")),
    Path(os.path.expanduser("~\\Documents")),
    Path(os.path.expanduser("~\\Downloads")),
]

ok = True


def line(s: str = "") -> None:
    print(s)


def head(s: str) -> None:
    line()
    line("=" * 66)
    line(s)
    line("=" * 66)


# ---------- 1. 设备 ----------
head("1. HID 设备（新插入的会列在「↑ 新设备」下）")
try:
    import hid  # type: ignore
except ImportError:
    line("未安装 hidapi，跳过。装：pip install hidapi")
    ok = False
else:
    try:
        devs = hid.enumerate()
    except Exception as exc:  # noqa: BLE001
        line(f"枚举失败：{exc}")
        devs = []

    seen = set()
    new_devs, known = [], []
    for d in devs:
        vid = d.get("vendor_id") or 0
        pid = d.get("product_id") or 0
        key = (vid, pid, d.get("product_string"))
        if key in seen:
            continue
        seen.add(key)
        name = f"{d.get('manufacturer_string') or '-':<14} {d.get('product_string') or '-':<26}"
        item = (vid, pid, name, d.get("path") or "")
        (known if (vid, pid) in BASELINE else new_devs).append(item)

    line(f"固有设备 {len(known)} 个：")
    for vid, pid, name, _ in known:
        line(f"   {vid:#06x}:{pid:#06x}  {name}")

    if new_devs:
        line()
        line("↑ 新设备：")
        for vid, pid, name, path in new_devs:
            line(f"   {vid:#06x}:{pid:#06x}  {name}")
            line(f"      path = {path}")
        line()
        line("→ 可能就是这个。把上面的 VID/PID 发我，我直接试读原始报告。")
    else:
        line()
        line("→ 没有新设备。放大器还没被 Windows 认到（没插 / 没开机 / 线只供电）。")
        ok = False

# ---------- 2. 授权 ----------
head("2. 授权文件（key）")
if KEY_DIR.exists():
    keys = sorted(KEY_DIR.glob("*.key"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not keys:
        line("目录里没有 .key —— 需要走验证码流程。")
        ok = False
    else:
        today = datetime.now().date()
        line(f"共 {len(keys)} 个：")
        has_today = False
        for k in keys:
            mt = datetime.fromtimestamp(k.stat().st_mtime)
            tag = "  ← 今天" if mt.date() == today else ""
            if mt.date() == today:
                has_today = True
            line(f"   {k.name}  {mt:%Y-%m-%d %H:%M}{tag}")
        line()
        if has_today:
            line("→ 今天已生成过 key，授权链路当天走通过。")
        else:
            line("→ 最近的 key 不是今天。按「授权一次、之后直接进」的机制，")
            line("   仍可直接双击 MultiDevice.exe；只有弹验证窗时才需要重新走一次。")
else:
    line(f"目录不存在：{KEY_DIR}")
    ok = False

# ---------- 3. 最近 BDF ----------
head("3. 最近 3 天的 BDF")
since = datetime.now() - timedelta(days=3)
found = []
for root in BDF_ROOTS:
    if not root.exists():
        continue
    try:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix.lower() not in (".bdf", ".edf"):
                continue
            st = p.stat()
            if datetime.fromtimestamp(st.st_mtime) >= since:
                found.append((st.st_mtime, p, st.st_size))
    except (PermissionError, OSError):
        continue

if found:
    for mt, p, size in sorted(found, reverse=True)[:10]:
        line(f"   {datetime.fromtimestamp(mt):%Y-%m-%d %H:%M}  {size/1e6:6.2f} MB  {p}")
    line()
    line("→ 有近期文件。路径给我，我跑 probe_bdf 核对通道/采样率/SQI。")
else:
    line("→ 最近 3 天没有新 BDF（这轮还没录）。")

# ---------- 结论 ----------
head("结论")
if ok:
    line("设备已认到、授权在。可以打开 MultiDevice.exe → 阻抗检测 → 录 BDF。")
else:
    line("还差上面标红的那几项。按标注的顺序处理，不要跳步。")
line()
