"""本机业务日志。只采集预定义步骤、数值指标和异常类型。"""

import asyncio
import json
import logging
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from traceback import extract_tb


_logger = logging.getLogger("yunyingxw.operations")
_logger.setLevel(logging.INFO)
_logger.propagate = False
_TASK_ID = re.compile(r"[0-9a-f]{32}")
_PORTAL_BATCH_ID = re.compile(r"[0-9]{12,64}")
_BEIJING_TASK = re.compile(r"/api/beijing-mobile/tasks/([^/]+)/(.+)")
_OPERATION_PATHS = {
    "GET": (
        (re.compile(r"/api/beijing-mobile/port-workbooks/[^/]+"), ("北京移动", "下载回填工作簿")),
        (re.compile(r"/api/mobile-yinliu/query-history/[^/]+"), ("移动集团引流", "查看历史查询")),
        (re.compile(r"/api/mobile-yinliu/query-history/[^/]+/excel"), ("移动集团引流", "导出查询 Excel")),
        (re.compile(r"/api/changsha-mobile/jobs/[^/]+/files/\d+"), ("长沙移动", "下载任务文件")),
        (re.compile(r"/api/changsha-mobile/jobs/[^/]+/results/\d+"), ("长沙移动", "查看上报结果")),
    ),
    "POST": (
        (re.compile(r"/api/mobile-yinliu/imports/[^/]+/query"), ("移动集团引流", "按上传记录查询")),
        (re.compile(r"/api/changsha-mobile/jobs/[^/]+/retry"), ("长沙移动", "继续上报任务")),
        (re.compile(r"/api/local-storage/downloads/changsha-mobile/[^/]+/\d+"), ("长沙移动", "保存下载文件")),
    ),
}
DOWNLOAD_OPERATORS = {
    "gd-mobile": "广东移动", "beijing-mobile": "北京移动",
    "sh-mobile": "上海移动", "mobile-yinliu": "移动集团引流", "changsha-mobile": "长沙移动",
}
OPERATION_LOG_FILE = "operations.jsonl"
_OPERATIONS = {
    ("POST", "/api/product-order/batch-import"): ("广东移动", "批量上传"),
    ("POST", "/api/pipeline/report-status"): ("广东移动", "报备结果查询"),
    ("GET", "/api/page/product-order/query"): ("广东移动", "产品订购申请查询"),
    ("GET", "/api/page/order-relation/query"): ("广东移动", "订购关系查询"),
    ("GET", "/api/page/table/query"): ("广东移动", "批量处理结果查询"),
    ("GET", "/api/page/table/query-failures"): ("广东移动", "批量处理结果解析"),
    ("POST", "/api/beijing-mobile/login"): ("北京移动", "打开门户"),
    ("POST", "/api/changsha-mobile/files/precheck"): ("长沙移动", "本地预检"),
    ("POST", "/api/changsha-mobile/files/filing"): ("长沙移动", "批量上报"),
    ("POST", "/api/changsha-mobile/group-reject"): ("长沙移动", "集团驳回导出"),
    ("POST", "/api/changsha-mobile/group-reject/list"): ("长沙移动", "集团驳回列表查询"),
    ("POST", "/api/changsha-mobile/import-result"): ("长沙移动", "按批次查询报备状态"),
    ("POST", "/api/changsha-mobile/session"): ("长沙移动", "打开接口门户"),
    ("POST", "/api/gateway/changsha/auth/login"): ("长沙移动", "网关登录"),
    ("POST", "/api/gateway/changsha/auth/logout"): ("长沙移动", "撤销工作台授权"),
    ("POST", "/api/gateway/changsha/discover"): ("长沙移动", "读取门户接口清单"),
    ("POST", "/api/gateway/changsha/portal-request"): ("长沙移动", "网关接口试调"),
    ("POST", "/api/gateway/changsha/import-real-ports"): ("长沙移动", "网关报备"),
    ("POST", "/api/gateway/changsha/filing-files"): ("长沙移动", "网关报备"),
    ("GET", "/api/gateway/changsha/import-batches"): ("长沙移动", "网关导入任务查询"),
    ("GET", "/api/gateway/changsha/import-batch-detail"): ("长沙移动", "网关批次结果查询"),
    ("GET", "/api/gateway/changsha/import-batch-search"): ("长沙移动", "按任务名称查询网关批次"),
    ("POST", "/api/gateway/changsha/batch-audit"): ("长沙移动", "核对网关批次子端口状态"),
    ("POST", "/api/gateway/changsha/batch-audit-file"): ("长沙移动", "上传文件查询子端口流程"),
    ("GET", "/api/gateway/changsha/port-info"): ("长沙移动", "网关端口信息查询"),
    ("GET", "/api/gateway/changsha/group-rejects"): ("长沙移动", "网关集团驳回查询"),
    ("POST", "/api/gateway/changsha/group-reject/export"): ("长沙移动", "网关集团驳回导出"),
    ("GET", "/api/gateway/changsha/export-tasks"): ("长沙移动", "网关导出任务查询"),
    ("GET", "/api/gateway/changsha/port-status-dict"): ("长沙移动", "网关端口状态字典查询"),
    ("GET", "/api/gateway/changsha/real-ports"): ("长沙移动", "网关真实端口查询"),
    ("POST", "/api/gateway/changsha/result-files"): ("长沙移动", "网关结果导出"),
    ("POST", "/api/beijing-mobile/tasks"): ("北京移动", "创建端口报备任务"),
    ("POST", "/api/sh/port/batch-import"): ("上海移动", "批量上报"),
    ("GET", "/api/sh/port/sync-status"): ("上海移动", "台账状态查询"),
    ("DELETE", "/api/sh/port/ledger/file"): ("上海移动", "删除本地台账文件"),
    ("GET", "/api/sh/port/ad-hoc-query"): ("上海移动", "端口临时查询"),
    ("GET", "/api/sh/port/ledger"): ("上海移动", "读取报备台账"),
    ("GET", "/api/sh/port/browser-wakeup"): ("上海移动", "打开门户"),
    ("POST", "/api/sh/port/export/xlsx"): ("上海移动", "导出台账 Excel"),
    ("POST", "/api/hangzhou-telecom/query"): ("杭州电信", "端口查询"),
    ("POST", "/api/mobile-yinliu/session"): ("移动集团引流", "打开门户"),
    ("POST", "/api/mobile-yinliu/workspace"): ("移动集团引流", "切换报备公司"),
    ("POST", "/api/mobile-yinliu/import"): ("移动集团引流", "批量上报"),
    ("POST", "/api/mobile-yinliu/query"): ("移动集团引流", "按报备文件查询"),
    ("POST", "/api/mobile-yinliu/direct-query"): ("移动集团引流", "按子端口或时间查询"),
    ("POST", "/api/mobile-yinliu/export"): ("移动集团引流", "导出已生效报备"),
    ("POST", "/api/local-storage/cleanup"): ("工作台", "清理本机文件"),
}
_BEIJING_OPERATIONS = {
    "port-status": "录入与管理查询",
    "port-status/by-child": "录入与管理查询",
    "port-status/search": "录入与管理查询",
    "port-status/search/bounded": "录入与管理查询",
    "port-status/search/by-month": "录入与管理查询",
    "port-status/search/file-history": "录入与管理查询",
    "port-status/search/by-file": "用 Excel 按子端口查询",
    "port-status/search/by-file-history": "用 Excel 查询文件历史及子端口",
    "port-management": "端口管理查询",
    "port-import": "材料补齐与端口批量导入",
    "material-import/signature": "单独导入签名核验材料",
    "material-import/consent": "单独导入承诺书",
    "port-import-status": "按上传文件查询端口",
    "port-import-status/by-month": "按上传文件查询端口",
    "port-import-status/file-history": "按上传文件查询端口",
    "vpn-check": "内网连通性检测",
    "open-page": "打开登录窗口",
    "end-session": "结束任务会话",
}


@dataclass
class Operation:
    request_id: str
    operator: str
    name: str
    task_id: str | None = None
    partial: bool = False
    batch_id: str | None = None


_operation: ContextVar[Operation | None] = ContextVar("operation", default=None)
_steps: ContextVar[tuple[str, ...]] = ContextVar("operation_steps", default=())


def configure_operation_log(directory: Path) -> None:
    if _logger.handlers:
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(directory / OPERATION_LOG_FILE, maxBytes=5 * 1024 * 1024,
                                      backupCount=5, encoding="utf-8")
    except OSError:
        logging.getLogger("uvicorn.error").warning("无法写入本机业务日志，请检查日志目录的写入权限和磁盘空间。")
        return
    _logger.addHandler(handler)


@contextmanager
def pause_operation_log(directory: Path):
    """在清理当前日志和轮转文件时暂停写入，下一条记录自动重新打开日志。"""
    path = (directory / OPERATION_LOG_FILE).resolve()
    handler = next(
        (item for item in _logger.handlers if isinstance(item, RotatingFileHandler)
         and Path(item.baseFilename).resolve() == path), None,
    )
    if handler is None:
        yield
        return
    with handler.lock:
        if handler.stream is not None:
            handler.stream.close()
            handler.stream = None
        yield


def bind_log_task(task_id: str) -> None:
    current = _operation.get()
    if current and _TASK_ID.fullmatch(task_id):
        current.task_id = task_id


def bind_log_batch(batch_id: str) -> None:
    current = _operation.get()
    if current and isinstance(batch_id, str) and _PORTAL_BATCH_ID.fullmatch(batch_id):
        current.batch_id = batch_id


@contextmanager
def resume_operation_log(operator: str, name: str, request_id: str):
    if not _TASK_ID.fullmatch(request_id):
        raise ValueError("Invalid operation log ID")
    token = _operation.set(Operation(request_id, operator, name))
    try:
        yield
    finally:
        _operation.reset(token)


def operation_request_id() -> str | None:
    current = _operation.get()
    return current.request_id if current else None


def mark_operation_partial() -> None:
    current = _operation.get()
    if current:
        current.partial = True


def _write(event: str, outcome: str | None, duration_ms: int | None, metrics: dict,
           *, error: BaseException | None = None, reason: str | None = None) -> None:
    current = _operation.get()
    if current is None or not _logger.handlers:
        return
    data = {
        "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds"),
        "request_id": current.request_id, "operator": current.operator, "operation": current.name,
        "event": event,
    }
    if current.task_id:
        data["task_id"] = current.task_id
    if current.batch_id:
        data["batch_id"] = current.batch_id
    if _steps.get():
        data["steps"] = _steps.get()
    if outcome:
        data["outcome"] = outcome
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    if reason:
        data["reason_code"] = reason
    if error:
        data["error_type"] = type(error).__name__
        status = getattr(error, "status_code", None)
        if type(status) is int:
            data["http_status"] = status
        cause = error.__cause__
        frames = [f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                  for frame in extract_tb((cause or error).__traceback__)]
        if cause:
            data["cause_type"] = type(cause).__name__
        if frames:
            data["locations"] = frames[-6:]
    numbers = {key: value for key, value in metrics.items() if type(value) in (int, bool, float)}
    if numbers:
        data["metrics"] = numbers
    _logger.info(json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def log_event(
    stage: str, *, outcome: str | None = None, reason: str | None = None, error: BaseException | None = None, **metrics,
) -> None:
    token = _steps.set((*_steps.get(), stage))
    try:
        _write("step.note", outcome, None, metrics, error=error, reason=reason)
    finally:
        _steps.reset(token)


@contextmanager
def log_step(name: str, **metrics):
    token = _steps.set((*_steps.get(), name))
    started = monotonic()
    _write("step.start", None, None, metrics)
    try:
        yield metrics
    except BaseException as exc:
        _write("step.end", "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
               round((monotonic() - started) * 1000), metrics, error=exc)
        raise
    else:
        failure = metrics.pop("failure_code", None)
        _write("step.end", "failed" if failure else "success", round((monotonic() - started) * 1000),
               metrics, reason=failure)
    finally:
        _steps.reset(token)


def trace_async_step(name: str):
    def decorate(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            with log_step(name):
                return await function(*args, **kwargs)
        return wrapped
    return decorate


class OperationLogMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method, path = scope["method"], scope["path"]
        operation = _OPERATIONS.get((method, path))
        if operation is None:
            for pattern, description in _OPERATION_PATHS.get(method, ()):
                if pattern.fullmatch(path):
                    operation = description
                    break
        if not operation and method == "POST" and path.startswith("/api/local-storage/downloads/"):
            if operator := DOWNLOAD_OPERATORS.get(path.rsplit("/", 1)[-1]):
                operation = operator, "保存下载文件"
        task = _BEIJING_TASK.fullmatch(path) if method == "POST" else None
        if task and task[2] in _BEIJING_OPERATIONS:
            operation = "北京移动", _BEIJING_OPERATIONS[task[2]]
        if not operation:
            await self.app(scope, receive, send)
            return

        task_id = task[1] if task and _TASK_ID.fullmatch(task[1]) else None
        trace = Operation(uuid.uuid4().hex, *operation, task_id=task_id)
        token = _operation.set(trace)
        scope.setdefault("state", {})["operation_request_id"] = trace.request_id
        started = monotonic()
        status = 500

        async def send_traced(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(key, value) for key, value in message.get("headers", []) if key.lower() != b"x-request-id"]
                message = {**message, "headers": [*headers, (b"x-request-id", trace.request_id.encode())]}
            await send(message)

        _write("request.start", None, None, {})
        try:
            await self.app(scope, receive, send_traced)
        except BaseException as exc:
            _write("request.end", "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                   round((monotonic() - started) * 1000), {"http_status": status}, error=exc)
            raise
        else:
            outcome = "failed" if status >= 400 else "partial" if trace.partial else "success"
            _write("request.end", outcome, round((monotonic() - started) * 1000), {"http_status": status})
        finally:
            _operation.reset(token)
