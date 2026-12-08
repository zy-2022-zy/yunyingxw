"""Expose Hangzhou Telecom imports and port lookups to the local workbench."""

import base64
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field, NaiveDatetime, StringConstraints, model_validator

from app.config import settings
from app.core.operation_log import log_step
from app.operators.hangzhou_telecom import CHINA_TIME, HangzhouTelecomClient, PlatformError
from app.services.hangzhou_telecom_import import (
    LOG_FIELDS,
    MAX_UPLOAD_BYTES,
    ImportFileError,
    ImportLog,
    LogStage,
    build_import_log,
    export_import_details,
    is_port_import_log,
    platform_basename,
    prepare_import,
    read_log_file,
)


router = APIRouter(prefix="/api/hangzhou-telecom", tags=["杭州电信"])
client = HangzhouTelecomClient(settings)
PortNumber = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64, pattern=r"^[0-9]+$")]


class QueryRequest(BaseModel):
    kind: Literal["ports", "failures"] = "ports"
    pport: PortNumber
    cport: PortNumber | None = None
    page: int = Field(default=1, ge=1)
    rows: int = Field(default=10, ge=1, le=50)


class PortRecord(BaseModel):
    pport: str
    cport: str
    company_name: str = ""
    signature: str = ""
    created_at: str = ""
    failure_reason: str | None = None


class QueryResult(BaseModel):
    kind: Literal["ports", "failures"]
    page: int
    rows: int
    records: list[PortRecord]
    possibly_has_more: bool


FileName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class ImportReceipt(BaseModel):
    status: Literal["submitted"] = "submitted"
    archive_name: str
    excel_files: list[str]
    submitted_at: str


class ImportLogRequest(BaseModel):
    file_name: FileName | None = None
    start_at: NaiveDatetime | None = None
    end_at: NaiveDatetime | None = None
    page: int = Field(default=1, ge=1)
    rows: int = Field(default=10, ge=1, le=50)

    @model_validator(mode="after")
    def check_time_range(self):
        if (self.start_at is None) != (self.end_at is None):
            raise ValueError("请同时填写开始和结束时间。")
        if self.start_at is not None and self.end_at is not None and self.end_at < self.start_at:
            raise ValueError("结束时间不能早于开始时间。")
        return self


class ImportLogResult(BaseModel):
    records: list[ImportLog]
    page: int
    rows: int
    possibly_has_more: bool


class ImportDownloadRequest(BaseModel):
    file_name: FileName
    operated_at: NaiveDatetime
    stage: LogStage


TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def _operator_time_range(start: datetime, end: datetime) -> str:
    return start.strftime(TIME_FORMAT) + "#" + end.strftime(TIME_FORMAT)


def _text(record: dict, field: str) -> str:
    value = record.get(field)
    return value.strip() if isinstance(value, str) else ""


def _port(record: dict, field: str) -> str:
    value = record.get(field)
    port = str(value).strip() if isinstance(value, str) or type(value) is int else ""
    if not port.isascii() or not port.isdigit():
        raise PlatformError("杭州电信平台返回了缺失或无效的端口号。")
    return port


@router.post("/query", response_model=QueryResult)
def query(request: QueryRequest, response: Response) -> QueryResult:
    params = request.model_dump(exclude={"kind"}, exclude_none=True)
    failures = request.kind == "failures"
    try:
        with log_step("查询平台端口记录", page=request.page, page_size=request.rows, has_child=request.cport is not None):
            rows = client.query(failures=failures, params=params)
        with log_step("整理杭州电信结果", rows=len(rows)):
            records = [
                PortRecord(
                    pport=_port(row, "pport"),
                    cport=_port(row, "cport"),
                    company_name=_text(row, "sjsykhmc" if failures else "companyName"),
                    signature=_text(row, "cportqm" if failures else "cportsignature"),
                    created_at=_text(row, "createdate"),
                    failure_reason=_text(row, "failureReasonname") if failures else None,
                )
                for row in rows
            ]
    except PlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    return QueryResult(
        kind=request.kind,
        page=request.page,
        rows=request.rows,
        records=records,
        possibly_has_more=len(records) >= request.rows,
    )


@router.post("/imports", response_model=ImportReceipt)
def submit_import(response: Response, file: Annotated[UploadFile, File()]) -> ImportReceipt:
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="上传文件不能超过 50 MB。")
    try:
        archive_name, archive, excel_files = prepare_import(file.filename or "", content)
    except ImportFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    submitted_at = datetime.now(CHINA_TIME).isoformat(timespec="seconds")
    try:
        with log_step("提交杭州电信子端口导入", excel_file_count=len(excel_files)):
            client.submit_import({"fileName": archive_name, "file": base64.b64encode(archive).decode("ascii")})
    except PlatformError as exc:
        detail = str(exc)
        if exc.status_code in (502, 504):
            detail += " 请先按文件名查询导入日志，再决定是否重新提交。"
        raise HTTPException(status_code=exc.status_code, detail=detail) from None
    response.headers["Cache-Control"] = "no-store"
    return ImportReceipt(archive_name=archive_name, excel_files=excel_files, submitted_at=submitted_at)


@router.post("/imports/query", response_model=ImportLogResult)
def query_imports(request: ImportLogRequest, response: Response) -> ImportLogResult:
    params = {"page": request.page, "rows": request.rows}
    if request.file_name:
        params["fileName"] = request.file_name
    if request.start_at is not None and request.end_at is not None:
        params["operateTime"] = _operator_time_range(request.start_at, request.end_at)
    try:
        with log_step("查询杭州电信导入日志", page=request.page, page_size=request.rows):
            rows = client.import_logs(params)
        records = [build_import_log(row) for row in rows if is_port_import_log(row)]
    except PlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    return ImportLogResult(records=records, page=request.page, rows=request.rows, possibly_has_more=len(rows) >= request.rows)


@router.post("/imports/download")
def download_import_log(request: ImportDownloadRequest) -> Response:
    key = request.operated_at.replace(microsecond=0)
    try:
        rows = client.import_logs({
            "fileName": request.file_name,
            "operateTime": _operator_time_range(key - timedelta(seconds=1), key + timedelta(seconds=1)),
            "page": 1,
            "rows": 50,
        })
        matches = [
            row for row in rows
            if is_port_import_log(row) and _text(row, "fileName") == request.file_name
            and _text(row, "operateTime") == key.strftime(TIME_FORMAT)
        ]
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail="有多批记录使用同一文件名和操作时间，无法确定要下载的日志。")
        raw = read_log_file(matches[0], request.stage) if matches else None
    except (PlatformError, ImportFileError) as exc:
        status = exc.status_code if isinstance(exc, PlatformError) else 502
        raise HTTPException(status_code=status, detail=str(exc)) from None
    if not raw:
        raise HTTPException(status_code=404, detail="该批次暂无对应的日志文件。")
    name_field, _ = LOG_FIELDS[request.stage]
    filename = platform_basename(_text(matches[0], name_field)) or "杭州电信处理日志.csv"
    return Response(raw, media_type="application/octet-stream", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe=""),
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/imports/export")
def export_import_result(batch: ImportLog) -> Response:
    try:
        content = export_import_details(batch)
    except ImportFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    name = PurePosixPath(platform_basename(batch.file_name)).stem or "杭州电信"
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name + "_加工明细.xlsx", safe=""),
        "X-Content-Type-Options": "nosniff",
    })
