"""业务人员通过工作台查看、打开和清理本机文件。"""

import asyncio
import os
import re
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote
from uuid import uuid4

from anyio import open_file
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.core.local_storage import StorageKind, cleanup, directory_for, storage_summary
from app.core.operation_log import DOWNLOAD_OPERATORS, bind_log_task, log_event, mark_operation_partial
from app.services.changsha_mobile_service import changsha_mobile_service


def _local_workbench(request: Request) -> None:
    loopback = {"localhost", "127.0.0.1", "::1"}
    origin = request.headers.get("origin")
    if (not request.client or request.client.host not in loopback or request.url.hostname not in loopback
            or (origin is not None and origin != str(request.base_url).rstrip("/"))):
        raise HTTPException(403, "请从本机报备工作台操作。")


router = APIRouter(prefix="/api/local-storage", dependencies=[Depends(_local_workbench)])


class CleanupRequest(BaseModel):
    kind: StorageKind


@router.get("")
async def storage_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    downloads, logs = await asyncio.gather(
        asyncio.to_thread(storage_summary, "downloads"), asyncio.to_thread(storage_summary, "logs"),
    )
    return {"downloads": downloads, "logs": logs}


@router.post("/cleanup")
async def clean_storage(request: CleanupRequest):
    worker = asyncio.create_task(asyncio.to_thread(cleanup, request.kind))
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        # 等磁盘操作结束再释放中间件的清理状态。
        await worker
        raise
    if result["failed"]:
        mark_operation_partial()
    log_event("核对本机清理结果", **result)
    return result


@router.post("/open/{kind}")
def open_storage_folder(kind: StorageKind):
    directory = directory_for(kind)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.startfile(str(directory.resolve()), "explore")
    except (AttributeError, OSError) as exc:
        raise HTTPException(422, "无法打开本机文件夹。") from exc
    return {"ok": True}


def _available_path(directory: Path, filename: str) -> Path:
    path = directory / filename
    if path.exists() or path.is_symlink():
        return directory / f"{path.stem}-{uuid4().hex[:8]}{path.suffix}"
    return path


async def _store_download(directory: Path, filename: str, chunks: AsyncIterator[bytes]) -> tuple[str, int]:
    directory.mkdir(parents=True, exist_ok=True)
    pending = directory / f"{uuid4().hex}.part"
    written = 0
    try:
        with pending.open("xb") as file:
            async for chunk in chunks:
                written += file.write(chunk)
        if not written:
            raise HTTPException(422, "没有可保存的下载内容。")
        target = _available_path(directory, filename)
        pending.replace(target)
        return target.name, written
    finally:
        with suppress(OSError):
            pending.unlink(missing_ok=True)


async def _save_download(filename: str, chunks: AsyncIterator[bytes]):
    try:
        saved, size = await _store_download(directory_for("downloads"), filename, chunks)
    except OSError as exc:
        log_event("写入报备下载目录", outcome="failed", error=exc)
        raise HTTPException(507, "无法写入报备助手下载目录，请检查磁盘空间和写入权限。") from exc
    log_event("保存到报备下载目录", bytes=size)
    return {"filename": saved, "bytes": size}


@router.post("/downloads/changsha-mobile/{job_id}/{index}")
async def save_changsha_download(job_id: str, index: int):
    bind_log_task(job_id)
    source = changsha_mobile_service.download(job_id, index)

    async def read_result():
        async with await open_file(source, "rb") as file:
            while chunk := await file.read(1024 * 1024):
                yield chunk

    return await _save_download(source.name, read_result())


@router.post("/downloads/{operator}")
async def save_download(operator: str, request: Request):
    if operator not in DOWNLOAD_OPERATORS:
        raise HTTPException(404, "未找到该运营商的下载入口。")
    if request.headers.get("content-type") != "application/octet-stream":
        raise HTTPException(415, "下载内容格式无效。")
    name = PureWindowsPath(unquote(request.headers.get("x-download-name", ""))).name
    suffix = PureWindowsPath(name).suffix.lower()
    if suffix not in {".xlsx", ".csv"}:
        raise HTTPException(422, "仅支持保存报备 Excel 或 CSV。")
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name[:-len(suffix)]).strip(" .")[:100] or "查询结果"
    filename = stem + suffix
    if PureWindowsPath(filename).is_reserved():
        filename = "报备-" + filename
    return await _save_download(filename, request.stream())
