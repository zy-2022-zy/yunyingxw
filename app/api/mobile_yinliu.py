"""移动集团引流上报、上传与审核查询及明细导出。"""

import asyncio
import json
import shutil
import sqlite3
import tempfile
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from playwright.async_api import Error as BrowserError
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app.core.operation_log import log_event, log_step, mark_operation_partial
from app.operators import mobile_yinliu as portal
from app.operators.mobile_yinliu_workbook import AUDIT, PORT, read_original, read_rows, validate_proof
from app.services import mobile_yinliu_query_history as queries
from app.services import mobile_yinliu_upload_history as history
from app.services.mobile_yinliu_service import query_audit_ports, query_reports

router = APIRouter(prefix="/api/mobile-yinliu", tags=["移动集团引流"])
MAX_FILE_BYTES = 50 * 1024 * 1024


class BrowserRequest(BaseModel):
    network: portal.Network = "public"


class WorkspaceRequest(BaseModel):
    account: str


class ExportRequest(BaseModel):
    start: date
    end: date


class DirectQueryRequest(BaseModel):
    ports: tuple[str, ...] = ()
    start: date | None = None
    end: date | None = None
    include_preview: bool = False


@asynccontextmanager
async def _browser_operation():
    if portal.session.lock.locked():
        raise HTTPException(409, "移动集团引流正在执行操作，请等待本次操作完成。")
    async with portal.session.lock:
        try:
            yield
        except portal.PortalError as exc:
            log_event("执行移动集团门户操作", outcome="failed", error=exc)
            raise HTTPException(422, str(exc)) from exc
        except (BrowserError, FileNotFoundError) as exc:
            log_event("执行移动集团门户操作", outcome="failed", error=exc)
            raise HTTPException(
                502, "无法完成门户操作。请检查专用 Chrome、入口网络和登录状态，并在传输中心核对已发起的任务。"
            ) from exc


@router.get("/session")
async def browser_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        return await portal.session.workspace_status()


@router.post("/session")
async def open_browser(request: BrowserRequest):
    async with _browser_operation():
        with log_step("打开专用 Chrome"):
            return await portal.session.open(request.network)


@router.post("/workspace")
async def switch_workspace(request: WorkspaceRequest):
    async with _browser_operation():
        with log_step("点击公司菜单并确认切换"):
            return await portal.session.switch_workspace(request.account)


async def _save_input(upload: UploadFile, directory: Path, suffix: str) -> Path:
    name = PureWindowsPath(upload.filename or "").name
    if Path(name).suffix.lower() != suffix or ":" in name:
        raise HTTPException(422, f"请选择 {suffix} 格式的文件。")
    if upload.size is not None and upload.size > MAX_FILE_BYTES:
        raise HTTPException(413, "每个文件最大 50 MB。")
    target = directory / name
    size = 0
    with target.open("wb") as out:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise HTTPException(413, "每个文件最大 50 MB。")
            out.write(chunk)
    if size == 0:
        raise HTTPException(422, "文件内容为空。")
    return target


async def _history_directory() -> Path | None:
    session = await portal.session.status()
    if session["authenticated"] and session["account"]:
        return history.account_directory(session["network"], session["account"])
    return None


async def _require_history_directory() -> Path:
    directory = await _history_directory()
    if directory is None:
        raise HTTPException(422, "请先登录门户并确认当前报备公司。")
    return directory


async def _save_query_result(directory: Path, mode: str, condition: str, result: dict) -> dict:
    view = queries.snapshot(mode, condition, result)
    try:
        await asyncio.to_thread(queries.save, directory, view)
    except (OSError, sqlite3.Error) as exc:
        mark_operation_partial()
        log_event("保存查询历史", outcome="failed", error=exc)
        view["query_id"] = None
        view["messages"].append("查询历史保存失败，当前结果暂时无法导出。")
    return view


@router.get("/query-history")
async def recent_queries(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        directory = await _history_directory()
        items = await asyncio.to_thread(queries.recent, directory) if directory is not None else []
    return {"items": items}


async def _saved_query(query_id: UUID) -> dict:
    async with _browser_operation():
        directory = await _require_history_directory()
        result = await asyncio.to_thread(queries.get, directory, query_id)
    if result is None:
        raise HTTPException(404, "当前公司的最近查询中找不到这条结果。")
    return result


@router.get("/query-history/{query_id}")
async def load_query_result(query_id: UUID, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await _saved_query(query_id)


@router.get("/query-history/{query_id}/excel")
async def download_query_result(
    query_id: UUID, status: Annotated[list[Literal["已生效", "已驳回", "待审核"]] | None, Query()] = None,
):
    view = await _saved_query(query_id)
    workbook = await asyncio.to_thread(queries.excel, view, status or [])
    stamp = view["queried_at"][:19].replace(":", "").replace("T", "-")
    filename = quote(f"移动集团引流-{stamp}.xlsx")
    return Response(
        workbook,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
        },
    )


@router.get("/imports")
async def recent_imports(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        directory = await _history_directory()
        items = await asyncio.to_thread(history.recent_uploads, directory) if directory is not None else []
        return {"items": items}


@router.post("/import")
async def import_reports(
    excel: Annotated[UploadFile, File()],
    proof: Annotated[UploadFile | None, File()] = None,
):
    async with _browser_operation():
        with tempfile.TemporaryDirectory(prefix="mobile-yinliu-import-") as folder:
            excel_path = await _save_input(excel, Path(folder), ".xlsx")
            proof_path = await _save_input(proof, Path(folder), ".zip") if proof else None
            try:
                with log_step("校验报备 Excel 和证明材料") as step:
                    step["rows"] = len(await asyncio.to_thread(read_original, excel_path))
                    if proof_path:
                        await asyncio.to_thread(validate_proof, proof_path)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            directory = await _history_directory()
            staged = None
            if directory is not None:
                try:
                    staged = await asyncio.to_thread(history.prepare_upload, directory, excel_path)
                except OSError as exc:
                    log_event("暂存原始报备表", outcome="warning", error=exc)
            try:
                with log_step("提交批量导入并等待回执", has_proof=proof_path is not None):
                    result = await portal.import_reports(excel_path, proof_path)
            except BaseException:
                if staged is not None:
                    await asyncio.to_thread(history.discard_upload, staged)
                raise

            if result["status"] == "待确认":
                mark_operation_partial()
                log_event("等待提交回执", outcome="warning", reason="submission_unconfirmed")
            result["history_saved"] = False
            if staged is not None:
                try:
                    record = await asyncio.to_thread(
                        history.save_upload_receipt, staged, excel_path.name, result["time"], result["status"],
                    )
                except OSError as exc:
                    log_event("保存上传回执", outcome="warning", error=exc)
                    await asyncio.to_thread(history.discard_upload, staged)
                else:
                    result["history_saved"] = True
                    result["upload_id"] = str(record.upload_id)
            return result


async def _query_original(
    excel: Path, filename: str, work_dir: Path, *, submitted_at: str | None = None, next_submission_at: str | None = None,
) -> dict:
    try:
        with log_step("读取原始报备表") as step:
            originals = await asyncio.to_thread(read_original, excel)
            step["rows"] = len(originals)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    downloads = work_dir / "downloads"
    downloads.mkdir()
    return await query_reports(
        filename, originals, downloads, submitted_at=submitted_at, next_submission_at=next_submission_at,
    )


@router.post("/imports/{upload_id}/query")
async def query_saved_import(upload_id: UUID, response: Response, result_view: bool = False):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        directory = await _history_directory()
        if directory is None:
            raise HTTPException(422, "请先在专用 Chrome 登录并选择上传文件时的地区账号。")
        record = await asyncio.to_thread(history.get_upload, directory, upload_id)
        if record is None:
            raise HTTPException(404, "当前账号中找不到这条上传记录。")
        next_submission_at = await asyncio.to_thread(history.next_named_upload_time, directory, record)
        with tempfile.TemporaryDirectory(prefix="mobile-yinliu-query-") as folder:
            result = await _query_original(
                record.workbook, record.filename, Path(folder),
                submitted_at=record.uploaded_at, next_submission_at=next_submission_at,
            )
        if record.status == "待确认" and result.get("task") and result.get("task_count_matches", True):
            try:
                await asyncio.to_thread(
                    history.save_upload_receipt, record.workbook.parent, record.filename, record.uploaded_at,
                )
            except OSError:
                pass
        return await _save_query_result(directory, "file", record.filename, result) if result_view else result


@router.post("/query")
async def query_upload(
    response: Response,
    excel: Annotated[UploadFile, File()],
    result_view: bool = False,
):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        history_dir = await _require_history_directory() if result_view else None
        with tempfile.TemporaryDirectory(prefix="mobile-yinliu-query-") as folder:
            directory = Path(folder)
            excel_path = await _save_input(excel, directory, ".xlsx")
            result = await _query_original(excel_path, excel_path.name, directory)
        if history_dir is not None:
            return await _save_query_result(history_dir, "file", excel_path.name, result)
        return result


async def _audit_preview(page, path: Path) -> dict:
    try:
        with log_step("读取门户审核导出") as step:
            records = [row.values for row in await asyncio.to_thread(read_rows, path, AUDIT)]
            step["rows"] = len(records)
    except ValueError as exc:
        mark_operation_partial()
        return {"columns": [], "rows": [], "error": f"页面明细读取失败。{exc}"}
    available = list(records[0]) if records else []
    await portal.add_rejection_reasons(page, records)
    if records and portal.REJECTION_COLUMN not in available:
        available.append(portal.REJECTION_COLUMN)
    primary = (PORT, "签名", AUDIT, "报备时间", portal.REJECTION_COLUMN)
    columns = [name for name in primary if name in available]
    columns.extend(name for name in available if name not in primary)
    return {"columns": columns, "rows": [[record.get(name, "") for name in columns] for record in records]}


def _export_parts(path: Path, media_type: str, preview: dict, boundary: str):
    payload = json.dumps(preview, ensure_ascii=False, separators=(",", ":")).encode()
    yield (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="preview"\r\n'
        "Content-Type: application/json; charset=utf-8\r\n\r\n"
    ).encode()
    yield payload
    yield (
        f"\r\n--{boundary}\r\n"
        f'Content-Disposition: form-data; name="excel"; filename="report{path.suffix.lower()}"\r\n'
        f"Content-Type: {media_type}\r\n\r\n"
    ).encode()
    with path.open("rb") as workbook:
        while chunk := workbook.read(64 * 1024):
            yield chunk
    yield f"\r\n--{boundary}--\r\n".encode()


async def _export_file(
    start: date, end: date, *, effective_only: bool, include_preview: bool = False, result_view: bool = False,
) -> Response:
    headers = {"Cache-Control": "no-store"}
    async with _browser_operation():
        history_dir = await _require_history_directory() if result_view else None
        directory = Path(tempfile.mkdtemp(prefix="mobile-yinliu-export-"))
        try:
            page = await portal.session.require_login()
            with log_step("按报备时间筛选并下载门户导出", effective_only=effective_only):
                path = await portal.export_audits(page, start, end, directory, effective_only=effective_only)
            if history_dir is not None:
                result = await _audit_preview(page, path) if path else {"columns": [], "rows": []}
                view = await _save_query_result(history_dir, "time", f"{start} 至 {end}", result)
                shutil.rmtree(directory, ignore_errors=True)
                return JSONResponse(view, headers=headers)
            if path is None:
                if include_preview:
                    shutil.rmtree(directory, ignore_errors=True)
                    return JSONResponse({"columns": [], "rows": []}, headers=headers)
                message = "所选报备时间内没有已生效记录。" if effective_only else "所选报备时间内没有记录。"
                raise portal.PortalError(message)
            if include_preview:
                preview = await _audit_preview(page, path)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
    media_type = (
        "application/vnd.ms-excel" if path.suffix.lower() == ".xls"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    cleanup = BackgroundTask(shutil.rmtree, directory, ignore_errors=True)
    if not include_preview:
        return FileResponse(path, filename=path.name, media_type=media_type, headers=headers, background=cleanup)

    boundary = uuid4().hex
    return StreamingResponse(
        _export_parts(path, media_type, {**preview, "filename": path.name}, boundary),
        media_type=f"multipart/form-data; boundary={boundary}", headers=headers, background=cleanup,
    )


@router.post("/export")
async def export_effective(request: ExportRequest):
    if request.end < request.start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    return await _export_file(request.start, request.end, effective_only=True)


@router.post("/direct-query")
async def direct_query(request: DirectQueryRequest, response: Response, result_view: bool = False):
    ports = list(dict.fromkeys(port.strip() for port in request.ports if port.strip()))
    has_dates = request.start is not None or request.end is not None
    if bool(ports) == has_dates:
        raise HTTPException(422, "请选择子端口号或报备时间范围，两者须且只能填写一项。")
    if ports:
        response.headers["Cache-Control"] = "no-store"
        async with _browser_operation():
            directory = await _require_history_directory() if result_view else None
            result = await query_audit_ports(ports)
            return await _save_query_result(directory, "port", "、".join(ports), result) if directory else result
    if request.start is None or request.end is None:
        raise HTTPException(422, "请填写完整的报备开始日期和结束日期。")
    start, end = request.start, request.end
    if end < start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    return await _export_file(
        start, end, effective_only=False, include_preview=request.include_preview, result_view=result_view,
    )
