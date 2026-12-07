"""移动集团引流上报、上传与审核查询及明细导出。"""

import asyncio
import json
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path, PureWindowsPath
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from playwright.async_api import Error as BrowserError
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.operators import mobile_yinliu as portal
from app.operators.mobile_yinliu_workbook import AUDIT, PORT, read_original, read_rows, validate_proof
from app.services import mobile_yinliu_upload_history as history
from app.services.mobile_yinliu_service import query_audit_ports, query_reports

router = APIRouter(prefix="/api/mobile-yinliu", tags=["移动集团引流"])
MAX_FILE_BYTES = 50 * 1024 * 1024


class BrowserRequest(BaseModel):
    network: portal.Network = "public"


class ExportRequest(BaseModel):
    start: date
    end: date


class DirectQueryRequest(BaseModel):
    ports: tuple[str, ...] = ()
    start: date | None = None
    end: date | None = None
    include_preview: bool = False


class SavedQueryRequest(BaseModel):
    operation_time: str | None = Field(default=None, max_length=40)


@asynccontextmanager
async def _browser_operation():
    if portal.session.lock.locked():
        raise HTTPException(409, "移动集团引流正在执行操作，请等待本次操作完成。")
    async with portal.session.lock:
        try:
            yield
        except portal.PortalError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (BrowserError, FileNotFoundError) as exc:
            raise HTTPException(
                502, "无法完成门户操作。请检查专用 Chrome、入口网络和登录状态，并在传输中心核对已发起的任务。"
            ) from exc


@router.get("/session")
async def browser_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        return await portal.session.status()


@router.post("/session")
async def open_browser(request: BrowserRequest):
    async with _browser_operation():
        return await portal.session.open(request.network)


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
                await asyncio.to_thread(read_original, excel_path)
                if proof_path:
                    await asyncio.to_thread(validate_proof, proof_path)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            directory = await _history_directory()
            staged = None
            if directory is not None:
                try:
                    staged = await asyncio.to_thread(history.prepare_upload, directory, excel_path)
                except OSError:
                    pass
            try:
                result = await portal.import_reports(excel_path, proof_path)
            except BaseException:
                if staged is not None:
                    await asyncio.to_thread(history.discard_upload, staged)
                raise

            result["history_saved"] = False
            if staged is not None:
                try:
                    record = await asyncio.to_thread(
                        history.save_upload_receipt, staged, excel_path.name, result["time"], result["status"],
                    )
                except OSError:
                    await asyncio.to_thread(history.discard_upload, staged)
                else:
                    result["history_saved"] = True
                    result["upload_id"] = str(record.upload_id)
            return result


async def _query_original(
    excel: Path, filename: str, work_dir: Path, operation_time: str | None, *, submitted_after: str | None = None,
) -> dict:
    try:
        originals = await asyncio.to_thread(read_original, excel)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    downloads = work_dir / "downloads"
    downloads.mkdir()
    return await query_reports(filename, originals, downloads, operation_time, submitted_after=submitted_after)


@router.post("/imports/{upload_id}/query")
async def query_saved_import(upload_id: UUID, request: SavedQueryRequest, response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        directory = await _history_directory()
        if directory is None:
            raise HTTPException(422, "请先在专用 Chrome 登录并选择上传文件时的地区账号。")
        record = await asyncio.to_thread(history.get_upload, directory, upload_id)
        if record is None:
            raise HTTPException(404, "当前账号中找不到这条上传记录。")
        with tempfile.TemporaryDirectory(prefix="mobile-yinliu-query-") as folder:
            result = await _query_original(
                record.workbook, record.filename, Path(folder), request.operation_time, submitted_after=record.uploaded_at,
            )
        if record.status == "待确认" and result.get("task") and result["stage"] != "mismatch":
            try:
                await asyncio.to_thread(
                    history.save_upload_receipt, record.workbook.parent, record.filename, record.uploaded_at,
                )
            except OSError:
                pass
        return result


@router.post("/query")
async def query_upload(
    response: Response,
    excel: Annotated[UploadFile, File()],
    operation_time: Annotated[str | None, Form(max_length=40)] = None,
):
    response.headers["Cache-Control"] = "no-store"
    async with _browser_operation():
        with tempfile.TemporaryDirectory(prefix="mobile-yinliu-query-") as folder:
            directory = Path(folder)
            excel_path = await _save_input(excel, directory, ".xlsx")
            return await _query_original(excel_path, excel_path.name, directory, operation_time)


def _audit_preview(path: Path) -> dict:
    records = read_rows(path, AUDIT)
    available = list(records[0].values) if records else []
    primary = (PORT, "签名", AUDIT, "报备时间")
    columns = [name for name in primary if name in available]
    columns.extend(name for name in available if name not in primary)
    return {"columns": columns, "rows": [[record.values[name] for name in columns] for record in records]}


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
    start: date, end: date, *, effective_only: bool, include_preview: bool = False,
) -> Response:
    headers = {"Cache-Control": "no-store"}
    async with _browser_operation():
        directory = Path(tempfile.mkdtemp(prefix="mobile-yinliu-export-"))
        try:
            page = await portal.session.require_login()
            path = await portal.export_audits(page, start, end, directory, effective_only=effective_only)
            if path is None:
                if include_preview:
                    shutil.rmtree(directory, ignore_errors=True)
                    return JSONResponse({"columns": [], "rows": []}, headers=headers)
                message = "所选报备时间内没有已生效记录。" if effective_only else "所选报备时间内没有记录。"
                raise portal.PortalError(message)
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

    try:
        preview = await asyncio.to_thread(_audit_preview, path)
    except ValueError as exc:
        preview = {"columns": [], "rows": [], "error": f"页面明细读取失败。{exc}可下载门户 Excel。"}
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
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
async def direct_query(request: DirectQueryRequest, response: Response):
    ports = list(dict.fromkeys(port.strip() for port in request.ports if port.strip()))
    has_dates = request.start is not None or request.end is not None
    if bool(ports) == has_dates:
        raise HTTPException(422, "请选择子端口号或报备时间范围，两者须且只能填写一项。")
    if ports:
        response.headers["Cache-Control"] = "no-store"
        async with _browser_operation():
            return await query_audit_ports(ports)
    if request.start is None or request.end is None:
        raise HTTPException(422, "请填写完整的报备开始日期和结束日期。")
    start, end = request.start, request.end
    if end < start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    return await _export_file(start, end, effective_only=False, include_preview=request.include_preview)
