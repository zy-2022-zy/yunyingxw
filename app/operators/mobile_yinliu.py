"""移动集团短彩自服务平台的浏览器操作。"""

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Literal

from playwright.async_api import BrowserContext, Locator, Page, Response, TimeoutError as BrowserTimeout

from app.config import settings
from app.core.browser import browser_manager

Network = Literal["public", "vpn"]
ORIGINS = {"public": "http://36.212.255.248:8112", "vpn": "http://10.30.251.9:8112"}
ENTRANCES = {"public": "/", "vpn": "/vitalInfo/phone"}
REPORT = "/vitalInfo/portReporting"
TRANSFER = "/downLoadManage"
CHINA_TIME = timezone(timedelta(hours=8))
UPLOAD_PAGE = "子端口号关键信息报备"
EXPORT_PAGE = "子端口号关键信息报备-导出"
EXPORT_PREFIX = "关键信息报备表"
UPLOAD_COMPLETE = {"处理完成", "部分成功", "处理失败"}
TASK_WAIT_SECONDS = 105


class PortalError(Exception):
    pass


class PortalSession:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.network: Network = "public"

    def _url(self, path: str) -> str:
        return ORIGINS[self.network] + path

    async def open(self, network: Network) -> dict:
        if self.context is None:
            profile = settings.mobile_yinliu_browser_user_data_dir.expanduser().resolve()
            other_profiles = (settings.browser_user_data_dir, settings.beijing_mobile_browser_user_data_dir)
            if any(profile == Path(path).expanduser().resolve() for path in other_profiles):
                raise PortalError("移动集团引流需要使用独立的 Chrome 配置目录。")
            self.context = await browser_manager.launch_persistent_context(profile)
            self.context.on("close", self._closed)
        if self.page is None or self.page.is_closed():
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            self.page.set_default_timeout(settings.browser_timeout_ms)
        if self.network != network or not self.page.url.startswith(ORIGINS[network] + "/"):
            self.network = network
            await self.page.goto(self._url(ENTRANCES[network]), wait_until="domcontentloaded")
            await _require_navigation(self.page)
        await self.page.bring_to_front()
        return await self.status()

    def _closed(self, context: BrowserContext) -> None:
        if self.context is context:
            self.context = None
            self.page = None

    async def close(self) -> None:
        if self.context:
            await self.context.close()

    async def status(self) -> dict:
        page = self.page
        if page is None or page.is_closed():
            return {"open": False, "authenticated": False, "account": "", "network": self.network}
        authenticated = (
            page.url.startswith(ORIGINS[self.network] + "/")
            and await page.locator(f'a[href="{TRANSFER}"]').count() > 0
            and not await page.get_by_placeholder("短信验证码").first.is_visible()
        )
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
        await page.goto(self._url(REPORT), wait_until="domcontentloaded")
        await _require_navigation(page)
        body = page.locator("body")
        await _button(body, "批量导入").wait_for()
        return body

    async def transfer(self, page: Page, tab: str) -> Locator:
        await page.goto(self._url(TRANSFER), wait_until="domcontentloaded")
        await _require_navigation(page)
        await page.get_by_role("tab", name=tab, exact=True).click()
        body = page.locator("body")
        placeholder = "请输入文件名" if tab == "上传中心" else "请输入任务名称"
        await body.get_by_placeholder(placeholder, exact=True).wait_for()
        return body


async def _account(page: Page) -> str:
    triggers = page.locator(".el-dropdown [role=button][aria-haspopup]:visible")
    text = await triggers.all_inner_texts()
    return next((name.strip() for name in text if name.strip()), "")


async def _require_navigation(page: Page) -> None:
    navigation = page.locator(f'a[href="{TRANSFER}"]')
    login = page.get_by_placeholder("短信验证码").first
    await navigation.or_(login).first.wait_for()
    if await login.is_visible():
        raise PortalError("自服务平台会话已失效，请重新登录。")


def _button(scope: Locator, label: str) -> Locator:
    # 门户部分按钮把图标字体字符一起暴露给无障碍名称。
    return scope.get_by_role("button", name=re.compile(rf"^[\ue000-\uf8ff\s]*{re.escape(label)}$"))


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


async def _wait_response(response: Response) -> None:
    if not response.ok:
        raise PortalError(f"门户请求失败（HTTP {response.status}）。")
    await response.finished()


async def _rows(panel: Locator) -> list[dict[str, str]]:
    return await panel.evaluate("""panel => {
        const table = [...panel.querySelectorAll('.el-table')].find(table => table.getClientRects().length);
        const root = table || panel;
        const header = root.querySelector('.el-table__header-wrapper thead, table thead');
        const headers = [...(header?.querySelectorAll('tr:last-child th') || [])]
            .map(cell => cell.innerText.trim());
        const body = root.querySelector('.el-table__body-wrapper tbody, table tbody');
        return [...(body?.rows || [])].filter(row => row.cells.length === headers.length)
            .map(row => Object.fromEntries(headers.map((name, i) => [name, row.cells[i].innerText.trim()])));
    }""")


async def _select_audit_status(page: Page, panel: Locator, status: str) -> None:
    field = panel.locator("#pane-first").get_by_placeholder("请选择审核状态", exact=True)
    await field.click()
    await page.locator(".el-select-dropdown:visible").get_by_text(status, exact=True).click()
    if await field.input_value() != status:
        raise PortalError(f"未能应用审核状态「{status}」。")


async def _pick_day(calendar: Locator, target: date) -> None:
    left = calendar.locator(".el-date-range-picker__content.is-left")
    header = left.locator(".el-date-range-picker__header")
    current = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", await header.inner_text())
    if current is None:
        raise PortalError("无法识别门户日期面板的当前月份。")
    offset = (target.year - int(current[1])) * 12 + target.month - int(current[2])
    if abs(offset) > 240:
        raise PortalError("报备日期超出日历可选择的范围。")
    for distance in (12, 1):
        direction = "left" if offset < 0 else "right"
        icon = f".el-icon-{'d-arrow' if distance == 12 else 'arrow'}-{direction}:visible"
        for _ in range(abs(offset) // distance):
            await calendar.locator(icon).click()
        offset = (-1 if offset < 0 else 1) * (abs(offset) % distance)
    await left.locator("td.available:not(.prev-month):not(.next-month)").get_by_text(
        str(target.day), exact=True
    ).click()


async def _select_dates(page: Page, panel: Locator, start: date, end: date) -> None:
    filters = panel.locator("#pane-first")
    start_input = filters.get_by_placeholder("开始日期", exact=True)
    end_input = filters.get_by_placeholder("结束日期", exact=True)
    await start_input.click()
    calendar = page.locator(".el-date-range-picker:visible")
    await calendar.wait_for()
    await _pick_day(calendar, start)
    await _pick_day(calendar, end)
    for label, value in (("开始时间", "00:00:00"), ("结束时间", "23:59:59")):
        field = calendar.get_by_placeholder(label, exact=True)
        if await field.is_visible():
            await field.fill(value)
            await field.press("Tab")
    confirm = _button(calendar, "确定")
    if await confirm.is_visible():
        await confirm.click()
    for field, target, clock in ((start_input, start, "00:00:00"), (end_input, end, "23:59:59")):
        selected = await field.input_value()
        valid = {target.isoformat(), f"{target.isoformat()} {clock}"}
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
    page: Page, panel: Locator, filename: str, before: set[tuple[str, str, str]],
    *, upload: bool,
) -> dict[str, str]:
    field, source = ("文件名", UPLOAD_PAGE) if upload else ("任务名称", EXPORT_PAGE)
    final_states = UPLOAD_COMPLETE if upload else {"处理完成", "处理失败", "导出失败"}
    deadline = monotonic() + TASK_WAIT_SECONDS
    while monotonic() < deadline:
        rows = await _transfer_rows(page, panel, filename, upload=upload)
        matches = []
        for row in rows:
            name, origin, operated_at = _transfer_key(row, field)
            name_matches = name == filename if upload else name.startswith(filename)
            if name_matches and origin == source and operated_at and (name, origin, operated_at) not in before:
                matches.append(row)
        if len(matches) > 1:
            raise PortalError("发现多个新任务，无法确认本次结果，请在数据传输中心按操作时间核对。")
        if matches and matches[0].get("状态") in final_states:
            return matches[0]
        await asyncio.sleep(3)
    center = "上传中心" if upload else "下载中心"
    raise PortalError(f"尚未确认本次任务的处理结果，请在数据传输中心的{center}查看任务。")


async def _pending_check(page: Page, ports: set[str], submitted: datetime) -> int:
    panel = await session.report(page)
    await _select_audit_status(page, panel, "待审核")
    # 报备列表与上传任务独立，按本次表格的子端口和提交后的时间核对可见记录。
    await _select_dates(page, panel, submitted.date(), datetime.now(CHINA_TIME).date())
    await _search(page, panel)
    found = 0
    for row in await _rows(panel):
        if row.get("子端口号") not in ports or row.get("审核状态") != "待审核":
            continue
        try:
            filed = datetime.fromisoformat(row.get("报备时间", "")).replace(tzinfo=CHINA_TIME)
        except ValueError:
            continue
        if filed >= submitted:
            found += 1
    return found


async def import_reports(excel: Path, proof: Path, ports: set[str]) -> dict:
    page = await session.require_login()
    transfer = await session.transfer(page, "上传中心")
    before = {
        _transfer_key(row, "文件名")
        for row in await _transfer_rows(page, transfer, excel.name, upload=True)
    }
    report = await session.report(page)
    await _button(report, "批量导入").click()
    dialog = page.get_by_role("dialog", name="批量导入", exact=True)
    for label, path in (("上传文件", excel), ("证明材料", proof)):
        field = dialog.locator(".el-form-item").filter(has=page.get_by_text(label, exact=True))
        button = _button(field, "选取文件")
        async with page.expect_file_chooser() as selection:
            await button.click()
        await (await selection.value).set_files(path)
        await dialog.get_by_text(path.name, exact=True).wait_for()
    await page.wait_for_load_state("networkidle")
    submitted = datetime.now(CHINA_TIME).replace(microsecond=0)
    try:
        async with page.expect_response(lambda response: _portal_response(page, response)) as submission:
            await _button(dialog, "提交").click()
        await _wait_response(await submission.value)
        await dialog.wait_for(state="hidden")
        transfer = await session.transfer(page, "上传中心")
        task = await _wait_transfer(page, transfer, excel.name, before, upload=True)
    except BrowserTimeout as exc:
        raise PortalError("未能确认提交结果。请先在上传中心核对本次文件，避免重复提交。") from exc
    success_value = task.get("上传成功量", "").replace(",", "")
    verified = None
    if success_value.isdecimal() and int(success_value) > 0:
        try:
            verified = await _pending_check(page, ports, submitted)
        except (BrowserTimeout, PortalError):
            # 已拿到上传任务结果，审核列表核对失败时仍返回该结果。
            pass
    return {
        "filename": excel.name, "status": task["状态"], "time": task["操作时间"],
        "total": task.get("总数据量", "—"), "success": task.get("上传成功量", "—"),
        "failed": task.get("上传失败量", "—"), "pending_visible": verified,
    }


async def export_effective(start: date, end: date, save_dir: Path) -> Path:
    page = await session.require_login()
    transfer = await session.transfer(page, "下载中心")
    before = {
        _transfer_key(row, "任务名称")
        for row in await _transfer_rows(page, transfer, EXPORT_PREFIX, upload=False)
    }
    report = await session.report(page)
    await _select_audit_status(page, report, "已生效")
    await _select_dates(page, report, start, end)
    await _search(page, report)
    rows = await _rows(report)
    if not rows:
        raise PortalError("所选报备时间内没有已生效记录。")
    if any(row.get("审核状态") != "已生效" for row in rows):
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
    task = await _wait_transfer(page, transfer, EXPORT_PREFIX, before, upload=False)
    if task.get("状态") != "处理完成":
        raise PortalError("自服务平台的本次导出任务处理失败。")
    row = transfer.locator(".el-table__body-wrapper tr").filter(
        has=page.get_by_text(task["任务名称"], exact=True)
    ).filter(has=page.get_by_text(task["操作时间"], exact=True))
    async with page.expect_download() as response:
        await _button(row, "下载").click()
    download = await response.value
    filename = Path(download.suggested_filename).name
    if Path(filename).suffix.lower() not in {".xlsx", ".xls"}:
        raise PortalError("自服务平台返回的已生效明细不是 Excel 文件。")
    destination = save_dir / filename
    await download.save_as(destination)
    await download.delete()
    return destination


session = PortalSession()
