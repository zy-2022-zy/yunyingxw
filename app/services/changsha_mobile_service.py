"""Manage the local Changsha worker process, job history and downloadable files."""

import asyncio
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from time import monotonic, time
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from fastapi import HTTPException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.config import settings
from app.core.operation_log import bind_log_batch, bind_log_task, log_event, operation_request_id, resume_operation_log


PROJECT = Path(__file__).resolve().parents[2]
WORKER = PROJECT / "app/operators/changsha_mobile/worker"
RECENT_JOB_LIMIT = 10
RESULT_PAGE_SIZE = 50
PORTAL_WORKER_GENERATION = "worker-v2"


def filing_rows(result: dict) -> list[dict]:
    rows = [row.copy() for row in result.get("rows", [])]
    artifacts = result.get("artifacts", [])
    # 旧任务只在下载文件标签里保留了文件与 SEDP 结果的对应关系。
    labels = {}
    for index, artifact in enumerate(artifacts):
        labels.setdefault(artifact["label"], []).append(index)
    row_names = Counter(row["name"] for row in rows)
    for row in rows:
        if row["status"] not in ("COMPLETED", "SKIPPED"):
            continue
        total, succeeded, failed = (row.get(key) for key in ("count", "succeeded", "failed"))
        if type(total) is int:
            if succeeded is None and type(failed) is int and 0 <= failed <= total:
                row["succeeded"] = total - failed
            if failed is None and type(succeeded) is int and 0 <= succeeded <= total:
                row["failed"] = total - succeeded
        if "resultFile" not in row and row_names[row["name"]] == 1:
            matches = labels.get(f'{row["name"]} SEDP 结果', [])
            if len(matches) == 1:
                row["resultFile"] = matches[0]
    return rows


def filing_summary(rows: list[dict]) -> dict | None:
    counted = [row for row in rows if type(row.get("succeeded")) is int and type(row.get("failed")) is int]
    return {
        "succeeded": sum(row["succeeded"] for row in counted),
        "failed": sum(row["failed"] for row in counted),
    } if counted else None


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def write_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


class ChangshaMobileService:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.legacy_portal_worker = self.root / "api-session" / "worker"
        self.portal_worker = self.root / "api-session" / PORTAL_WORKER_GENERATION
        self.portal_queue = self.portal_worker / "queue"
        self.active: asyncio.Task | None = None
        self.active_id: str | None = None
        self.resident: subprocess.Popen | None = None

    @staticmethod
    def _worker_alive(folder: Path) -> bool:
        try:
            return time() - (folder / "heartbeat.json").stat().st_mtime < 12
        except FileNotFoundError:
            return False

    def resident_alive(self) -> bool:
        return self._worker_alive(self.portal_worker)

    def portal_session_state(self) -> str:
        if not self.resident_alive():
            return "closed"
        state = read_json(self.portal_worker / "heartbeat.json").get("session_state")
        return state if state in ("closed", "checking", "login_required", "expired", "signed_in") else "unknown"

    def portal_session_detail(self) -> dict:
        """心跳里的主动探测结果与疑似告警（不含 cookie / token 的值）。"""
        if not self.resident_alive():
            return {"worker_upgrade_pending": self._worker_alive(self.legacy_portal_worker)}
        data = read_json(self.portal_worker / "heartbeat.json")
        return {key: data[key] for key in ("session_warning", "last_probe") if key in data}

    def queued(self, job_id: str = "*") -> bool:
        return self.resident_alive() and any(
            next(self.portal_queue.glob(f"{job_id}.{suffix}"), None) is not None for suffix in ("queued", "active")
        )

    @property
    def running(self) -> bool:
        legacy_queue = self.legacy_portal_worker / "queue"
        legacy_active = self._worker_alive(self.legacy_portal_worker) and any(
            next(legacy_queue.glob(f"*.{suffix}"), None) is not None for suffix in ("queued", "active")
        )
        return self.active_id is not None or self.queued() or legacy_active

    def command(self) -> tuple[str, Path] | None:
        bundled = PROJECT / "runtime/node.exe"
        node = settings.changsha_mobile_node or (str(bundled) if bundled.is_file() else shutil.which("node"))
        entry = WORKER / "dist/platform.js"
        if node and entry.is_file() and (WORKER / "node_modules/playwright/package.json").is_file():
            return node, entry
        return None

    def worker_env(self) -> dict[str, str]:
        """门户地址可由工作台 .env 覆盖，未配置时沿用工作进程内置地址。"""
        env = os.environ.copy()
        base_url = settings.changsha_mobile_portal_base_url.strip()
        if base_url:
            env["MOBILE_PORTAL_BASE_URL"] = base_url
        sign_key = settings.changsha_mobile_sign_key.strip()
        if sign_key:
            env["MOBILE_PORTAL_SIGN_KEY"] = sign_key
        return env

    def auth_snapshot(self) -> dict:
        """读取门户认证快照（只含名称/键名，不含 cookie 或 token 的值）。"""
        path = self.root / "api-session" / "auth" / "portal-auth.json"
        data = read_json(path)
        keys = ("saved_at", "origin", "app_base", "api_base", "cookie_names",
                "local_storage_keys", "session_storage_keys", "header_names", "observed_endpoints")
        return {key: data[key] for key in keys if key in data} if data else {}

    def check_ready(self) -> tuple[str, Path]:
        command = self.command()
        if command is None:
            log_event("检查长沙工作进程", outcome="failed", reason="worker_unavailable")
            raise HTTPException(503, "长沙移动运行环境未就绪，请按 README 安装并构建工作进程。")
        if self.running:
            log_event("检查长沙工作进程", outcome="failed", reason="worker_busy")
            raise HTTPException(409, "已有长沙移动任务正在执行，请在任务记录中查看进度。")
        return command

    def directory(self, job_id: str) -> Path:
        if len(job_id) != 32 or any(char not in "0123456789abcdef" for char in job_id):
            raise HTTPException(404, "任务不存在。")
        return self.root / "jobs" / job_id

    def start(self, request: dict, job_id: str | None = None) -> dict:
        mode = request.get("mode", "automation")
        command = self.check_ready()
        job_id = job_id or uuid4().hex
        folder = self.directory(job_id)
        folder.mkdir(parents=True, exist_ok=True)
        bind_log_task(job_id)
        request = {**request, "mode": mode, "created_at": datetime.now(timezone.utc).isoformat(),
                   "request_id": operation_request_id()}
        write_json(folder / "request.json", request)
        self.active_id = job_id
        self.active = asyncio.create_task(self.run(folder, command, mode, request["kind"]))
        return self.get(job_id)

    async def ensure_resident_worker(self, command: tuple[str, Path]) -> None:
        if self.resident_alive():
            return
        if self.resident is None or self.resident.poll() is not None:
            node, entry = command
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            profile = "browser-v2" if (self._worker_alive(self.legacy_portal_worker)
                                      or (self.root / "api-session" / "browser-v2").is_dir()) else "browser"
            # Use independent stdio and process groups so Uvicorn shutdown cannot close the portal.
            self.resident = subprocess.Popen(
                [node, str(entry), str(self.root), "--portal-process", settings.changsha_mobile_browser, PORTAL_WORKER_GENERATION, profile],
                cwd=WORKER, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags, start_new_session=os.name != "nt", env=self.worker_env(),
            )
        deadline = monotonic() + 15
        while not self.resident_alive():
            if monotonic() >= deadline:
                raise TimeoutError("长沙门户会话进程未就绪。")
            await asyncio.sleep(0.2)

    async def run(self, folder: Path, command: tuple[str, Path], mode: str, kind: str) -> None:
        node, entry = command
        process = None
        use_resident = mode in ("api", "gateway") and kind != "precheck"
        started = monotonic()
        log_event("启动长沙移动工作进程", resident=use_resident)
        try:
            if use_resident:
                await self.ensure_resident_worker(command)
                write_json(self.portal_queue / f"{folder.name}.queued", {})
                while self.resident_alive() and not (folder / "result.json").is_file():
                    await asyncio.sleep(0.25)
            else:
                process = await asyncio.create_subprocess_exec(
                    node, str(entry), str(self.root), str(folder), settings.changsha_mobile_browser,
                    cwd=WORKER, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    env=self.worker_env(),
                )
                await process.wait()
            result = read_json(folder / "result.json")
            if not result:
                write_json(folder / "result.json", {"status": "failed", "error": "长沙移动工作进程异常退出，请检查 Node.js 和依赖安装后重试。"})
            status = result.get("status")
            outcome, reason = {
                "completed": ("success", None),
                "partial": ("partial", "job_partial"),
                "pending": ("partial", "portal_pending"),
                "failed": ("failed", "job_failed"),
            }.get(status, ("failed", "worker_exit"))
            metrics = {key: result[key] for key in ("total", "passed", "completed", "failed", "skipped") if key in result}
            summary = filing_summary(filing_rows(result))
            if summary:
                metrics.update(portal_succeeded=summary["succeeded"], portal_failed=summary["failed"])
            if result.get("summary"):
                metrics["exported_rows"] = result["summary"].get("actualRows")
            if result.get("importResult"):
                metrics["portal_total"] = result["importResult"].get("total")
                metrics["portal_failed"] = result["importResult"].get("failed")
            if result.get("rejectPage"):
                metrics["portal_total"] = result["rejectPage"]["total"]
                metrics["page_rows"] = len(result["rejectPage"]["records"])
            if audit := result.get("batchAudit"):
                metrics.update(rows=len(audit.get("rows", [])), portal_total=audit.get("total"),
                               portal_succeeded=audit.get("succeeded"), portal_failed=audit.get("failed"),
                               batch_ready=audit.get("ready"))
                if audit.get("terminal"):
                    outcome, reason = "failed", "import_terminated"
                elif not audit.get("ready"):
                    outcome, reason = "partial", "portal_pending"
            log_event("长沙移动任务结果", outcome=outcome, reason=reason,
                      elapsed_ms=round((monotonic() - started) * 1000),
                      exit_code=process.returncode if process is not None else None, **metrics)
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                await process.wait()
            if use_resident and self.queued(folder.name):
                log_event("工作台停止等待，长沙门户继续处理")
            elif not (folder / "result.json").is_file():
                log_event("长沙移动任务结果", outcome="cancelled", reason="service_shutdown",
                          elapsed_ms=round((monotonic() - started) * 1000))
            raise
        except (OSError, ValueError) as exc:
            log_event("长沙移动任务结果", outcome="failed", reason="worker_error", error=exc,
                      elapsed_ms=round((monotonic() - started) * 1000))
            write_json(folder / "result.json", {"status": "failed", "error": "无法启动长沙移动工作进程，请检查 Node.js 路径和数据目录权限。"})
        finally:
            self.active_id = None
            if kind == "batch_audit" and not self.queued(folder.name):
                try:
                    (folder / "audit-source.xlsx").unlink(missing_ok=True)
                except OSError as exc:
                    log_event("清理流程查询临时文件", outcome="failed", error=exc)

    def get(self, job_id: str) -> dict:
        folder = self.directory(job_id)
        request = read_json(folder / "request.json")
        if not request:
            raise HTTPException(404, "任务不存在。")
        result = read_json(folder / "result.json")
        progress = read_json(folder / "progress.json")
        if not result:
            result = (
                {"status": "running"} if job_id == self.active_id or self.queued(job_id) else
                {"status": "failed", "error": "服务在任务结束前停止，请按原文件或批次续查。"}
            )
        if request["kind"] == "filing" and "rows" in result:
            rows = filing_rows(result)
            result = {**result, "rows": rows, "filingSummary": filing_summary(rows)}
        artifacts = [
            {"label": file["label"], "url": f"/api/changsha-mobile/jobs/{job_id}/files/{index}"}
            for index, file in enumerate(result.get("artifacts", []))
        ]
        can_retry = request["kind"] == "filing" and (
            result["status"] in ("failed", "pending") or
            any(row["status"] == "FAILED" for row in result.get("rows", []))
        )
        return {
            "id": job_id, "kind": request["kind"], "created_at": request["created_at"],
            "mode": request.get("mode", "automation"),
            "request_id": request.get("request_id"),
            "files": [file["name"] for file in request.get("files", [])],
            "start": request.get("start"), "end": request.get("end"),
            "batchId": request.get("batch_id"), "portType": request.get("port_type"),
            "filingType": request.get("filing_type"),
            "queryBasis": request.get("query_basis"),
            **progress, **result, "artifacts": artifacts, "can_retry": can_retry,
        }

    def recent(self, kind: str | None = None, mode: str | None = None) -> list[dict]:
        jobs = []
        for request_path in (self.root / "jobs").glob("*/request.json"):
            request = read_json(request_path)
            if not request or request["kind"] in ("session", "portal_request", "discover", "batch_audit") or (mode is not None and request.get("mode", "automation") != mode):
                continue
            if kind is None or request["kind"] == kind or (kind == "reject" and request["kind"] == "reject_list"):
                jobs.append((request["created_at"], request_path.parent.name))
        return [
            {key: value for key, value in self.get(job_id).items() if key not in ("rows", "externalChecks", "rejectPage")}
            for _, job_id in sorted(jobs, reverse=True)[:RECENT_JOB_LIMIT]
        ]

    def record_gateway_filing(self, batch_id: str, file_name: str, filing_type: str = "STANDARD") -> None:
        folder = self.root / "gateway-filings"
        folder.mkdir(parents=True, exist_ok=True)
        write_json(folder / f"{batch_id}.json", {
            "batch_id": batch_id,
            "file_name": file_name,
            "filing_type": filing_type,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
            "request_id": operation_request_id(),
        })

    def record_gateway_import_result(self, batch_id: str, summary: dict) -> dict:
        if not summary["final"] or not re.fullmatch(r"[0-9]{12,64}", batch_id):
            return {}
        path = self.root / "gateway-filings" / f"{batch_id}.json"
        receipt = read_json(path)
        if not receipt or receipt.get("import_result") == summary:
            return receipt

        request_id = receipt.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
            request_id = uuid4().hex
        with resume_operation_log("长沙移动", "网关报备", request_id):
            bind_log_batch(batch_id)
            receipt.update(request_id=request_id, import_result=summary)
            try:
                write_json(path, receipt)
            except OSError as exc:
                log_event("保存网关导入结果", outcome="failed", reason="history_write_failed", error=exc)
                return {}
            total, succeeded, failed = (summary[key] for key in ("total", "succeeded", "failed"))
            if summary["task_status"] != "30":
                outcome, reason = "failed", "import_terminated"
            elif any(count is None for count in (total, succeeded, failed)) or succeeded + failed != total:
                outcome, reason = "partial", "import_counts_unavailable"
            elif failed:
                outcome, reason = ("partial", "import_partial") if succeeded else ("failed", "import_all_failed")
            else:
                outcome, reason = "success", None
            log_event("门户最终导入结果", outcome=outcome, reason=reason, rows=total,
                      succeeded=succeeded, failed=failed, filing_5g=receipt.get("filing_type") == "5G")
        return receipt

    def recent_gateway_filings(self) -> list[dict]:
        paths = (self.root / "gateway-filings").glob("*.json")
        records = [record for path in paths if (record := read_json(path))]
        return sorted(records, key=lambda record: record["submitted_at"], reverse=True)[:RECENT_JOB_LIMIT]

    def download(self, job_id: str, index: int) -> Path:
        folder = self.directory(job_id)
        artifacts = read_json(folder / "result.json").get("artifacts", [])
        if 0 <= index < len(artifacts):
            filename = artifacts[index].get("path")
            if filename:
                path = Path(filename).resolve()
                if path.is_relative_to(self.root) and path.suffix.lower() == ".xlsx" and path.is_file():
                    return path
        raise HTTPException(404, "结果文件不存在。")

    def result_page(self, job_id: str, index: int, page: int) -> dict:
        job = self.get(job_id)
        if job["kind"] != "filing" or not any(row.get("resultFile") == index for row in job.get("rows", [])):
            raise HTTPException(404, "该文件暂无上报明细。")
        path = self.download(job_id, index)
        try:
            book = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet = book.active
                rows = sheet.iter_rows(max_col=4, values_only=True)
                if next(rows, None) != ("子端口", "签名", "报备结果", "备注"):
                    raise HTTPException(422, "结果文件表头无法识别。")
                start = (page - 1) * RESULT_PAGE_SIZE
                page_rows = list(islice(rows, start, start + RESULT_PAGE_SIZE + 1))
            finally:
                book.close()
        except (OSError, ValueError, BadZipFile, InvalidFileException, ParseError) as exc:
            raise HTTPException(422, "无法读取上报明细 Excel，请检查结果文件。") from exc
        entries = [
            {"port": port, "signature": signature, "result": result, "reason": reason}
            for port, signature, result, reason in page_rows[:RESULT_PAGE_SIZE]
        ]
        return {"rows": entries, "page": page, "has_more": len(page_rows) > RESULT_PAGE_SIZE}

    async def run_portal_job(self, request: dict, timeout: float = 120.0) -> dict:
        """同步执行一个门户接口任务：排队 → 等 result.json → 返回结果。

        门户会话由常驻工作进程持有，多个任务通过 check_ready() 串行使用同一窗口，
        避免并发请求互相打断门户页面。
        """
        command = self.check_ready()
        job_id = uuid4().hex
        folder = self.directory(job_id)
        folder.mkdir(parents=True, exist_ok=True)
        bind_log_task(job_id)
        payload = {**request, "mode": "api", "created_at": datetime.now(timezone.utc).isoformat(),
                   "request_id": operation_request_id()}
        write_json(folder / "request.json", payload)
        self.active_id = job_id
        self.active = asyncio.create_task(self.run(folder, command, "api", payload["kind"]))
        task = self.active
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            log_event("等待网关任务结果", outcome="failed", reason="worker_timeout", timeout_seconds=timeout)
            write_json(folder / "result.json", {
                "status": "failed",
                "error": "门户接口调用超时，请确认门户窗口仍处于登录状态后重试。",
            })
        return read_json(folder / "result.json")

    async def close(self) -> None:
        if (task := self.active) and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


changsha_mobile_service = ChangshaMobileService(settings.changsha_mobile_data_dir)
