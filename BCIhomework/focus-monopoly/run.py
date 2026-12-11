#!/usr/bin/env python3
"""启动入口。

    python run.py                    启动并自动打开浏览器
    python run.py --no-open          只启动服务
    python run.py --port 9000        换端口（网页端口，不是数据转发端口）
    python run.py --mode forward --fwd-port 20000
                                     接厂商软件「数据转发」
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend import settings          # noqa: E402
from backend.app import serve        # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="专注力大富翁 demo")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--port", type=int, default=None, help="覆盖端口")
    ap.add_argument("--config", default=None, help="额外配置文件路径")
    ap.add_argument("--mode", default=None,
                    help="覆盖数据源：simulator / bdf / hid / forward / lsl")
    ap.add_argument("--fwd-port", type=int, default=None,
                    help="数据转发监听端口（与厂商软件里填的一致）")
    ap.add_argument("--fwd-proto", default=None, choices=["auto", "tcp", "udp"],
                    help="数据转发协议；默认 auto（TCP/UDP 同时监听）")
    ap.add_argument("--fwd-host", default=None, help="监听地址，默认 127.0.0.1")
    ap.add_argument("--fwd-byteorder", default=None, choices=["auto", "little", "big"],
                    help="24 位采样字节序；默认按信号自证")
    ap.add_argument("--fwd-wait", type=float, default=None,
                    help="启动时等厂商软件连上的秒数")
    ap.add_argument("--lsl-name", default=None,
                    help="订阅指定名字的 LSL 流；不给则取第一个 type=EEG 的流")
    ap.add_argument("--lsl-unit", default=None, help="LSL 单位：uV / mV / V")
    args = ap.parse_args()

    cfg = settings.load(args.config)
    if args.port:
        cfg["server"]["port"] = args.port
    if args.mode:
        cfg["device"]["mode"] = args.mode
    if args.fwd_port is not None:
        cfg["device"]["forward_port"] = int(args.fwd_port)
    if args.fwd_proto:
        cfg["device"]["forward_proto"] = args.fwd_proto
    if args.fwd_host:
        cfg["device"]["forward_host"] = args.fwd_host
    if args.fwd_byteorder:
        cfg["device"]["forward_byteorder"] = args.fwd_byteorder
    if args.fwd_wait is not None:
        cfg["device"]["forward_wait_s"] = float(args.fwd_wait)
    if args.lsl_name:
        cfg["device"]["lsl_name"] = args.lsl_name
    if args.lsl_unit:
        cfg["device"]["lsl_unit"] = args.lsl_unit
    serve(cfg, open_browser=not args.no_open)


if __name__ == "__main__":
    main()
