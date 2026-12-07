"""移动集团引流上报、上传与审核查询及明细导出。"""

import asyncio
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path, PureWindowsPath
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from playwright.async_api import Error as BrowserError
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app.operators import mobile_yinliu as portal
from app.operators.mobile_yinliu_workbook import read_original, validate_proof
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
    start: datetime | None = None
    end: datetime | None = None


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
            return await portal.import_reports(excel_path, proof_path)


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
            try:
                originals = await asyncio.to_thread(read_original, excel_path)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            downloads = directory / "downloads"
            downloads.mkdir()
            return await query_reports(excel_path.name, originals, downloads, operation_time)


async def _export_file(start: date | datetime, end: date | datetime, *, effective_only: bool) -> FileResponse:
    async with _browser_operation():
        directory = Path(tempfile.mkdtemp(prefix="mobile-yinliu-export-"))
        try:
            page = await portal.session.require_login()
            path = await portal.export_audits(page, start, end, directory, effective_only=effective_only)
            if path is None:
                message = "所选报备时间内没有已生效记录。" if effective_only else "所选报备时间内没有记录。"
                raise portal.PortalError(message)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
    return FileResponse(
        path,
        filename=path.name,
        media_type=(
            "application/vnd.ms-excel" if path.suffix.lower() == ".xls"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True),
    )


@router.post("/export")
async def export_effective(request: ExportRequest):
    if request.end < request.start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    return await _export_file(request.start, request.end, effective_only=True)


def _china_time(value: datetime) -> datetime:
    local = value.astimezone(portal.CHINA_TIME) if value.tzinfo else value.replace(tzinfo=portal.CHINA_TIME)
    return local.replace(microsecond=0)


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
        raise HTTPException(422, "请填写完整的报备开始时间和结束时间。")
    start, end = _china_time(request.start), _china_time(request.end)
    if end < start:
        raise HTTPException(422, "结束时间不能早于开始时间。")
    return await _export_file(start, end, effective_only=False)
