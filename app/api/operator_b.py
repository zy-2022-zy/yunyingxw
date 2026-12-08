"""上海移动（运营商 B）HTTP 路由。

路径前缀 /api/sh/port，与广东移动 的 /api/product-order/*、/api/pipeline/* 并列。

功能
----
· /api/sh/port/batch-import —— 一键上传：导入并核对上传结果
· /api/sh/port/sync-status  —— 查询技能：复查未达终态记录的同步状态
· /api/sh/port/ledger        —— 读取报备台账
· /api/sh/port/export/xlsx   —— 把前端当前表格导出成 Excel
"""

import re
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Body, HTTPException, Response

from app.operators.operator_b.browser import (
    browser_session,
    ensure_login_page_open,
    pop_window_to_user,
)
from app.operators.registry import list_operators
from app.services.operator_b_service import (
    export_rows_to_xlsx,
    sh_mobile_ad_hoc_query,
    sh_mobile_batch_import_and_verify,
    sh_mobile_delete_ledger_file,
    sh_mobile_get_ledger,
    sh_mobile_sync_status,
)

router = APIRouter()

router.add_api_route(
    "/api/sh/port/batch-import",
    sh_mobile_batch_import_and_verify,
    methods=["POST"],
)

router.add_api_route(
    "/api/sh/port/sync-status",
    sh_mobile_sync_status,
    methods=["GET"],
)

router.add_api_route(
    "/api/sh/port/ad-hoc-query",
    sh_mobile_ad_hoc_query,
    methods=["GET"],
)

router.add_api_route(
    "/api/sh/port/ledger",
    sh_mobile_get_ledger,
    methods=["GET"],
)

router.add_api_route(
    "/api/sh/port/ledger/file",
    sh_mobile_delete_ledger_file,
    methods=["DELETE"],
)


@router.post("/api/sh/port/export/xlsx")
async def sh_mobile_export_xlsx(payload: dict = Body(...)):
    """接口用途：把当前表格导出成 xlsx，直接返回文件流，不落盘。

    前端只传来「表头 + 行」，格式由后端统一生成——这样中文列名、
    15 位子端口号在不同电脑上打开都不会变成乱码或科学计数法。
    """
    headers = [str(h) for h in (payload.get("headers") or []) if str(h).strip()]
    rows = payload.get("rows") or []
    if not isinstance(rows, list):
        raise HTTPException(status_code=400, detail="rows 必须是数组。")

    raw_name = str(payload.get("filename") or "报备明细").strip()
    # 文件名只用于下载，去掉路径分隔符等非法字符，长度也收一下。
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", raw_name)[:80].strip() or "报备明细"
    if not name.lower().endswith(".xlsx"):
        name += ".xlsx"

    try:
        content = export_rows_to_xlsx(headers, rows, sheet_title=Path(name).stem)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                'attachment; filename="export.xlsx"; '
                f"filename*=UTF-8''{quote(name)}"
            )
        },
    )


@router.get("/api/sh/port/browser-status")
async def get_sh_browser_status():
    """接口用途：查看上海移动专用浏览器的连接状态；不会主动启动浏览器。"""
    return browser_session.status()


@router.get("/api/sh/port/browser-wakeup")
async def wake_up_sh_browser():
    """接口用途：唤起调试浏览器，并把窗口弹到用户眼前。

    为什么需要
    ----------
    用户反馈「点了开始上传，浏览器根本没出来」。实测有三种形态：

      · 浏览器压根没启动（服务没跑，或 CDP 端口不通）
      · 启动了但窗口**最小化**（坐标 ``(-32000,-32000)``）
      · 启动了但**被别的程序整个盖住**——实测 Edge 占满整块主屏，
        调试 Chrome 就在它下面，屏幕上一点都看不见

    这个接口一次做完：
      · 浏览器不存在 → 服务把它唤起来
      · 窗口不在主屏 / 最小化 → 摆好、恢复
      · 还没登录页 → 把第一段登录页打开
      · 标题改成醒目标识 + 提到前台 → 用户一眼看到、知道该点哪里

    只做连接、窗口摆放和打开登录页，不点页面上的任何按钮。
    """
    try:
        context = await browser_session.connect()
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        raise HTTPException(502, f"打开上海移动专用 Chrome 失败。{exc}") from exc
    # 还没有业务页时把登录页摆出来：用户一眼就知道要做什么，
    # 而不是对着一个空白页等。
    has_business = any(
        "agentIndustrySMSPort" in (p.url or "") for p in context.pages
    )
    if not has_business:
        try:
            await ensure_login_page_open(context)
        except Exception:
            # 打不开登录页不算失败——后面正式流程还会再试一次。
            pass
    # 最后一步：把窗口弹到用户眼前。
    try:
        await pop_window_to_user(context)
    except Exception:
        pass
    return {
        "ok": True,
        "browser_connected": True,
        "pages": [p.url for p in context.pages],
        "status": browser_session.status(),
    }


@router.get("/api/operators")
async def get_operators():
    """接口用途：列出已注册的运营商，供前端切换器渲染。"""
    return {"operators": list_operators()}
