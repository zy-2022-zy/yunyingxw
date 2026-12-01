"""北京移动网页自动化入口。

当前阶段只负责打开业务系统页面并保留浏览器会话，登录由业务人员手动完成。
后续查询、上传等操作在确认页面结构后继续扩展。
"""
from typing import Any

from app.core.browser import browser_manager


async def open_system_page(task: dict[str, Any]) -> dict[str, Any]:
    """在自动化专用 Chrome 中打开系统页面，等待人工登录。"""
    page = await browser_manager.get_page()
    response = await page.goto(
        task["system_url"],
        wait_until="domcontentloaded",
        timeout=60_000,
    )
    try:
        await page.wait_for_function(
            "() => document.readyState === 'interactive' || document.readyState === 'complete'",
            timeout=15_000,
        )
    except Exception:
        # 某些单页应用会持续加载资源；DOM 已就绪即可交由用户继续操作。
        pass
    await page.wait_for_timeout(1_000)
    return {
        "url": page.url,
        "title": await page.title(),
        "http_status": response.status if response else None,
        "message": "业务页面已打开，请在自动化 Chrome 窗口中手动完成登录/语音认证。",
    }


async def execute_task(task: dict[str, Any]) -> dict[str, Any]:
    """统一自动化任务入口；具体查询/上报流程后续实现。"""
    raise NotImplementedError("北京移动查询及上报流程尚未实现。")
