"""长沙移动 Excel 预检、门户上报与集团驳回导出。"""

import asyncio
import hashlib
import re
from collections import Counter
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from pydantic import BaseModel, Field

from app.config import settings
from app.core import workbench_auth
from app.core.operation_log import bind_log_batch, bind_log_task, log_event, mark_operation_partial, operation_request_id
from app.services.changsha_mobile_service import changsha_mobile_service as service, read_json


router = APIRouter(prefix="/api/changsha-mobile", tags=["长沙移动"])
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_FILES = 200
GATEWAY_FILE_BYTES = 2 * 1024 * 1024
GATEWAY_RESULT_HEADERS = {
    "ports": ("真实端口查询", ("子端口", "主端口", "企业名称", "签名", "创建时间", "状态")),
    "rejects": ("集团驳回查询", ("子端口", "主端口", "企业名称", "签名", "创建时间", "驳回说明")),
    "failures": ("批次失败明细", ("行号", "数据编号", "失败原因")),
    "reject_sedp": ("集团驳回-SEDP", ("子端口", "签名", "报备结果", "备注")),
    "batch_audit": ("批次子端口状态", ("Excel 行号", "子端口号", "局数据端口", "操作类型", "状态", "门户时间", "说明")),
    "import_rows": ("子端口导入结果", ("子端口号", "时间", "导入结果")),
    "port_info": ("端口信息", ("子端口号", "时间", "状态")),
    "workflow": ("子端口流程", ("子端口号", "导入时间", "导入结果", "审核节点", "门户当前状态")),
    "query_detail": ("长沙端口查询", ("子端口号", "信息报送单位", "时间", "状态", "错误原因")),
}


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
    page: int | None = Field(default=None, ge=1, le=1_000_000)


class ImportResultRequest(QueryRequest):
    batch_id: str = Field(pattern=r"^[0-9]{12,64}$")
    download_failures: bool = False
    export_batch_id: str | None = Field(default=None, pattern=r"^[0-9]{12,64}$")


@router.get("/jobs")
def jobs(kind: Literal["filing", "reject", "precheck", "import_result", "reject_list"] | None = None,
         mode: Literal["automation", "api", "gateway"] | None = None):
    return {"ready": service.command() is not None, "running": service.running,
            "jobs": service.recent(kind, mode)}


@router.get("/jobs/{job_id}")
async def job(job_id: str):
    result = service.get(job_id)
    if result["kind"] == "batch_audit":
        raise HTTPException(404, "任务不存在。")
    return result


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
    mode: Annotated[Literal["automation", "api", "gateway"], Form()] = "automation",
    filing_type: Annotated[Literal["STANDARD", "5G"] | None, Form()] = None,
):
    if mode == "gateway" and kind == "filing":
        raise HTTPException(422, "请使用接口网关的报备提交入口。")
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
    return _start_reject(request, request.mode)


def _start_reject(request: RejectRequest, mode: str):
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
    if request.batch_id:
        bind_log_batch(request.batch_id)
    data = {**request.model_dump(mode="json"), "results_only": bool(request.batch_id), "mode": mode}
    return service.start({"kind": "reject", "query_basis": "created", **data})


# ---------------------------------------------------------------------------
# 数据网关：门户人工登录 → 工作台保存门户会话并签发平台 Token → 调用方带 Token 取数
# ---------------------------------------------------------------------------

gateway_router = APIRouter(prefix="/api/gateway/changsha", tags=["长沙移动数据网关"])

DEFAULT_PORTAL_BASE_URL = "https://wap.hn.10086.cn/ismsports/"
SESSION_HINTS = {
    "closed": "门户窗口未打开，请先调用 POST /auth/login。",
    "checking": "正在检查门户登录状态，请稍后重试。",
    "login_required": "请在弹出的门户窗口完成手机号、计算题和短信验证码登录。",
    "expired": "门户登录已失效，请重新调用 POST /auth/login；重新登录会签发新的平台 Token，旧 Token 立即失效。",
    "signed_in": "门户已登录，可以调用数据接口。",
    "unknown": "门户会话状态未知，请稍后重试或重新登录。",
}

# 路径来自工作进程既有实现与生产门户抓包记录；未知接口用 /portal-request 透传。
KNOWN_ENDPOINTS = [
    {"name": "真实端口数据管理列表", "method": "GET", "path": "port/real/pageList",
     "params": ["pageNum", "pageSize", "createTimeStart", "createTimeEnd",
                "dateRange[0]", "dateRange[1]", "tMonth", "tDay", "portType", "portStatus"],
     "convenience": "/real-ports"},
    {"name": "集团驳回列表", "method": "GET", "path": "port/real/pageList",
     "params": ["portStatus=31", "portType=2", "createTimeStart", "createTimeEnd", "pageNum", "pageSize"],
     "convenience": "/group-rejects"},
    {"name": "批量导入结果", "method": "GET", "path": "file/importTask/pageList",
     "params": ["taskId", "pageNum", "pageSize"], "convenience": "/import-batches"},
    {"name": "批量导入失败明细", "method": "GET", "path": "file/importTask/pageFailDataList",
     "params": ["taskId", "tMonth(取自批次行 tmonth)", "pageNum", "pageSize", "lineNo", "dataCode"],
     "convenience": "/import-batch-detail"},
    {"name": "批量导出任务", "method": "GET", "path": "file/exportTask/pageList",
     "params": ["taskId", "pageNum", "pageSize"], "convenience": "/export-tasks"},
    {"name": "端口状态字典", "method": "GET", "path": "admin-api/admin/dict/data/type/port_status",
     "params": [], "convenience": "/port-status-dict"},
    {"name": "导出文件分片列表", "method": "GET", "path": "taskExportedFile/pageList",
     "params": ["taskId", "pageNum", "pageSize"], "convenience": None},
    {"name": "真实端口批量导出", "method": "POST", "path": "port/master/submitExportTask",
     "params": [], "convenience": None},
    {"name": "驳回端口批量导出", "method": "POST", "path": "rejectPort/submitExportTask",
     "params": [], "convenience": None},
]


def _portal_base_url() -> str:
    snapshot = service.auth_snapshot()
    return snapshot.get("app_base") or settings.changsha_mobile_portal_base_url or DEFAULT_PORTAL_BASE_URL


def _validate_portal_url(url: str) -> str:
    from urllib.parse import urlparse
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        valid = (parsed.scheme == "https" and parsed.username is None and parsed.password is None
                 and (host == "10086.cn" or host.endswith(".10086.cn")))
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(422, "请输入长沙移动的 HTTPS 门户地址，或清空该字段使用工作台配置。")
    return url


def _ensure_signed_in() -> str:
    state = service.portal_session_state()
    if state == "expired":
        log_event("校验门户会话", outcome="failed", reason="session_expired")
        raise HTTPException(401, _session_expired_detail(SESSION_HINTS["expired"]))
    if state != "signed_in":
        log_event("校验门户会话", outcome="failed", reason="session_not_ready")
        raise HTTPException(401, f"门户会话未就绪（{state}）：{SESSION_HINTS.get(state, SESSION_HINTS['unknown'])}")
    return state


def _clean_path(path: str) -> str:
    if "://" in path or path.startswith("//") or ".." in path:
        raise HTTPException(422, "接口路径必须为门户内的相对路径。")
    return path


class LoginRequest(BaseModel):
    wait_seconds: int = Field(default=660, ge=30, le=1800)
    portal_base_url: str | None = None


class PortalMultipart(BaseModel):
    field: str = "file"
    file_path: str = Field(min_length=1, max_length=500)
    file_name: str | None = None
    mime_type: str | None = None
    form: dict[str, str | int | float | bool | None] = Field(default_factory=dict)


class PortalRequest(BaseModel):
    method: Literal["GET", "POST", "PUT", "DELETE"] = "GET"
    path: str = Field(min_length=1, max_length=300)
    params: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    body: Any = None
    multipart: PortalMultipart | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    timeout: int = Field(default=30, ge=1, le=120)


class ImportRealPortsRequest(BaseModel):
    """批量导入真实端口：上传 xlsx（可选图片 ZIP）→ PUT importPort 提交。"""
    file_path: str = Field(min_length=1, max_length=500)
    image_zip_path: str | None = None
    file_name: str | None = None
    filing_type: Literal["STANDARD", "5G"] = "STANDARD"
    update_if_exist: bool = False
    add_if_absent: bool = False
    # 默认只上传不提交：真正在生产门户创建报备批次需要显式 confirm。
    dry_run: bool = True


class DiscoverRequest(BaseModel):
    hash: str = "#/portReport/portfolio"


@gateway_router.get("/auth/status")
def gateway_status():
    """无需 Token：查看门户会话与平台认证状态。"""
    state = service.portal_session_state()
    snapshot = service.auth_snapshot()
    detail = service.portal_session_detail()
    return {
        "portal_session_state": state,
        "hint": SESSION_HINTS.get(state, SESSION_HINTS["unknown"]),
        "session_warning": detail.get("session_warning", ""),
        "worker_upgrade_pending": detail.get("worker_upgrade_pending", False),
        "last_probe": detail.get("last_probe"),
        "portal_base_url": _portal_base_url(),
        "portal_api_base": snapshot.get("api_base") or "",
        "portal_auth_captured": bool(snapshot),
        "portal_auth": snapshot or None,
        "platform_token_issued": workbench_auth.token_issued(),
        "platform_token_issued_at": workbench_auth.token_issued_at(),
        "static_token_configured": bool(workbench_auth.static_token()),
        "token_required": True,
        "login_endpoint": "POST /api/gateway/changsha/auth/login",
        "data_endpoint": "POST /api/gateway/changsha/portal-request",
    }


@gateway_router.post("/auth/login")
async def gateway_login(request: LoginRequest):
    """打开门户窗口等待人工登录；登录成功后工作台保存会话并签发平台 API Token。"""
    configured = settings.changsha_mobile_portal_base_url.strip()
    override = (request.portal_base_url or "").strip()
    base = _validate_portal_url(override) if override else None
    if not base and configured:
        try:
            base = _validate_portal_url(configured)
        except HTTPException as exc:
            raise HTTPException(422, "工作台配置的长沙移动门户地址无效。请在高级设置填写正确的 HTTPS 门户地址。") from exc
    payload: dict[str, Any] = {"kind": "session"}
    if base:
        payload["portal_base_url"] = base
    result = await service.run_portal_job(payload, timeout=request.wait_seconds + 30)
    if result.get("status") != "completed":
        log_event("等待门户登录", outcome="failed", reason="login_incomplete")
        raise HTTPException(401, result.get("error") or "门户登录未完成，请在门户窗口完成登录后重试。")

    deadline = monotonic() + 120
    while monotonic() < deadline:
        if service.portal_session_state() == "signed_in":
            break
        await asyncio.sleep(0.5)
    else:
        log_event("同步门户登录状态", outcome="failed", reason="login_sync_timeout")
        raise HTTPException(401, "门户窗口已打开，但等待 2 分钟仍未同步为已登录。请刷新门户会话状态。")

    token, issued_at = workbench_auth.issue_token()
    log_event("签发平台 API Token", outcome="success")
    return {
        "token": token,
        "token_type": "Bearer",
        "issued_at": issued_at,
        "portal_session_state": "signed_in",
        "portal_base_url": _portal_base_url(),
        "note": "Token 仅本次明文返回，请妥善保存；调用数据接口时放在 Authorization: Bearer <token>。",
        "example": 'curl -H "Authorization: Bearer <token>" '
                   '"http://127.0.0.1:8000/api/gateway/changsha/real-ports?start=2026-11-03&end=2026-11-28"',
    }


@gateway_router.post("/auth/logout")
async def gateway_logout(_: str = Depends(workbench_auth.require_platform_token)):
    """撤销动态签发的 Token；静态 WORKBENCH_API_TOKEN 仍有效。"""
    workbench_auth.revoke_token()
    return {"revoked": True, "static_token_configured": bool(workbench_auth.static_token())}


@gateway_router.get("/endpoints")
def gateway_endpoints(_: str = Depends(workbench_auth.require_platform_token)):
    """已知接口 + 门户页面实际调用过的接口清单。"""
    snapshot = service.auth_snapshot()
    return {
        "portal_api_base": snapshot.get("api_base") or _portal_base_url(),
        "known": KNOWN_ENDPOINTS,
        "observed": snapshot.get("observed_endpoints", []),
        "tip": "未知接口用 POST /portal-request 传 path 直接调用；POST /discover 可让门户页面重新加载并记录其接口。",
    }


@gateway_router.post("/discover")
async def gateway_discover(request: DiscoverRequest, _: str = Depends(workbench_auth.require_platform_token)):
    """切到指定门户页面（默认工作台），记录页面实际调用的门户接口路径。"""
    if not request.hash.startswith("#/"):
        raise HTTPException(422, "hash 必须是 #/ 开头的门户前端路由。")
    _ensure_signed_in()
    result = await service.run_portal_job({"kind": "discover", "hash": request.hash}, timeout=60)
    if result.get("status") != "completed":
        raise HTTPException(502, result.get("error") or "门户接口发现失败。")
    return {"portal_api_base": (result.get("snapshot") or {}).get("api_base", ""),
            "observed": result.get("observed", [])}


def _session_expired_detail(reason: str) -> dict:
    """会话失效统一成一个可识别的结构，调用方不必去猜 502 文案。"""
    return {
        "code": "session_expired",
        "message": "门户会话已失效，请重新登录后再调用。",
        "reason": reason,
        "login_endpoint": "POST /api/gateway/changsha/auth/login",
        "hint": SESSION_HINTS["expired"],
    }


async def _call_portal(method: str, path: str, params: dict, timeout: int = 30,
                       body: Any = None, headers: dict | None = None,
                       multipart: dict | None = None) -> dict:
    _ensure_signed_in()
    spec = {"method": method, "path": _clean_path(path), "params": params,
            "timeout": timeout, "body": body, "headers": headers or {}}
    if multipart:
        spec["multipart"] = multipart
    result = await service.run_portal_job({"kind": "portal_request", "spec": spec}, timeout=timeout + 45)
    if result.get("status") != "completed":
        error = str(result.get("error") or "门户接口调用失败。")
        if "登录已失效" in error or "重新登录" in error:
            log_event("调用门户接口", outcome="failed", reason="session_expired")
            raise HTTPException(401, _session_expired_detail(error))
        raise HTTPException(502, error)
    portal = result.get("portal") or {}
    if portal.get("session_expired"):
        log_event("调用门户接口", outcome="failed", reason="session_expired", portal_http_status=portal.get("status"))
        raise HTTPException(401, _session_expired_detail(portal.get("session_reason") or ""))
    if not portal.get("ok"):
        log_event("调用门户接口", outcome="failed", reason="portal_http_error", portal_http_status=portal.get("status"))
        raise HTTPException(502, {"message": "门户接口返回非成功状态", "portal": portal})
    payload = portal.get("data")
    code = str(payload.get("code")) if isinstance(payload, dict) else ""
    if re.fullmatch(r"[0-9]{3,5}", code) and code != "200":
        log_event("读取门户业务响应", outcome="failed", reason="portal_business_error", portal_code=int(code))
    return {"portal_session_state": service.portal_session_state(), **portal}


@gateway_router.post("/portal-request")
async def gateway_portal_request(request: PortalRequest, _: str = Depends(workbench_auth.require_platform_token)):
    """通用透传：带门户会话直连任意门户 JSON 接口，同步返回数据。"""
    mp = request.multipart.model_dump(exclude_none=True) if request.multipart else None
    return await _call_portal(request.method, request.path, request.params, request.timeout,
                              request.body, request.headers, mp)


def _validate_local_upload(raw: str, suffixes: tuple[str, ...], label: str) -> str:
    """只接受本机存在的绝对路径文件，避免把任意路径的文件透传到门户。"""
    p = Path(raw)
    if not p.is_absolute() or p.suffix.lower() not in suffixes:
        raise HTTPException(422, f"{label}必须是本机绝对路径，且格式为 {'/'.join(suffixes)}。")
    if not p.is_file():
        raise HTTPException(422, f"{label}不存在或不是文件：{raw}")
    size = p.stat().st_size
    if not 0 < size <= GATEWAY_FILE_BYTES:
        raise HTTPException(422, f"{label}必须非空且不超过 2 MB（当前 {size} 字节）。")
    return str(p)


@gateway_router.post("/import-real-ports")
async def gateway_import_real_ports(request: ImportRealPortsRequest,
                                    _: str = Depends(workbench_auth.require_platform_token)):
    """批量导入真实端口：上传数据文件（可选图片 ZIP）→ PUT importPort 提交。

    dry_run=True（默认）只上传并取得 fileId，不在门户创建导入批次；
    需要显式 dry_run=False 才执行最后的提交，避免在真实门户误产生业务记录。
    """
    _ensure_signed_in()
    data_path = _validate_local_upload(request.file_path, (".xlsx",), "数据文件")
    zip_path = (_validate_local_upload(request.image_zip_path, (".zip",), "图片文件")
                if request.image_zip_path else None)
    flags = {
        "updateIfExist": "1" if request.update_if_exist else "0",
        "addIfAbsent": "1" if request.add_if_absent else "0",
        "onlyDelete": "0", "deleteIfAbsent": "0",
    }
    if request.filing_type == "5G":
        upload_type, data_type = "57", "57"
        submit_path = "portal-api/port/master5gPort/importPort/"
        action = "批量导入5G真实端口"
    else:
        upload_type, data_type = "6", "2"
        submit_path = "portal-api/port/master/importPort/"
        action = "批量导入真实端口"
    uploaded: dict[str, str] = {}

    data_result = await _call_portal(
        "POST", "file-api/portFile/uploadDataFile", {}, timeout=60,
        multipart={"field": "file", "file_path": data_path,
                   "file_name": request.file_name or "real-ports.xlsx",
                   "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                   "form": {"type": upload_type, **flags}},
    )
    data_file_id = _extract_file_id(data_result)
    uploaded["dataFileId"] = data_file_id
    log_event("校验门户数据文件上传回执", outcome="success", filing_5g=request.filing_type == "5G")

    if zip_path:
        zip_result = await _call_portal(
            "POST", "file-api/portFile/uploadImageFile", {}, timeout=60,
            multipart={"field": "file", "file_path": zip_path,
                       "file_name": "images.zip", "mime_type": "application/zip", "form": {}},
        )
        uploaded["imgsFileId"] = _extract_file_id(zip_result)
        log_event("校验门户图片上传回执", outcome="success")

    if request.dry_run:
        log_event(f"{action}预演", outcome="success")
        return {"submitted": False, "dry_run": True, "uploaded": uploaded,
                "next_step": f"确认无误后带 dry_run=false 再次调用，将执行 PUT {submit_path}。",
                "portal_upload": data_result.get("data")}

    submit_params = {"dataFileId": data_file_id, "imgsFileId": uploaded.get("imgsFileId", ""),
                     "dataType": data_type, **flags}
    result = await _call_portal("PUT", submit_path, submit_params, timeout=60)
    receipt = result.get("data")
    batch_id = receipt.get("msg") if isinstance(receipt, dict) and str(receipt.get("code")) == "200" else None
    if not isinstance(batch_id, str) or not re.fullmatch(r"[0-9]{12,64}", batch_id):
        log_event("校验门户提交回执", outcome="failed", reason="missing_batch_receipt")
        raise HTTPException(502, "未收到有效的门户受理批次号。请核对门户批量任务后再决定是否重新提交。")
    bind_log_batch(batch_id)
    history_saved = True
    try:
        service.record_gateway_filing(batch_id, request.file_name or Path(data_path).name, request.filing_type)
    except OSError as exc:
        history_saved = False
        mark_operation_partial()
        log_event("保存网关上报回执", outcome="partial", reason="history_write_failed", error=exc)
    log_event(f"{action}提交", outcome="success", history_saved=history_saved)
    return {"submitted": True, "dry_run": False, "uploaded": uploaded,
            "batch_id": batch_id, "history_saved": history_saved, "submit_params": submit_params, "portal": result}


async def _stage_gateway_file(file: UploadFile, directory: Path, suffix: str, label: str) -> Path:
    name = file.filename or ""
    if (len(name) > 120 or not name.lower().endswith(suffix) or PureWindowsPath(name).is_reserved()
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)):
        raise HTTPException(422, f"请选择文件名有效的 {suffix} {label}。")
    content = await file.read(GATEWAY_FILE_BYTES + 1)
    if not 0 < len(content) <= GATEWAY_FILE_BYTES:
        raise HTTPException(422, f"{label}必须非空且不超过 2 MB。")
    target = directory / f"{label}{suffix}"
    target.write_bytes(content)
    return target


@gateway_router.post("/filing-files")
async def gateway_filing_files(
    excel: Annotated[UploadFile, File()],
    token: Annotated[str, Depends(workbench_auth.require_platform_token)],
    images: Annotated[UploadFile | None, File()] = None,
    filing_type: Annotated[Literal["STANDARD", "5G"], Form()] = "STANDARD",
    update_if_exist: Annotated[bool, Form()] = False,
    add_if_absent: Annotated[bool, Form()] = False,
    dry_run: Annotated[bool, Form()] = True,
):
    """接收工作台页面选择的普短或 5G 文件，按报备类型调用门户。"""
    _ensure_signed_in()
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        data = await _stage_gateway_file(excel, directory, ".xlsx", "数据文件")
        zip_file = await _stage_gateway_file(images, directory, ".zip", "图片文件") if images else None
        result = await gateway_import_real_ports(ImportRealPortsRequest(
            file_path=str(data), image_zip_path=str(zip_file) if zip_file else None, file_name=excel.filename,
            filing_type=filing_type, update_if_exist=update_if_exist, add_if_absent=add_if_absent, dry_run=dry_run,
        ), token)
        return {"request_id": operation_request_id(),
                **{key: result[key] for key in ("submitted", "dry_run", "batch_id", "history_saved") if key in result}}


@gateway_router.get("/filing-history")
async def gateway_filing_history(
    _: str = Depends(workbench_auth.require_platform_token),
    batch_id: Annotated[list[str] | None, Query()] = None,
):
    if batch_id and (len(batch_id) > MAX_FILES or any(not re.fullmatch(r"[0-9]{12,64}", item) for item in batch_id)):
        raise HTTPException(422, "门户批次号格式或数量不正确。")
    records = {record["batch_id"]: record for record in service.recent_gateway_filings()}
    summaries = {}
    if service.portal_session_state() == "signed_in":
        items = dict.fromkeys([*(batch_id or []), *records])
        labels = None
        for task_id in items:
            try:
                row = await _gateway_import_task(task_id)
            except HTTPException as exc:
                if exc.status_code in (401, 409):
                    break
                if exc.status_code == 404:
                    continue
                raise
            if labels is None and str(row.get("taskStatus")) != "30" and not row.get("taskStatusName"):
                labels = await _gateway_dictionary("import_status")
            summaries[task_id] = _gateway_import_summary(row, labels)
            if task_id in records and (updated := service.record_gateway_import_result(task_id, summaries[task_id])):
                records[task_id] = updated
    return {"records": [{**record, "import_result": summaries.get(task_id, record.get("import_result"))}
                        for task_id, record in records.items()],
            "summaries": summaries}


class GatewayResultExport(BaseModel):
    kind: Literal["ports", "rejects", "failures", "reject_sedp", "batch_audit", "import_rows", "port_info", "workflow", "query_detail"]
    rows: list[list[str | int | None]] = Field(min_length=1, max_length=1_048_575)


@gateway_router.post("/result-files")
def gateway_result_file(request: GatewayResultExport, _: str = Depends(workbench_auth.require_platform_token)):
    """将工作台已读取的查询或失败明细保存为 Excel，无需创建新的门户任务。"""
    title, columns = GATEWAY_RESULT_HEADERS[request.kind]
    sedp = request.kind == "reject_sedp"
    row_width = 2 if sedp else len(columns)
    if any(len(row) != row_width for row in request.rows):
        raise HTTPException(422, "结果列数不正确，请重新查询。")
    if sedp and any(not re.fullmatch(r"[0-9]+", str(port)) or str(status) != "31"
                    for port, status in request.rows):
        raise HTTPException(422, "SEDP 需要可核对的子端口号和集团驳回状态，请核对查询结果。")
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Sheet1" if sedp else title)
    sheet.freeze_panes = "A2"
    sheet.append(columns)
    for row in request.rows:
        values = (row[0], "", "失败", "集团驳回") if sedp else row
        cells = [WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", str(value)) if value is not None else None)
                 for value in values]
        for cell in cells:
            cell.data_type = "s"
        sheet.append(cells)
    output = BytesIO()
    book.save(output)
    filename = f"长沙移动-{title}.xlsx"
    content = output.getvalue()
    log_event("生成长沙查询结果 Excel", outcome="success", rows=len(request.rows), bytes=len(content))
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
                             "Cache-Control": "no-store"})


def _extract_file_id(result: dict) -> str:
    payload = result.get("data")
    if isinstance(payload, dict):
        code = payload.get("code")
        if code is not None and str(code) != "200":
            log_event("校验门户上传回执", outcome="failed", reason="portal_upload_rejected")
            raise HTTPException(502, "门户未接受上传文件，请核对门户返回的上传结果。")
        # 门户通常将上传文件信息放在业务响应的 data 下，也兼容早期的平铺响应。
        for record in (payload.get("data"), payload):
            if not isinstance(record, dict):
                continue
            for key in ("fileId", "fileID", "id"):
                value = record.get(key)
                if type(value) in (str, int) and (file_id := str(value).strip()):
                    return file_id
    log_event("校验门户上传回执", outcome="failed", reason="missing_upload_receipt")
    raise HTTPException(502, "门户上传响应缺少文件编号，工作台未发起正式提交。")


@gateway_router.get("/real-ports")
async def gateway_real_ports(
    start: date, end: date,
    page_num: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 10,
    port_status: str = "", port_type: str = "",
    _: str = Depends(workbench_auth.require_platform_token),
):
    """真实端口数据管理分页列表（按创建时间筛选）。"""
    if end < start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    params: dict[str, Any] = {
        "createTimeStart": f"{start} 00:00:00", "createTimeEnd": f"{end} 23:59:59",
        "dateRange[0]": str(start), "dateRange[1]": str(end),
        "tMonth": start.month, "tDay": start.day,
        "pageNum": page_num, "pageSize": page_size,
    }
    if port_status:
        params["portStatus"] = port_status
    if port_type:
        params["portType"] = port_type
    return await _call_portal("GET", "port/real/pageList", params)


@gateway_router.get("/port-info")
async def gateway_port_info(
    _: str = Depends(workbench_auth.require_platform_token),
    real_port_no: Annotated[str | None, Query(pattern=r"^[0-9]{1,20}$")] = None,
    start: date | None = None,
    end: date | None = None,
    port_status: Literal["31"] | None = None,
):
    if real_port_no:
        start = end = None
    if bool(start) != bool(end) or (start and end and (start > end or (start.year, start.month) != (end.year, end.month))):
        raise HTTPException(422, "请选择同一个月内的有效日期范围。")
    if not real_port_no and not start:
        raise HTTPException(422, "请输入子端口号或选择创建日期。")
    params: dict[str, Any] = {"portType": "2", "pageSize": 100}
    if real_port_no:
        params["realPortNo"] = real_port_no
    if port_status:
        params["portStatus"] = port_status
    if start and end:
        params.update(_gateway_port_date_filter(start, end))

    initial_params = {**params, "tDay": start.strftime("%d")} if port_status and start and start == end else params
    ports, overlap = await _gateway_port_pages(initial_params)
    rejected_verified = True
    if start and end:
        if start == end and overlap:
            # 单日分页可能返回重叠的数据。换一个同月日期窗口重取，随后仍按用户选定的日期保留记录。
            retry_start = start - timedelta(days=1) if start.day > 1 else start
            retry_end = end + timedelta(days=1) if start.day == 1 else end
            try:
                retry, overlap = await _gateway_port_pages({**params, **_gateway_port_date_filter(retry_start, retry_end)},
                                                            created_on=start)
                ports.update(retry)
            except HTTPException as exc:
                if exc.status_code not in (409, 502, 503):
                    raise

    if start and end and not port_status:
        # 全状态分页可能漏掉集团驳回，按相同日期和目标状态再查询。
        rejected_params = {**params, "portStatus": "31"}
        if start == end:
            rejected_params["tDay"] = start.strftime("%d")
        try:
            rejected, rejected_overlap = await _gateway_port_pages(rejected_params)
            ports.update({key: row for key, row in rejected.items() if str(row.get("portStatus")) == "31"})
            overlap = overlap or rejected_overlap
        except HTTPException as exc:
            if exc.status_code not in (409, 502, 503):
                raise
            rejected_verified = False

    records = []
    for row in ports.values():
        number = str(row.get("realPortNo") or "")
        created = str(row.get("createTime") or "")
        if not number or (real_port_no and number != real_port_no) or (start and end and not str(start) <= created[:10] <= str(end)):
            continue
        status = row.get("portStatus")
        code = str(status) if status is not None else ""
        if port_status and code != port_status:
            continue
        reason = None
        if code in {"30", "31"}:
            reason = row.get("groupReceiptDesc") or row.get("errDesc") or _gateway_disposal_reason(row.get("groupDisposal"))
            if code == "30" and not reason:
                reason = row.get("gatewayReceiptDesc") or _gateway_disposal_reason(row.get("gatewayDisposal"))
        elif code == "32":
            reason = row.get("gatewayReceiptDesc") or row.get("errDesc") or _gateway_disposal_reason(row.get("gatewayDisposal"))
        elif code in {"13", "22"}:
            reason = row.get("errDesc")
        records.append({"port": number, "time": row.get("updateTime") or row.get("createTime"),
                        "unit": row.get("submitUnit"), "statusCode": code, "reason": reason})
    labels = await _gateway_dictionary("port_status") if records else {}
    for record in records:
        code = record["statusCode"]
        record["status"] = labels.get(code) or (f"门户状态 {code}" if code else "门户未提供状态")
    result = {"records": records}
    if overlap:
        result["warning"] = "门户分页仍有重叠，可能有部分记录未返回。"
    if not rejected_verified:
        result["warning"] = result.get("warning", "") + "本次未能完成集团驳回复核。"
    if overlap or not rejected_verified:
        mark_operation_partial()
    log_event("整理端口查询结果", outcome="partial" if overlap or not rejected_verified else "success",
              rows=len(records), by_sub_port=bool(real_port_no), group_reject_only=bool(port_status),
              page_overlap=overlap, reject_check_incomplete=not rejected_verified)
    return result


def _gateway_port_date_filter(start: date, end: date) -> dict:
    return {"createTimeStart": f"{start} 00:00:00", "createTimeEnd": f"{end} 23:59:59",
            "dateRange[0]": str(start), "dateRange[1]": str(end), "tMonth": start.strftime("%m")}


async def _gateway_port_pages(params: dict, created_on: date | None = None) -> tuple[dict, bool]:
    records = {}
    seen_pages = set()
    overlap = False
    selected_date = str(created_on) if created_on else None
    page = 1
    while True:
        rows = _gateway_rows(await _call_portal("GET", "port/real/pageList", {**params, "pageNum": page}))
        if not rows:
            return records, overlap
        keys = tuple((str(row["portId"]),) if row.get("portId") not in (None, "")
                     else (str(row.get("realPortNo")), str(row.get("createTime"))) for row in rows)
        if keys in seen_pages:
            return records, True
        seen_pages.add(keys)
        for key, row in zip(keys, rows):
            if selected_date and str(row.get("createTime") or "")[:10] != selected_date:
                continue
            overlap = overlap or key in records
            records[key] = row
        page += 1


def _gateway_disposal_reason(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    description = re.sub(r"^[0-9]+\s*\|\s*", "", value.strip())
    return description if description and not description.isdecimal() else None


@gateway_router.get("/group-rejects")
async def gateway_group_rejects(
    start: date, end: date,
    page_num: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 10,
    _: str = Depends(workbench_auth.require_platform_token),
):
    """集团驳回列表：固定 portStatus=31、portType=2。"""
    if end < start:
        raise HTTPException(422, "结束日期不能早于开始日期。")
    if (start.year, start.month) != (end.year, end.month):
        raise HTTPException(422, "真实端口查询请选择同一月份内的日期。")
    params: dict[str, Any] = {
        "createTimeStart": f"{start} 00:00:00", "createTimeEnd": f"{end} 23:59:59",
        "dateRange[0]": str(start), "dateRange[1]": str(end),
        "tMonth": start.strftime("%m"),
        "portType": "2", "portStatus": "31", "pageNum": page_num, "pageSize": page_size,
    }
    if start == end:
        params["tDay"] = start.strftime("%d")
    return await _call_portal("GET", "port/real/pageList", params)


@gateway_router.post("/group-reject/export", status_code=202)
async def gateway_group_reject_export(request: RejectRequest, _: str = Depends(workbench_auth.require_platform_token)):
    _ensure_signed_in()
    return _start_reject(request, "gateway")


@gateway_router.get("/import-batches")
async def gateway_import_batches(
    task_id: str = "", page_num: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 10,
    _: str = Depends(workbench_auth.require_platform_token),
):
    """批量导入结果（可按门户批次号 taskId 过滤）。"""
    params: dict[str, Any] = {"pageNum": page_num, "pageSize": page_size}
    if task_id:
        params["taskId"] = task_id
    return await _call_portal("GET", "file/importTask/pageList", params)


@gateway_router.get("/import-batch-detail")
async def gateway_import_batch_detail(
    task_id: str = Query(..., pattern=r"^[0-9]{12,64}$"),
    page_size: Annotated[int, Query(ge=1, le=200)] = 100,
    include_failures: bool = True,
    _: str = Depends(workbench_auth.require_platform_token),
):
    """批量导入批次详情 + 逐行失败原因。

    门户的失败明细按月分表：必须从批次行的 ``tmonth`` 字段取出月份，
    作为 ``tMonth`` 传给 pageFailDataList，否则接口会返回 total=0。
    门户前端 importPortFailDetail 组件同样是从路由 query.tMonth 取该值。
    """
    bind_log_batch(task_id)
    info = await _gateway_import_task(task_id)
    counts = _gateway_import_summary(info)
    log_event("读取门户导入批次", rows=counts["total"], succeeded=counts["succeeded"], failed=counts["failed"],
              final=counts["final"])
    tmonth = info.get("tmonth") or info.get("tMonth") or date.today().month
    result: dict[str, Any] = {
        "task_id": task_id,
        "batch": info,
        "tmonth": tmonth,
        "failures": [],
        "failure_summary": [],
    }
    fail_num = info.get("failNum") or 0
    if not (include_failures and fail_num):
        return result

    collected = await _gateway_import_failures(task_id, tmonth, page_size)
    log_event("读取导入失败明细", rows=len(collected))
    result["failures"] = collected
    reasons = Counter((row.get("failReason") or "未知原因") for row in collected)
    result["failure_summary"] = [
        {"reason": reason, "count": count} for reason, count in reasons.most_common()
    ]
    return result


async def _gateway_import_failures(task_id: str, tmonth: int, page_size: int, expected: int | None = None) -> list[dict]:
    collected: list[dict] = []
    page = 1
    seen = set()
    while True:
        response = await _call_portal(
            "GET", "file/importTask/pageFailDataList",
            {"taskId": task_id, "tMonth": tmonth, "pageNum": page, "pageSize": page_size},
        )
        chunk = _gateway_rows(response)
        if not chunk:
            return collected
        signature = tuple((str(row.get("lineNo")), str(row.get("dataCode"))) for row in chunk)
        if signature in seen:
            raise HTTPException(502, "门户重复返回导入失败明细，未能取回全部记录。")
        seen.add(signature)
        collected.extend(chunk)
        if expected is not None and len(collected) >= expected:
            return collected
        page += 1


def _gateway_rows(result: dict) -> list[dict]:
    payload = result.get("data")
    rows = payload.get("rows") if isinstance(payload, dict) and str(payload.get("code")) == "200" else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        log_event("解析门户记录列表", outcome="failed", reason="invalid_portal_rows")
        raise HTTPException(502, "门户未返回可读取的记录列表。")
    return rows


async def _gateway_import_task(task_id: str) -> dict:
    result = await _call_portal("GET", "file/importTask/pageList", {"taskId": task_id, "pageNum": 1, "pageSize": 1})
    task = next((row for row in _gateway_rows(result) if str(row.get("taskId")) == task_id), None)
    if task is None:
        raise HTTPException(404, f"门户未找到批次 {task_id}。")
    return task


async def _gateway_dictionary(name: Literal["import_status", "port_status"]) -> dict[str, str]:
    try:
        result = await _call_portal("GET", f"admin-api/admin/dict/data/type/{name}", {})
    except HTTPException as exc:
        if exc.status_code not in (403, 404, 502):
            raise
        return {}
    payload = result.get("data")
    values = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(values, list):
        return {}
    return {str(item["dictValue"]): str(item["dictLabel"]) for item in values
            if isinstance(item, dict) and item.get("dictValue") is not None and item.get("dictLabel")}


def _gateway_import_summary(row: dict, labels: dict[str, str] | None = None) -> dict:
    def count(key):
        value = row.get(key)
        return int(str(value)) if re.fullmatch(r"[0-9]+", str(value)) else None

    status_value = row.get("taskStatus")
    code = str(status_value) if status_value is not None else ""
    label = "处理完成" if code == "30" else row.get("taskStatusName") or (labels or {}).get(code) or None
    total, succeeded, failed = count("totalNum"), count("succNum"), count("failNum")
    if code == "30" and total is not None:
        if succeeded is None and failed is not None and failed <= total:
            succeeded = total - failed
        if failed is None and succeeded is not None and succeeded <= total:
            failed = total - succeeded
    return {"task_status": code, "task_status_name": label, "total": total, "succeeded": succeeded, "failed": failed,
            "final": code == "30" or label in ("异常结束", "禁止导入")}


@gateway_router.get("/import-batch-search")
async def gateway_import_batch_search(
    task_name: Annotated[str, Query(min_length=1, max_length=120)],
    filing_type: Literal["STANDARD", "5G"],
    _: str = Depends(workbench_auth.require_platform_token),
):
    name = task_name.strip()
    if not name:
        raise HTTPException(422, "请输入报备文件名。")
    category = "57" if filing_type == "5G" else "2"
    matches = {}
    seen = set()
    page = 1
    while True:
        result = await _call_portal("GET", "file/importTask/pageList",
                                    {"taskName": name, "pageNum": page, "pageSize": 100})
        rows = _gateway_rows(result)
        if not rows:
            break
        ids = tuple(str(row.get("taskId")) for row in rows)
        if ids in seen:
            raise HTTPException(502, "门户重复返回同一页，无法取回全部同名任务。")
        seen.add(ids)
        for row, task_id in zip(rows, ids):
            filename = str(row.get("taskName") or "")
            if (str(row.get("dataCategory")) == category and name.casefold() in filename.casefold()
                    and re.fullmatch(r"[0-9]{12,64}", task_id)):
                matches[task_id] = {
                    "task_id": task_id, "task_name": filename, "created_at": row.get("createTime"),
                    **_gateway_import_summary(row),
                }
        page += 1
    if any(row["task_status"] and not row["task_status_name"] for row in matches.values()):
        labels = await _gateway_dictionary("import_status")
        for row in matches.values():
            if not row["task_status_name"]:
                row["task_status_name"] = labels.get(row["task_status"])
                row["final"] = row["task_status_name"] in ("异常结束", "禁止导入")
    log_event("查找同名导入批次", rows=len(matches), pages=page - 1, filing_5g=filing_type == "5G")
    return {"records": sorted(matches.values(), key=lambda row: (str(row["created_at"] or ""), row["task_id"]), reverse=True)}


class GatewayBatchAuditRequest(BaseModel):
    task_id: str = Field(pattern=r"^[0-9]{12,64}$")
    view: Literal["audit", "imports"] = "audit"


@gateway_router.post("/batch-audit", status_code=202)
async def gateway_batch_audit(request: GatewayBatchAuditRequest, _: str = Depends(workbench_auth.require_platform_token)):
    bind_log_batch(request.task_id)
    _ensure_signed_in()
    if request.view == "imports":
        task = await _gateway_import_task(request.task_id)
        summary = _gateway_import_summary(task)
        category = str(task.get("dataCategory"))
        if (category in ("2", "57") and summary["task_status"] == "30" and summary["succeeded"] == 0
                and summary["total"] == summary["failed"]):
            failed = summary["failed"]
            tmonth = task.get("tmonth") or task.get("tMonth")
            if failed and not tmonth:
                raise HTTPException(502, "门户批次缺少失败明细月份。")
            records = await _gateway_import_failures(request.task_id, tmonth, 200, expected=failed) if failed else []
            if len(records) != failed or len({str(row.get("lineNo")) for row in records}) != failed:
                raise HTTPException(502, "门户失败明细与批次数量不一致，无法核对全部导入结果。")
            rows = []
            for row in records:
                data = row.get("data") if isinstance(row.get("data"), dict) else {}
                rows.append({"port": row.get("dataCode") or data.get("realPortNo"), "unit": data.get("submitUnit"),
                             "importTime": row.get("createTime") or task.get("endTime") or task.get("createTime"),
                             "importResult": "导入失败", "importReason": row.get("failReason")})
            log_event("读取批次导入明细", rows=len(rows), succeeded=0, failed=failed)
            return {"status": "completed", "request_id": operation_request_id(),
                    "batchAudit": {"taskId": request.task_id, "name": task.get("taskName"),
                    "filingType": "5G" if category == "57" else "STANDARD", "createdAt": task.get("createTime"),
                    "ready": True, "succeeded": 0, "failed": failed, "rows": rows}}
    return service.start({"kind": "batch_audit", "mode": "gateway", "batch_id": request.task_id, "audit_view": request.view})


@gateway_router.post("/batch-audit-file", status_code=202)
async def gateway_batch_audit_file(
    task_id: Annotated[str, Form(pattern=r"^[0-9]{12,64}$")], excel: Annotated[UploadFile, File()],
    _: str = Depends(workbench_auth.require_platform_token),
):
    bind_log_batch(task_id)
    _ensure_signed_in()
    service.check_ready()
    job_id = uuid4().hex
    folder = service.directory(job_id)
    folder.mkdir(parents=True, exist_ok=False)
    try:
        await _stage_gateway_file(excel, folder, ".xlsx", "audit-source")
        return service.start({"kind": "batch_audit", "mode": "gateway", "batch_id": task_id, "audit_view": "workflow"}, job_id)
    finally:
        if not (folder / "request.json").is_file():
            (folder / "audit-source.xlsx").unlink(missing_ok=True)
            folder.rmdir()


@gateway_router.get("/batch-audit/{job_id}")
def gateway_batch_audit_status(job_id: str, _: str = Depends(workbench_auth.require_platform_token)):
    result = service.get(job_id)
    if result["kind"] != "batch_audit":
        raise HTTPException(404, "任务不存在。")
    return result


@gateway_router.get("/export-tasks")
async def gateway_export_tasks(
    task_id: str = "", page_num: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 10,
    _: str = Depends(workbench_auth.require_platform_token),
):
    """批量导出任务列表。"""
    params: dict[str, Any] = {"pageNum": page_num, "pageSize": page_size}
    if task_id:
        params["taskId"] = task_id
    return await _call_portal("GET", "file/exportTask/pageList", params)


@gateway_router.get("/port-status-dict")
async def gateway_port_status_dict(_: str = Depends(workbench_auth.require_platform_token)):
    """端口状态字典（编码 → 中文）。"""
    return await _call_portal("GET", "admin-api/admin/dict/data/type/port_status", {})
