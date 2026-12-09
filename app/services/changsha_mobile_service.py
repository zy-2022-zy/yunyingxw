"""Manage the local Changsha worker process, job history and downloadable files."""

import asyncio
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from app.config import settings


PROJECT = Path(__file__).resolve().parents[2]
WORKER = PROJECT / "app/operators/changsha_mobile/worker"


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
        self.active: asyncio.Task | None = None
        self.active_id: str | None = None

    def command(self) -> tuple[str, Path] | None:
        bundled = PROJECT / "runtime/node.exe"
        node = settings.changsha_mobile_node or (str(bundled) if bundled.is_file() else shutil.which("node"))
        entry = WORKER / "dist/platform.js"
        if node and entry.is_file() and (WORKER / "node_modules/playwright/package.json").is_file():
            return node, entry
        return None

    def check_ready(self) -> tuple[str, Path]:
        command = self.command()
        if command is None:
            raise HTTPException(503, "长沙移动运行环境未就绪，请按 README 安装并构建工作进程。")
        if self.active and not self.active.done():
            raise HTTPException(409, "已有长沙移动任务正在执行，请在任务记录中查看进度。")
        return command

    def directory(self, job_id: str) -> Path:
        if len(job_id) != 32 or any(char not in "0123456789abcdef" for char in job_id):
            raise HTTPException(404, "任务不存在。")
        return self.root / "jobs" / job_id

    def start(self, request: dict, job_id: str | None = None) -> dict:
        command = self.check_ready()
        job_id = job_id or uuid4().hex
        folder = self.directory(job_id)
        folder.mkdir(parents=True, exist_ok=True)
        request = {**request, "created_at": datetime.now(timezone.utc).isoformat()}
        write_json(folder / "request.json", request)
        self.active_id = job_id
        self.active = asyncio.create_task(self.run(folder, command))
        return self.get(job_id)

    async def run(self, folder: Path, command: tuple[str, Path]) -> None:
        node, entry = command
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                node, str(entry), str(self.root), str(folder), settings.changsha_mobile_browser,
                cwd=WORKER, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await process.wait()
            if not (folder / "result.json").is_file():
                write_json(folder / "result.json", {"status": "failed", "error": "长沙移动工作进程异常退出，请检查 Node.js 和依赖安装后重试。"})
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                await process.wait()
            raise
        except OSError:
            write_json(folder / "result.json", {"status": "failed", "error": "无法启动长沙移动工作进程，请检查 Node.js 路径和数据目录权限。"})
        finally:
            self.active_id = None

    def get(self, job_id: str) -> dict:
        folder = self.directory(job_id)
        request = read_json(folder / "request.json")
        if not request:
            raise HTTPException(404, "任务不存在。")
        result = read_json(folder / "result.json")
        progress = read_json(folder / "progress.json")
        if not result:
            result = (
                {"status": "running"} if self.active_id == job_id else
                {"status": "failed", "error": "服务在任务结束前停止，请按原文件或批次续查。"}
            )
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
            "files": [file["name"] for file in request.get("files", [])],
            "start": request.get("start"), "end": request.get("end"),
            **progress, **result, "artifacts": artifacts, "can_retry": can_retry,
        }

    def recent(self) -> list[dict]:
        jobs = []
        for request_path in (self.root / "jobs").glob("*/request.json"):
            request = read_json(request_path)
            if request:
                jobs.append((request["created_at"], request_path.parent.name))
        return [
            {key: value for key, value in self.get(job_id).items() if key not in ("rows", "artifacts", "externalChecks")}
            for _, job_id in sorted(jobs, reverse=True)[:20]
        ]

    def download(self, job_id: str, index: int) -> Path:
        self.get(job_id)
        artifacts = read_json(self.directory(job_id) / "result.json").get("artifacts", [])
        if 0 <= index < len(artifacts):
            filename = artifacts[index].get("path")
            if filename:
                path = Path(filename).resolve()
                if path.is_relative_to(self.root) and path.suffix.lower() == ".xlsx" and path.is_file():
                    return path
        raise HTTPException(404, "结果文件不存在。")

    async def close(self) -> None:
        if self.active and not self.active.done():
            self.active.cancel()
            await asyncio.gather(self.active, return_exceptions=True)


changsha_mobile_service = ChangshaMobileService(settings.changsha_mobile_data_dir)
