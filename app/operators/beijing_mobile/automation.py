"""北京移动专用浏览器的人工登录入口。"""

from typing import Any

from playwright.async_api import BrowserContext, Error as PlaywrightError, Page

PORTAL_LOGIN_URL = "https://4aportal.bmcc.com.cn/login/v1/#/login"


async def open_system_page(
    context: BrowserContext, url: str, *, keep_window_on_error: bool = False, page: Page | None = None,
) -> tuple[Page, int | None]:
    if page is None:
        page = context.pages[0] if context.pages else await context.new_page()
    try:
        response = await page.goto(
            url, wait_until="domcontentloaded", timeout=15_000 if keep_window_on_error else 60_000
        )
    except PlaywrightError:
        if not keep_window_on_error or page.is_closed():
            raise
        return page, None
    if not keep_window_on_error and response and response.status >= 400:
        raise RuntimeError(f"北京移动页面返回 HTTP {response.status}。")
    return page, response.status if response else None


async def execute_task(task: dict[str, Any]) -> dict[str, Any]:
    """执行北京移动自动化任务（待实现）。

    这里保留稳定的服务层调用接口，避免任务调度层依赖具体页面操作。
    """
    raise NotImplementedError("北京移动网页自动化流程尚未实现。")
