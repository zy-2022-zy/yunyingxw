"""移动集团短彩自服务平台的浏览器操作。"""

import asyncio
import re
from base64 import b64encode
from contextlib import suppress
from datetime import date, datetime, time, timedelta, timezone
from itertools import count
from mimetypes import guess_type
from pathlib import Path
from time import monotonic
from typing import AsyncIterator, BinaryIO, Literal
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as BrowserError,
    Locator,
    Page,
    Response,
    TimeoutError as BrowserTimeout,
)

from app.config import settings
from app.core import detached_chrome
from app.core.action_pacing import wait_between_actions
from app.core.operation_log import log_event, mark_operation_partial
from app.operators.mobile_yinliu_workbook import AUDIT, PORT

Network = Literal["public", "vpn"]
ORIGINS = {"public": "http://36.212.255.248:8112", "vpn": "http://10.30.251.9:8112"}
ENTRANCES = {"public": "/", "vpn": "/vitalInfo/phone"}
REPORT = "/vitalInfo/portReporting"
REPORT_LIST = "/admin-api/custom/criticalInformation/subPortNumberReport/page"
TRANSFER = "/downLoadManage"
CHINA_TIME = timezone(timedelta(hours=8))
UPLOAD_PAGE = "子端口号关键信息报备"
EXPORT_PAGE = "子端口号关键信息报备-导出"
EXPORT_PREFIX = "关键信息报备表"
TASK_WAIT_SECONDS = 105
PORT_PLACEHOLDER = "请输入子端口号"
IMPORT_PAUSE = (1.8, 2.2)
FILE_SELECTION_TIMEOUT_SECONDS = 60
FILE_CHUNK_BYTES = 512 * 1024
SUBMISSION_TIMEOUT_SECONDS = 300
REJECTED = "已驳回"
REJECTION_FALLBACK = "具体原因请到系统去查看。"
REJECTION_COLUMN = "驳回原因"
COMPANY_SWITCH = ".right-menu .change-no [role=button][aria-controls]"
COMPANY_NAME = ".right-menu .avatar-wrapper .userName"


class PortalError(Exception):
    pass


class PortalSession:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.network: Network = "public"

    def _url(self, path: str) -> str:
        return ORIGINS[self.network] + path

    def _profile(self) -> Path:
        profile = settings.mobile_yinliu_browser_user_data_dir.expanduser().resolve()
        other_profiles = (settings.browser_user_data_dir, settings.beijing_mobile_browser_user_data_dir)
        if any(profile == Path(path).expanduser().resolve() for path in other_profiles):
            raise PortalError("移动集团引流需要使用独立的 Chrome 配置目录。")
        return profile

    def _attach(self, browser: Browser) -> None:
        if not browser.contexts:
            raise PortalError("移动集团引流专用 Chrome 没有可用的页面会话。")
        self.browser = browser
        self.context = browser.contexts[0]
        browser.on("disconnected", self._disconnected)

    async def _restore(self) -> None:
        if self.browser and self.browser.is_connected():
            return
        browser = await detached_chrome.reconnect_browser(self._profile())
        if browser is not None:
            self._attach(browser)

    def _portal_pages(self, network: Network) -> list[Page]:
        if self.context is None:
            return []
        prefix = ORIGINS[network] + "/"
        return [page for page in self.context.pages if not page.is_closed() and page.url.startswith(prefix)]

    def _existing_page(self, network: Network) -> Page | None:
        pages = self._portal_pages(network)
        return self.page if self.page in pages else next(iter(pages), None)

    async def workspace_status(self) -> dict:
        current = await self.status()
        companies = []
        if current["authenticated"] and self.page is not None:
            menu = await _company_menu(self.page)
            if menu is not None:
                names = await menu.locator(".el-dropdown-menu__item").all_text_contents()
                companies = list(dict.fromkeys(name.strip() for name in names if name.strip()))
        return {**current, "workspaces": companies}

    async def switch_workspace(self, account: str) -> dict:
        page = await self.require_login()
        if account == await _account(page):
            return await self.workspace_status()
        await _require_import_idle(page)
        menu = await _company_menu(page)
        if menu is None:
            raise PortalError("门户右上角暂未显示切换公司菜单，请刷新登录状态。")
        option = menu.get_by_text(account, exact=True)
        if await option.count() != 1:
            raise PortalError("当前门户账号的切换菜单中找不到该公司，请刷新登录状态。")
        try:
            if not await menu.is_visible():
                await page.locator(COMPANY_SWITCH).click()
                await menu.wait_for()
            async with page.expect_response(
                lambda response: _portal_response(page, response)
                and response.request.method == "POST"
                and urlsplit(response.url).path.endswith("/switchUser")
            ) as result:
                await option.click()
            await _wait_response(await result.value)
            await page.locator(COMPANY_NAME).filter(
                has_text=re.compile(rf"^\s*{re.escape(account)}\s*$"),
            ).wait_for()
            await _require_navigation(page)
        except BrowserTimeout as exc:
            raise PortalError("暂未确认公司切换，请刷新登录状态核对门户右上角的公司。") from exc
        current = await self.workspace_status()
        if not current["authenticated"] or current["account"] != account:
            raise PortalError("门户尚未进入所选公司，请刷新登录状态核对。")
        return current

    async def open(self, network: Network) -> dict:
        await self._restore()
        if self.context is None:
            try:
                browser, _ = await detached_chrome.launch_browser(self._profile(), "移动集团引流专用 Chrome")
            except RuntimeError as exc:
                raise PortalError(str(exc)) from exc
            self._attach(browser)
        self.page = self._existing_page(network)
        if self.page is None:
            pages = self.context.pages
            self.page = pages[0] if len(pages) == 1 and pages[0].url == "about:blank" else await self.context.new_page()
        self.page.set_default_timeout(settings.browser_timeout_ms)
        needs_navigation = not self.page.url.startswith(ORIGINS[network] + "/")
        if needs_navigation:
            await _require_import_idle(self.page)
        self.network = network
        if needs_navigation:
            await self.page.goto(self._url(ENTRANCES[network]), wait_until="domcontentloaded")
            await _require_navigation(self.page)
        await self.page.bring_to_front()
        return await self.workspace_status()

    def _disconnected(self, browser: Browser) -> None:
        if self.browser is browser:
            self.detach()

    def detach(self) -> None:
        """释放服务端引用，停用 Playwright 时由 CDP 断开连接。"""
        self.browser = None
        self.context = None
        self.page = None

    async def status(self) -> dict:
        page = self.page
        if page is None or page.is_closed():
            await self._restore()
            other: Network = "vpn" if self.network == "public" else "public"
            for network in (self.network, other):
                page = self._existing_page(network)
                if page is not None:
                    self.page = page
                    self.network = network
                    break
        if page is None or page.is_closed():
            return {"open": False, "authenticated": False, "account": "", "network": self.network}
        page.set_default_timeout(settings.browser_timeout_ms)
        authenticated = page in self._portal_pages(self.network) and await _is_authenticated(page)
        return {
            "open": True,
            "authenticated": authenticated,
            "account": await _account(page) if authenticated else "",
            "network": self.network,
        }

    async def require_login(self) -> Page:
        if not (await self.status())["authenticated"] or self.page is None:
            raise PortalError("请在短彩自服务平台的专用 Chrome 中登录并选好地区账号，再刷新登录状态。")
        return self.page

    async def report(self, page: Page) -> Locator:
        await _require_import_idle(page)
        body = page.locator("body")
        async with page.expect_response(lambda response: _report_list_response(page, response)) as initial:
            await page.goto(self._url(REPORT), wait_until="domcontentloaded")
            await _require_navigation(page)
            await _button(body, "批量导入").wait_for()
        await _wait_response(await initial.value)
        await body.locator(".el-loading-mask:visible").first.wait_for(state="hidden")
        return body

    async def transfer(self, page: Page, tab: str) -> Locator:
        await _require_import_idle(page)
        await page.goto(self._url(TRANSFER), wait_until="domcontentloaded")
        await _require_navigation(page)
        await page.get_by_role("tab", name=tab, exact=True).click()
        body = page.locator("body")
        placeholder = "请输入文件名" if tab == "上传中心" else "请输入任务名称"
        await body.get_by_placeholder(placeholder, exact=True).wait_for()
        return body


async def _account(page: Page) -> str:
    text = await page.locator(COMPANY_NAME).all_inner_texts()
    return next((name.strip() for name in text if name.strip()), "")


async def _company_menu(page: Page) -> Locator | None:
    trigger = page.locator(COMPANY_SWITCH)
    if not await trigger.count():
        return None
    menu_id = await trigger.get_attribute("aria-controls")
    return page.locator(f'ul.el-dropdown-menu[id="{menu_id}"]') if menu_id else None


async def _is_authenticated(page: Page) -> bool:
    return (
        await page.locator(f'a[href="{TRANSFER}"]').count() > 0
        and not await page.get_by_placeholder("短信验证码").first.is_visible()
    )


async def _require_navigation(page: Page) -> None:
    navigation = page.locator(f'a[href="{TRANSFER}"]')
    login = page.get_by_placeholder("短信验证码").first
    await navigation.or_(login).first.wait_for()
    if await login.is_visible():
        raise PortalError("自服务平台会话已失效，请重新登录。")


def _button(scope: Locator, label: str) -> Locator:
    # 门户部分按钮把图标字体字符一起暴露给无障碍名称。
    return scope.get_by_role("button", name=re.compile(rf"^[\ue000-\uf8ff\s]*{re.escape(label)}$"))


async def _require_import_idle(page: Page) -> None:
    dialog = page.get_by_role("dialog", name="批量导入", exact=True)
    loading = dialog.locator("button.is-loading:visible, button:has(.el-icon-loading):visible").filter(has_text="提交")
    if await loading.count():
        raise PortalError("门户仍在提交这批报备，请等提交按钮停止加载后再操作。")


async def _search(page: Page, panel: Locator) -> None:
    async with page.expect_response(lambda response: _portal_response(page, response)) as result:
        await _button(panel, "查询").click()
    await _wait_response(await result.value)
    await panel.locator(".el-loading-mask:visible").first.wait_for(state="hidden")


def _portal_response(page: Page, response: Response) -> bool:
    return (
        response.request.resource_type in {"xhr", "fetch"}
        and response.frame == page.main_frame
        and response.url.startswith(ORIGINS[session.network] + "/")
    )


def _report_list_response(page: Page, response: Response, port: str = "", page_no: int = 1) -> bool:
    if not _portal_response(page, response):
        return False
    url = urlsplit(response.url)
    params = parse_qs(url.query)
    return (
        url.path == REPORT_LIST
        and params.get("subportNumber", [""]) == [port]
        and params.get("pageNo") == [str(page_no)]
    )


async def _wait_response(response: Response) -> None:
    if not response.ok:
        raise PortalError(f"门户请求失败（HTTP {response.status}）。")
    await response.finished()


async def _rows(panel: Locator) -> list[dict[str, str]]:
    return await panel.evaluate("""panel => {
        const table = [...panel.querySelectorAll('.el-table')].find(table => table.getClientRects().length);
        const root = table || panel;
        const header = root.querySelector('.el-table__header-wrapper thead, table thead');
        const headers = [...(header?.querySelectorAll('tr:last-child th:not(.gutter)') || [])]
            .map(cell => cell.innerText.trim());
        const body = root.querySelector('.el-table__body-wrapper tbody, table tbody');
        return [...(body?.rows || [])]
            .map(row => [...row.cells].filter(cell => !cell.classList.contains('gutter')))
            .filter(cells => cells.length === headers.length)
            .map(cells => Object.fromEntries(headers.map((name, i) => [name, cells[i].innerText.trim()])));
    }""")


def _report_filters(panel: Locator) -> Locator:
    # 现网把查询表单渲染在「信息报备」的 tabpanel 外面。
    return panel.locator("form:visible").filter(
        has=panel.page.get_by_placeholder(PORT_PLACEHOLDER, exact=True)
    )


async def _select_audit_status(page: Page, panel: Locator, status: str) -> None:
    field = _report_filters(panel).get_by_placeholder("请选择审核状态", exact=True)
    await field.click()
    await page.locator(".el-select-dropdown:visible").get_by_text(status, exact=True).click()
    if await field.input_value() != status:
        raise PortalError(f"未能应用审核状态「{status}」。")


async def _calendar_month(panel: Locator) -> int:
    header = panel.locator(".el-date-range-picker__header")
    current = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", await header.inner_text())
    if current is None:
        raise PortalError("无法识别门户日期面板的当前月份。")
    return int(current[1]) * 12 + int(current[2])


async def _pick_day(calendar: Locator, target: date) -> None:
    left = calendar.locator(".el-date-range-picker__content.is-left")
    right = calendar.locator(".el-date-range-picker__content.is-right")
    left_month, right_month = await _calendar_month(left), await _calendar_month(right)
    month = target.year * 12 + target.month
    offset = month - (left_month if month <= left_month else right_month)
    if abs(offset) > 240:
        raise PortalError("报备日期超出日历可选择的范围。")
    direction = "left" if offset < 0 else "right"
    months_left = abs(offset)
    for distance in (12, 1):
        icon = f"button.el-picker-panel__icon-btn.el-icon-{'d-arrow' if distance == 12 else 'arrow'}-{direction}"
        steps, months_left = divmod(months_left, distance)
        for _ in range(steps):
            await calendar.locator(icon).click()
    displayed = left if month == await _calendar_month(left) else right
    if month != await _calendar_month(displayed):
        raise PortalError("门户日历未切换到所选报备月份。")
    await displayed.locator("td.available:not(.prev-month):not(.next-month)").get_by_text(
        str(target.day), exact=True
    ).click()


async def _select_dates(page: Page, panel: Locator, start: date | datetime, end: date | datetime) -> None:
    filters = _report_filters(panel)
    start_input = filters.get_by_placeholder("开始日期", exact=True)
    end_input = filters.get_by_placeholder("结束日期", exact=True)
    start_at = start if isinstance(start, datetime) else datetime.combine(start, time.min)
    end_at = end if isinstance(end, datetime) else datetime.combine(end, time(23, 59, 59))
    await start_input.click()
    calendar = page.locator(".el-date-range-picker:visible")
    await calendar.wait_for()
    await _pick_day(calendar, start_at.date())
    await _pick_day(calendar, end_at.date())
    for label, target in (("结束时间", end_at), ("开始时间", start_at)):
        field = calendar.get_by_placeholder(label, exact=True)
        if await field.is_visible():
            await field.fill(target.strftime("%H:%M:%S"))
            await field.press("Tab")
    confirm = _button(calendar.locator(".el-picker-panel__footer"), "确定")
    if await confirm.is_visible():
        await confirm.click()
    for field, target, original in ((start_input, start_at, start), (end_input, end_at, end)):
        selected = await field.input_value()
        valid = {target.strftime("%Y-%m-%d %H:%M:%S")}
        if not isinstance(original, datetime):
            valid.add(target.date().isoformat())
        if selected not in valid:
            raise PortalError("报备时间范围未完整应用，请在门户中核对日期控件。")


def _transfer_key(row: dict[str, str], field: str) -> tuple[str, str, str]:
    return row.get(field, ""), row.get("页面", ""), row.get("操作时间", "")


async def _transfer_rows(page: Page, panel: Locator, filename: str, *, upload: bool) -> list[dict[str, str]]:
    placeholder = "请输入文件名" if upload else "请输入任务名称"
    await panel.locator("input:visible").and_(panel.get_by_placeholder(placeholder, exact=True)).fill(filename)
    await _search(page, panel)
    return await _rows(panel)


async def _wait_transfer(
    page: Page, panel: Locator, before: set[tuple[str, str, str]],
) -> dict[str, str]:
    deadline = monotonic() + TASK_WAIT_SECONDS
    while monotonic() < deadline:
        rows = await _transfer_rows(page, panel, EXPORT_PREFIX, upload=False)
        matches = []
        for row in rows:
            name, origin, operated_at = _transfer_key(row, "任务名称")
            if name.startswith(EXPORT_PREFIX) and origin == EXPORT_PAGE and operated_at and (name, origin, operated_at) not in before:
                matches.append(row)
        if len(matches) > 1:
            raise PortalError("发现多个新任务，无法确认本次结果，请在数据传输中心按操作时间核对。")
        if matches and matches[0].get("状态") in {"处理完成", "处理失败", "导出失败"}:
            return matches[0]
        await asyncio.sleep(3)
    raise PortalError("本次导出仍未取得结果，请在数据传输中心的下载中心查看任务。")


async def _set_import_file(input_field: Locator, source: BinaryIO, filename: str) -> None:
    # 分块传入内容，让浏览器组装文件而无需访问来源文件系统。
    chunks = await input_field.page.evaluate_handle("[]")
    try:
        while chunk := await asyncio.to_thread(source.read, FILE_CHUNK_BYTES):
            await chunks.evaluate(
                """(parts, encoded) => {
                    const bytes = Uint8Array.from(atob(encoded), character => character.charCodeAt(0));
                    parts.push(bytes);
                }""",
                b64encode(chunk).decode("ascii"),
            )
        await input_field.evaluate(
            """(input, {parts, name, mimeType}) => {
                const selection = new DataTransfer();
                selection.items.add(new File(parts, name, {type: mimeType}));
                input.files = selection.files;
                input.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
                input.dispatchEvent(new Event('change', {bubbles: true}));
            }""",
            {"parts": chunks, "name": filename, "mimeType": guess_type(filename)[0] or "application/octet-stream"},
        )
    finally:
        with suppress(BrowserError):
            await chunks.dispose()


async def _select_import_file(page: Page, dialog: Locator, label: str, path: Path) -> None:
    try:
        field = dialog.locator(".el-form-item").filter(has=page.get_by_text(label, exact=True))
        input_field = field.locator('input[type="file"]')
        await input_field.wait_for(state="attached")
        try:
            async with asyncio.timeout(max(settings.browser_timeout_ms / 1000, FILE_SELECTION_TIMEOUT_SECONDS)):
                with path.open("rb") as source:
                    await _set_import_file(input_field, source, path.name)
        except (BrowserTimeout, TimeoutError) as exc:
            raise PortalError(f"向 Chrome 传入「{label}」超时，门户尚未确认选中文件。") from exc
        filename = field.get_by_text(path.name, exact=True)
        await filename.wait_for()
        uploading = field.locator(".el-upload-list__item.is-uploading:visible").first
        await uploading.wait_for(state="hidden")
        await wait_between_actions(*IMPORT_PAUSE)
        await uploading.wait_for(state="hidden")
        if await field.locator(".el-upload-list__item.is-fail:visible").count():
            raise PortalError(f"门户处理「{label}」失败，请查看导入弹窗中的提示。")
        await filename.wait_for()
    except BrowserTimeout as exc:
        raise PortalError(f"门户「{label}」未就绪，请查看导入弹窗中的文件状态。") from exc


async def import_reports(excel: Path, proof: Path | None) -> dict:
    page = await session.require_login()
    try:
        panel = await session.report(page)
        await panel.locator(".el-table:visible .el-table__body-wrapper").first.wait_for()
        loading = panel.locator(".el-loading-mask:visible").first
        await loading.wait_for(state="hidden")
        await wait_between_actions(*IMPORT_PAUSE)
        await loading.wait_for(state="hidden")
    except BrowserTimeout as exc:
        raise PortalError("关键信息报备列表尚未加载完成，请稍后再试。") from exc

    dialog = page.get_by_role("dialog", name="批量导入", exact=True)
    try:
        await _button(panel, "批量导入").click()
        await dialog.wait_for()
    except BrowserTimeout as exc:
        raise PortalError("门户批量导入弹窗未打开，请确认列表页面已就绪。") from exc
    await wait_between_actions(*IMPORT_PAUSE)

    await _select_import_file(page, dialog, "上传文件", excel)
    if proof is not None:
        await _select_import_file(page, dialog, "证明材料", proof)

    submitted = datetime.now(CHINA_TIME).replace(microsecond=0)
    result = {"filename": excel.name, "status": "已提交", "time": submitted.isoformat(sep=" ")}
    timeout_ms = SUBMISSION_TIMEOUT_SECONDS * 1000
    try:
        async with asyncio.timeout(SUBMISSION_TIMEOUT_SECONDS):
            async with page.expect_response(
                lambda response: _portal_response(page, response), timeout=timeout_ms,
            ) as submission:
                await _button(dialog, "提交").click()
            await _wait_response(await submission.value)
            await dialog.wait_for(state="hidden", timeout=timeout_ms)
    except (BrowserTimeout, TimeoutError):
        result["status"] = "待确认"
    return result


async def upload_tasks(page: Page, filename: str) -> tuple[Locator, list[dict[str, str]]]:
    transfer = await session.transfer(page, "上传中心")
    rows = await _transfer_rows(page, transfer, Path(filename).stem, upload=True)
    return transfer, [r for r in rows if r.get("文件名") == filename and r.get("页面") == UPLOAD_PAGE]


async def _download(row: Locator, label: str, save_dir: Path) -> Path:
    page = row.page
    async with page.expect_download() as response:
        await row.get_by_text(label, exact=True).click()
    download = await response.value
    try:
        filename = Path(download.suggested_filename).name
        if Path(filename).suffix.lower() not in {".xlsx", ".xls"}:
            raise PortalError(f"门户「{label}」返回的文件无法作为 Excel 读取。")
        destination = save_dir / filename
        await download.save_as(destination)
        return destination
    finally:
        await download.delete()


def _task_row(panel: Locator, task_name: str, operated_at: str) -> Locator:
    return panel.locator(".el-table__body-wrapper tr").filter(
        has=panel.page.get_by_text(task_name, exact=True)
    ).filter(has=panel.page.get_by_text(operated_at, exact=True))


async def download_failures(panel: Locator, task: dict[str, str], save_dir: Path) -> Path | None:
    row = _task_row(panel, task["文件名"], task["操作时间"])
    if not await row.get_by_text("失败明细", exact=True).is_visible():
        return None
    return await _download(row, "失败明细", save_dir)


async def _port_audit_pages(page: Page, panel: Locator, port: str) -> AsyncIterator[list[dict[str, str]]]:
    field = _report_filters(panel).get_by_placeholder(PORT_PLACEHOLDER, exact=True)
    try:
        await field.wait_for()
        await field.fill(port)
        control = _button(panel, "查询")
        for page_no in count(1):
            async with page.expect_response(
                lambda response: _report_list_response(page, response, port, page_no)
            ) as result:
                await control.click()
            await _wait_response(await result.value)
            await panel.locator(".el-loading-mask:visible").first.wait_for(state="hidden")
            yield await _rows(panel)
            control = panel.locator(".el-pagination:visible .btn-next").first
            if not await control.is_visible() or await control.is_disabled():
                return
    except BrowserTimeout as exc:
        raise PortalError("门户子端口查询超时，请检查查询表单和结果加载情况。") from exc


async def search_audits(page: Page, ports: set[str], *, latest_only: bool = False) -> list[dict[str, str]]:
    panel = await session.report(page)
    records = []
    for port in sorted(ports):
        latest: dict[str, str] | None = None
        visible_index = None
        async for rows in _port_audit_pages(page, panel, port):
            visible_index = None
            for index, row in enumerate(rows):
                if row.get(PORT) != port:
                    continue
                if not latest_only:
                    records.append(row)
                elif latest is None or audit_sort_time(row) > audit_sort_time(latest):
                    latest, visible_index = row, index
        if latest is not None:
            if visible_index is not None and latest.get(AUDIT) == REJECTED:
                latest[REJECTION_COLUMN] = await _read_rejection_or_fallback(page, panel, visible_index)
            records.append(latest)
    return records


_REJECTION_DETAILS = r"""dialog => {
    const text = node => node?.innerText.trim() || '';
    const section = name => [...dialog.querySelectorAll('.reject_title, .reject_sty')]
        .find(title => text(title) === name)?.parentElement.nextElementSibling;
    const redText = node => {
        if (!node) return '';
        const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
        const red = [];
        while (walker.nextNode()) {
            const {parentElement, textContent} = walker.currentNode;
            if (!textContent.trim() || !parentElement.getClientRects().length) continue;
            const style = getComputedStyle(parentElement);
            if (style.visibility !== 'visible') continue;
            const [r, g, b] = style.color.match(/[\d.]+/g).map(Number);
            if (r >= 140 && r > 1.4 * g && r > 1.4 * b) red.push(textContent.trim());
        }
        return red.join('，');
    };
    const table = name => {
        const root = section(name);
        const fields = [...(root?.querySelectorAll('.el-table__header-wrapper th:not(.gutter)') || [])]
            .map(text);
        return [...(root?.querySelectorAll('.el-table__body-wrapper tr.el-table__row') || [])]
            .map(row => Object.fromEntries(fields.map((field, i) => [field, row.cells[i]])));
    };
    const verification = [...(section('核验结果')?.querySelectorAll('.el-descriptions-item__container') || [])]
        .map(item => {
            const label = item.querySelector('.el-descriptions-item__label');
            const value = item.querySelector('.el-descriptions-item__content');
            return {label: text(label).replace(/[:：]$/, ''), value: text(value),
                red: redText(value) || (redText(label) ? text(value) : '')};
        });
    const phones = table('号码信息').map(row => Object.fromEntries(
        Object.entries(row).map(([label, cell]) => [label, {value: text(cell), red: redText(cell)}])));
    const logs = table('操作日志').map(row => Object.fromEntries(
        Object.entries(row).map(([label, cell]) => [label, text(cell)])));
    return {verification, phones, logs};
}"""


def _format_rejection(details: dict) -> str:
    verification = details["verification"]
    reasons = [f"{item['label']}：{item['red']}" for item in verification if item["label"] and item["red"]]
    for row in details["phones"]:
        number = row.get("报备电话号码", {})
        if not number.get("value"):
            continue
        flags = []
        for label, item in row.items():
            if not label.startswith("是否") or not item["red"]:
                continue
            flag = re.sub(r"^是否为?", "", label)
            if item["red"] not in {"是", "√", "✓", "true", "True"}:
                flag += f"（{item['red']}）"
            flags.append(f" --是{flag}")
        if flags or number.get("red"):
            reasons.append(f"报备电话号码：{number['value']}" + "".join(flags))

    if not reasons:
        values = {item["label"]: item["value"] for item in verification if item["value"]}
        for field in ("链接可访问性校验", "页面合规性校验"):
            if field in values:
                reasons.append(f"{field}：{values[field]}")
    if not reasons:
        reasons.append(REJECTION_FALLBACK)

    logs = details["logs"]
    if logs:
        latest = max(logs, key=lambda log: _audit_stamp(log.get("操作时间", "")))
        fields = ("操作类型", "操作结果", "备注", "操作时间")
        reasons.append("操作日志：" + " ｜ ".join(f"{field}：{latest.get(field) or '—'}" for field in fields))
    return "\n".join(reasons)


async def _read_rejection(page: Page, panel: Locator, index: int) -> str:
    table = panel.locator(".el-table:visible").first
    rows = table.locator(".el-table__fixed-right .el-table__fixed-body-wrapper tbody tr.el-table__row")
    if not await rows.count():
        rows = table.locator(".el-table__body-wrapper tbody tr.el-table__row")
    view = rows.nth(index).get_by_text("查看", exact=True)
    dialog = page.get_by_role("dialog", name="查看", exact=True)
    close = dialog.locator(":scope > .el-dialog__header .el-dialog__headerbtn")

    def detail_response(response: Response, name: str) -> bool:
        return _portal_response(page, response) and urlsplit(response.url).path.endswith("/" + name)

    try:
        async with (
            page.expect_response(lambda r: detail_response(r, "getSubportNumberReportById")) as detail,
            page.expect_response(lambda r: detail_response(r, "getSubPortNumberReportLogById")) as log,
        ):
            await view.click()
        await _wait_response(await detail.value)
        await _wait_response(await log.value)
        await dialog.get_by_text("操作日志", exact=True).wait_for()
        await dialog.locator(".el-loading-mask:visible").first.wait_for(state="hidden")
        return _format_rejection(await dialog.evaluate(_REJECTION_DETAILS))
    finally:
        if await dialog.is_visible():
            await close.click()
            await dialog.wait_for(state="hidden")


def _audit_stamp(value: str) -> str:
    return " ".join(value.strip().replace("/", "-").replace("T", " ").split()).removesuffix(".000")


def _parse_audit_time(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(_audit_stamp(value))
    except ValueError:
        return None
    return stamp.astimezone(CHINA_TIME) if stamp.tzinfo is not None else stamp.replace(tzinfo=CHINA_TIME)


def audit_sort_time(row: dict[str, str]) -> datetime:
    return _parse_audit_time(row.get("报备时间", "")) or datetime.min.replace(tzinfo=CHINA_TIME)


async def _read_rejection_or_fallback(page: Page, panel: Locator, index: int) -> str:
    try:
        return await _read_rejection(page, panel, index)
    except (BrowserError, PortalError) as exc:
        mark_operation_partial()
        log_event("读取驳回详情", outcome="failed", error=exc)
        return REJECTION_FALLBACK


def _same_rejection(target: dict[str, str], actual: dict[str, str]) -> bool:
    if actual.get(AUDIT) != REJECTED or actual.get(PORT) != target.get(PORT):
        return False
    for field in ("签名", "归属省", "归属市", "消息类型", "局数据范围"):
        if target.get(field) and actual.get(field) and target[field] != actual[field]:
            return False
    filed = _audit_stamp(target.get("报备时间", ""))
    actual_time = _audit_stamp(actual.get("报备时间", ""))
    if not filed or filed == actual_time:
        return True
    filed_at = _parse_audit_time(filed)
    listed_at = _parse_audit_time(actual_time)
    if filed_at is None or listed_at is None:
        return False
    if len(filed) == 10:
        return filed_at.date() == listed_at.date()
    # 门户列表只显示到秒，Excel 导出可能保留毫秒。
    return filed_at.replace(microsecond=0) == listed_at.replace(microsecond=0)


async def add_rejection_reasons(page: Page, records: list[dict[str, str]]) -> None:
    by_port: dict[str, list[dict[str, str]]] = {}
    for record in records:
        if record.get(AUDIT) == REJECTED and REJECTION_COLUMN not in record:
            record[REJECTION_COLUMN] = REJECTION_FALLBACK
            if port := record.get(PORT):
                by_port.setdefault(port, []).append(record)
    if not by_port:
        return
    try:
        panel = await session.report(page)
    except (BrowserError, PortalError) as exc:
        mark_operation_partial()
        log_event("定位报备页面以补查驳回原因", outcome="failed", error=exc, ports=len(by_port))
        return
    for port, targets in by_port.items():
        reasons: list[set[str]] = [set() for _ in targets]
        try:
            async for rows in _port_audit_pages(page, panel, port):
                for index, row in enumerate(rows):
                    matches = [i for i, target in enumerate(targets) if _same_rejection(target, row)]
                    if not matches:
                        continue
                    reason = await _read_rejection_or_fallback(page, panel, index)
                    for i in matches:
                        reasons[i].add(reason)
        except (BrowserError, PortalError) as exc:
            mark_operation_partial()
            log_event("按子端口匹配驳回记录", outcome="failed", error=exc)
            continue
        for target, choices in zip(targets, reasons, strict=True):
            if len(choices) == 1:
                target[REJECTION_COLUMN] = choices.pop()
    log_event("汇总驳回原因", matched=sum(row[REJECTION_COLUMN] != REJECTION_FALLBACK
                                      for rows in by_port.values() for row in rows))


async def export_audits(
    page: Page, start: date | datetime, end: date | datetime, save_dir: Path, *, effective_only: bool = False,
) -> Path | None:
    transfer = await session.transfer(page, "下载中心")
    before = {
        _transfer_key(row, "任务名称")
        for row in await _transfer_rows(page, transfer, EXPORT_PREFIX, upload=False)
    }
    report = await session.report(page)
    if effective_only:
        await _select_audit_status(page, report, "已生效")
    await _select_dates(page, report, start, end)
    await _search(page, report)
    rows = await _rows(report)
    if not rows:
        return None
    if effective_only and any(row.get("审核状态") != "已生效" for row in rows):
        raise PortalError("门户列表含有其他审核状态，未能确认查询条件已生效。")
    async with page.expect_response(lambda response: _portal_response(page, response)) as export:
        await _button(report, "导出").click()
        confirmation = page.locator(".el-message-box:visible")
        try:
            await confirmation.wait_for(timeout=1000)
        except BrowserTimeout:
            pass
        else:
            await _button(confirmation, "确定").or_(_button(confirmation, "确认")).click()
    await _wait_response(await export.value)
    transfer = await session.transfer(page, "下载中心")
    task = await _wait_transfer(page, transfer, before)
    if task.get("状态") != "处理完成":
        raise PortalError("自服务平台的本次导出任务处理失败。")
    return await _download(_task_row(transfer, task["任务名称"], task["操作时间"]), "下载", save_dir)


session = PortalSession()
