"""启动网页工作台。

用法：
    python run_web.py                # 默认 http://127.0.0.1:8000
    python run_web.py --port 9000

只绑 127.0.0.1：配置里有 SESSDATA 登录凭证，不要暴露到局域网。
"""
from __future__ import annotations

import argparse
import sys

import uvicorn

from bili2text import PRODUCT_NAME, __version__

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except AttributeError:
    pass


def main() -> None:
    p = argparse.ArgumentParser(description=f"{PRODUCT_NAME} 多平台数据处理工作台")
    p.add_argument("--version", action="version", version=f"{PRODUCT_NAME} {__version__}")
    p.add_argument("--host", default="127.0.0.1",
                   help="默认只绑本机，改 0.0.0.0 会让局域网都能访问（有泄露 SESSDATA 风险）")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()

    print(f"{PRODUCT_NAME}：http://{args.host}:{args.port}  （Ctrl+C 退出）")
    uvicorn.run("webapp.app:app", host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
