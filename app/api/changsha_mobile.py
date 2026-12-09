"""长沙移动 Excel 预检、门户上报与集团驳回导出。"""

import hashlib
import re
from datetime import date
from pathlib import PureWindowsPath
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.core.operation_log import bind_log_task, log_event
from app.services.changsha_mobile_service import changsha_mobile_service as service, read_json


router = APIRouter(prefix="/api/changsha-mobile", tags=["长沙移动"])
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_FILES = 200


class RejectRequest(BaseModel):
    start: date | None = None
    end: date | None = None
    batch_id: str | None = Field(default=None, pattern=r"^[0-9]{12,64}$")
    results_only: bool = False


@router.get("/jobs")
def jobs(kind: Literal["filing", "reject", "precheck"] | None = None):
    return {"ready": service.command() is not None, "running": service.active_id is not None, "jobs": service.recent(kind)}


@router.get("/jobs/{job_id}")
async def job(job_id: str):
    return service.get(job_id)


@router.get("/jobs/{job_id}/files/{index}")
async def download(job_id: str, index: int):
    bind_log_task(job_id)
    path = service.download(job_id, index)
    return FileResponse(path, filename=path.name)


@router.get("/jobs/{job_id}/results/{index}")
def filing_result(job_id: str, index: int, page: Annotated[int, Query(ge=1, le=21000)] = 1):
    bind_log_task(job_id)
    result = service.result_page(job_id, index, page)
    log_event("读取 SEDP 上报结果", rows=len(result["rows"]), page=page)
    return result


@router.post("/jobs/{job_id}/retry", status_code=202)
async def retry_filing(job_id: str):
    bind_log_task(job_id)
    if not service.get(job_id)["can_retry"]:
        raise HTTPException(409, "该任务当前无法继续报备。")
    request = read_json(service.directory(job_id) / "request.json")
    return service.start(request)


@router.post("/files/{kind}", status_code=202)
async def create_filing(
    kind: Literal["precheck", "filing"], files: Annotated[list[UploadFile], File()],
):
    service.check_ready()
    if not 1 <= len(files) <= MAX_FILES:
        raise HTTPException(422, f"请选择 1 到 {MAX_FILES} 个 Excel 文件。")
    names = set()
    for file in files:
        name = file.filename or ""
        if (len(name) > 120 or not name.lower().endswith(".xlsx")
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or PureWindowsPath(name).is_reserved()):
            raise HTTPException(422, "请选择文件名有效的 .xlsx 文件。")
        if name.casefold() in names:
            raise HTTPException(422, "同一任务中请使用不同的文件名。")
        names.add(name.casefold())
        if file.size is not None and not 0 < file.size <= MAX_FILE_BYTES:
            raise HTTPException(422, f"{name} 必须为非空文件，且大小不超过 200 MB。")

    job_id = uuid4().hex
    directory = service.directory(job_id) / "input"
    directory.mkdir(parents=True)
    inputs = []
    try:
        for file in files:
            digest = hashlib.sha256()
            size = 0
            with (directory / file.filename).open("xb") as output:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise HTTPException(422, f"{file.filename} 超过 200 MB。")
                    digest.update(chunk)
                    output.write(chunk)
            if not size:
                raise HTTPException(422, f"{file.filename} 为空文件。")
            inputs.append({"name": file.filename, "sha256": digest.hexdigest()})
        return service.start({"kind": kind, "files": inputs, "input_id": job_id}, job_id)
    finally:
        if not (directory.parent / "request.json").is_file():
            for item in directory.iterdir():
                item.unlink()
            directory.rmdir()
            directory.parent.rmdir()


@router.post("/group-reject", status_code=202)
async def create_reject(request: RejectRequest):
    if bool(request.start) != bool(request.end) or (request.start and request.start > request.end):
        raise HTTPException(422, "请填写有效的开始和结束日期。")
    if not request.start and not request.batch_id:
        raise HTTPException(422, "请填写日期范围或完整批次号。")
    data = request.model_dump(mode="json")
    if request.batch_id:
        data["results_only"] = True
    return service.start({"kind": "reject", **data})
