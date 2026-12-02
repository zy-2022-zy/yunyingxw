"""在已登录的北京移动业务页面查询端口录入和管理表。"""

import asyncio
from dataclasses import dataclass
from time import monotonic
from urllib.parse import unquote_plus, urlsplit

from playwright.async_api import Error as PlaywrightError, Locator, Page, Response, TimeoutError as PlaywrightTimeout


BUSINESS_SYSTEM_URL = "http://dde.crm.bmcc.com.cn:30125/dde/portal/gmrn"
TABLE_SELECTOR = "div.to-table > div.body > table:visible"


@dataclass(frozen=True)
class PortQueryPage:
    fragment: str
    section: str
    identifying_column: str


ENTRY_PAGE = PortQueryPage("/portInfoEntry", ".to-boxContent", "导入校验状态")
MANAGEMENT_PAGE = PortQueryPage("/portInfoAdd", ".to-scrollContent", "上报网关状态")
ENTRY_FAILED = {"校验未通过", "校验失败", "导入失败"}
ENTRY_PASSED = {"校验通过", "导入成功"}


class PortManagementError(RuntimeError):
    """北京移动端口页面无法完成本次查询。"""


def is_business_page(page: Page) -> bool:
    current = urlsplit(page.url)
    return current._replace(query="", fragment="").geturl() == BUSINESS_SYSTEM_URL


def is_management_page(page: Page) -> bool:
    return is_business_page(page) and urlsplit(page.url).fragment == MANAGEMENT_PAGE.fragment


async def _read_table(table: Locator) -> dict:
    return await table.evaluate(
        """table => {
            const text = cell => (cell.innerText || cell.textContent || '').trim();
            const headerRow = Array.from(table.tHead?.rows || []).at(-1);
            const headers = Array.from(headerRow?.cells || [], text);
            const pager = table.closest('.to-table').parentElement.querySelector('.to-page');
            const total = pager?.innerText.match(/共\\s*([\\d,]+)\\s*条/);
            const bodyRows = Array.from(table.tBodies).flatMap(body => Array.from(body.rows));
            const rows = bodyRows.filter(row => row.cells.length === headers.length)
                .map(row => Array.from(row.cells, text));
            const empty = bodyRows.some(row => row.cells.length === 1 && /^(暂无数据|暂无记录|无数据)$/.test(text(row)));
            const count = total ? Number(total[1].replace(/,/g, '')) : (empty ? 0 : null);
            return {headers, rows, total: count};
        }""",
        timeout=2000,
    )


async def _wait_for_rows(table: Locator, main_port: str, *, previous_rows: list | None = None) -> dict:
    deadline = monotonic() + 12
    last = None
    stable_since = 0.0
    while monotonic() < deadline:
        try:
            snapshot = await _read_table(table)
        except PlaywrightTimeout:
            last = None
            await asyncio.sleep(0.12)
            continue
        headers, rows, total = (snapshot[key] for key in ("headers", "rows", "total"))
        if "主端口号" in headers and "子端口号" in headers and total is not None:
            main_index = headers.index("主端口号")
            child_index = headers.index("子端口号")
            matches_query = all(row[main_index] == main_port and row[child_index] for row in rows)
            has_expected_rows = total == 0 if not rows else total >= len(rows)
            if matches_query and has_expected_rows and rows != previous_rows:
                if snapshot != last:
                    stable_since = monotonic()
                elif monotonic() - stable_since >= 0.35:
                    return snapshot
            else:
                stable_since = monotonic()
        last = snapshot
        await asyncio.sleep(0.12)
    raise PortManagementError("未能确认查询结果已刷新。请检查主端口号和页面状态后重试。")


async def _clear_entry_status_filter(page: Page, form: Locator) -> None:
    widget = form.locator("li").filter(has=page.get_by_text("校验状态", exact=True)).locator(".to-select:visible")
    await widget.wait_for(state="visible", timeout=5000)
    blank = widget.get_by_text("请选择", exact=True).and_(page.locator(":visible"))
    if not await blank.count():
        await widget.click(timeout=5000)
        option = page.get_by_text("请选择", exact=True).and_(page.locator("body :not(.to-form *):visible"))
        try:
            await option.click(timeout=5000)
            await blank.wait_for(state="visible", timeout=5000)
        except PlaywrightError as exc:
            raise PortManagementError("未能清空录入页的校验状态筛选，无法确认已查齐成功和失败记录。") from exc


async def _query_port_table(page: Page, main_port: str, target_page: PortQueryPage) -> dict:
    if not is_business_page(page):
        raise PortManagementError("请先在专用 Chrome 中登录并进入行业短信实名制系统。")

    current = urlsplit(page.url)
    if current.fragment != target_page.fragment:
        await page.goto(current._replace(fragment=target_page.fragment).geturl(), wait_until="domcontentloaded")

    table = page.locator(TABLE_SELECTOR).filter(
        has=page.get_by_role("columnheader", name=target_page.identifying_column, exact=True)
    )
    await table.wait_for(state="visible", timeout=10000)
    container = page.locator(target_page.section + ":visible").filter(has=table)
    form = container.locator(".to-form.to-form-col-3:visible")
    main_input = form.locator("li").filter(
        has=page.get_by_text("主端口号", exact=True)
    ).locator("input")
    await form.get_by_role("button", name="重置", exact=True).click(timeout=5000)
    if target_page == ENTRY_PAGE:
        await _clear_entry_status_filter(page, form)
    await main_input.fill(main_port, timeout=5000)
    if await main_input.input_value(timeout=2000) != main_port:
        raise PortManagementError("页面未接受该主端口号，请检查输入格式。")

    def matches_search(response: Response) -> bool:
        request = response.request
        target = urlsplit(response.url)
        if request.resource_type not in {"xhr", "fetch"} or target.netloc != current.netloc:
            return False
        return main_port in unquote_plus(target.query) or main_port in unquote_plus(request.post_data or "")

    try:
        async with page.expect_response(matches_search, timeout=15000) as pending:
            await form.get_by_role("button", name="查询", exact=True).click(timeout=5000)
        response = await pending.value
    except PlaywrightTimeout as exc:
        raise PortManagementError("未收到与主端口号匹配的查询响应。请检查 VPN 或页面提示。") from exc
    if not response.ok:
        raise PortManagementError(f"北京移动返回 HTTP {response.status}，查询未完成。")
    if await response.finished():
        raise PortManagementError("北京移动查询响应未完整返回，请重试。")

    snapshot = await _wait_for_rows(table, main_port)
    headers = snapshot["headers"]
    total = snapshot["total"]
    rows = list(snapshot["rows"])
    seen_pages = {tuple(map(tuple, snapshot["rows"]))}
    while len(rows) < total:
        await container.get_by_role("button", name="下一页", exact=True).click(timeout=5000)
        snapshot = await _wait_for_rows(table, main_port, previous_rows=snapshot["rows"])
        if snapshot["total"] != total or snapshot["headers"] != headers:
            raise PortManagementError("翻页时结果总数或表头发生变化，请重新查询。")
        signature = tuple(map(tuple, snapshot["rows"]))
        if signature in seen_pages:
            raise PortManagementError("翻页时重复读取到同一页，请重新查询。")
        seen_pages.add(signature)
        rows.extend(snapshot["rows"])

    if len(rows) != total:
        raise PortManagementError("已读取记录数与页面总数不一致，请重新查询。")
    fields = [(index, header) for index, header in enumerate(headers) if header and header != "操作"]
    return {
        "main_port": main_port,
        "total": total,
        "columns": [header for _, header in fields],
        "rows": [{header: row[index] for index, header in fields} for row in rows],
    }


async def query_port_management(page: Page, main_port: str) -> dict:
    """通过主端口号单独查询端口信息管理，读取所有分页。"""
    return await _query_port_table(page, main_port, MANAGEMENT_PAGE)


def _summarize_children(entry_rows: list[dict[str, str]], management_rows: list[dict[str, str]]) -> list[dict]:
    children: dict[str, dict] = {}
    for row in entry_rows:
        child = children.setdefault(row["子端口号"], {"entry_statuses": [], "failure_reasons": [], "management_found": False})
        status = row.get("导入校验状态", "")
        child["entry_statuses"].append(status)
        if status in ENTRY_FAILED:
            reason = row.get("校验失败原因", "")
            if reason and reason not in {"-", "—", "--"}:
                child["failure_reasons"].append(reason)

    for row in management_rows:
        child = children.setdefault(row["子端口号"], {"entry_statuses": [], "failure_reasons": [], "management_found": False})
        child["management_found"] = True

    result = []
    for child_port, child in children.items():
        statuses = list(dict.fromkeys(child["entry_statuses"]))
        if any(status in ENTRY_FAILED for status in statuses):
            entry_status = "failed"
        elif statuses and all(status in ENTRY_PASSED for status in statuses):
            entry_status = "passed"
        else:
            entry_status = "unknown"
        result.append({
            "child_port": child_port,
            "entry_status": entry_status,
            "entry_statuses": statuses,
            "failure_reasons": list(dict.fromkeys(child["failure_reasons"])),
            "management_found": child["management_found"],
        })
    return result


async def query_port_workflow(page: Page, main_port: str) -> dict:
    """先查询端口信息录入，再查询端口信息管理。"""
    try:
        entry = await _query_port_table(page, main_port, ENTRY_PAGE)
    except PortManagementError as exc:
        raise PortManagementError(f"端口信息录入查询失败：{exc}") from exc
    except PlaywrightError as exc:
        raise PortManagementError("端口信息录入页面未就绪。请确认保持登录且 VPN 可用，再重试。") from exc

    management = None
    management_error = None
    try:
        management = await query_port_management(page, main_port)
    except PortManagementError as exc:
        management_error = str(exc)
    except PlaywrightError:
        management_error = "端口信息管理页面未就绪。请确认保持登录且 VPN 可用，再重试。"

    return {
        "main_port": main_port,
        "entry": entry,
        "management": management,
        "management_error": management_error,
        "children": _summarize_children(entry["rows"], management["rows"] if management else []),
    }
