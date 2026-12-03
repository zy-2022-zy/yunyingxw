"""在已登录的北京移动业务页面查询端口录入和管理表。"""

import asyncio
from dataclasses import dataclass
from time import monotonic
from urllib.parse import unquote_plus, urlsplit

from playwright.async_api import Error as PlaywrightError, Locator, Page, Response, TimeoutError as PlaywrightTimeout


from app.core.operation_log import log_event, log_step, mark_operation_partial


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
            const text = cell => (cell.innerText ?? cell.textContent ?? '').trim();
            const readCell = cell => {
                const labels = new Set();
                for (const el of [cell, ...cell.querySelectorAll('[title], [aria-label], img[alt]')]) {
                    if (!el.getClientRects().length || getComputedStyle(el).visibility === 'hidden') continue;
                    for (const attr of ['title', 'aria-label', 'alt']) {
                        const label = el.getAttribute(attr)?.trim();
                        if (label) labels.add(label);
                    }
                }
                for (const title of cell.querySelectorAll('svg > title')) {
                    const label = title.textContent?.trim();
                    if (label && title.parentElement.getClientRects().length) labels.add(label);
                }
                const displayed = text(cell);
                const prefix = displayed.match(/^(.*?)\\s*(?:…|\\.{3})$/)?.[1];
                const full = prefix && [...labels].find(label => label.startsWith(prefix) && label.length > prefix.length);
                const value = full || displayed || [...labels][0] || '';
                return {value, hints: [...labels].filter(label => label !== value && label !== displayed)};
            };
            const headerRow = Array.from(table.tHead?.rows || []).at(-1);
            const headers = Array.from(headerRow?.cells || [], text);
            const pager = table.closest('.to-table').parentElement.querySelector('.to-page');
            const total = pager?.innerText.match(/共\\s*([\\d,]+)\\s*条/);
            const bodyRows = Array.from(table.tBodies).flatMap(body => Array.from(body.rows));
            const cells = bodyRows.filter(row => row.cells.length === headers.length)
                .map(row => Array.from(row.cells, readCell));
            const rows = cells.map(row => row.map(cell => cell.value));
            const hints = cells.map(row => row.map(cell => cell.hints));
            const empty = bodyRows.some(row => row.cells.length === 1 && /^(暂无数据|暂无记录|无数据)$/.test(text(row)));
            const count = total ? Number(total[1].replace(/,/g, '')) : (empty ? 0 : null);
            return {headers, rows, hints, total: count};
        }""",
        timeout=2000,
    )


async def _wait_for_rows(
    table: Locator, main_port: str | None, *, child_port: str | None = None, previous_page: dict | None = None
) -> dict:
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
            matches_query = all(
                (main_port is None or row[main_index] == main_port) and row[child_index]
                and (child_port is None or row[child_index] == child_port)
                for row in rows
            )
            has_expected_rows = total == 0 if not rows else total >= len(rows)
            if matches_query and has_expected_rows and snapshot != previous_page:
                if snapshot != last:
                    stable_since = monotonic()
                elif monotonic() - stable_since >= 0.35:
                    return snapshot
            else:
                stable_since = monotonic()
        last = snapshot
        await asyncio.sleep(0.12)
    raise PortManagementError("结果页未返回与输入端口号一致的完整结果，请检查页面筛选和查询结果后重试。")


def _page_signature(snapshot: dict) -> tuple:
    return tuple(
        (tuple(row), tuple(map(tuple, hints)))
        for row, hints in zip(snapshot["rows"], snapshot["hints"], strict=True)
    )


def _column_names(headers: list[str]) -> list[str]:
    original_names = {header for header in headers if header}
    used: set[str] = set()
    columns = []
    for index, header in enumerate(headers, start=1):
        base_name = header or f"未命名列 {index}"
        name = base_name
        suffix = 2
        while name in used or (name in original_names and name != header):
            name = f"{base_name}（{suffix}）"
            suffix += 1
        used.add(name)
        columns.append(name)
    return columns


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


async def _query_port_table(
    page: Page, main_port: str | None, target_page: PortQueryPage, *, child_port: str | None = None,
    reset_filters: bool = True,
) -> dict:
    if not main_port and not child_port:
        raise PortManagementError("请至少指定一个端口号。")
    if not is_business_page(page):
        raise PortManagementError("请先在专用 Chrome 中登录并进入行业短信实名制系统。")

    with log_step("进入查询页面并准备筛选"):
        current = urlsplit(page.url)
        navigated = current.fragment != target_page.fragment
        if navigated:
            await page.goto(current._replace(fragment=target_page.fragment).geturl(), wait_until="domcontentloaded")

        table = page.locator(TABLE_SELECTOR).filter(
            has=page.get_by_role("columnheader", name=target_page.identifying_column, exact=True)
        )
        await table.wait_for(state="visible", timeout=10000)
        container = page.locator(target_page.section + ":visible").filter(has=table)
        form = container.locator(".to-form.to-form-col-3:visible")
        if reset_filters or navigated:
            await form.get_by_role("button", name="重置", exact=True).click(timeout=5000)
        if target_page == ENTRY_PAGE and (reset_filters or navigated):
            await _clear_entry_status_filter(page, form)

    with log_step("填写并核对端口筛选", has_main=bool(main_port), has_child=bool(child_port)):
        filters = {"主端口号": main_port or "", "子端口号": child_port or ""}
        for label, value in filters.items():
            field = form.locator("li").filter(has=page.get_by_text(label, exact=True)).locator("input")
            await field.fill(value, timeout=5000)
            if await field.input_value(timeout=2000) != value:
                raise PortManagementError(f"页面未接受该{label}，请检查输入格式。")

    def matches_search(response: Response) -> bool:
        request = response.request
        target = urlsplit(response.url)
        if request.resource_type not in {"xhr", "fetch"} or target.netloc != current.netloc:
            return False
        terms = unquote_plus(target.query) + "\n" + unquote_plus(request.post_data or "")
        return all(value in terms for value in filters.values() if value)

    with log_step("提交查询并等待运营商响应") as logged:
        try:
            async with page.expect_response(matches_search, timeout=15000) as pending:
                await form.get_by_role("button", name="查询", exact=True).click(timeout=5000)
            response = await pending.value
        except PlaywrightTimeout as exc:
            raise PortManagementError("未收到与输入端口号匹配的查询响应。请检查 VPN 或页面提示。") from exc
        logged["status"] = response.status
        if not response.ok:
            raise PortManagementError(f"北京移动返回 HTTP {response.status}，查询未完成。")
        if await response.finished():
            raise PortManagementError("北京移动查询响应未完整返回，请重试。")

    with log_step("读取查询结果首屏") as logged:
        snapshot = await _wait_for_rows(table, main_port, child_port=child_port)
        logged.update(rows=len(snapshot["rows"]), total=snapshot["total"])
    headers = snapshot["headers"]
    total = snapshot["total"]
    rows = list(snapshot["rows"])
    hints = list(snapshot["hints"])
    seen_pages = {_page_signature(snapshot)}
    while len(rows) < total:
        with log_step("翻页并读取结果", page=len(seen_pages)+1) as logged:
            await container.get_by_role("button", name="下一页", exact=True).click(timeout=5000)
            snapshot = await _wait_for_rows(table, main_port, child_port=child_port, previous_page=snapshot)
            if snapshot["total"] != total or snapshot["headers"] != headers:
                raise PortManagementError("翻页时结果总数或表头发生变化，请重新查询。")
            signature = _page_signature(snapshot)
            if signature in seen_pages:
                raise PortManagementError("翻页时重复读取到同一页，请重新查询。")
            seen_pages.add(signature)
            rows.extend(snapshot["rows"])
            hints.extend(snapshot["hints"])
            logged["rows"] = len(snapshot["rows"])

    if len(rows) != total:
        raise PortManagementError("已读取记录数与页面总数不一致，请重新查询。")
    columns = _column_names(headers)
    return {
        "main_port": main_port,
        "total": total,
        "columns": columns,
        "rows": [dict(zip(columns, row, strict=True)) for row in rows],
        "row_hints": [{key: value for key, value in zip(columns, row, strict=True) if value} for row in hints],
    }


async def query_port_management(page: Page, main_port: str) -> dict:
    """通过主端口号单独查询端口信息管理，读取所有分页。"""
    return await _query_port_table(page, main_port, MANAGEMENT_PAGE)


def _summarize_children(entry_rows: list[dict[str, str]], entry_hints: list[dict[str, list[str]]]) -> list[dict]:
    children: dict[str, dict] = {}
    for row, hints in zip(entry_rows, entry_hints, strict=True):
        child = children.setdefault(row["子端口号"], {"main_ports": [], "entry_statuses": [], "failure_reasons": []})
        if row["主端口号"]:
            child["main_ports"].append(row["主端口号"])
        status = row.get("导入校验状态", "")
        child["entry_statuses"].append(status)
        if status in ENTRY_FAILED:
            reasons = [row.get("校验失败原因", ""), *hints.get("校验失败原因", [])]
            child["failure_reasons"].extend(reason for reason in reasons if reason and reason not in {"-", "—", "--"})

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
            "main_ports": list(dict.fromkeys(child["main_ports"])),
            "entry_status": entry_status,
            "entry_statuses": statuses,
            "failure_reasons": list(dict.fromkeys(child["failure_reasons"])),
            "management_found": False,
            "management_status": "skipped",
        })
    return result


async def query_port_workflow(page: Page, main_port: str | None, *, child_ports: list[str] | None = None) -> dict:
    """以录入页为范围，只到管理页逐一查询本次校验通过的子端口。"""
    requested_children = list(dict.fromkeys(child_ports or []))
    entry_rows: list[dict[str, str]] = []
    entry_hints: list[dict[str, list[str]]] = []
    entry_columns: list[str] = []
    entry_errors: dict[str, str] = {}
    for index, requested_child in enumerate(requested_children or [None], start=1):
        try:
            with log_step("查询端口信息录入", item=index) as logged:
                result = await _query_port_table(
                    page, main_port, ENTRY_PAGE, child_port=requested_child, reset_filters=not entry_columns
                )
                if entry_columns and result["columns"] != entry_columns:
                    raise PortManagementError("录入页表头发生变化，请重新查询。")
                logged["rows"] = result["total"]
        except (PortManagementError, PlaywrightError) as exc:
            message = (f"端口信息录入查询失败：{exc}" if isinstance(exc, PortManagementError)
                       else "端口信息录入页面未就绪。请确认保持登录且 VPN 可用，再重试。")
            if requested_child is None:
                raise PortManagementError(message) from exc
            entry_errors[requested_child] = message
            mark_operation_partial()
        else:
            entry_columns = result["columns"]
            entry_rows.extend(result["rows"])
            entry_hints.extend(result["row_hints"])

    children = _summarize_children(entry_rows, entry_hints)
    if requested_children:
        by_port = {child["child_port"]: child for child in children}
        children = []
        for port in requested_children:
            child = by_port.get(port)
            if child is None:
                child = {
                    "child_port": port,
                    "main_ports": [main_port] if main_port else [],
                    "entry_status": "error" if port in entry_errors else "missing",
                    "entry_statuses": [],
                    "entry_error": entry_errors.get(port),
                    "failure_reasons": [],
                    "management_found": False,
                    "management_status": "skipped",
                }
            children.append(child)

    eligible = [child for child in children if child["entry_status"] == "passed"]
    columns: list[str] = []
    management_rows: list[dict[str, str]] = []
    management_hints: list[dict[str, list[str]]] = []
    failed_count = 0
    log_event("完成录入校验汇总", entry_rows=len(entry_rows), child_count=len(children), eligible=len(eligible),
              import_failed=sum(child["entry_status"] == "failed" for child in children), entry_errors=len(entry_errors))
    if not eligible:
        log_event("查询端口信息管理", outcome="skipped", reason="no_passed_children")
    for index, child in enumerate(eligible, start=1):
        owners = child["main_ports"]
        management_main = main_port or (owners[0] if len(owners) == 1 else None)
        try:
            with log_step("查询端口信息管理", item=index) as logged:
                result = await _query_port_table(
                    page, management_main, MANAGEMENT_PAGE, child_port=child["child_port"], reset_filters=not columns
                )
                if columns and result["columns"] != columns:
                    raise PortManagementError("管理页表头发生变化，请重新查询。")
                logged["rows"] = result["total"]
        except (PortManagementError, PlaywrightError) as exc:
            child["management_status"] = "error"
            child["management_error"] = (
                str(exc) if isinstance(exc, PortManagementError)
                else "管理页未就绪，请确认保持登录且 VPN 可用。"
            )
            failed_count += 1
            mark_operation_partial()
        else:
            columns = result["columns"]
            management_rows.extend(result["rows"])
            management_hints.extend(result["row_hints"])
            child["management_found"] = bool(result["rows"])
            child["management_status"] = "found" if child["management_found"] else "missing"

    log_event("汇总北京移动查询结果", management_rows=len(management_rows), management_errors=failed_count)
    return {
        "main_port": main_port,
        "child_ports": requested_children,
        "entry": {
            "main_port": main_port, "total": len(entry_rows), "columns": entry_columns,
            "rows": entry_rows, "row_hints": entry_hints,
        },
        "entry_error": f"{len(entry_errors)} 个子端口录入查询未完成。" if entry_errors else None,
        "management": {
            "main_port": main_port,
            "total": len(management_rows),
            "columns": columns,
            "rows": management_rows,
            "row_hints": management_hints,
            "target_count": len(eligible),
            "queried_count": len(eligible) - failed_count,
        },
        "management_error": f"{failed_count} 个子端口管理查询未完成。" if failed_count else None,
        "children": children,
    }
