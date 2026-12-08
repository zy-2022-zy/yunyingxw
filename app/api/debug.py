from fastapi import APIRouter, HTTPException, Query

from app.config import settings
from app.core.browser import browser_manager
from app.core.page_dom import inspect_page_dom
from app.operators.operator_a.table_reader import read_batch_result_page

router = APIRouter()

@router.get("/api/page/dom")
async def get_page_dom(
    include_html: bool = Query(
        default=False,
        description="是否返回完整 HTML。完整 HTML 可能包含业务数据，默认关闭。",
    ),
):
    """接口用途：调试时读取当前页面及所有 Frame 的可见文本、交互元素和页面容器；不会读取输入框 value。"""
    async with browser_manager.operation_lock:
        page = await browser_manager.get_page(settings.browser_timeout_ms)
        return await inspect_page_dom(page, include_html=include_html)


@router.get("/api/page/table")
async def get_page_table(
    page: int | None = Query(
        default=None,
        ge=1,
        description="可选页码；不传时只读取当前页，不改变网页当前分页。",
    ),
):
    """读取当前批量处理结果查询表格；具体读取逻辑由运营商自动化模块提供。"""
    return await read_batch_result_page(page=page)

@router.get("/api/page/table/pages")
async def get_page_table_pages(
    start_page: int = Query(default=1, ge=1, description="起始页码，默认第 1 页。"),
    end_page: int = Query(default=3, ge=1, description="结束页码，包含该页，默认第 3 页。"),
):
    """按顺序读取指定页码范围；每一页都复用单页接口的翻页等待与数据校验逻辑。"""
    if end_page < start_page:
        raise HTTPException(status_code=400, detail="结束页码不能小于起始页码。")
    if end_page - start_page > 19:
        raise HTTPException(status_code=400, detail="单次最多连续读取 20 页。")

    pages = []
    all_rows = []
    expected_columns = None

    # 按页顺序调用单页读取逻辑；每次调用都等待翻页完成和表格数据稳定后才返回。
    # 不在此处额外持有 operation_lock，避免与 get_page_table 内部锁发生重复加锁。
    for page_number in range(start_page, end_page + 1):
        result = await get_page_table(page=page_number)
        pagination = result.get("pagination") or {}
        actual_page = pagination.get("current_page")

        if actual_page != page_number:
            raise HTTPException(
                status_code=502,
                detail=f"请求读取第 {page_number} 页，但接口确认当前页为 {actual_page}；已停止汇总，避免混入错误页数据。",
            )

        columns = result.get("columns", [])
        if expected_columns is None:
            expected_columns = columns
        elif columns != expected_columns:
            raise HTTPException(
                status_code=502,
                detail=f"第 {page_number} 页表头与前面页面不一致，已停止汇总。",
            )

        page_rows = result.get("rows", [])
        pages.append({
            "page": page_number,
            "row_count": len(page_rows),
            "rows": page_rows,
        })
        all_rows.extend(page_rows)

        total_pages = pagination.get("total_pages")
        if total_pages is not None and page_number >= total_pages:
            break

    return {
        "columns": expected_columns or [],
        "pages": pages,
        "page_count": len(pages),
        "rows": all_rows,
        "row_count": len(all_rows),
        "page_range": {
            "requested_start_page": start_page,
            "requested_end_page": end_page,
            "actual_start_page": pages[0]["page"] if pages else None,
            "actual_end_page": pages[-1]["page"] if pages else None,
        },
        "message": "已按顺序读取各页；每页均经过单页接口的数据更新等待和页码核验。",
    }
