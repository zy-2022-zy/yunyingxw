"""北京移动专用浏览器的人工登录入口。"""

from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Error as PlaywrightError, Page

from app.config import settings
from app.core.browser import browser_manager


async def open_system_page(url: str) -> tuple[BrowserContext, Page, int | None]:
    profile_dir = settings.beijing_mobile_browser_user_data_dir.expanduser().resolve()
    if profile_dir == Path(settings.browser_user_data_dir).expanduser().resolve():
        raise ValueError("北京移动与运营商 A 必须使用不同的 Chrome 配置目录。")
    context = await browser_manager.open_manual_context(profile_dir)
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        response = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        if response and response.status >= 400:
            raise RuntimeError(f"北京移动页面返回 HTTP {response.status}。")
    except BaseException:
        try:
            await context.close()
        except PlaywrightError:
            pass
        raise
    return context, page, response.status if response else None


async def execute_task(task: dict[str, Any]) -> dict[str, Any]:
    """执行北京移动自动化任务（待实现）。

    这里保留稳定的服务层调用接口，避免任务调度层依赖具体页面操作。
    """
    raise NotImplementedError("北京移动网页自动化流程尚未实现。")
