#!/usr/bin/env python
"""轻壳 App 启动器：后台拉起本地工作台服务，并用独立窗口打开。

用法：
    python scripts/launch_app.py [--port 8765] [--no-browser] [--url-path /]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from dataclasses import replace
from pathlib import Path

from app_config import AppConfig, load_config

PING_TIMEOUT = 1.0
START_TIMEOUT = 15.0
PING_INTERVAL = 0.5


def ping(port: int) -> bool:
    """探测本地工作台是否已就绪。"""
    url = f"http://127.0.0.1:{port}/api/ping"
    try:
        with urllib.request.urlopen(url, timeout=PING_TIMEOUT) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
            return payload.get("status") == "ok"
    except Exception:
        return False


def _server_python() -> Path:
    """Windows 下优先使用 pythonw.exe，避免弹出控制台窗口。"""
    executable = Path(sys.executable)
    if sys.platform == "win32":
        pythonw = executable.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return executable


def ensure_server(cfg: AppConfig) -> bool:
    """确保工作台服务在运行；未运行时以无窗口后台方式启动并轮询。"""
    if ping(cfg.port):
        return True

    log_dir = cfg.project_root / ".tmp" / "app"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "server.log"

    command = [
        str(_server_python()),
        str(cfg.project_root / "scripts" / "flow_workbench.py"),
        "serve",
        "--port",
        str(cfg.port),
    ]

    popen_kwargs: dict[str, object] = {}
    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        with open(log_path, "ab") as log_file:
            log_file.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 启动服务：{' '.join(command)}\n".encode("utf-8"))
            log_file.flush()
            subprocess.Popen(
                command,
                cwd=str(cfg.project_root),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                **popen_kwargs,  # type: ignore[arg-type]
            )
    except OSError as exc:
        print(f"服务启动失败：{exc}", file=sys.stderr)
        return False

    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if ping(cfg.port):
            return True
        time.sleep(PING_INTERVAL)

    print(f"服务启动超时（{START_TIMEOUT:.0f}s），请查看日志：{log_path}", file=sys.stderr)
    return False


def _windows_browser_candidates() -> list[Path]:
    roots = [
        os.environ.get("PROGRAMFILES"),
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    relative_paths = [
        r"Microsoft\Edge\Application\msedge.exe",
        r"Google\Chrome\Application\chrome.exe",
        r"Chromium\Application\chrome.exe",
        r"BraveSoftware\Brave-Browser\Application\brave.exe",
    ]
    candidates: list[Path] = []
    for root in roots:
        if not root:
            continue
        candidates.extend(Path(root) / relative for relative in relative_paths)
    return candidates


def _macos_browser_candidates() -> list[Path]:
    return [
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
    ]


def find_browser(cfg: AppConfig) -> str | None:
    """按 BROWSER_BIN、平台常见安装路径、PATH 的顺序查找浏览器。"""
    if cfg.browser_bin:
        candidate = Path(cfg.browser_bin).expanduser()
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(cfg.browser_bin)
        if found:
            return found

    if sys.platform == "win32":
        candidates = _windows_browser_candidates()
    elif sys.platform == "darwin":
        candidates = _macos_browser_candidates()
    else:
        candidates = []

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def build_parser(default_port: int) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动爆款复刻工作台（轻壳 App）")
    parser.add_argument("--port", type=int, default=default_port, help=f"服务端口（默认 {default_port}）")
    parser.add_argument("--no-browser", action="store_true", help="只拉起服务，不打开浏览器")
    parser.add_argument("--url-path", default="/", help="打开的相对路径（默认 /）")
    return parser


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()
    args = build_parser(cfg.port).parse_args(argv)

    if not 1 <= args.port <= 65535:
        print(f"--port 非法：{args.port}，应在 1-65535 之间。", file=sys.stderr)
        return 2

    cfg = replace(cfg, port=args.port)
    url_path = args.url_path if args.url_path.startswith("/") else f"/{args.url_path}"
    url = f"http://127.0.0.1:{cfg.port}{url_path}"

    if not ensure_server(cfg):
        return 1

    print(f"工作台已就绪：{url}")
    if args.no_browser:
        print("已跳过浏览器打开（--no-browser）。")
        return 0

    browser = find_browser(cfg)
    if browser:
        try:
            subprocess.Popen(
                [browser, f"--app={url}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(f"已用独立窗口打开：{browser}")
            return 0
        except OSError as exc:
            print(f"独立窗口启动失败，回退系统默认浏览器：{exc}", file=sys.stderr)

    webbrowser.open(url)
    print("已调用系统默认浏览器打开。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
