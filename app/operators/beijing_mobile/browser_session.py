"""独立启动北京移动 Chrome，支持服务重启后通过本机端口重新连接。"""

import asyncio
from pathlib import Path

from playwright.async_api import Browser, Error as PlaywrightError

from app.config import settings
from app.core import detached_chrome


def browser_profile() -> Path:
    profile = settings.beijing_mobile_browser_user_data_dir.expanduser().resolve()
    if profile == Path(settings.browser_user_data_dir).expanduser().resolve():
        raise ValueError("北京移动与广东移动必须使用不同的 Chrome 配置目录。")
    return profile


async def reconnect_browser(endpoint: str) -> Browser | None:
    return await detached_chrome.reconnect_browser(browser_profile(), endpoint)


async def launch_browser() -> tuple[Browser, str]:
    return await detached_chrome.launch_browser(browser_profile(), "北京移动专用 Chrome")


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
