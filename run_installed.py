"""启动并识别当前安装自己的本机工作台。"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import webbrowser

from bili2text import PRODUCT_NAME, __version__
from bili2text.storage import StateBusyError, atomic_write, project_lock

APP = Path(__file__).resolve().parent
WORKSPACE = APP.parent / "workspace"
START_TIMEOUT = 45
IDENTITY_PATH = "/api/installed/identity"


def _proof(secret: str, challenge: str) -> str:
    return hmac.new(secret.encode("ascii"), challenge.encode("ascii"), hashlib.sha256).hexdigest()


def _ready_url(state_path: Path) -> str | None:
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        port, secret = state["port"], state["secret"]
        if (state["app"] != str(APP) or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(secret, str)):
            return None
        challenge = secrets.token_hex(16)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            conn.request("GET", f"{IDENTITY_PATH}?challenge={challenge}")
            response = conn.getresponse()
            if response.status == 200 and hmac.compare_digest(
                response.read(65), _proof(secret, challenge).encode("ascii")
            ):
                return f"http://127.0.0.1:{port}"
        finally:
            conn.close()
    except (OSError, KeyError, ValueError, TypeError, http.client.HTTPException):
        pass
    return None


def _start(state_path: Path) -> str:
    found = _ready_url(state_path)
    if found:
        return found
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    log_path = WORKSPACE / "workbench.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [str(python), str(APP / "run_installed.py"), "--serve"],
            cwd=WORKSPACE, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    deadline = time.monotonic() + START_TIMEOUT
    while process.poll() is None and time.monotonic() < deadline:
        found = _ready_url(state_path)
        if found:
            return found
        time.sleep(0.15)
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=5)
    raise RuntimeError(f"工作台启动失败。请查看 {log_path}")


def ensure_workbench() -> str:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    state_path = WORKSPACE / "workbench.json"
    deadline = time.monotonic() + START_TIMEOUT + 7
    while True:
        try:
            with project_lock(WORKSPACE / "workbench-start"):
                return _start(state_path)
        except StateBusyError:
            if time.monotonic() >= deadline:
                raise RuntimeError("等待另一个工作台启动超时") from None
            time.sleep(0.15)


def _serve() -> None:
    os.environ["BILI2TEXT_WORKSPACE"] = str(WORKSPACE)
    os.environ["HF_HUB_CACHE"] = str(WORKSPACE / "models-hf")
    if (APP / "runtime" / "node.exe").is_file():
        os.environ["PATH"] = str(APP / "runtime") + os.pathsep + os.environ.get("PATH", "")
    from fastapi import HTTPException
    from fastapi.responses import PlainTextResponse
    import uvicorn
    from webapp.app import app

    secret = secrets.token_hex(32)

    @app.get(IDENTITY_PATH, include_in_schema=False)
    async def identity(challenge: str):
        if len(challenge) != 32 or any(c not in "0123456789abcdef" for c in challenge):
            raise HTTPException(status_code=400, detail="无效的校验参数")
        return PlainTextResponse(_proof(secret, challenge))

    with project_lock(WORKSPACE / "workbench-server"), socket.socket() as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        state_path = WORKSPACE / "workbench.json"
        atomic_write(state_path, json.dumps({"app": str(APP), "port": port, "secret": secret}))
        try:
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                                   access_log=False, proxy_headers=False))
            server.run(sockets=[listener])
        finally:
            state_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=f"启动已安装的 {PRODUCT_NAME}")
    parser.add_argument("--version", action="version", version=f"{PRODUCT_NAME} {__version__}")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--open", action="store_true")
    mode.add_argument("--no-browser", action="store_true", help="启动并输出当前实例地址")
    mode.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        _serve()
        return
    try:
        url = ensure_workbench()
        if args.no_browser:
            print(url)
        elif not webbrowser.open(url):
            raise RuntimeError(f"请在浏览器访问 {url}")
    except Exception as exc:
        if args.no_browser or os.name != "nt":
            raise
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(exc), PRODUCT_NAME, 0x10)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
