"""广西电信 HTTP 路由。

路径前缀 /api/gx/port，与上海移动 /api/sh/port、广东移动 /api/product-order 并列。

功能
----
· /api/gx/port/batch-import    —— 一键上传：导入站点并登记台账
· /api/gx/port/sync-status     —— 查询技能：按入库时间查校验状态、回填台账
· /api/gx/port/ledger           —— 读取报备台账
· /api/gx/port/ledger/file      —— 删除台账里的一个文件
· /api/gx/port/browser-status  —— 浏览器连接状态
· /api/gx/port/browser-wakeup  —— 唤起浏览器并摆到用户眼前

为什么浏览器由服务进程持有
--------------------------
用户不该手动去起浏览器。点一下按钮，服务把 Chrome 唤起来、把窗口摆到眼前、
打开登录页。浏览器用 DETACHED_PROCESS 启动，挂在服务进程之外，
更不会被某个命令行会话带走（之前「一操作浏览器就没了」的根因）。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.operators.guangxi_telecom import config as cfg
from app.operators.guangxi_telecom.browser import session as gx_session
from app.services.guangxi_telecom_service import (
    gx_batch_import,
    gx_delete_ledger_file,
    gx_get_ledger,
    gx_sync_status,
)

router = APIRouter()

router.add_api_route(
    "/api/gx/port/batch-import",
    gx_batch_import,
    methods=["POST"],
)

router.add_api_route(
    "/api/gx/port/sync-status",
    gx_sync_status,
    methods=["GET"],
)

router.add_api_route(
    "/api/gx/port/ledger",
    gx_get_ledger,
    methods=["GET"],
)

router.add_api_route(
    "/api/gx/port/ledger/file",
    gx_delete_ledger_file,
    methods=["DELETE"],
)


@router.get("/api/gx/port/browser-status")
async def get_gx_browser_status():
    """接口用途：查看广西电信专用浏览器的连接状态；不会主动启动浏览器。"""
    return gx_session.status()


@router.get("/api/gx/port/diag")
async def diag_event_loop():
    """接口用途：诊断当前事件循环类型，以及 Playwright 驱动能否启动。

    Playwright 的驱动进程（node.exe）靠管道通信，必须跑在支持子进程的
    Proactor 循环上。Windows 上如果被换成 Selector 循环，驱动会立刻断开，
    报 `Exception: Connection closed while reading from the driver`。

    这里除了看 loop 类型，还**在服务进程内部真起一次驱动**，
    把失败的原始错误抓出来 —— 只看 loop 类型会误判（实测 loop 是 Proactor
    但驱动照样起不来）。
    """
    import asyncio
    import os
    import sys

    loop = asyncio.get_running_loop()
    info: dict = {
        "python": sys.version,
        "executable": sys.executable,
        "loop_type": type(loop).__name__,
        "is_proactor": "proactor" in type(loop).__name__.lower(),
        "policy": type(asyncio.get_event_loop_policy()).__name__,
        "cwd": os.getcwd(),
        "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
        "PLAYWRIGHT_NODEJS_PATH": os.environ.get("PLAYWRIGHT_NODEJS_PATH", ""),
    }

    try:
        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        try:
            info["driver_ok"] = True
            info["driver_executable"] = getattr(pw, "_connection", None) is not None
        finally:
            await pw.stop()
    except Exception as exc:  # 抓原始错误，不吞
        info["driver_ok"] = False
        info["driver_error"] = f"{type(exc).__name__}: {exc}"

    # 再对全局单例实测：它和上面新起的实例不一样，失败原因可能完全不同。
    try:
        ctx = await gx_session.connect()
        info["session_ok"] = True
        info["session_pages"] = [p.url for p in ctx.pages]
    except Exception as exc:
        info["session_ok"] = False
        info["session_error"] = f"{type(exc).__name__}: {exc}"

    return info


@router.get("/api/gx/port/browser-wakeup")
async def wake_up_gx_browser():
    """接口用途：唤起调试浏览器，并把窗口弹到用户眼前。

    一次做完四件事：
      · 浏览器不存在 → 服务把它唤起来
      · 窗口不在主屏 / 最小化 / 被别的程序盖住 → 摆好、恢复、提到最前
      · 还没有站点页面 → 把登录页打开，用户一眼就知道要做什么
      · 窗口标题改成「广西电信报备 · 请在此完成登录」→ 好几个浏览器开着时能认出来

    只做连接、窗口摆放和打开登录页，**不点页面上的任何按钮**。
    """
    try:
        context = await gx_session.connect()
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        raise HTTPException(502, f"打开广西电信专用 Chrome 失败。{exc}") from exc

    target_url = cfg.HOME_URL or cfg.LOGIN_URL
    pages = list(context.pages)

    # 已有站点页面就不动它——用户可能已经登录好了，
    # 重新 goto 会把人踢回登录页。
    has_site = any("gxxcnet.cn" in (p.url or "") for p in pages)
    if not has_site and target_url:
        try:
            page = pages[0] if pages else await context.new_page()
            await page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            # 打不开登录页不算失败——后面正式流程还会再试一次。
            pass

    # 最后一步：把窗口弹到用户眼前。
    try:
        from app.operators.guangxi_telecom.browser import ensure_window_visible

        await ensure_window_visible(context)
    except Exception:
        pass

    return {
        "ok": True,
        "browser_connected": True,
        "pages": [p.url for p in context.pages],
        "status": gx_session.status(),
    }
