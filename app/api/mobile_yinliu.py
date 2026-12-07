"""移动集团引流上报及已生效明细导出。"""

import asyncio
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path, PureWindowsPath
from typing import Annotated
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from fastapi import APIRouter, File, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from playwright.async_api import Error as BrowserError
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app.operators import mobile_yinliu as portal

router = APIRouter(prefix="/api/mobile-yinliu", tags=["移动集团引流"])
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_REPORTS = 10_000


class BrowserRequest(BaseModel):
    network: portal.Network = "public"


class ExportRequest(BaseModel):
    start: date
    end: date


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


def _validate_inputs(excel: Path, proof: Path) -> set[str]:
    try:
        with ZipFile(proof) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            allowed = {".png", ".jpg", ".jpeg"}
            if not files or any(Path(item.filename).suffix.lower() not in allowed for item in files):
                raise ValueError("证明材料 ZIP 至少包含一张图片，仅支持 PNG、JPG、JPEG。")
    except BadZipFile as exc:
        raise ValueError("证明材料无法读取，请使用有效的 ZIP 压缩包。") from exc

    try:
        workbook = load_workbook(excel, read_only=True, data_only=True)
        try:
            rows = workbook.worksheets[0].iter_rows(values_only=True)
            port_index = None
            for row in rows:
                names = [str(value or "").strip().strip("*＊") for value in row]
                if "子端口号" in names:
                    port_index = names.index("子端口号")
                    break
            if port_index is None:
                raise ValueError("报备表中未找到「子端口号」列，请使用门户的关键信息报备模板。")
            count = 0
            ports = set()
            for row in rows:
                if not any(value is not None and str(value).strip() for value in row):
                    continue
                count += 1
                if count > MAX_REPORTS:
                    raise ValueError("每批报备最多 1 万条。")
                if port_index < len(row) and row[port_index] is not None:
                    ports.add(str(row[port_index]).strip())
            if not count:
                raise ValueError("报备表没有数据行。")
            return ports
        finally:
            workbook.close()
    except (BadZipFile, IndexError, InvalidFileException, KeyError, OSError, ParseError) as exc:
        raise ValueError("关键信息报备表无法读取，请使用有效的 XLSX 文件。") from exc


@router.post("/import")
async def import_reports(
    excel: Annotated[UploadFile, File()],
    proof: Annotated[UploadFile, File()],
):
    async with _browser_operation():
        with tempfile.TemporaryDirectory(prefix="mobile-yinliu-import-") as folder:
            excel_path = await _save_input(excel, Path(folder), ".xlsx")
            proof_path = await _save_input(proof, Path(folder), ".zip")
            try:
                ports = await asyncio.to_thread(_validate_inputs, excel_path, proof_path)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return await portal.import_reports(excel_path, proof_path, ports)


@router.post("/export")
async def export_effective(request: ExportRequest):
    if request.end < request.start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    async with _browser_operation():
        directory = Path(tempfile.mkdtemp(prefix="mobile-yinliu-export-"))
        try:
            path = await portal.export_effective(request.start, request.end, directory)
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
