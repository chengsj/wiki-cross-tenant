#!/usr/bin/env python3
"""跨租户迁移控制台 · 入口

    python sync-console.py                 # 起服务并自动打开浏览器
    python sync-console.py --port 8790     # 换端口
    python sync-console.py --no-browser    # 不自动开浏览器（远程/无头环境）
    python sync-console.py --demo          # 用构造数据跑，不碰真实 state/

只监听 127.0.0.1。启动后会打印一条带 ?t=<令牌> 的地址——必须用那条地址打开，
直接访问根路径会被 API 层拒绝（这是防「本机其他进程往端口发 POST」的一道）。
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "console"))

from console import server as console_server      # noqa: E402
from console import lark as lark_mod              # noqa: E402
from console import store as store_mod            # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="跨租户迁移控制台（本地 Web）")
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址，默认 127.0.0.1（只允许回环，不建议改）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--state-dir", default="",
                    help="事实文件目录，默认仓库下的 state/（换库/多环境时用）")
    ap.add_argument("--demo", action="store_true",
                    help="演示模式：事实文件取自 state/demo，启动时自动生成")
    args = ap.parse_args()

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"拒绝启动：只允许监听回环地址（当前 {args.host}）。")
        print("这个进程会经手 App Secret，不能暴露到局域网。")
        return 2

    demo = args.demo
    if demo:
        from console import demo as demo_mod
        out_dir = os.path.join(ROOT, "state", "demo")
        # 每次启动重建：演示数据要跟「今天」对得上，否则时间列全是几个月前
        demo_mod.write(out_dir)
        store_mod.set_state_dir(out_dir)
        print(f"\n  已生成演示数据：{out_dir}")
    elif args.state_dir:
        store_mod.set_state_dir(args.state_dir)

    try:
        lark_mod.ensure_path()
        lark_mod.cli_version()
    except lark_mod.LarkCliUnavailable as e:
        print(f"警告：{e}")
        print("服务仍会启动，但账号相关操作会失败。请安装 lark-cli 或设置 LARK_CLI 环境变量。")

    console_server.serve(host=args.host, port=args.port,
                         open_browser=not args.no_browser, demo=demo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
