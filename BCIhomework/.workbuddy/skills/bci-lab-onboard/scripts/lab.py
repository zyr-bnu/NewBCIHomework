#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实验机一键工具：体检 / 冒烟 / 标定。

    <python> lab.py check   [--fix] [--fast] [--no-net]
    <python> lab.py smoke   [--config X.json] [--seconds 8]
    <python> lab.py anchor  --bdf "D:/录制/x.bdf" [--rest 60] [--dry-run]

设计约束（很重要，改这个文件前先读一遍）
--------------------------------------
1. **check 必须在没有 numpy/scipy 的机器上也能跑起来**。实验机刚拉下仓库时
   依赖通常还没装，如果脚本 import numpy 就会直接崩，等于体检工具本身需要体检。
   所以 numpy/scipy 只在函数里 import，失败就报"缺依赖"，而不是让脚本死掉。
2. **不猜 HID 协议**。真机直读（hid）在说明书里没有报告描述符，本项目故意让它
   抛错。check 只报告 hidapi 是否安装，不假装能读。
3. **不动 default.json**。个人参数写到 backend/config/local.json（局部覆盖），
   这是仓库的约定；改默认文件会在下次 pull 时冲突。
4. **只报告，不擅自改用户数据**。除了 --fix（装依赖、建 data 目录）和 anchor
   （写 local.json，且先备份），其余一律只读。

子进程统一带 PYTHONIOENCODING=utf-8，否则 Windows 中文控制台会把子进程输出
按 cp936 编码，父进程按 utf-8 解码就是一堆问号，连"全部通过"都匹配不到。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

MIN_PY = (3, 10)

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
MARK = {OK: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]", INFO: "[--]  "}

# 配置里的 mode → 页面左上角应该显示的数据源名字（前缀匹配）
EXPECT_SOURCE = {
    "simulator": "simulator",
    "bdf": "replay:bdf",
    "hid": "hid:",
}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# --------------------------------------------------------------------------- #
# 基础设施
# --------------------------------------------------------------------------- #
def child_env() -> dict:
    """子进程环境：强制 UTF-8，避免中文输出乱码导致解析失败。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.pop("PYTHONPATH", None)
    return env


def pycmd() -> str:
    """当前解释器的可复制形式：能对上 PATH 里的 python 就用 python，否则给全路径。"""
    exe = sys.executable or "python"
    w = shutil.which("python")
    if w and os.path.normcase(os.path.abspath(w)) == os.path.normcase(os.path.abspath(exe)):
        return "python"
    return f'"{exe}"' if " " in exe else exe


def self_cmd(app: str) -> str:
    """本脚本相对于项目目录的调用形式（命令都约定在项目目录执行）。"""
    try:
        rel = os.path.relpath(os.path.abspath(__file__), app)
    except ValueError:
        rel = os.path.abspath(__file__)
    return f'{pycmd()} "{rel}"'


def _cells(text: str) -> int:
    """显示宽度：中文/全角算 2 格。"""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    """左对齐补空格（按显示宽度）。"""
    return text + " " * max(1, width - _cells(text))


def _rjust(text: str, width: int) -> str:
    """右对齐补空格（按显示宽度）。"""
    return " " * max(0, width - _cells(text)) + text


def die(msg: str, code: int = 2) -> None:
    sys.stdout.flush()          # 先冲掉已打印的表头，报错才不会跑到上面去
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def find_app_dir(explicit: str | None = None) -> str | None:
    """从脚本位置、当前目录、--app-dir 三条线找 focus-monopoly 项目目录。

    技能放在 <repo>/.workbuddy/skills/<name>/scripts/ 下，所以向上最多 8 层
    一定能碰到仓库根；同时容忍技能被复制到 ~/.workbuddy/skills/ 后用
    --app-dir 或 cwd 指定。
    """
    cands: list[str] = []
    if explicit:
        p = os.path.abspath(explicit)
        cands.append(p if os.path.isdir(p) else os.path.dirname(p))
    cands.append(os.getcwd())
    here = os.path.dirname(os.path.abspath(__file__))
    p = here
    for _ in range(8):
        cands.append(p)
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent

    seen = set()
    for c in cands:
        for probe in (c, os.path.join(c, "focus-monopoly")):
            probe = os.path.abspath(probe)
            if probe in seen:
                continue
            seen.add(probe)
            if (os.path.isfile(os.path.join(probe, "run.py"))
                    and os.path.isdir(os.path.join(probe, "backend"))):
                return probe
    return None


def require_app(explicit: str | None) -> str:
    app = find_app_dir(explicit)
    if not app:
        die(
            "找不到 focus-monopoly 项目目录。\n"
            "请在仓库根目录执行，或显式指定：\n"
            f'  {pycmd()} lab.py check --app-dir "D:/路径/BCIHomework/focus-monopoly"'
        )
    return app


def deep_merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def effective_config(app: str) -> tuple[dict, str, str | None]:
    """返回 (合并后的配置, 说明, 错误)。只用标准库，check 阶段依赖没装也能读。"""
    path = os.path.join(app, "backend", "config", "default.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        return {}, path, f"default.json 读不出来：{type(exc).__name__}: {exc}"

    local = os.path.join(app, "backend", "config", "local.json")
    if os.path.exists(local):
        try:
            with open(local, "r", encoding="utf-8") as fh:
                deep_merge(cfg, json.load(fh))
            return cfg, "default.json + local.json", None
        except Exception as exc:  # noqa: BLE001
            return cfg, "default.json（local.json 解析失败，已忽略）", (
                f"local.json 不是合法 JSON：{type(exc).__name__}: {exc}"
            )
    return cfg, "default.json（无 local.json）", None


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) != 0
    finally:
        s.close()


def pick_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def read_state(port: int, timeout: float = 1.0) -> dict | None:
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}/api/state", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------- #
# check：环境体检
# --------------------------------------------------------------------------- #
def _pip_install(app: str, allow_net: bool) -> tuple[bool, str]:
    req = os.path.join(app, "requirements.txt")
    if not os.path.isfile(req):
        return False, f"找不到 {req}"
    base = [sys.executable, "-m", "pip", "install", "-r", req]
    attempts = [("默认源", base)]
    if allow_net:
        attempts.append(("清华镜像", base + ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple"]))

    last = ""
    for label, cmd in attempts:
        try:
            p = subprocess.run(cmd, cwd=app, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               env=child_env(), timeout=600)
        except Exception as exc:  # noqa: BLE001
            last = f"{label}：{type(exc).__name__}: {exc}"
            continue
        if p.returncode == 0:
            return True, f"pip install 成功（{label}）"
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-6:]
        last = f"{label}：" + " / ".join(tail)
    return False, last


def run_checks(app: str, fix: bool, fast: bool, allow_net: bool) -> list[dict]:
    checks: list[dict] = []

    def add(cid: str, level: str, title: str, detail: str, hint: str = "") -> None:
        checks.append({"id": cid, "level": level, "title": title,
                       "detail": detail, "hint": hint})

    # 1) 解释器 ------------------------------------------------------------
    ver = "%d.%d.%d" % sys.version_info[:3]
    if sys.version_info[:2] >= MIN_PY:
        add("python", OK, "Python 版本", f"{ver}  ≥ 3.10  ({sys.executable})")
    else:
        add("python", FAIL, "Python 版本", f"{ver} 低于 3.10（项目用了 `dict | None` 写法）",
            "装 Python 3.10+ 后，用新解释器重跑本脚本；别用系统自带的老 python")

    if sys.prefix == getattr(sys, "base_prefix", sys.prefix):
        add("venv", INFO, "虚拟环境", "未使用 venv（全局安装，能和别的项目抢依赖）")
    else:
        add("venv", OK, "虚拟环境", sys.prefix)

    # 2) 项目文件 ----------------------------------------------------------
    missing = [p for p in ("run.py", "backend/app.py", "frontend/index.html",
                           "requirements.txt", "backend/config/default.json")
               if not os.path.exists(os.path.join(app, p))]
    if missing:
        add("files", FAIL, "项目文件", "缺少：" + "、".join(missing),
            "仓库没拉全，或当前目录不是 focus-monopoly；重新 clone 或核对 --app-dir")
    else:
        add("files", OK, "项目文件", "run.py / backend / frontend / requirements.txt 齐全")

    # 3) 依赖 --------------------------------------------------------------
    missing_mods = []
    versions = {}
    for mod in ("numpy", "scipy"):
        try:
            m = importlib.import_module(mod)
            versions[mod] = getattr(m, "__version__", "?")
        except Exception as exc:  # noqa: BLE001
            missing_mods.append(f"{mod}({type(exc).__name__})")

    fix_note = ""
    if missing_mods and fix:
        okfix, msg = _pip_install(app, allow_net)
        fix_note = msg
        missing_mods = []
        versions = {}
        for mod in ("numpy", "scipy"):
            try:
                m = importlib.import_module(mod)
                versions[mod] = getattr(m, "__version__", "?")
            except Exception as exc:  # noqa: BLE001
                missing_mods.append(f"{mod}({type(exc).__name__})")

    if not missing_mods:
        note = f"numpy {versions.get('numpy')}  scipy {versions.get('scipy')}"
        if fix_note:
            note += f"（{fix_note}）"
        add("deps", OK, "numpy / scipy", note)
    else:
        hint = (f"在项目目录执行：{pycmd()} -m pip install -r requirements.txt\n"
                "装不上时：加 -i https://pypi.tuna.tsinghua.edu.cn/simple 换源；"
                "完全离线时拷 wheels 目录后 pip install --no-index --find-links=wheels -r requirements.txt")
        if fix_note:
            hint = "自动安装失败：" + _short(fix_note, 300) + "\n" + hint
        add("deps", FAIL, "numpy / scipy", "缺少 " + "、".join(missing_mods), hint)

    # 4) 模块导入（能抓 numpy 2.x 的 trapz 兼容、循环导入这类问题）------------
    if not missing_mods:
        sys.path.insert(0, app)
        try:
            importlib.import_module("backend.processing.processor")
            importlib.import_module("backend.app")
            add("import", OK, "项目模块导入", "backend.app / backend.processing 均可导入")
        except Exception as exc:  # noqa: BLE001
            add("import", FAIL, "项目模块导入", f"{type(exc).__name__}: {_short(exc, 90)}",
                "这条失败说明依赖版本或代码本身有问题；把上面这行原文发给维护者，"
                "不要靠重装碰运气")
    else:
        add("import", INFO, "项目模块导入", "依赖不全，已跳过")

    # 5) 语法编译 ----------------------------------------------------------
    try:
        import compileall

        okc = compileall.compile_dir(os.path.join(app, "backend"), quiet=1, force=True)
        if okc:
            add("syntax", OK, "语法编译", "backend/ 全部 .py 可编译")
        else:
            add("syntax", FAIL, "语法编译", "有 .py 编译失败",
                "看上面报错的文件与行号；多为 pull 冲突残留的 <<<<<<< 标记")
    except Exception as exc:  # noqa: BLE001
        add("syntax", WARN, "语法编译", f"跳过：{type(exc).__name__}")

    # 6) 配置 --------------------------------------------------------------
    cfg, src, err = effective_config(app)
    if err:
        add("config", FAIL, "配置文件", err,
            "local.json 常见错：末尾多逗号、用了中文引号“”、注释没删。"
            "宁可删掉 local.json 先用默认值跑通")
    else:
        mode = str(cfg.get("device", {}).get("mode", "simulator")).lower()
        if mode not in EXPECT_SOURCE:
            add("config", FAIL, "配置文件", f"device.mode = {mode!r} 不认识",
                "只能是 simulator / bdf / hid；填错会静默回退到模拟源")
        elif mode == "bdf":
            bdf = cfg.get("device", {}).get("bdf_path")
            if not bdf:
                add("config", FAIL, "配置文件", f"{src}；mode=bdf 但没填 bdf_path",
                    "跑 anchor 子命令自动写；或手填绝对路径（正斜杠）")
            elif not os.path.exists(str(bdf)):
                add("config", FAIL, "配置文件", f"mode=bdf，但文件不存在：{bdf}",
                    "路径含中文/反斜杠最容易出错；换成 D:/录制/x.bdf 这种正斜杠绝对路径")
            else:
                add("config", OK, "配置文件", f"{src}；mode=bdf，文件存在")
        elif mode == "hid":
            add("config", WARN, "配置文件",
                f"{src}；mode=hid（本仓库的 HID 解析故意留空，会回退到模拟源）",
                "先用 bdf 路径完成验收，再按 docs/真机连接调试指南.md 第 3 节抓包补解析")
        else:
            add("config", OK, "配置文件", f"{src}；mode=simulator（无设备默认值）")

    # 7) 数据目录可写 ------------------------------------------------------
    data = os.path.join(app, "data")
    if not os.path.isdir(data):
        if fix:
            try:
                os.makedirs(data, exist_ok=True)
            except OSError as exc:
                add("data", FAIL, "data 目录", f"创建失败：{exc}")
                data = ""
    if data:
        probe = os.path.join(data, ".write_probe")
        try:
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.remove(probe)
            add("data", OK, "data 目录", "存在且可写")
        except OSError as exc:
            add("data", FAIL, "data 目录", f"不可写：{exc}",
                "目录被占用/只读，或被安全软件拦；换个位置 clone 仓库")

    # 8) 端口 --------------------------------------------------------------
    port = int(cfg.get("server", {}).get("port", 8777) or 8777)
    if port_free(port):
        add("port", OK, "服务端口", f"{port} 空闲")
    else:
        add("port", WARN, "服务端口", f"{port} 已被占用（可能上一次的 run.py 没关）",
            f"换端口启动：{pycmd()} run.py --port 9000\n"
            f"查占用：netstat -ano | findstr :{port}")

    # 9) 内置自检 ----------------------------------------------------------
    if fast:
        add("selftest", INFO, "内置自检", "已跳过（--fast）")
    elif missing_mods:
        add("selftest", INFO, "内置自检", "依赖不全，已跳过")
    else:
        try:
            p = subprocess.run([sys.executable, "-m", "backend.tests.selftest"],
                               cwd=app, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               env=child_env(), timeout=300)
            out = ((p.stdout or "") + (p.stderr or "")).strip()
            lines = [ln for ln in out.splitlines() if ln.strip()]
            tail = lines[-1] if lines else "(无输出)"
            if p.returncode == 0:
                add("selftest", OK, "内置自检", tail)
            else:
                add("selftest", FAIL, "内置自检", f"失败：{_short(tail, 80)}",
                    "完整输出：\n" + "\n".join(lines[-12:]))
        except Exception as exc:  # noqa: BLE001
            add("selftest", WARN, "内置自检", f"没跑起来：{type(exc).__name__}")

    # 10) hidapi（只有路径 B 需要）-----------------------------------------
    try:
        importlib.import_module("hid")
        add("hidapi", OK, "hidapi", "已安装（HID 直读路径的前提）")
    except Exception:  # noqa: BLE001
        lvl = WARN if str(cfg.get("device", {}).get("mode", "")).lower() == "hid" else INFO
        add("hidapi", lvl, "hidapi",
            "未安装（只有 HID 直读需要，BDF 路径不需要）",
            "pip install hidapi；Windows 编译失败就 pip install hidapi --only-binary :all:")

    # 11) 说明书是否在本地 --------------------------------------------------
    root = os.path.dirname(app)
    pdfs = glob.glob(os.path.join(root, "脑电生物反馈仪说明书*.pdf"))
    if pdfs:
        add("manual", INFO, "厂商说明书", "仓库根目录有 PDF：" + os.path.basename(pdfs[0]))
    else:
        add("manual", INFO, "厂商说明书",
            "PDF 不在仓库（版权原因已 gitignore，属正常现象）；本技能 references/ 内有摘录")

    return checks


def print_report(checks: list[dict], app: str) -> None:
    print("=" * 74)
    print(" 实验机环境体检 · focus-monopoly")
    print("=" * 74)
    print(f" 解释器   {sys.version.split()[0]}   {sys.executable}")
    print(f" 项目目录 {app}")
    print("-" * 74)
    for c in checks:
        print(f" {MARK[c['level']]} {_pad(c['title'], 16)}{c['detail']}")
        if c.get("hint"):
            for ln in str(c["hint"]).splitlines():
                print(f"          | {ln}")
    print("-" * 74)

    fails = [c for c in checks if c["level"] == FAIL]
    warns = [c for c in checks if c["level"] == WARN]
    verdict = "可以往下走" if not fails else "先解决下面的阻塞项，别急着接设备"
    print(f" 结论  {verdict}（阻塞 {len(fails)} 项 / 提醒 {len(warns)} 项）")
    print()
    print(" 下一步（命令都约定在项目目录里执行）")
    print(f'   cd "{app}"')
    if fails:
        hint = str(fails[0].get("hint") or fails[0]["detail"]).strip().splitlines()
        for ln in hint[:4]:
            print("   " + ln)
    else:
        print(f"   {self_cmd(app)} smoke      # 启动 8 秒，验证数据源确实是它")
        print(f"   {pycmd()} run.py          # 手动启动并打开浏览器")


def cmd_check(args) -> int:
    app = require_app(args.app_dir)
    checks = run_checks(app, fix=args.fix, fast=args.fast, allow_net=not args.no_net)

    if args.json:
        fails = [c for c in checks if c["level"] == FAIL]
        print(json.dumps({
            "app_dir": app,
            "python": {"exe": sys.executable, "version": "%d.%d.%d" % sys.version_info[:3]},
            "checks": checks,
            "summary": {
                "ok": len([c for c in checks if c["level"] == OK]),
                "warn": len([c for c in checks if c["level"] == WARN]),
                "fail": len(fails),
            },
            "blocked": bool(fails),
        }, ensure_ascii=False, indent=2))
    else:
        print_report(checks, app)

    return 1 if any(c["level"] == FAIL for c in checks) else 0


# --------------------------------------------------------------------------- #
# smoke：真启动一次，拿 /api/state 当证据
# --------------------------------------------------------------------------- #
def _resolve_config(app: str, raw: str | None) -> str | None:
    if not raw:
        return None
    path = raw if os.path.isabs(raw) else os.path.abspath(raw)
    if os.path.exists(path):
        return path
    alt = os.path.join(app, raw)
    return alt if os.path.exists(alt) else path


def _event_texts(state: dict, kind: str | None = None) -> list[str]:
    out = []
    for ev in state.get("events") or []:
        if not isinstance(ev, dict):
            continue
        if kind and ev.get("kind") != kind:
            continue
        txt = ev.get("text")
        if txt:
            out.append(str(txt))
    return out


def cmd_smoke(args) -> int:
    app = require_app(args.app_dir)
    cfg_path = _resolve_config(app, args.config)
    port = int(args.port) if args.port else pick_free_port()

    cmd = [sys.executable, "run.py", "--no-open", "--port", str(port)]
    if cfg_path:
        cmd += ["--config", cfg_path]

    # 先自己校验 JSON：新手最常见的错是末尾多逗号，服务端的 traceback 太吓人
    cand = cfg_path or os.path.join(app, "backend", "config", "local.json")
    if os.path.exists(cand):
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                json.load(fh)
        except Exception as exc:  # noqa: BLE001
            msg = (f"配置文件不是合法 JSON：{cand}（{type(exc).__name__}: {exc}）\n"
                   "常见原因：最后一个字段后多了逗号、用了中文引号“”、写了注释。改好再跑。")
            if args.json:
                print(json.dumps({"verdict": "FAIL", "problems": [msg]},
                                 ensure_ascii=False, indent=2))
            else:
                print(msg)
            return 1

    proc = subprocess.Popen(cmd, cwd=app, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace", env=child_env())
    lines: list[str] = []

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line.rstrip())

    threading.Thread(target=pump, daemon=True).start()

    state = None
    warns: list[str] = []          # 服务端 warning 事件（回退原因就在这里）
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < args.wait:
            if proc.poll() is not None:
                break
            st = read_state(port)
            if st and int(st.get("version", 0)) >= 2:
                state = st
                break
            time.sleep(0.2)

        if state is not None:
            warns.extend(_event_texts(state, kind="warn"))

        samples: list[dict] = []
        if state is not None:
            deadline = time.monotonic() + args.seconds
            while time.monotonic() < deadline and proc.poll() is None:
                st = read_state(port)
                if st:
                    state = st
                    eeg = st.get("eeg") or {}
                    samples.append({
                        "ts": st.get("ts"),
                        "a": eeg.get("a"),
                        "ei": eeg.get("ei"),
                        "sqi": eeg.get("sqi"),
                    })
                    warns.extend(_event_texts(st, kind="warn"))
                time.sleep(0.25)
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    # ---- 判定 ----
    problems: list[str] = []
    warnings: list[str] = []
    mode = "simulator"
    cfg, _src, _err = effective_config(app)
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                mode = str(json.load(fh).get("device", {}).get("mode", "simulator")).lower()
        except Exception:  # noqa: BLE001
            pass
    else:
        mode = str(cfg.get("device", {}).get("mode", "simulator")).lower()

    name = ""
    kind = ""
    if state is None:
        problems.append(f"{args.wait:.0f} 秒内服务没起来（端口 {port}）")
        tail = [ln for ln in lines if ln.strip()][-8:]
        if tail:
            problems.append("服务端输出：" + " | ".join(tail))
    else:
        dev = state.get("device") or {}
        name = str(dev.get("name") or "")
        kind = str(dev.get("kind") or "")

        want = EXPECT_SOURCE.get(mode, "simulator")
        if name.startswith(want):
            pass
        elif name.startswith("simulator") and mode != "simulator":
            problems.append(f"请求的是 {mode}，实际回退到了 {name}")
        else:
            warnings.append(f"配置 mode={mode}，实际数据源 {name}（预期前缀 {want}）")

        for txt in dict.fromkeys(warns):
            problems.append("服务端警告：" + _short(txt, 160))

        a_vals = [s["a"] for s in samples if isinstance(s.get("a"), (int, float))]
        ei_vals = [s["ei"] for s in samples if isinstance(s.get("ei"), (int, float))]
        q_vals = [s["sqi"] for s in samples if isinstance(s.get("sqi"), (int, float))]

        if kind == "raw":
            if len(ei_vals) < max(2, len(samples) // 2):
                problems.append(
                    f"原始信号链没产出有效 EI（{len(ei_vals)}/{len(samples)} 个样本有值）"
                )
        if a_vals:
            if max(a_vals) - min(a_vals) < 0.05:
                warnings.append(f"专注度完全没变化（恒为 {a_vals[0]}）")
            if all(v <= 0.5 for v in a_vals):
                warnings.append("专注度一直贴底（0）——锚点偏低或静息段不干净")
            if all(v >= 99.5 for v in a_vals):
                warnings.append("专注度一直贴顶（100）——锚点跨度太小")
        if q_vals and (sum(q_vals) / len(q_vals)) < 40:
            warnings.append(f"平均 SQI {sum(q_vals) / len(q_vals):.0f} < 40，电极接触差或有伪迹")

    verdict = "PASS" if not problems else "FAIL"

    if args.json:
        print(json.dumps({
            "verdict": verdict,
            "mode": mode,
            "config": cfg_path,
            "port": port,
            "device": {"name": name, "kind": kind},
            "samples": samples,
            "problems": problems,
            "warnings": warnings,
            "server_log_tail": [ln for ln in lines if ln.strip()][-12:],
        }, ensure_ascii=False, indent=2))
        return 0 if verdict == "PASS" else 1

    print("=" * 74)
    print(" 冒烟测试 · 真启动一次服务，看它自己报什么")
    print("=" * 74)
    print(f" 配置   {cfg_path or '默认（backend/config/local.json 若存在则自动加载）'}")
    print(f" 端口   {port}    观测 {args.seconds:.0f} 秒")
    print("-" * 74)
    if state is not None:
        print(f" 数据源 {name}   kind={kind}   预期前缀 {EXPECT_SOURCE.get(mode, '?')}")
        print()
        print(" " + _rjust("t(s)", 8) + _rjust("专注度", 9) + _rjust("EI", 10) + _rjust("SQI", 7))
        for s in samples[:24]:
            ei = s.get("ei")
            ei_txt = "---" if ei is None else f"{ei:.3f}"
            print(" " + _rjust(f"{s.get('ts') or 0:.2f}", 8)
                  + _rjust(f"{s.get('a') or 0:.1f}", 9)
                  + _rjust(ei_txt, 10)
                  + _rjust(f"{s.get('sqi') or 0:.1f}", 7))
        if len(samples) > 24:
            print(f" … 另 {len(samples) - 24} 个样本")
    print("-" * 74)
    for w in warnings:
        print(f" [WARN] {w}")
    for p in problems:
        print(f" [FAIL] {p}")
    print(f" 结论  {verdict}")
    if verdict == "PASS":
        print("       这不只是「没报错」：服务确实起来了、数据源确实是它，样本也确实在动。")
    else:
        print("       失败分支见 references/troubleshooting.md 的 B 节「冒烟测试失败」。")
        tail = [ln for ln in lines if ln.strip()][-6:]
        if tail:
            print("       服务端最后几行：")
            for ln in tail:
                print("         | " + ln)
    return 0 if verdict == "PASS" else 1


# --------------------------------------------------------------------------- #
# anchor：BDF → 锚点 → local.json
# --------------------------------------------------------------------------- #
def cmd_anchor(args) -> int:
    app = require_app(args.app_dir)

    bdf = os.path.abspath(os.path.expanduser(args.bdf))
    if not os.path.exists(bdf) and not os.path.isabs(args.bdf):
        alt = os.path.join(app, args.bdf)
        if os.path.exists(alt):
            bdf = alt
    if not os.path.exists(bdf):
        die(f"BDF 文件不存在：{bdf}\n路径含中文时用正斜杠，例如 D:/录制/xxx.bdf")

    sys.path.insert(0, app)
    try:
        from backend.tools.probe_bdf import analyze, anchor_stats
        from backend.processing.normalize import Normalizer
    except Exception as exc:  # noqa: BLE001
        die(f"依赖没装好，先跑 check --fix。原因：{type(exc).__name__}: {exc}")

    print("=" * 74)
    print(" 锚点标定 · 读一段「静息 + 专注」的 BDF")
    print("=" * 74)
    print(f" 文件 {bdf}")
    print(f" 静息段 前 {args.rest:.0f} 秒")
    print("-" * 74)

    try:
        res = analyze(bdf, max_seconds=args.max_seconds)
    except Exception as exc:  # noqa: BLE001
        die(f"读取失败：{type(exc).__name__}: {exc}\n"
            "若这是厂商软件产出的文件，多半是文件头不规范或文件被截断——把文件交给维护者，\n"
            "不要在错的文件上继续调锚点。先用 data/test_rest_focus.bdf 验证链路本身是好的：\n"
            "  python -m backend.tools.probe_bdf --path data/test_rest_focus.bdf --rest 60")

    meta = res["meta"]
    labels = [str(x) for x in meta["labels"]]
    print(f" 通道   {', '.join(labels) or '(无)'}")
    print(f" 采样率 {meta['fs']:.1f} Hz    时长 {meta['duration']:.1f} s"
          f"    有效样本 {sum(1 for r in res['rows'] if r[2] == r[2])}/{len(res['rows'])}")
    print("-" * 74)

    problems: list[str] = []
    if "F3" not in labels or "F4" not in labels:
        problems.append(
            f"通道里没有 F3/F4（当前 {labels}）。本项目默认用额区 F3/F4 算 EI，"
            "通道名不对时要先修 BDF 头的 label，而不是调锚点"
        )
    if meta["duration"] < args.rest + 20:
        problems.append(f"总时长 {meta['duration']:.0f}s 太短，静息 {args.rest:.0f}s 之后不足 20s 专注段")
    if meta["fs"] <= 0:
        problems.append("采样率读成 0，BDF 头损坏或不是标准 BDF")

    st = anchor_stats(res["rows"], args.rest)
    if st is None:
        die("静息段/专注段各自的有效样本不足 8 个（坏窗太多）。\n"
            "先解决信号质量：电极阻抗、导电膏、受试者是否在动。这条不能靠调参数绕过。")

    gap = st["ei_focus"] - st["ei_rest"]
    ei_rest = st["ei_rest"] - args.margin
    ei_focus = st["ei_focus"] + args.margin
    sd_rest = max(st["sd_rest"], 0.05)
    sd_focus = max(st["sd_focus"], 0.05)

    print(f" 静息段 EI 中位数 {st['ei_rest']:+.3f}  标准差 {st['sd_rest']:.3f}"
          f"（{st['n_rest']} 样本）")
    print(f" 专注段 EI 中位数 {st['ei_focus']:+.3f}  标准差 {st['sd_focus']:.3f}"
          f"（{st['n_focus']} 样本）")
    print(f" 两者差距        {gap:+.3f}")
    print()

    if gap < 0.15:
        problems.append(
            f"静息与专注的 EI 差距只有 {gap:+.3f}（< 0.15），这组锚点不可靠。"
            "按概率排查：专注任务太轻松 > 导联位置偏 > 受试者状态差"
        )

    # 用这组锚点回放一遍，看分数落在哪 —— 比看 EI 直观得多
    nz = Normalizer(ei_rest=ei_rest, ei_focus=ei_focus,
                    sd_rest=sd_rest, sd_focus=sd_focus, calibrated=True)
    rest_scores, focus_scores = [], []
    for t, _a, ei, _q in res["rows"]:
        if ei != ei:  # nan
            continue
        s = nz.to_score(ei)
        (rest_scores if t < args.rest else focus_scores).append(s)

    def _med(xs: list[float]) -> float:
        xs = sorted(xs)
        return xs[len(xs) // 2] if xs else float("nan")

    def _pct(xs: list[float], pred) -> float:
        return 100.0 * sum(1 for x in xs if pred(x)) / len(xs) if xs else 0.0

    if rest_scores and focus_scores:
        enter, exit_ = cfg_enter(app), cfg_exit(app)
        above = _pct(focus_scores, lambda x: x >= enter)
        false_alarm = _pct(rest_scores, lambda x: x >= enter)
        print(f" 预计分数  静息 中位 {_med(rest_scores):.0f}"
              f"（贴底 {_pct(rest_scores, lambda x: x <= 0.5):.0f}%）"
              f"   专注 中位 {_med(focus_scores):.0f}"
              f"（贴顶 {_pct(focus_scores, lambda x: x >= 99.5):.0f}%）")
        print(f" 过阈情况  专注段 {above:.0f}% 的样本能越过 θ进 {enter:.0f}"
              f"（θ出 {exit_:.0f}）；静息段误触发 {false_alarm:.0f}%")
        if _pct(rest_scores, lambda x: x <= 0.5) > 30:
            problems.append("静息段有超过 30% 的样本贴底，锚点偏低：试 --margin 0.2 再跑一次")
        if above < 50:
            problems.append(
                f"专注段只有 {above:.0f}% 的样本越过 θ进 {enter:.0f}，游戏里会「经常不亮」。"
                "先重录更专注的段落；确认数据没问题后再把 threshold.default_enter 调低 5-10"
            )
        if false_alarm > 20:
            problems.append(
                f"静息段有 {false_alarm:.0f}% 的样本越过 θ进 {enter:.0f}，坐着不动也会开始检定。"
                "优先调高 threshold.default_enter，或检查静息段是否真的放松"
            )

    print("-" * 74)

    payload = {
        "device": {
            "mode": "bdf",
            "bdf_path": bdf.replace("\\", "/"),
            "bdf_speed": float(args.speed),
        },
        "processing": {
            "ei_rest": round(ei_rest, 3),
            "ei_focus": round(ei_focus, 3),
            "sd_rest": round(sd_rest, 3),
            "sd_focus": round(sd_focus, 3),
        },
    }
    if args.keep_mode:
        payload["device"].pop("mode", None)

    local = os.path.join(app, "backend", "config", "local.json")
    merged: dict = {}
    if os.path.exists(local):
        try:
            with open(local, "r", encoding="utf-8") as fh:
                merged = json.load(fh)
        except Exception as exc:  # noqa: BLE001
            die(f"现有 local.json 不是合法 JSON，先修它：{type(exc).__name__}: {exc}")
    deep_merge(merged, payload)
    merged.setdefault("_note", "由 lab.py anchor 生成：BDF 回放 + 实测锚点；个人参数放这里，别改 default.json")

    if args.dry_run:
        print(" 只预览，不写文件（--dry-run）。将写入 local.json 的内容：")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        os.makedirs(os.path.dirname(local), exist_ok=True)
        if os.path.exists(local):
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = f"{local}.bak-{stamp}"
            shutil.copy2(local, bak)
            print(f" 旧配置已备份  {os.path.basename(bak)}")
        with open(local, "w", encoding="utf-8") as fh:
            json.dump(merged, fh, ensure_ascii=False, indent=2)
        print(f" 已写入        {local}")

    print()
    for p in problems:
        print(f" [WARN] {p}")
    print(f" 结论  {'锚点可用' if not problems else '锚点写好了，但有保留意见（见上）'}")
    print()
    print(" 下一步（在项目目录执行）：")
    print(f"   {self_cmd(app)} smoke")
    print("   期望：数据源 replay:bdf、不按键专注度自己动、SQI > 60")
    return 0


def cfg_enter(app: str) -> float:
    cfg, _s, _e = effective_config(app)
    try:
        return float(cfg.get("thresholds", {}).get("default_enter", 60.0))
    except Exception:  # noqa: BLE001
        return 60.0


def cfg_exit(app: str) -> float:
    cfg, _s, _e = effective_config(app)
    try:
        return float(cfg.get("thresholds", {}).get("default_exit", 50.0))
    except Exception:  # noqa: BLE001
        return 50.0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--app-dir", default=argparse.SUPPRESS,
                        help="focus-monopoly 目录（默认自动向上查找）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="输出机读 JSON")

    ap = argparse.ArgumentParser(
        prog="lab.py",
        description="实验机一键工具：check 环境体检 / smoke 冒烟 / anchor 锚点标定",
        parents=[common],
    )
    sub = ap.add_subparsers(dest="cmd")

    c = sub.add_parser("check", parents=[common], help="环境体检（默认子命令）")
    c.add_argument("--fix", action="store_true", help="缺依赖时自动 pip install")
    c.add_argument("--fast", action="store_true", help="跳过内置自检（省 5-10 秒）")
    c.add_argument("--no-net", action="store_true", help="不尝试换源/联网安装")

    s = sub.add_parser("smoke", parents=[common], help="启动服务并从 /api/state 取证据")
    s.add_argument("--config", default=None, help="指定配置文件（相对路径按当前目录/项目目录解析）")
    s.add_argument("--port", type=int, default=0, help="默认自动挑空闲端口")
    s.add_argument("--seconds", type=float, default=8.0, help="观测时长（默认 8 秒）")
    s.add_argument("--wait", type=float, default=25.0, help="等服务起来的超时（默认 25 秒）")

    a = sub.add_parser("anchor", parents=[common], help="BDF → 锚点 → local.json")
    a.add_argument("--bdf", required=True, help="BDF 文件绝对路径")
    a.add_argument("--rest", type=float, default=60.0, help="前 N 秒是静息段（默认 60）")
    a.add_argument("--speed", type=float, default=1.0, help="写入 bdf_speed（默认 1.0，验收别加速）")
    a.add_argument("--margin", type=float, default=0.0, help="锚点外扩量，贴底/贴顶时试 0.2")
    a.add_argument("--dry-run", action="store_true", help="只预览，不写 local.json")
    a.add_argument("--keep-mode", action="store_true", help="不改 device.mode")
    a.add_argument("--max-seconds", type=float, default=None, help="只分析前 N 秒")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    if not hasattr(args, "app_dir"):
        args.app_dir = None

    cmd = args.cmd or "check"
    if cmd == "check":
        if not hasattr(args, "fix"):
            args.fix, args.fast, args.no_net = False, False, False
        return cmd_check(args)
    if cmd == "smoke":
        return cmd_smoke(args)
    if cmd == "anchor":
        return cmd_anchor(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        raise SystemExit(130)
