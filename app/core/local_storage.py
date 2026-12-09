"""仅管理报备助手的下载目录、操作日志及已过期的后台暂存文件。"""

import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Iterator, Literal

from starlette.responses import JSONResponse

from app.config import settings
from app.core.operation_log import OPERATION_LOG_FILE, pause_operation_log

StorageKind = Literal["downloads", "logs"]
_LOG_NAME = re.compile(re.escape(OPERATION_LOG_FILE) + r"(?:\.\d+)?")
_TEMP_PREFIX = re.compile(
    r"(?:mobile-yinliu-(?:import|query|export)-|beijing_mobile_(?:import|material)_|beijing_port_file_query_|sh_export_)"
    r"[a-z0-9_]{8}",
)
_TEMP_ROOTS = ("yunyingxw_downloads", "yunyingxw_tasks", "sh_mobile_tasks")
_TEMP_MAX_AGE = 24 * 60 * 60


@dataclass(frozen=True)
class StoredFile:
    path: Path
    size: int


def directory_for(kind: StorageKind) -> Path:
    return settings.operation_log_dir if kind == "logs" else settings.workbench_download_dir


def _safe_stat(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    return info


def _children(directory: Path) -> list[Path]:
    info = _safe_stat(directory)
    if info is None or not stat.S_ISDIR(info.st_mode):
        return []
    try:
        return list(directory.iterdir())
    except OSError:
        return []


def _files(directory: Path, *, older_than: float | None = None) -> Iterator[StoredFile]:
    root = directory.resolve()
    for path in _children(directory):
        info = _safe_stat(path)
        if info is None or not path.resolve().is_relative_to(root):
            continue
        if stat.S_ISDIR(info.st_mode) and older_than is not None:
            yield from _files(path, older_than=older_than)
        elif stat.S_ISREG(info.st_mode) and (older_than is None or info.st_mtime < older_than):
            yield StoredFile(path, info.st_size)


def _owned_files(kind: StorageKind) -> Iterator[StoredFile]:
    directory = directory_for(kind)
    if kind == "logs":
        yield from (item for item in _files(directory) if _LOG_NAME.fullmatch(item.path.name))
        return
    yield from (item for item in _files(directory) if item.path.suffix.lower() in {".csv", ".xlsx", ".part"})
    temp = Path(tempfile.gettempdir())
    cutoff = time() - _TEMP_MAX_AGE
    for path in _children(temp):
        if path.name in _TEMP_ROOTS or _TEMP_PREFIX.fullmatch(path.name):
            yield from _files(path, older_than=cutoff)


def storage_summary(kind: StorageKind) -> dict:
    files = list(_owned_files(kind))
    return {"count": len(files), "bytes": sum(item.size for item in files)}


def _remove_files(kind: StorageKind) -> dict:
    removed = released = failed = 0
    for item in _owned_files(kind):
        try:
            if _safe_stat(item.path) is None:
                continue
            item.path.unlink()
        except OSError:
            failed += 1
        else:
            removed += 1
            released += item.size
    return {"removed": removed, "bytes": released, "failed": failed}


def cleanup(kind: StorageKind) -> dict:
    if kind == "logs":
        with pause_operation_log(directory_for(kind)):
            return _remove_files(kind)
    return _remove_files(kind)


class LocalStorageMiddleware:
    """清理期间暂停业务入口，并避开尚未结束的查询、上报和下载。"""

    def __init__(self, app):
        self.app = app
        self.active = 0
        self.cleaning = False

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/"):
            return await self.app(scope, receive, send)
        cleanup_request = path == "/api/local-storage/cleanup" and scope["method"] == "POST"
        if self.cleaning or (cleanup_request and self.active):
            response = JSONResponse({"detail": "报备助手正在执行操作，请完成后再清理。"}, status_code=409)
            return await response(scope, receive, send)
        if cleanup_request:
            self.cleaning = True
            try:
                return await self.app(scope, receive, send)
            finally:
                self.cleaning = False
        self.active += 1
        try:
            return await self.app(scope, receive, send)
        finally:
            self.active -= 1
