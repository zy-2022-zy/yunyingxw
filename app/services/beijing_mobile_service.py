"""北京移动本地任务、人工登录会话和 DOM 采集。"""

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException
from playwright.async_api import BrowserContext, Error as PlaywrightError, Page

from app.core.page_dom import inspect_page_dom, safe_page_url
from app.core.vpn import ensure_customer_site_reachable
from app.operators.beijing_mobile.automation import open_system_page
from app.services.beijing_mobile_task_store import task_store


class BeijingMobileTaskService:
    def __init__(self) -> None:
        self._session_lock = asyncio.Lock()
        self._session_task_id: str | None = None
        self._context: BrowserContext | None = None
        self._page_ids: dict[Page, str] = {}

    def create_task(self, *, title: str, system_url: str,
                    payload: dict[str, Any], callback_url: str | None = None) -> dict[str, Any]:
        parsed = urlsplit(system_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(status_code=400, detail="system_url 必须是有效的 http 或 https 地址。")
        return task_store.create({
            "task_id": uuid.uuid4().hex,
            "title": title.strip() or "北京移动自动化任务",
            "system_url": system_url.strip(),
            "callback_url": callback_url,
            "payload": payload,
        })

    def get_task(self, task_id: str) -> dict[str, Any]:
        task = task_store.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在。")
        return task

    async def check_vpn(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        await ensure_customer_site_reachable(task["system_url"])
        if task["status"] == "waiting_vpn":
            task_store.update(task_id, status="ready")
        return {
            "task_id": task_id,
            "reachable": True,
            "status": task_store.get(task_id)["status"],
            "message": "北京移动内网已连通，可以打开登录窗口。",
        }

    def _open_pages(self) -> list[Page]:
        return [page for page in self._context.pages if not page.is_closed()] if self._context else []

    def _task_pages(self, task_id: str) -> list[Page]:
        self.get_task(task_id)
        pages = self._open_pages()
        if self._session_task_id != task_id or not pages:
            raise HTTPException(409, "当前任务的专用 Chrome 会话不可用，请先打开登录窗口。")
        return pages

    async def open_login_page(self, task_id: str) -> dict[str, Any]:
        async with self._session_lock:
            task = self.get_task(task_id)
            if task["status"] not in ("ready", "waiting_manual_login"):
                raise HTTPException(409, "请先连接北京移动 VPN 并检测内网。")
            pages = self._open_pages()
            if pages and self._session_task_id != task_id:
                raise HTTPException(409, "已有北京移动任务在使用专用 Chrome，请先结束那个任务的采集。")
            http_status = (task["result"] or {}).get("http_status")
            new_session = not pages
            if pages:
                page = pages[-1]
                try:
                    async with asyncio.timeout(5):
                        await page.bring_to_front()
                except (PlaywrightError, TimeoutError) as exc:
                    raise HTTPException(409, "切换窗口失败，请确认专用 Chrome 中的页面仍然打开。") from exc
            else:
                await ensure_customer_site_reachable(task["system_url"])
                await self._close_context()
                try:
                    self._context, page, http_status = await open_system_page(task["system_url"])
                except (PlaywrightError, OSError, RuntimeError, ValueError) as exc:
                    raise HTTPException(502, "打开登录窗口失败，请确认已安装 Chrome 且北京移动内网可以访问。") from exc
                self._session_task_id = task_id
            page_info = {
                "url": safe_page_url(page.url),
                "title": await self._page_title(page),
                "http_status": http_status,
            }
            if new_session:
                task_store.update(task_id, status="waiting_manual_login", result=page_info, error_message="")
            return {
                "task_id": task_id,
                "status": "waiting_manual_login",
                **page_info,
                "message": "请在专用 Chrome 中完成登录，进入目标页面后回来采集 DOM。",
            }

    @staticmethod
    async def _page_title(page: Page) -> str:
        try:
            async with asyncio.timeout(2):
                return await page.title()
        except (PlaywrightError, TimeoutError):
            return ""

    async def list_pages(self, task_id: str) -> dict[str, Any]:
        async with self._session_lock:
            pages = self._task_pages(task_id)
            self._page_ids = {page: self._page_ids.get(page) or uuid.uuid4().hex for page in pages}

            async def describe(page: Page) -> dict[str, str]:
                return {"page_id": self._page_ids[page], "title": await self._page_title(page), "url": safe_page_url(page.url)}

            return {"items": await asyncio.gather(*(describe(page) for page in reversed(pages)))}

    async def capture_dom(self, task_id: str, page_id: str | None) -> dict[str, Any]:
        async with self._session_lock:
            pages = self._task_pages(task_id)
            if page_id is None and len(pages) == 1:
                page = pages[0]
            elif page_id is None:
                raise HTTPException(409, "专用 Chrome 中打开了多个页面，请选择要采集的页面。")
            else:
                page = next((item for item in pages if self._page_ids.get(item) == page_id), None)
                if page is None:
                    raise HTTPException(409, "选择的页面已关闭，请重新选择要采集的页面。")
            try:
                async with asyncio.timeout(20):
                    snapshot = await inspect_page_dom(page, structure_only=True)
            except (PlaywrightError, TimeoutError) as exc:
                raise HTTPException(502, "采集失败，请等待页面加载完成后重试。") from exc
            if not any("error" not in frame for frame in snapshot["frames"]):
                raise HTTPException(502, "页面正在切换或已经关闭，请确认目标页面打开后重试。")
            return {"task_id": task_id, "captured_at": datetime.now(timezone.utc).isoformat(), **snapshot}

    async def end_session(self, task_id: str) -> dict[str, Any]:
        async with self._session_lock:
            task = self.get_task(task_id)
            if task["status"] != "waiting_manual_login":
                raise HTTPException(409, "该任务当前没有待结束的 DOM 采集会话。")
            if self._session_task_id == task_id:
                await self._close_context()
            task_store.update(task_id, status="ready")
            return {"task_id": task_id, "status": "ready", "message": "已结束该任务的采集会话。"}

    async def _close_context(self) -> None:
        if self._context:
            await self._context.close()
        self._context = None
        self._session_task_id = None
        self._page_ids.clear()

    async def close(self) -> None:
        async with self._session_lock:
            await self._close_context()


beijing_mobile_task_service = BeijingMobileTaskService()
