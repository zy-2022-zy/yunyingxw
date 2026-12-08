"""北京移动本地任务、人工登录会话和 DOM 采集。"""

import asyncio
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, UploadFile
from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError, Page

from app.core.page_dom import inspect_page_dom, safe_page_url
from app.core.operation_log import bind_log_task, log_event, log_step, mark_operation_partial, trace_async_step
from app.core.vpn import ensure_customer_site_reachable
from app.operators.beijing_mobile.automation import PORTAL_LOGIN_URL, open_system_page
from app.operators.beijing_mobile.browser_session import close_browser, launch_browser, reconnect_browser
from app.operators.beijing_mobile.import_portal import (
    CONSENT_PAGE, SIGNATURE_PAGE, MaterialPage, PortalImportError, close_port_import_panel,
)
from app.operators.beijing_mobile.import_workbook import ImportWorkbookError, read_query_child_ports
from app.operators.beijing_mobile.port_management import (
    BUSINESS_SYSTEM_URL,
    TABLE_SELECTOR,
    PortManagementError,
    is_business_page,
    is_management_page,
    query_port_management,
    query_port_workflow,
)
from app.services.beijing_mobile_import import (
    WORKBOOK_ERRORS, import_material, read_port_workbook, run_port_import, stage_import_file, stage_material_files,
)
from app.services.beijing_mobile_task_store import task_store


class BeijingMobileTaskService:
    def __init__(self) -> None:
        self._session_lock = asyncio.Lock()
        self._session_task_id: str | None = None
        self._browser: Browser | None = None
        self._browser_endpoint: str | None = None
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

    @trace_async_step("检测北京移动内网连通性")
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

    def _attach_browser(self, browser: Browser, task_id: str, endpoint: str) -> None:
        self._browser = browser
        self._context = browser.contexts[0]
        self._session_task_id = task_id
        self._browser_endpoint = endpoint

    @trace_async_step("检查并恢复专用浏览器会话")
    async def _restore_session(self) -> None:
        if self._browser and self._browser.is_connected():
            return
        self._forget_browser()
        saved_session = task_store.get_browser_session()
        if saved_session:
            task_id, endpoint = saved_session
            browser = await reconnect_browser(endpoint)
            if browser and browser.contexts:
                self._attach_browser(browser, task_id, endpoint)

    async def _task_pages(self, task_id: str) -> list[Page]:
        self.get_task(task_id)
        await self._restore_session()
        pages = self._open_pages()
        if self._session_task_id != task_id or not pages:
            raise HTTPException(409, "当前任务的专用 Chrome 会话不可用，请先打开登录窗口。")
        return pages

    async def open_login_page(self, task_id: str) -> dict[str, Any]:
        async with self._session_lock:
            task = self.get_task(task_id)
            if task["status"] not in ("ready", "waiting_manual_login"):
                raise HTTPException(409, "请先连接北京移动 VPN 并检测内网。")
            await self._restore_session()
            return await self._open_task_page(task)

    @trace_async_step("准备门户登录任务")
    async def open_portal_login(self) -> dict[str, Any]:
        async with self._session_lock:
            await self._restore_session()
            if self._session_task_id and self._open_pages():
                task = self.get_task(self._session_task_id)
            else:
                title = "北京移动门户登录"
                task = task_store.find_openable(title=title, system_url=PORTAL_LOGIN_URL)
                if task is None:
                    task = self.create_task(title=title, system_url=PORTAL_LOGIN_URL, payload={})
            bind_log_task(task["task_id"])
            return await self._open_task_page(task, portal_login=True)

    @trace_async_step("打开或切回专用 Chrome")
    async def _open_task_page(self, task: dict[str, Any], *, portal_login: bool = False) -> dict[str, Any]:
        task_id = task["task_id"]
        pages = self._open_pages()
        if pages and self._session_task_id != task_id:
            raise HTTPException(409, "已有北京移动任务在使用专用 Chrome，请先结束那个任务的采集。")
        http_status = (task["result"] or {}).get("http_status")
        message = "请在专用 Chrome 中登录并打开行业短信实名制系统。"
        if pages:
            page = pages[-1]
            if portal_login:
                business_page = next((item for item in reversed(pages) if is_business_page(item)), None)
                login_page = next((item for item in reversed(pages) if
                                   item.url.split("#", 1)[0] == PORTAL_LOGIN_URL.split("#", 1)[0]), None)
                page = business_page or login_page
                if page is None:
                    with log_step("在专用 Chrome 打开北京移动门户"):
                        page = await self._context.new_page()
                        _, http_status = await open_system_page(
                            self._context, PORTAL_LOGIN_URL, keep_window_on_error=True, page=page,
                        )
            try:
                async with asyncio.timeout(5):
                    await page.bring_to_front()
            except (PlaywrightError, TimeoutError) as exc:
                raise HTTPException(409, "切换窗口失败，请确认专用 Chrome 中的页面仍然打开。") from exc
            if portal_login and is_business_page(page):
                message = "已切回已打开的行业短信实名制系统。"
            elif not portal_login:
                message = "已切回专用 Chrome，当前页面和登录会话保持打开。"
        else:
            if not portal_login:
                await ensure_customer_site_reachable(task["system_url"])
            await self._close_context()
            try:
                with log_step("启动专用 Chrome 进程"):
                    browser, endpoint = await launch_browser()
                if not browser.contexts:
                    await close_browser(browser)
                    raise RuntimeError("北京移动专用 Chrome 没有可用的页面会话。")
                context = browser.contexts[0]
                self._attach_browser(browser, task_id, endpoint)
                try:
                    task_store.save_browser_session(task_id, endpoint)
                    with log_step("加载登录页面") as logged:
                        page, http_status = await open_system_page(
                            context, task["system_url"], keep_window_on_error=portal_login
                        )
                        logged["status"] = http_status
                        if http_status is None or http_status >= 400:
                            logged["failure_code"] = "portal_response_unavailable" if http_status is None else "portal_http_error"
                except BaseException:
                    await self._close_context()
                    raise
            except (PlaywrightError, OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(502, "打开登录窗口失败，请确认已安装 Chrome 且北京移动内网可以访问。") from exc
            if portal_login and (http_status is None or http_status >= 400):
                message = "专用 Chrome 已打开。若门户未加载，请连接北京移动 VPN 后在该窗口重试。"

        page_info = {
            "url": safe_page_url(page.url),
            "title": await self._page_title(page),
            "http_status": http_status,
        }
        if not pages:
            task_store.update(task_id, status="waiting_manual_login", result=page_info, error_message="")
        return {"task_id": task_id, "status": "waiting_manual_login", **page_info, "message": message}

    @staticmethod
    async def _page_title(page: Page) -> str:
        try:
            async with asyncio.timeout(2):
                return await page.title()
        except (PlaywrightError, TimeoutError):
            return ""

    async def list_pages(self, task_id: str) -> dict[str, Any]:
        async with self._session_lock:
            pages = await self._task_pages(task_id)
            self._page_ids = {page: self._page_ids.get(page) or uuid.uuid4().hex for page in pages}

            async def describe(page: Page) -> dict[str, str]:
                return {"page_id": self._page_ids[page], "title": await self._page_title(page), "url": safe_page_url(page.url)}

            return {"items": await asyncio.gather(*(describe(page) for page in reversed(pages)))}

    async def capture_dom(self, task_id: str, page_id: str | None) -> dict[str, Any]:
        async with self._session_lock:
            pages = await self._task_pages(task_id)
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

    @trace_async_step("定位已登录的实名制业务页")
    async def _port_query_page(self, task_id: str, *, operation: str = "查询") -> Page:
        pages = await self._task_pages(task_id)
        with log_step("检测北京移动业务内网连通性"):
            try:
                await ensure_customer_site_reachable(BUSINESS_SYSTEM_URL)
            except HTTPException as exc:
                raise HTTPException(503, f"北京移动业务系统当前不可达，请确认已连接北京移动 VPN 后再{operation}。") from exc
        business_pages = [page for page in pages if is_business_page(page)]
        if not business_pages:
            raise HTTPException(409, f"请在专用 Chrome 中登录北京移动门户并打开行业短信实名制系统后再{operation}。")
        management_pages = [page for page in business_pages if is_management_page(page)]
        candidates = management_pages or business_pages
        if len(candidates) != 1:
            raise HTTPException(409, f"专用 Chrome 中有多个同类业务标签页，请保留一个再{operation}。")
        page = candidates[0]
        with log_step("确认北京移动业务页面已加载"):
            menu = page.get_by_text(re.compile(r"^(实名信息录入|实名信息查询|前置资料核验)$"))
            known_column = page.get_by_role("columnheader", name=re.compile(r"^(导入校验状态|上报集团状态|导入处理状态|签名核验类型|商业性短信接收意愿类型)$"))
            business_table = page.locator(TABLE_SELECTOR).filter(has=known_column)
            ready = menu.and_(page.locator(":visible")).or_(business_table)
            try:
                await ready.first.wait_for(state="visible", timeout=5000)
            except PlaywrightError as exc:
                raise HTTPException(
                    409, f"行业短信实名制系统尚未就绪。请检查是否需要重新登录，进入业务首页后再{operation}。",
                ) from exc
            if not is_business_page(page):
                raise HTTPException(409, f"业务页面已离开，请登录并打开行业短信实名制系统后再{operation}。")
        return page

    async def read_port_management(self, task_id: str, main_port: str) -> dict[str, Any]:
        log_event("等待北京移动浏览器执行权")
        async with self._session_lock:
            log_event("取得北京移动浏览器执行权")
            page = await self._port_query_page(task_id)
            try:
                with log_step("查询端口信息管理"):
                    result = await query_port_management(page, main_port)
            except PortManagementError as exc:
                raise HTTPException(502, str(exc)) from exc
            except PlaywrightError as exc:
                raise HTTPException(502, "端口信息管理页面未就绪。请确认保持登录且 VPN 可用，再重试。") from exc
            return {"task_id": task_id, **result}

    async def read_port_status(
        self, task_id: str, main_port: str | None, child_ports: list[str] | None = None, *,
        max_rows: int | None = None, entry_month: str | None = None, portal_filename: str | None = None,
        uploaded_at: str | None = None,
    ) -> dict[str, Any]:
        log_event("等待北京移动浏览器执行权", specified_children=len(child_ports or []),
                  has_main=bool(main_port), max_rows=max_rows, entry_month=int(entry_month.replace("-", "")) if entry_month else None)
        async with self._session_lock:
            log_event("取得北京移动浏览器执行权")
            page = await self._port_query_page(task_id)
            try:
                await close_port_import_panel(page)
                result = await query_port_workflow(page, main_port, child_ports=child_ports, max_rows=max_rows,
                                                   entry_month=entry_month, filename=portal_filename, uploaded_at=uploaded_at)
            except (PortManagementError, PortalImportError) as exc:
                raise HTTPException(502, str(exc)) from exc
            except PlaywrightError as exc:
                label = "文件历史或端口查询页面" if portal_filename else "端口查询页面"
                raise HTTPException(502, f"{label}未能完成操作，请按日志编号检查失败步骤。") from exc
            return {"task_id": task_id, **result}

    async def read_port_import_status(
        self, task_id: str, upload_id: int, *, entry_month: str | None = None, portal_filename: str | None = None,
    ) -> dict[str, Any]:
        record = task_store.get_port_import(upload_id)
        if record is None:
            raise HTTPException(404, "未找到这条上传记录，请刷新最近上传列表。")
        child_ports = record["child_ports"]
        filename = record["portal_filename"] or portal_filename
        if not filename:
            raise HTTPException(422, "该旧上传记录缺少门户文件名，请填写文件历史查询中显示的完整文件名。")
        if not child_ports:
            raise HTTPException(409, "该上传文件没有可查询的子端口。")
        log_event("读取上传文件的子端口", upload_id=upload_id, child_ports=len(child_ports))
        return await self.read_port_status(
            task_id, None, child_ports, entry_month=entry_month, portal_filename=filename,
            uploaded_at=record["uploaded_at"] if record["workbook_id"] else None,
        )

    async def read_port_file_status(
        self, task_id: str, port_file: UploadFile, *, entry_month: str | None = None, portal_filename: str | None = None,
    ) -> dict[str, Any]:
        self.get_task(task_id)
        with tempfile.TemporaryDirectory(prefix="beijing_port_file_query_") as folder:
            path = await stage_import_file(port_file, Path(folder) / "端口查询.xlsx")
            try:
                with log_step("读取 Excel 子端口") as step:
                    child_ports, invalid_rows = await asyncio.to_thread(read_query_child_ports, path)
                    step.update(child_ports=len(child_ports), invalid_rows=len(invalid_rows))
            except ImportWorkbookError as exc:
                raise HTTPException(422, str(exc)) from exc
            except WORKBOOK_ERRORS as exc:
                raise HTTPException(422, "无法读取端口查询 Excel，请检查文件是否损坏。") from exc

        filename = PureWindowsPath(port_file.filename or "端口查询.xlsx").name
        if not portal_filename:
            with log_step("匹配 Excel 对应的门户文件名") as step:
                matches = task_store.find_portal_filenames(filename, child_ports)
                step["matches"] = len(matches)
                if len(matches) > 1:
                    raise HTTPException(409, "本机找到多个对应的上传批次，请填写文件历史中显示的完整门户文件名。")
                portal_filename = matches[0] if matches else filename
        result = await self.read_port_status(task_id, None, child_ports, entry_month=entry_month, portal_filename=portal_filename)
        query_file = {"filename": filename, "invalid_count": len(invalid_rows), "invalid_rows": invalid_rows[:10]}
        return {**result, "query_file": query_file}

    async def import_ports(
        self, task_id: str, port_file: UploadFile, signature_excel: UploadFile | None,
        signature_zip: UploadFile | None, consent_excel: UploadFile | None, consent_zip: UploadFile | None,
    ) -> dict[str, Any]:
        self.get_task(task_id)
        original_path = PureWindowsPath(port_file.filename or "端口导入文件.xlsx")
        original_name = original_path.name
        if (not original_name or original_path.is_reserved()
                or any(ord(char) < 32 or char in '<>:"|?*' for char in original_name)):
            raise HTTPException(422, "端口 Excel 文件名无法在 Windows 上保存，请检查文件名。")
        with tempfile.TemporaryDirectory(prefix="beijing_mobile_import_") as workdir:
            folder = Path(workdir)
            port_path = await stage_import_file(port_file, folder / "端口导入文件.xlsx")
            signature = await stage_material_files(folder, SIGNATURE_PAGE, signature_excel, signature_zip)
            consent = await stage_material_files(folder, CONSENT_PAGE, consent_excel, consent_zip)
            book = None
            try:
                try:
                    with log_step("检查端口导入工作簿") as step:
                        book = await asyncio.to_thread(read_port_workbook, port_path)
                        rows = await asyncio.to_thread(book.rows)
                        step["rows"] = len(rows)
                except ImportWorkbookError as exc:
                    raise HTTPException(422, str(exc)) from exc
                except WORKBOOK_ERRORS as exc:
                    raise HTTPException(422, "上传的 Excel 或 ZIP 无法读取，请检查文件格式或损坏情况。") from exc
                log_event("等待北京移动浏览器执行权", rows=len(rows))
                async with self._session_lock:
                    log_event("取得北京移动浏览器执行权")
                    page = await self._port_query_page(task_id, operation="导入")
                    result = await run_port_import(page, book, rows, signature, consent,
                                                   original_filename=original_name, store=task_store)
                return {"task_id": task_id, **result}
            finally:
                if book is not None:
                    book.workbook.close()

    async def import_material_files(
        self, task_id: str, kind: MaterialPage, excel: UploadFile, archive: UploadFile,
    ) -> dict[str, Any]:
        self.get_task(task_id)
        with tempfile.TemporaryDirectory(prefix="beijing_mobile_material_") as workdir:
            files = await stage_material_files(Path(workdir), kind, excel, archive)
            log_event("等待北京移动浏览器执行权")
            async with self._session_lock:
                log_event("取得北京移动浏览器执行权")
                page = await self._port_query_page(task_id, operation="导入材料")
                result = await import_material(page, kind, files)
        if result["status"] != "submitted":
            mark_operation_partial()
        return {"task_id": task_id, **result}

    async def end_session(self, task_id: str) -> dict[str, Any]:
        async with self._session_lock:
            task = self.get_task(task_id)
            if task["status"] != "waiting_manual_login":
                raise HTTPException(409, "该任务当前没有待结束的 DOM 采集会话。")
            await self._restore_session()
            if self._session_task_id == task_id:
                await self._close_context()
            task_store.update(task_id, status="ready")
            return {"task_id": task_id, "status": "ready", "message": "已结束该任务的采集会话。"}

    async def _close_context(self) -> None:
        if self._browser and self._browser.is_connected():
            await close_browser(self._browser)
        if self._browser_endpoint:
            task_store.clear_browser_session(self._browser_endpoint)
        self._forget_browser()

    def _forget_browser(self) -> None:
        self._browser = None
        self._browser_endpoint = None
        self._context = None
        self._session_task_id = None
        self._page_ids.clear()

    async def close(self) -> None:
        """释放服务端状态，Chrome 由业务人员或结束会话操作关闭。"""
        async with self._session_lock:
            self._forget_browser()


beijing_mobile_task_service = BeijingMobileTaskService()
