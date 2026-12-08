"""独立启动北京移动 Chrome，支持服务重启后通过本机端口重新连接。"""

import asyncio
import re
import subprocess
from contextlib import suppress
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from playwright.async_api import Browser, Error as PlaywrightError

from app.config import settings
from app.core.browser import browser_manager


def browser_profile() -> Path:
    profile = settings.beijing_mobile_browser_user_data_dir.expanduser().resolve()
    if profile == Path(settings.browser_user_data_dir).expanduser().resolve():
        raise ValueError("北京移动与广东移动必须使用不同的 Chrome 配置目录。")
    return profile


def _read_endpoint(profile: Path) -> str | None:
    try:
        port, browser_id = (profile / "DevToolsActivePort").read_text(encoding="ascii").splitlines()
    except (OSError, ValueError):
        return None
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        return None
    if not re.fullmatch(r"/devtools/browser/[0-9a-fA-F-]{36}", browser_id):
        return None
    return f"ws://127.0.0.1:{port}{browser_id}"


async def reconnect_browser(endpoint: str) -> Browser | None:
    if _read_endpoint(browser_profile()) != endpoint:
        return None
    try:
        return await browser_manager.connect_manual_browser(endpoint)
    except PlaywrightError:
        return None


def _launch_chrome(profile: Path) -> subprocess.Popen:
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


async def launch_browser() -> tuple[Browser, str]:
    profile = browser_profile()
    profile.mkdir(parents=True, exist_ok=True)
    previous = _read_endpoint(profile)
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
            raise RuntimeError("北京移动专用 Chrome 已在运行，请先结束现有会话后再打开。")

    process = _launch_chrome(profile)
    deadline = monotonic() + 15
    try:
        while monotonic() < deadline:
            endpoint = _read_endpoint(profile)
            if endpoint and endpoint != previous:
                try:
                    browser = await browser_manager.connect_manual_browser(endpoint)
                except PlaywrightError:
                    pass
                else:
                    return browser, endpoint
            if process.poll() is not None:
                break
            await asyncio.sleep(0.15)
        raise RuntimeError("未能连接北京移动专用 Chrome，请检查专用浏览器窗口是否仍在使用。")
    except BaseException:
        if process.poll() is None:
            with suppress(OSError, subprocess.TimeoutExpired):
                process.terminate()
                await asyncio.to_thread(process.wait, 5)
        raise


async def close_browser(browser: Browser) -> None:
    disconnected = asyncio.Event()
    browser.once("disconnected", lambda *_: disconnected.set())
    try:
        connection = await browser.new_browser_cdp_session()
        await connection.send("Browser.close")
    except PlaywrightError:
        if browser.is_connected():
            raise
    if browser.is_connected():
        await asyncio.wait_for(disconnected.wait(), timeout=5)
