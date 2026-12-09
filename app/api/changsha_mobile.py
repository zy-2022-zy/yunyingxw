"""长沙移动 Excel 预检、门户上报与集团驳回导出。"""

import hashlib
import re
from datetime import date
from pathlib import PureWindowsPath
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.core.operation_log import bind_log_task, log_event
from app.services.changsha_mobile_service import changsha_mobile_service as service, read_json


router = APIRouter(prefix="/api/changsha-mobile", tags=["长沙移动"])
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_FILES = 200


QueryMode = Literal["automation", "api"]


class QueryRequest(BaseModel):
    mode: QueryMode = "automation"


class RejectRequest(QueryRequest):
    start: date | None = None
    end: date | None = None
    batch_id: str | None = Field(default=None, pattern=r"^[0-9]{12,64}$")
    results_only: bool = False
    create_full_export: bool = False


class RejectListRequest(QueryRequest):
    start: date
    end: date
    port_type: Literal["standard", "5g"] = "standard"
    page: int = Field(default=1, ge=1, le=1_000_000)


class ImportResultRequest(QueryRequest):
    batch_id: str = Field(pattern=r"^[0-9]{12,64}$")
    download_failures: bool = False
    export_batch_id: str | None = Field(default=None, pattern=r"^[0-9]{12,64}$")


@router.get("/jobs")
def jobs(kind: Literal["filing", "reject", "precheck", "import_result", "reject_list"] | None = None,
         mode: QueryMode | None = None):
    return {"ready": service.command() is not None, "running": service.running,
            "jobs": service.recent(kind, mode)}


@router.get("/jobs/{job_id}")
async def job(job_id: str):
    return service.get(job_id)


@router.post("/session", status_code=202)
async def open_session():
    return service.start({"mode": "api", "kind": "session"})


@router.get("/session")
def session_state():
    return {"state": service.portal_session_state()}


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
    mode: Annotated[QueryMode, Form()] = "automation",
    filing_type: Annotated[Literal["STANDARD", "5G"] | None, Form()] = None,
):
    if kind == "filing" and mode == "api":
        raise HTTPException(409, "普短和 5G 的新报备尚未接入直连提交接口。当前可进行本地预检和已有批次查询。")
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
        return service.start({"kind": kind, "files": inputs, "input_id": job_id, "mode": mode,
                              "filing_type": filing_type}, job_id)
    finally:
        if not (directory.parent / "request.json").is_file():
            for item in directory.iterdir():
                item.unlink()
            directory.rmdir()
            directory.parent.rmdir()


@router.post("/import-result", status_code=202)
async def create_import_result(request: ImportResultRequest):
    if request.export_batch_id and (request.mode != "api" or not request.download_failures):
        raise HTTPException(422, "导出批次号仅用于接口模式下载失败明细。")
    if request.export_batch_id == request.batch_id:
        raise HTTPException(422, "导入批次号和导出批次号必须不同。")
    return service.start({"kind": "import_result", **request.model_dump()})


@router.post("/group-reject/list", status_code=202)
async def create_reject_list(request: RejectListRequest):
    if request.port_type == "5g":
        raise HTTPException(422, "5G 上报结果在报备上报中查看，集团驳回查询仅用于普短和视频短信。")
    if request.start > request.end:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    if request.start.strftime("%Y-%m") != request.end.strftime("%Y-%m"):
        raise HTTPException(422, "真实端口查询请选择同一月份内的日期。")
    return service.start({"kind": "reject_list", "query_basis": "created", **request.model_dump(mode="json")})


@router.post("/group-reject", status_code=202)
async def create_reject(request: RejectRequest):
    if request.create_full_export:
        raise HTTPException(422, "请选择日期，按真实端口数据管理导出集团驳回结果。")
    if bool(request.start) != bool(request.end) or (request.start and request.start > request.end):
        raise HTTPException(422, "请填写有效的开始和结束日期。")
    if not request.start and not request.batch_id:
        raise HTTPException(422, "请填写日期范围或完整批次号。")
    if request.results_only and not request.batch_id:
        raise HTTPException(422, "请填写已有真实端口导出批次号。")
    if request.start and request.end and request.start.strftime("%Y-%m") != request.end.strftime("%Y-%m"):
        raise HTTPException(422, "真实端口导出请选择同一月份内的日期。")
    data = {**request.model_dump(mode="json"), "results_only": bool(request.batch_id)}
    return service.start({"kind": "reject", "query_basis": "created", **data})
