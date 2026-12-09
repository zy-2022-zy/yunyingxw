"""启动独立的 Chrome，并通过其用户资料目录恢复本机 CDP 连接。"""

import asyncio
import re
import subprocess
from contextlib import suppress
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from playwright.async_api import Browser, Error as PlaywrightError

from app.core.browser import browser_manager


def read_endpoint(profile: Path) -> str | None:
    try:
        port, browser_id = (profile / "DevToolsActivePort").read_text(encoding="ascii").splitlines()
    except (OSError, ValueError):
        return None
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        return None
    if not re.fullmatch(r"/devtools/browser/[0-9a-fA-F-]{36}", browser_id):
        return None
    return f"ws://127.0.0.1:{port}{browser_id}"


async def reconnect_browser(profile: Path, endpoint: str | None = None) -> Browser | None:
    current = read_endpoint(profile)
    if current is None or (endpoint is not None and current != endpoint):
        return None
    try:
        return await browser_manager.connect_manual_browser(current)
    except PlaywrightError:
        return None


def _launch_process(profile: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [
            browser_manager._find_chrome(),
            f"--user-data-dir={profile}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )


async def launch_browser(profile: Path, label: str) -> tuple[Browser, str]:
    profile.mkdir(parents=True, exist_ok=True)
    previous = read_endpoint(profile)
    if previous:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", urlsplit(previous).port), timeout=1
            )
        except (OSError, TimeoutError):
            pass
        else:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            raise RuntimeError(f"{label}已在运行，请先结束现有会话后再打开。")

    process = _launch_process(profile)
    deadline = monotonic() + 15
    try:
        while monotonic() < deadline:
            endpoint = read_endpoint(profile)
            if endpoint and endpoint != previous:
                browser = await reconnect_browser(profile, endpoint)
                if browser is not None:
                    return browser, endpoint
            if process.poll() is not None:
                break
            await asyncio.sleep(0.15)
        raise RuntimeError(f"未能连接{label}，请检查专用浏览器窗口是否仍在使用。")
    except BaseException:
        if process.poll() is None:
            with suppress(OSError, subprocess.TimeoutExpired):
                process.terminate()
                await asyncio.to_thread(process.wait, 5)
        raise
