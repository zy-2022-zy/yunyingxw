"""广西电信引流报备业务编排。

和集团实名服务层（``guangxi_telecom_service``）**完全独立**：
两套业务的台账、状态语义、匹配键都不同，混在一起只会到处加 if。

但**共用同一个浏览器会话**（同一个 Chrome、同一个登录态）——
所以浏览器一律转发给 ``guangxi_telecom.browser.session``，不另开端口。

⚠️ 任务锁和集团实名**各用一把**，而不是共用一把：
两个业务跑的是同一个 Chrome，共用一把锁能避免互相抢页面，但代价是
用户没法一边传实名一边查引流。实测更常见的诉求是「别让我重复点」，
所以按业务各自串行、忙时报 409 即可。
（真出现互相干扰再加一把全局锁。）
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import File, HTTPException, UploadFile
from playwright.async_api import Error as PlaywrightError

from app.core.task_manager import TaskManager
from app.operators.guangxi_drainage import ledger as lg
from app.operators.guangxi_drainage import page_ops as po
from app.operators.guangxi_drainage import query as qy
from app.operators.guangxi_telecom.browser import session as gx_session

#: 串行执行引流任务，保护共用的浏览器会话和引流台账。
_task_manager = TaskManager()

BUSY_MESSAGE = "广西电信引流已有任务在运行，请等当前任务结束后再试。"

ALLOWED_EXCEL = {".xlsx", ".xls"}
MAX_FILE_SIZE = 50 * 1024 * 1024

OPERATOR_ID = "gx_drainage"
OPERATOR_NAME = "广西电信引流"


def _reject_if_busy() -> None:
    """有任务在跑就直接报 409，不排队。

    在 ``async with task_lock`` **之前**调用。检查与抢锁之间没有 await，
    事件循环不会切走，因此不存在「检查通过了但锁已被别人拿走」的竞态。
    """
    if _task_manager.task_lock.locked():
        raise HTTPException(status_code=409, detail=BUSY_MESSAGE)


def _safe_name(raw: str | None, fallback: str) -> str:
    """保留原始文件名，仅剥离路径分隔符。"""
    name = Path(raw or "").name.strip()
    return name or fallback


async def _save_upload(upload: UploadFile, destination: Path) -> int:
    """把上传的文件流写到磁盘，返回字节数。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with destination.open("wb") as handle:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise HTTPException(status_code=400, detail="上传文件超过 50 MB 上限。")
            handle.write(chunk)
    return size


async def _resolve_page():
    """拿到已登录的站点页面。

    引流页和集团实名页都在 iframe 里，外层永远停在 /index，
    所以只要找到带 gxxcnet.cn 的页面即可，具体内容页由 page_ops 自己导航。
    """
    context = await gx_session.connect()
    page = next((p for p in context.pages if "gxxcnet.cn" in (p.url or "")), None)
    if page is None:
        raise HTTPException(
            status_code=401,
            detail="没有已打开的广西电信页面。请先点「打开广西电信 Chrome」并完成登录。",
        )
    return page


def _rows_from_entry(entry: dict | None) -> list[dict]:
    """把台账文件条目摊平成前端表格要的行。"""
    if not entry:
        return []
    rows: list[dict] = []
    for index, detail in enumerate(entry.get("明细", []), 1):
        row = dict(detail)
        row.setdefault("序号", str(index))
        row["文件名"] = entry.get("文件名", "")
        row["批次入库时间"] = entry.get("批次入库时间", "")
        row["综合状态"] = lg.stage_of(detail)
        rows.append(row)
    return rows


def _overview() -> dict:
    """统计卡片数据（引流台账口径）。

    直接用 ledger.stats() 的业务状态分布 —— 「处理状态」是附属信息，
    自己再按原始字段算一遍会把它误当成状态维度。
    """
    return lg.stats()


async def gxd_batch_import(
    excel_file: UploadFile = File(..., description="引流报备导入模板（.xlsx/.xls）。"),
):
    """接口用途：上传引流报备文件，导入站点并登记引流台账。

    只做「导入 + 登记」，不逐条核对状态 —— 核对已并入「引流查询」。
    """
    suffix = Path(excel_file.filename or "").suffix.lower()
    if suffix not in ALLOWED_EXCEL:
        raise HTTPException(status_code=400, detail="数据文件仅支持 .xlsx 或 .xls 格式。")

    task_root = Path(tempfile.gettempdir()) / "gx_drainage_tasks"
    task_root.mkdir(parents=True, exist_ok=True)
    task_dir = Path(tempfile.mkdtemp(dir=task_root))
    excel_path = task_dir / _safe_name(excel_file.filename, "待报备数据" + suffix)
    await _save_upload(excel_file, excel_path)

    filename = excel_path.name

    # 忙就立刻报 409，别让请求在这把锁上默默排队。
    _reject_if_busy()
    async with _task_manager.task_lock:
        try:
            # 在同一把锁内验重和登记，避免同名请求同时导入。
            lg.ensure_import_name_free(filename, [])
            page = await _resolve_page()
            rows, result = await po.import_and_collect(page, excel_path)
        except lg.DuplicateFileError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="广西电信引流报备任务执行失败：" + str(exc)[:400]
            ) from exc

    # 校验不通过**绝不能写台账** —— 筛出来的可能混了站点的历史记录
    # （实测踩过：上传 1 行，台账多了 3 条 7/8/9 月的历史数据）。
    if not rows or not result.get("可登记"):
        reason = result.get("校验结论") or "没在页面上筛出本批新增行"
        return {
            "operator": OPERATOR_ID,
            "operator_name": OPERATOR_NAME,
            "files": {"excel": {"filename": excel_file.filename}},
            "import": result,
            "rows": [],
            "summary": _overview(),
            "ledger": {"文件名": filename, "明细数": 0},
            "message": (
                f"导入已提交到站点，但**台账未登记**：{reason} "
                "请人工到站点核对这批数据是否真的导进去了。"
            ),
        }

    batch_time = str(rows[0].get("入库时间") or "")
    entry = lg.register_import(filename, rows, batch_time=batch_time)

    return {
        "operator": OPERATOR_ID,
        "operator_name": OPERATOR_NAME,
        "files": {"excel": {"filename": excel_file.filename}},
        "import": result,
        "rows": _rows_from_entry(entry),
        "summary": _overview(),
        "ledger": {
            "文件名": filename,
            "导入时间": entry.get("导入时间"),
            "批次入库时间": entry.get("批次入库时间"),
            "明细数": len(entry.get("明细", [])),
        },
        "message": (
            f"已完成引流文件导入，共 {len(rows)} 条已写入台账，"
            "请点「引流查询」获取每条记录的最新审核状态。"
        ),
    }


async def gxd_sync_status(filename: str = ""):
    """接口用途：引流查询 —— 查状态并回填引流台账。

    引流**不用两阶段**：状态、处理状态、审核意见全在 `/linghang/drainage` 一个页面上。

    匹配键是「入库日期 + 子端口号 + 模板名称」三级键 ——
    同一个子端口可能有多个模板，只用双键会把同一端口的几条明细配到同一行页面上。
    模板名对不上时再用「入库日期 + 子端口号」兜一次。

    filename 留空则查台账里所有还有未终态明细的文件。
    """
    _reject_if_busy()
    async with _task_manager.task_lock:
        try:
            page = await _resolve_page()
            if filename:
                try:
                    results = [await qy.query_file_status(page, filename)]
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
            else:
                results = await qy.query_all_pending(page)
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="广西电信引流状态查询失败：" + str(exc)[:400]
            ) from exc

    rows: list[dict] = []
    for res in results:
        # 明细从台账取完整字段，查询结果只用来判断状态有没有变 / 有没有匹配上。
        # 只带查询结果的精简字段会让前端表格大片空白（企业签名、模板内容等都没有）。
        entry = lg.find_file_entry(lg.load_ledger(), res.get("文件名", ""))
        # 匹配键和 query.match_key 一致：入库日期 + 子端口号（双键）。
        # 入库时间必须归一成日期 —— 页面和台账的格式可能不同。
        by_key = {
            (qy.date_text(d.get("入库时间")), str(d.get("子端口号") or "").strip()): d
            for d in res.get("明细", [])
        }
        for detail in (entry or {}).get("明细", []):
            row = dict(detail)
            rid = (
                qy.date_text(detail.get("入库时间")),
                str(detail.get("子端口号") or "").strip(),
            )
            hit = by_key.get(rid, {})
            row["文件名"] = res.get("文件名", "")
            row["查询日期"] = res.get("查询日期", "")
            row["状态变化"] = bool(hit.get("状态变化"))
            row["匹配阶段"] = hit.get("匹配阶段", "")
            row["综合状态"] = lg.stage_of(detail)
            rows.append(row)

    summary = _overview()
    summary.update(qy.summary(results))

    if not results:
        message = "引流台账里所有记录都已是终态，无需查询。"
    else:
        changed = sum(r.get("状态变化数", 0) for r in results)
        matched = sum(r.get("匹配数", 0) for r in results)
        conflicts = sum(len(r.get("键冲突") or []) for r in results)
        dist = summary.get("状态分布") or {}
        note = ""
        if dist:
            parts = [f"{k} {v} 条" for k, v in dist.items()]
            note = "（" + "、".join(parts) + "）"
        message = (
            f"引流查询完成：{len(results)} 个文件、匹配 {matched} 条{note}，"
            f"其中 {changed} 条状态有更新。"
        )
        if conflicts:
            message += (
                f" ⚠️ 有 {conflicts} 个子端口在同一天出现多条记录，"
                "双键只能配到第一条，其余明细拿到的是同一个状态，请人工核对。"
            )

    return {
        "operator": OPERATOR_ID,
        "operator_name": OPERATOR_NAME,
        "results": results,
        "rows": rows,
        "summary": summary,
        "message": message,
    }


async def gxd_get_ledger():
    """接口用途：读取广西电信引流报备台账。"""
    ledger = lg.load_ledger()
    files = []
    for entry in ledger.get("files", []):
        details = []
        for detail in entry.get("明细", []):
            row = dict(detail)
            row["综合状态"] = lg.stage_of(detail)
            details.append(row)
        files.append({
            "文件名": entry.get("文件名", ""),
            "导入时间": entry.get("导入时间", ""),
            "首次导入时间": entry.get("首次导入时间", ""),
            "更新时间": entry.get("更新时间", ""),
            "批次入库时间": entry.get("批次入库时间", ""),
            "最近查询时间": entry.get("最近查询时间", ""),
            "明细数": len(details),
            "明细": details,
        })
    return {
        "operator": OPERATOR_ID,
        "operator_name": OPERATOR_NAME,
        "files": files,
        "summary": _overview(),
    }


async def gxd_delete_ledger_file(filename: str):
    """接口用途：删除引流台账里的一个文件条目。

    同名导入被拦之后需要一个出口处理「传错了」的文件，
    否则那份错数据会永远留在台账里，既不能再传同名文件，也去不掉。
    """
    if not filename:
        raise HTTPException(status_code=400, detail="filename 不能为空。")
    removed = lg.delete_file_entry(filename)
    if not removed:
        raise HTTPException(status_code=404, detail=f"引流台账里没有文件「{filename}」。")
    return {
        "ok": True,
        "filename": filename,
        "summary": _overview(),
        "message": f"已从引流台账删除「{filename}」。",
    }
