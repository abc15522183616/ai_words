"""启动本地 Web 工作台，并在服务就绪后自动打开浏览器。"""

from __future__ import annotations

import argparse
import threading
import webbrowser

import uvicorn

from web.server import app

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def _valid_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口必须是 1~65535 的整数") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须是 1~65535 的整数")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动词境 · AI 英语词汇工作台")
    parser.add_argument(
        "--port",
        type=_valid_port,
        default=DEFAULT_PORT,
        help=f"监听端口（默认 {DEFAULT_PORT}）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="启动后不自动打开浏览器",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    url = f"http://{DEFAULT_HOST}:{args.port}"
    browser_timer: threading.Timer | None = None
    if not args.no_browser:
        # 给 Uvicorn 一秒完成绑定，再把浏览器引到本地工作台。
        browser_timer = threading.Timer(1.0, webbrowser.open, args=(url,))
        browser_timer.daemon = True
        browser_timer.start()
    try:
        uvicorn.run(app, host=DEFAULT_HOST, port=args.port)
    finally:
        if browser_timer is not None:
            browser_timer.cancel()


if __name__ == "__main__":
    main()
