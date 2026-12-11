"""Expose Hangzhou Telecom services to the local workbench."""

import base64
from datetime import date, datetime, timedelta
from pathlib import PurePosixPath
from typing import Annotated, Callable, Literal
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field, NaiveDatetime, StringConstraints, ValidationError, model_validator

from app.config import settings
from app.core.operation_log import log_step
from app.operators.hangzhou_telecom import Attachments, CHINA_TIME, HangzhouTelecomClient, PlatformError, SignatureRejected
from app.services.hangzhou_signature_batch import (
    HEADERS as BATCH_HEADERS,
    MAX_BATCH_BYTES,
    TYPES as BATCH_TYPES,
    Application as BatchApplication,
    BatchError,
    BatchPreview,
    BatchReceipts,
    BatchResult,
    BatchRow,
    application_batch_id,
    read_workbook,
)
from app.services.hangzhou_telecom_import import (
    LOG_FIELDS,
    MAX_UPLOAD_BYTES,
    ImportFileError,
    ImportLog,
    LogStage,
    TrafficProvinceError,
    build_import_log,
    export_import_details,
    is_port_import_log,
    is_traffic_import_log,
    platform_basename,
    prepare_import,
    read_log_file,
    read_traffic_errors,
    validate_import_excel,
)


router = APIRouter(prefix="/api/hangzhou-telecom", tags=["杭州电信"])
client = HangzhouTelecomClient(settings)
batch_receipts = BatchReceipts(settings.operation_log_dir.parent / "hangzhou-signature-batches.sqlite3")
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
    task_type: Literal["realname", "traffic"] = "realname"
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


class ImportBatchKey(BaseModel):
    file_name: FileName
    operated_at: NaiveDatetime


class ImportDownloadRequest(ImportBatchKey):
    stage: LogStage


class TrafficImportReceipt(BaseModel):
    status: Literal["submitted"] = "submitted"
    file_name: str
    submitted_at: str


class TrafficImportLog(BaseModel):
    file_name: str
    operator: str
    operated_at: str
    province_status: str
    has_province_log: bool
    province_errors: list[TrafficProvinceError] = Field(default_factory=list)
    province_log_message: str = ""


class TrafficImportLogResult(BaseModel):
    task_type: Literal["traffic"] = "traffic"
    records: list[TrafficImportLog]
    page: int
    rows: int
    possibly_has_more: bool


RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
SignatureType = Annotated[int, Field(ge=1, le=6)]
DateRange = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}#\d{4}-\d{2}-\d{2}$")]


class SignatureQuery(BaseModel):
    company_name: RequiredText | None = Field(default=None, serialization_alias="companyName")
    credit_code: RequiredText | None = Field(default=None, serialization_alias="creditCode")
    signature: RequiredText | None = None
    signature_type: SignatureType | None = Field(default=None, serialization_alias="signatureType")
    signature_status: Annotated[int, Field(ge=1, le=5)] | None = Field(default=None, serialization_alias="signatureStatus")
    created_by: RequiredText | None = Field(default=None, serialization_alias="createUserName")
    created_range: DateRange | None = Field(default=None, serialization_alias="createDt", description="创建日期范围，格式 YYYY-MM-DD#YYYY-MM-DD")
    reviewed_range: DateRange | None = Field(default=None, serialization_alias="reviewTime", description="审核日期范围，格式 YYYY-MM-DD#YYYY-MM-DD")
    review_city_code: RequiredText | None = Field(default=None, serialization_alias="reviewCityCode")
    page: int = Field(default=1, ge=1)
    rows: int = Field(default=10, ge=1, le=50)

    @model_validator(mode="after")
    def check_date_ranges(self):
        for value in (self.created_range, self.reviewed_range):
            if value:
                start, end = map(date.fromisoformat, value.split("#"))
                if end < start:
                    raise ValueError("结束日期不能早于开始日期。")
        return self


class SignatureRecord(BaseModel):
    id: str | None
    company_name: str
    credit_code: str
    signature: str
    signature_type: int | None
    signature_type_name: str
    signature_status: int | None
    signature_status_name: str
    review_city_code: str
    review_city_name: str
    created_at: str
    created_by: str
    reviewed_at: str


class SignatureQueryResult(BaseModel):
    records: list[SignatureRecord]
    page: int
    rows: int
    possibly_has_more: bool


class SignatureApplication(BaseModel):
    company_name: RequiredText = Field(serialization_alias="companyName")
    credit_code: RequiredText = Field(serialization_alias="creditCode")
    signature: RequiredText
    signature_type: SignatureType = Field(serialization_alias="signatureType", description="1 商标，2 专利，3 软著，4 网站，5 公司简称，6 管控")
    signature_status: Literal["1", "2"] = Field(serialization_alias="signatureStatus", description="1 暂存，2 正式提交")
    custom_field1: RequiredText | None = Field(default=None, serialization_alias="customField1")
    custom_field2: RequiredText | None = Field(default=None, serialization_alias="customField2")
    custom_field3: RequiredText | None = Field(default=None, serialization_alias="customField3")
    custom_field4: RequiredText | None = Field(default=None, serialization_alias="customField4")
    custom_field5: RequiredText | None = Field(default=None, serialization_alias="customField5")
    custom_field6: RequiredText | None = Field(default=None, serialization_alias="customField6")
    attach_file1: UploadFile | None = None
    attach_file2: UploadFile | None = None


class SignatureReceipt(BaseModel):
    status: Literal["draft_saved", "submitted"]
    company_name: str
    signature: str
    submitted_at: str


TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
SIGNATURE_FIELDS = {
    1: ("商标名称", "商标编号", "注册人名称", "注册日期", "商标截止时间", "国际分类"),
    2: ("发明名称", "专利权人", "专利证书号", "专利号", "专利生效日期", "专利截止日期"),
    3: ("软件名称", "著作权人", "证书号", "软著生效日期", "软著截止日期"),
    4: ("网站域名/服务名称", "主办单位名称", "ICP备案/许可证号", "审核通过日期"),
    5: ("法定代表人", "公司成立日期", "公司存续时间"),
}
SIGNATURE_DATES = {1: (4, 5), 2: (5, 6), 3: (4, 5), 4: (4,), 5: (2, 3)}
ATTACHMENT_FORMATS = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".jpg": ("image/jpeg", b"\xff\xd8"),
    ".jpeg": ("image/jpeg", b"\xff\xd8"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
}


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


def _upload_content(file: UploadFile) -> bytes:
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="上传文件不能超过 50 MB。")
    return content


def _signature_attachments(request: SignatureApplication, read_content: Callable[[UploadFile], bytes] = _upload_content) -> Attachments:
    labels = SIGNATURE_FIELDS.get(request.signature_type, ())
    if request.signature_status == "2" and labels:
        missing = [label for i, label in enumerate(labels, 1) if getattr(request, f"custom_field{i}") is None]
        if not request.attach_file1:
            missing.append("单位证件")
        if not request.attach_file2:
            missing.append("签名证明材料")
        if missing:
            raise HTTPException(status_code=422, detail="正式提交缺少材料：" + "、".join(missing))

    for i in SIGNATURE_DATES.get(request.signature_type, ()):
        value = getattr(request, f"custom_field{i}")
        if value is None:
            continue
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail=f"{labels[i - 1]}需为有效的 YYYY-MM-DD 日期。") from None

    attachments = {}
    for index, file in enumerate((request.attach_file1, request.attach_file2), 1):
        if file is None:
            continue
        name = platform_basename(file.filename or "")
        content = read_content(file)
        if not name or not content or any(ord(c) < 32 for c in name):
            raise HTTPException(status_code=422, detail=f"附件 {index} 的文件名或内容无效。")
        content_type = "application/octet-stream"
        if labels:
            suffix = PurePosixPath(name).suffix.lower()
            expects_pdf = index == 1 or request.signature_type <= 3
            allowed = {".pdf"} if expects_pdf else {".jpg", ".jpeg", ".png"}
            if suffix not in allowed or not content.startswith(ATTACHMENT_FORMATS[suffix][1]):
                formats = "PDF" if expects_pdf else "JPG 或 PNG"
                raise HTTPException(status_code=422, detail=f"附件 {index} 需为有效的 {formats} 文件。")
            content_type = ATTACHMENT_FORMATS[suffix][0]
        attachments[f"attachFile{index}"] = (name, content, content_type)
    return attachments


def _signature_params(request: SignatureApplication) -> dict:
    return request.model_dump(by_alias=True, exclude_none=True, exclude={"attach_file1", "attach_file2"})


def _prepare_signature_batch(file: UploadFile, attachments: list[UploadFile]) -> tuple[BatchPreview, list[BatchApplication]]:
    name = platform_basename(file.filename or "")
    if PurePosixPath(name).suffix.lower() != ".xlsx":
        raise HTTPException(status_code=422, detail="请选择签名批量申请模板（.xlsx）。")
    content = _upload_content(file)
    try:
        inputs = read_workbook(content)
    except BatchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    sources = {}
    for attachment in attachments:
        filename = platform_basename(attachment.filename or "").casefold()
        if not filename or filename in sources:
            raise HTTPException(status_code=422, detail="证明材料文件名不能为空或重复。")
        sources[filename] = attachment
    if sum(attachment.size or 0 for attachment in attachments) + len(content) > MAX_BATCH_BYTES:
        raise HTTPException(status_code=413, detail="Excel 与证明附件合计不能超过 100 MB。")

    cache = {}
    remaining = MAX_BATCH_BYTES - len(content)

    def read_once(upload: UploadFile) -> bytes:
        nonlocal remaining
        key = id(upload)
        if key not in cache:
            data = _upload_content(upload)
            remaining -= len(data)
            if remaining < 0:
                raise HTTPException(status_code=413, detail="Excel 与证明附件合计不能超过 100 MB。")
            cache[key] = data
        return cache[key]

    labels = {field: label for label, field in BATCH_HEADERS.items()}
    seen = {}
    rows = []
    applications = []
    for number, values, message in inputs:
        row = BatchRow(row_number=number, company_name=values["company_name"], signature=values["signature"])
        rows.append(row)
        if message:
            row.status, row.message = "invalid", message
            continue
        fields = {key: value for key, value in values.items() if value}
        fields["signature_type"] = BATCH_TYPES.get(values["signature_type"], values["signature_type"])
        fields["signature_status"] = "2"
        try:
            for key in ("attach_file1", "attach_file2"):
                filename = fields.pop(key, "")
                if filename:
                    attachment = sources.get(filename.casefold())
                    if attachment is None:
                        raise HTTPException(status_code=422, detail=f"未找到{labels[key]}指定的附件「{filename}」。")
                    fields[key] = attachment
            application = SignatureApplication.model_validate(fields)
            row.signature_type = application.signature_type
            documents = _signature_attachments(application, read_once)
            identity = (application.credit_code.casefold(), application.signature, application.signature_type)
            if identity in seen:
                raise HTTPException(status_code=422, detail=f"与第 {seen[identity]} 行为同一企业、签名和类型。")
            seen[identity] = number
            applications.append(BatchApplication(number, _signature_params(application), documents))
        except ValidationError as exc:
            names = dict.fromkeys(labels[problem["loc"][0]] for problem in exc.errors() if problem["loc"][0] in labels)
            row.status, row.message = "invalid", "请核对 " + "、".join(names) + "。"
        except HTTPException as exc:
            if exc.status_code == 413:
                raise
            row.status, row.message = "invalid", str(exc.detail)

    namespace = (settings.hangzhou_telecom_base_url, settings.hangzhou_telecom_app_id.get_secret_value())
    batch_id = application_batch_id(applications, namespace) if len(applications) == len(rows) else None
    return BatchPreview(file_name=name, rows=rows, batch_id=batch_id), applications


def _signature_record(row: dict) -> SignatureRecord:
    return SignatureRecord(
        id=str(row["id"]) if row.get("id") is not None else None,
        company_name=_text(row, "companyName"),
        credit_code=_text(row, "creditCode"),
        signature=_text(row, "signature"),
        signature_type=row.get("signatureType") or None,
        signature_type_name=_text(row, "signatureTypename"),
        signature_status=row.get("signatureStatus") or None,
        signature_status_name=_text(row, "signatureStatusname"),
        review_city_code=_text(row, "reviewCityCode"),
        review_city_name=_text(row, "reviewCityCodename"),
        created_at=_text(row, "createDt"),
        created_by=_text(row, "createUserName"),
        reviewed_at=_text(row, "reviewTime"),
    )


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
    content = _upload_content(file)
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


def _fetch_import_logs(request: ImportLogRequest) -> list[dict]:
    params = {"page": request.page, "rows": request.rows}
    if request.file_name:
        name = request.file_name
        if request.task_type == "traffic" and not is_traffic_import_log({"fileName": name}):
            suffix = PurePosixPath(name).suffix
            if suffix.lower() in {".xls", ".xlsx"}:
                name = name.removesuffix(suffix)
        params["fileName"] = name
    if request.start_at is not None and request.end_at is not None:
        params["operateTime"] = _operator_time_range(request.start_at, request.end_at)
    with log_step("查询杭州电信导入日志", page=request.page, page_size=request.rows):
        return client.import_logs(params)


@router.post("/imports/query", response_model=ImportLogResult | TrafficImportLogResult, summary="查询实名和引流导入日志")
def query_imports(request: ImportLogRequest, response: Response) -> ImportLogResult | TrafficImportLogResult:
    """按任务类型筛选共用导入日志。页码与运营商日志一致。"""
    try:
        rows = _fetch_import_logs(request)
    except PlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    pagination = {"page": request.page, "rows": request.rows, "possibly_has_more": len(rows) >= request.rows}
    if request.task_type == "traffic":
        records = [_traffic_import_log(row) for row in rows if is_traffic_import_log(row)]
        return TrafficImportLogResult(records=records, **pagination)
    return ImportLogResult(records=[build_import_log(row) for row in rows if is_port_import_log(row)], **pagination)


@router.post("/imports/download")
def download_import_log(request: ImportDownloadRequest) -> Response:
    return _download_import_log(request, request.stage, is_port_import_log)


def _find_import_log(request: ImportBatchKey, matches_task: Callable[[dict], bool]) -> dict | None:
    key = request.operated_at.replace(microsecond=0)
    try:
        rows = client.import_logs({
            "fileName": request.file_name,
            "operateTime": _operator_time_range(key - timedelta(seconds=1), key + timedelta(seconds=1)),
            "page": 1,
            "rows": 50,
        })
    except PlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    matches = [
        row for row in rows
        if matches_task(row) and _text(row, "fileName") == request.file_name
        and _text(row, "operateTime") == key.strftime(TIME_FORMAT)
    ]
    if len(matches) > 1:
        raise HTTPException(status_code=409, detail="有多批记录使用同一文件名和操作时间，无法确定要查询的批次。")
    return matches[0] if matches else None


def _download_import_log(request: ImportBatchKey, stage: LogStage, matches_task: Callable[[dict], bool]) -> Response:
    row = _find_import_log(request, matches_task)
    try:
        raw = read_log_file(row, stage) if row is not None else None
    except ImportFileError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    if not raw:
        raise HTTPException(status_code=404, detail="该批次暂无对应的日志文件。")
    name_field, _ = LOG_FIELDS[stage]
    filename = platform_basename(_text(row, name_field)) or "杭州电信处理日志.csv"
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


@router.post("/signatures", response_model=SignatureReceipt, summary="新增签名申请")
def submit_signature(
    request: Annotated[SignatureApplication, Form(media_type="multipart/form-data")], response: Response,
) -> SignatureReceipt:
    """按 SP 客户版接口协议附录 B.1 提供相应的活动字段和附件。"""
    attachments = _signature_attachments(request)
    params = _signature_params(request)
    submitted_at = datetime.now(CHINA_TIME).isoformat(timespec="seconds")
    try:
        with log_step("新增杭州电信签名申请", attachment_count=len(attachments)):
            client.submit_signature(params, attachments)
    except PlatformError as exc:
        detail = str(exc)
        if exc.status_code in (502, 504):
            detail += " 请先查询签名申请列表，再决定是否重新提交。"
        raise HTTPException(status_code=exc.status_code, detail=detail) from None
    response.headers["Cache-Control"] = "no-store"
    return SignatureReceipt(
        status="draft_saved" if request.signature_status == "1" else "submitted",
        company_name=request.company_name,
        signature=request.signature,
        submitted_at=submitted_at,
    )


BatchID = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


def _run_signature_batch(batch_id: str, applications: list[BatchApplication], preview: BatchPreview) -> None:
    rows = [row.model_copy(update={"status": "queued"}) for row in preview.rows]
    for application, row in zip(applications, rows, strict=True):
        row.status = "sending"
        if not batch_receipts.save(batch_id, rows, "running"):
            return
        try:
            with log_step("提交杭州电信批量签名申请", excel_row=row.row_number, attachment_count=len(application.attachments)):
                client.submit_signature(application.params, application.attachments)
        except SignatureRejected as exc:
            row.status, row.message = "rejected", exc.reason or str(exc)
        except PlatformError as exc:
            if exc.status_code == 503:
                row.status, row.message = "not_sent", str(exc)
            else:
                row.status, row.message = "unknown", f"{exc} 请先查询签名申请列表核对是否已受理。"
            for pending in rows:
                if pending.status == "queued":
                    pending.status, pending.message = "not_sent", "批次已暂停，本行未提交。"
            break
        else:
            row.status = "submitted"
        if not batch_receipts.save(batch_id, rows, "running"):
            return
    batch_receipts.save(batch_id, rows, "finished")


@router.post("/signatures/batch/preview", response_model=BatchPreview, summary="校验签名批量申请 Excel")
def preview_signature_batch(
    response: Response, file: Annotated[UploadFile, File()], attachments: Annotated[list[UploadFile] | None, File()] = None,
) -> BatchPreview:
    preview, _ = _prepare_signature_batch(file, attachments or [])
    response.headers["Cache-Control"] = "no-store"
    return preview


@router.post("/signatures/batch", response_model=BatchResult, status_code=202, summary="提交签名批量申请")
def submit_signature_batch(
    response: Response, background_tasks: BackgroundTasks, batch_id: Annotated[BatchID, Form()],
    file: Annotated[UploadFile, File()], attachments: Annotated[list[UploadFile] | None, File()] = None,
) -> BatchResult:
    preview, applications = _prepare_signature_batch(file, attachments or [])
    if preview.batch_id != batch_id:
        raise HTTPException(status_code=409, detail="文件内容或附件发生变化，请重新校验整批申请。")
    if batch_receipts.create(batch_id, preview.rows):
        background_tasks.add_task(_run_signature_batch, batch_id, applications, preview)
    return signature_batch_result(batch_id, response)


@router.get("/signatures/batch/{batch_id}", response_model=BatchResult, summary="查看签名批量申请回执")
def signature_batch_result(batch_id: BatchID, response: Response) -> BatchResult:
    response.headers["Cache-Control"] = "no-store"
    result = batch_receipts.get(batch_id)
    if result is None:
        raise HTTPException(status_code=404, detail="暂无对应的批量申请回执。")
    return result


@router.post("/signatures/query", response_model=SignatureQueryResult, summary="查询签名申请")
def query_signatures(request: SignatureQuery, response: Response) -> SignatureQueryResult:
    try:
        with log_step("查询杭州电信签名申请", page=request.page, page_size=request.rows):
            rows = client.signature_list(request.model_dump(by_alias=True, exclude_none=True))
        records = [_signature_record(row) for row in rows]
    except PlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    except ValidationError:
        raise HTTPException(status_code=502, detail="杭州电信平台返回的签名记录字段格式异常。") from None
    response.headers["Cache-Control"] = "no-store"
    return SignatureQueryResult(records=records, page=request.page, rows=request.rows, possibly_has_more=len(rows) >= request.rows)


@router.post("/traffic/imports", response_model=TrafficImportReceipt, summary="上报引流号码和短链")
def submit_traffic_import(response: Response, file: Annotated[UploadFile, File()]) -> TrafficImportReceipt:
    """上传平台引流模板 Excel。提交后通过批次查询查看处理进度。"""
    content = _upload_content(file)
    try:
        name = validate_import_excel(file.filename or "", content)
    except ImportFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    submitted_at = datetime.now(CHINA_TIME).isoformat(timespec="seconds")
    try:
        with log_step("提交杭州电信引流导入"):
            client.submit_traffic_import({"fileName": name, "file": base64.b64encode(content).decode("ascii")})
    except PlatformError as exc:
        detail = str(exc)
        if exc.status_code in (502, 504):
            detail += " 请先按文件名查询引流导入日志，再决定是否重新提交。"
        raise HTTPException(status_code=exc.status_code, detail=detail) from None
    response.headers["Cache-Control"] = "no-store"
    return TrafficImportReceipt(file_name=name, submitted_at=submitted_at)


def _traffic_import_log(row: dict) -> TrafficImportLog:
    status = _text(row, "importStatusName") or {"1": "未执行", "2": "执行中", "3": "执行完成"}.get(str(row.get("importStatus")), "")
    log = TrafficImportLog(
        file_name=_text(row, "fileName"),
        operator=_text(row, "operator"),
        operated_at=_text(row, "operateTime"),
        province_status=status,
        has_province_log=False,
    )
    try:
        raw = read_log_file(row, "province")
        if raw:
            log.has_province_log = True
            log.province_errors = read_traffic_errors(raw)
        elif _text(row, "errorLogFileName") not in {"", "-", "—"}:
            log.province_log_message = "平台返回了省侧错误文件名，文件内容暂未返回。"
    except ImportFileError as exc:
        log.province_log_message = str(exc)
    return log


@router.post("/traffic/imports/query", response_model=TrafficImportLogResult, summary="查询引流导入批次")
def query_traffic_imports(request: ImportLogRequest, response: Response) -> ImportLogResult | TrafficImportLogResult:
    return query_imports(request.model_copy(update={"task_type": "traffic"}), response)


@router.post("/traffic/imports/details", response_model=TrafficImportLog, summary="查询引流批次的最新省侧结果")
def traffic_import_details(request: ImportBatchKey, response: Response) -> TrafficImportLog:
    row = _find_import_log(request, is_traffic_import_log)
    if row is None:
        raise HTTPException(status_code=404, detail="平台暂未返回该引流批次，请核对文件名和操作时间。")
    response.headers["Cache-Control"] = "no-store"
    return _traffic_import_log(row)


@router.post("/traffic/imports/download", summary="下载引流原始处理日志")
def download_traffic_import_log(request: ImportBatchKey) -> Response:
    return _download_import_log(request, "province", is_traffic_import_log)
