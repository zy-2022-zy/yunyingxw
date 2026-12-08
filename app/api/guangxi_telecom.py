"""广西电信 HTTP 路由。

路径前缀 /api/gx/port，与上海移动 /api/sh/port、广东移动 /api/product-order 并列。

当前阶段只提供「唤起浏览器」和「状态查询」两个接口——业务主流程（实名报备）
还在摸清站点步骤，等 CLI 跑通后再往这里接。

为什么先有这两个接口
--------------------
用户不该手动去起浏览器。点一下按钮，服务把 Chrome 唤起来、把窗口摆到眼前、
打开登录页。浏览器由**服务进程**持有，服务不重启它就不死，
更不会被某个命令行会话带走（之前「一操作浏览器就没了」的根因）。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.operators.guangxi_telecom import config as cfg
from app.operators.guangxi_telecom.browser import session as gx_session

router = APIRouter()


@router.get("/api/gx/port/browser-status")
async def get_gx_browser_status():
    """接口用途：查看广西电信专用浏览器的连接状态；不会主动启动浏览器。"""
    return gx_session.status()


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
