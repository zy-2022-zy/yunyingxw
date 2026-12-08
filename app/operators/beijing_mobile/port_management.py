"""在已登录的北京移动业务页面查询端口录入和管理表。"""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from unicodedata import normalize
from urllib.parse import unquote_plus, urlsplit

from playwright.async_api import Error as PlaywrightError, Locator, Page, Response, TimeoutError as PlaywrightTimeout, expect


from app.core.operation_log import log_event, log_step, mark_operation_partial


BUSINESS_SYSTEM_URL = "http://dde.crm.bmcc.com.cn:30125/dde/portal/gmrn"
TABLE_SELECTOR = "div.to-table > div.body > table:visible"


@dataclass(frozen=True)
class PortQueryPage:
    fragment: str
    section: str
    identifying_column: str


@dataclass
class EntryQueryFilters:
    month: str
    prepared: bool = False


ENTRY_PAGE = PortQueryPage("/portInfoEntry", ".to-boxContent", "导入校验状态")
MANAGEMENT_PAGE = PortQueryPage("/portInfoAdd", ".to-scrollContent", "上报集团状态")
FILE_HISTORY_FRAGMENT = "/batchResultSearch"
PORTAL_TIMEZONE = timezone(timedelta(hours=8))
ENTRY_FAILED = {"校验未通过", "校验失败", "导入失败"}
ENTRY_PASSED = {"校验通过", "导入成功"}
CHILD_QUERY_ATTEMPTS = 3
CHILD_QUERY_TIMEOUT = 40


class PortManagementError(RuntimeError):
    """北京移动端口页面无法完成本次查询。"""


class EntryMonthError(PortManagementError):
    """运营商录入页未能应用本次查询的创建月份。"""


def is_business_page(page: Page) -> bool:
    current = urlsplit(page.url)
    return current._replace(query="", fragment="").geturl() == BUSINESS_SYSTEM_URL


def is_management_page(page: Page) -> bool:
    return is_business_page(page) and urlsplit(page.url).fragment == MANAGEMENT_PAGE.fragment


async def _read_table(table: Locator, *, allow_empty_marker: bool = False) -> dict:
    return await table.evaluate(
        """(table, allowEmptyMarker) => {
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
            const container = table.closest('.to-table');
            const pager = container.parentElement.querySelector('.to-page');
            const total = pager?.innerText.match(/共\\s*([\\d,]+)\\s*条/);
            const bodyRows = Array.from(table.tBodies).flatMap(body => Array.from(body.rows));
            const cells = bodyRows.filter(row => row.cells.length === headers.length)
                .map(row => Array.from(row.cells, readCell));
            const rows = cells.map(row => row.map(cell => cell.value));
            const hints = cells.map(row => row.map(cell => cell.hints));
            const emptyLabel = /^(暂无数据|暂无记录|无数据)$/;
            const empty = bodyRows.some(row => row.cells.length === 1 && emptyLabel.test(text(row)));
            const emptyMarker = allowEmptyMarker && !rows.length && !total &&
                Array.from(container.querySelectorAll('div, p, span')).some(el =>
                    el.getClientRects().length && getComputedStyle(el).visibility === 'visible' &&
                    emptyLabel.test(text(el)));
            const count = total ? Number(total[1].replace(/,/g, '')) : (empty || emptyMarker ? 0 : null);
            return {headers, rows, hints, total: count};
        }""",
        allow_empty_marker,
        timeout=2000,
    )


async def _wait_for_rows(
    table: Locator, required_columns: set[str], *, filters: dict[str, str], previous_page: dict | None = None,
    allow_empty_marker: bool = False,
) -> dict:
    deadline = monotonic() + 12
    last = None
    stable_since = 0.0
    while monotonic() < deadline:
        try:
            snapshot = await _read_table(table, allow_empty_marker=allow_empty_marker)
        except PlaywrightTimeout:
            last = None
            await asyncio.sleep(0.12)
            continue
        headers, rows, total = (snapshot[key] for key in ("headers", "rows", "total"))
        if required_columns.issubset(headers) and total is not None:
            positions = [(headers.index(key), value) for key, value in filters.items() if value]
            child_index = headers.index("子端口号") if "子端口号" in headers else None
            matches_query = all((child_index is None or row[child_index])
                                and all(row[index] == value for index, value in positions) for row in rows)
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
    raise PortManagementError("结果页未返回与筛选条件一致的完整结果，请检查页面后重试。")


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


def _visible_text(scope: Page | Locator, pattern: re.Pattern) -> Locator:
    return scope.get_by_text(pattern).and_(scope.locator(":visible"))


async def _choose_calendar_year(calendar: Locator, current_year: int, selected_year: int) -> None:
    current = _visible_text(calendar, re.compile(rf"^{current_year}\s*年?$"))
    chosen = _visible_text(calendar, re.compile(rf"^{selected_year}\s*年?$"))
    year_cells = _visible_text(calendar, re.compile(r"^[1-9][0-9]{3}\s*年?$"))
    if not await chosen.count() and await year_cells.count() < 2:
        await current.first.click(timeout=3000)
    if not await chosen.count():
        labels = (r"^(?:上一个十年|上十年|前十年|上一组年份|上一年代|Previous decade|Prev decade)$"
                  if selected_year < current_year else
                  r"^(?:下一个十年|下十年|后十年|下一组年份|下一年代|Next decade)$")
        arrow = calendar.get_by_role("button", name=re.compile(labels, re.I))
        for _ in range(abs(selected_year // 10 - current_year // 10)):
            if await chosen.count():
                break
            await arrow.click(timeout=3000)
    await chosen.click(timeout=3000)


async def _set_entry_month(page: Page, form: Locator, entry_month: str) -> None:
    year, month = map(int, entry_month.split("-"))
    expected = re.compile(rf"^\s*{year}[-/年]0?{month}月?\s*$")
    field = form.locator("li").filter(has=page.get_by_text("创建月份", exact=True)).locator(".to-date-picker input")
    if not await field.count():
        field = form.locator(".to-date-picker input:visible")
    try:
        current_value = await field.input_value(timeout=3000)
        if expected.fullmatch(current_value):
            return
        if await field.get_attribute("type") == "month":
            await field.fill(entry_month, timeout=3000)
        else:
            year_in_field = re.match(r"\s*([1-9][0-9]{3})", current_value)
            current_year = int(year_in_field[1]) if year_in_field else await page.evaluate("new Date().getFullYear()")
            first_month = _visible_text(page, re.compile(r"^0?1\s*月$"))
            last_month = _visible_text(page, re.compile(r"^12\s*月$"))
            calendars = page.locator("body *:visible").filter(has=first_month).filter(has=last_month)
            await field.click(timeout=3000)
            try:
                await calendars.last.wait_for(state="visible", timeout=2000)
            except PlaywrightTimeout:
                icon = field.locator("xpath=..").locator(".to-inputSuffix:visible")
                await icon.click(timeout=3000)
                await calendars.last.wait_for(state="visible", timeout=3000)
            if year != current_year:
                year_text = _visible_text(page, re.compile(r"^[1-9][0-9]{3}\s*年?$"))
                calendar = calendars.filter(has=year_text).last
                await _choose_calendar_year(calendar, current_year, year)
            choice = _visible_text(calendars.last, re.compile(rf"^0?{month}\s*月$"))
            await choice.click(timeout=3000)
        await expect(field).to_have_value(expected, timeout=3000)
    except (AssertionError, PlaywrightError) as exc:
        raise EntryMonthError(f"录入页未能选中创建月份 {entry_month}，请确认页面已加载后重试。") from exc


async def _submit_table_search(page: Page, form: Locator, filters: dict[str, str]) -> None:
    host = urlsplit(page.url).netloc
    for label, value in filters.items():
        field = form.locator("li").filter(has=page.get_by_text(label, exact=True)).locator("input:visible")
        await field.fill(value, timeout=5000)
        if await field.input_value(timeout=2000) != value:
            raise PortManagementError(f"页面未接受该{label}，请检查输入格式。")

    def matches_search(response: Response) -> bool:
        request = response.request
        target = urlsplit(response.url)
        if request.resource_type not in {"xhr", "fetch"} or target.netloc != host:
            return False
        body = request.post_data or ""
        terms = unquote_plus(target.query) + "\n" + unquote_plus(body) + "\n" + body
        return all(value in terms or json.dumps(value)[1:-1] in terms for value in filters.values() if value)

    with log_step("提交查询并等待运营商响应") as logged:
        try:
            async with page.expect_response(matches_search, timeout=15000) as pending:
                await form.get_by_role("button", name="查询", exact=True).click(timeout=5000)
            response = await pending.value
        except PlaywrightTimeout as exc:
            raise PortManagementError("未收到与当前查询条件匹配的运营商响应。") from exc
        logged["status"] = response.status
        if not response.ok:
            raise PortManagementError(f"北京移动返回 HTTP {response.status}，查询未完成。")
        try:
            response_error = await asyncio.wait_for(response.finished(), timeout=15)
        except TimeoutError as exc:
            raise PortManagementError("北京移动查询响应未完整返回，请重试。") from exc
        if response_error:
            raise PortManagementError("北京移动查询响应未完整返回，请重试。")

async def _read_paginated_table(
    table: Locator, next_page: Locator, required_columns: set[str], *, filters: dict[str, str], max_rows: int | None = None,
    allow_empty_marker: bool = False,
) -> dict:
    with log_step("读取查询结果首屏") as logged:
        snapshot = await _wait_for_rows(table, required_columns, filters=filters, allow_empty_marker=allow_empty_marker)
        logged.update(rows=len(snapshot["rows"]), total=snapshot["total"])
    headers = snapshot["headers"]
    source_total = snapshot["total"]
    total = source_total if max_rows is None else min(source_total, max_rows)
    rows = snapshot["rows"][:total]
    hints = snapshot["hints"][:total]
    seen_pages = {_page_signature(snapshot)}
    while len(rows) < total:
        with log_step("翻页并读取结果", page=len(seen_pages)+1) as logged:
            await next_page.click(timeout=5000)
            snapshot = await _wait_for_rows(table, required_columns, filters=filters, previous_page=snapshot)
            if snapshot["total"] != source_total or snapshot["headers"] != headers:
                raise PortManagementError("翻页时结果总数或表头发生变化，请重新查询。")
            signature = _page_signature(snapshot)
            if signature in seen_pages:
                raise PortManagementError("翻页时重复读取到同一页，请重新查询。")
            seen_pages.add(signature)
            remaining = total - len(rows)
            rows.extend(snapshot["rows"][:remaining])
            hints.extend(snapshot["hints"][:remaining])
            logged["rows"] = len(snapshot["rows"])

    if len(rows) != total:
        raise PortManagementError("已读取记录数与页面总数不一致，请重新查询。")
    columns = _column_names(headers)
    return {
        "total": total,
        "source_total": source_total,
        "columns": columns,
        "rows": [dict(zip(columns, row, strict=True)) for row in rows],
        "row_hints": [{key: value for key, value in zip(columns, row, strict=True) if value} for row in hints],
    }


async def _query_port_table(
    page: Page, main_port: str | None, target_page: PortQueryPage, *, child_port: str | None = None,
    reset_filters: bool = True, max_rows: int | None = None,
    entry_filters: EntryQueryFilters | None = None,
) -> dict:
    if not (main_port or child_port):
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
        if navigated or (not entry_filters.prepared if entry_filters else reset_filters):
            if entry_filters:
                entry_filters.prepared = False
            await form.get_by_role("button", name="重置", exact=True).click(timeout=5000)
            if target_page == ENTRY_PAGE:
                await _clear_entry_status_filter(page, form)
                batch_field = form.locator("li").filter(has=page.get_by_text("批次号", exact=True)).locator("input:visible")
                if await batch_field.count() and await batch_field.input_value(timeout=3000):
                    await batch_field.fill("", timeout=3000)
        if entry_filters:
            with log_step("核对录入创建月份", entry_month=int(entry_filters.month.replace("-", ""))):
                await _set_entry_month(page, form, entry_filters.month)
            entry_filters.prepared = True

    filters = {"主端口号": main_port or "", "子端口号": child_port or ""}
    with log_step("填写并核对端口筛选", has_main=bool(main_port), has_child=bool(child_port)):
        await _submit_table_search(page, form, filters)
    result = await _read_paginated_table(table, container.get_by_role("button", name="下一页", exact=True),
                                         set(filters), filters=filters, max_rows=max_rows,
                                         allow_empty_marker=target_page == MANAGEMENT_PAGE)
    return {"main_port": main_port, **result}


async def query_port_management(page: Page, main_port: str) -> dict:
    """通过主端口号单独查询端口信息管理，读取所有分页。"""
    return await _query_port_table(page, main_port, MANAGEMENT_PAGE)


def _history_created_at(row: dict) -> datetime | None:
    try:
        created = datetime.fromisoformat(row.get("创建时间", "").strip())
    except ValueError:
        return None
    return created if created.tzinfo is not None else created.replace(tzinfo=PORTAL_TIMEZONE)


async def _query_file_history(page: Page, filename: str, *, uploaded_at: str | None = None) -> dict:
    with log_step("查询文件历史及导入状态"):
        if not is_business_page(page):
            raise PortManagementError("请先在专用 Chrome 中进入北京移动行业短信实名制系统。")
        current = urlsplit(page.url)
        if current.fragment != FILE_HISTORY_FRAGMENT:
            await page.goto(current._replace(fragment=FILE_HISTORY_FRAGMENT).geturl(), wait_until="domcontentloaded", timeout=15000)
        table = page.locator(TABLE_SELECTOR).filter(has=page.get_by_role("columnheader", name="导入处理状态", exact=True))
        await table.wait_for(state="visible", timeout=10000)
        title = page.get_by_text("文件名称", exact=True)
        form = page.locator(".to-form:visible").filter(has=page.locator("li").filter(has=title).locator("input"))
        await _submit_table_search(page, form, {"文件名称": filename, "批次号": ""})
        data = await _read_paginated_table(table, page.get_by_role("button", name="下一页", exact=True),
                                          {"文件名称", "导入处理状态", "失败条数"}, filters={})
        matches = [row for row in data["rows"] if row["文件名称"].strip().casefold() == filename.casefold()]
        if uploaded_at and matches:
            submitted = datetime.fromisoformat(uploaded_at)
            if submitted.tzinfo is None:
                submitted = submitted.replace(tzinfo=timezone.utc)
            timestamped = [(row, _history_created_at(row)) for row in matches]
            matches = [row for row, created in timestamped
                       if created is not None and abs((created - submitted).total_seconds()) <= 90]
            log_event("按提交时间核对同名文件批次", filename_matches=len(timestamped), time_matches=len(matches))
        if len(matches) > 1:
            raise PortManagementError("文件历史查到多个同名批次，无法确定本次导入记录，请在门户核对批次 ID。")
        if not matches:
            message = ("文件历史暂未查到本次提交，请稍后再查。" if uploaded_at else
                       "文件历史暂未查到该文件，请核对门户文件名后重试。")
            return {"filename": filename, "state": "not_found", "message": message}

        row = matches[0]
        status = row["导入处理状态"].strip()
        failed_count = re.sub(r"[,\s]", "", row["失败条数"])
        success_count = re.sub(r"[,\s]", "", row.get("成功条数", ""))
        history = {"filename": filename, "status": status, "batch_id": row.get("批次ID", "").strip(),
                   "created_at": row.get("创建时间", ""),
                   "failed_count": int(failed_count) if failed_count.isdecimal() else None,
                   "success_count": int(success_count) if success_count.isdecimal() else None}
        if status != "处理完成":
            return {**history, "state": "processing", "message": "文件正在导入中，请稍后再查。"}
        if history["failed_count"] is None:
            return {**history, "state": "unknown", "message": "文件已处理完成，但门户未返回有效的失败条数。"}
        return {**history, "state": "completed"}


REPORT_SUCCESS = {"成功", "上报成功", "报备成功", "上报集团成功", "上报网关成功"}
REPORT_FAILURE = re.compile(r"失败|未成功|未通过|驳回|拒绝|异常|不通过")
REPORT_PENDING = re.compile(r"待|正在|审核中|审批中|处理中|上报中|未上报|未审核|未审批|未处理")
EMPTY_CELL = {"", "-", "—", "--", "无", "暂无"}


def _report_result(row: dict, hints: dict) -> tuple[str, list[str]]:
    reasons = []
    complete = True
    is_5g = "5G" in normalize("NFKC", row.get("端口消息类型", "")).upper()
    for channel in (("集团",) if is_5g else ("集团", "网关")):
        status = row.get(f"上报{channel}状态", "").strip()
        result_key = f"上报{channel}结果"
        result = row.get(result_key, "").strip()
        channel_reasons = [value for value in (result, *hints.get(result_key, []))
                           if value not in EMPTY_CELL and value not in REPORT_SUCCESS]
        failed = REPORT_FAILURE.search(status) or any(REPORT_FAILURE.search(value) for value in channel_reasons)
        if failed or (status in EMPTY_CELL and result in channel_reasons and not REPORT_PENDING.search(result)):
            reasons.extend(f"上报{channel}：{value}" for value in (channel_reasons or [status]))
        complete &= status in REPORT_SUCCESS or result in REPORT_SUCCESS
    if reasons:
        return "failed", list(dict.fromkeys(reasons))
    return ("success" if complete else "review"), []


def _summarize_children(entry_rows: list[dict[str, str]], entry_hints: list[dict[str, list[str]]]) -> list[dict]:
    children: dict[str, dict] = {}
    for row, hints in zip(entry_rows, entry_hints, strict=True):
        child_port = row["子端口号"]
        if child_port in children:
            continue
        status = row.get("导入校验状态", "")
        reasons = []
        if status in ENTRY_FAILED:
            entry_status = "failed"
            reasons = [row.get("校验失败原因", ""), *hints.get("校验失败原因", [])]
        elif status in ENTRY_PASSED:
            entry_status = "passed"
        else:
            entry_status = "unknown"
        children[child_port] = {
            "child_port": child_port,
            "main_ports": [row["主端口号"]] if row["主端口号"] else [],
            "entry_status": entry_status,
            "entry_statuses": [status],
            "failure_reasons": list(dict.fromkeys(reason for reason in reasons if reason and reason not in {"-", "—", "--"})),
            "management_found": False,
            "management_status": "skipped",
        }
    return list(children.values())


async def _query_items(
    page: Page, target_page: PortQueryPage, lookups: list[tuple[str | None, str | None]], *,
    max_rows: int | None = None, entry_month: str | None = None, expected_columns: list[str] | None = None,
) -> tuple[list[dict | None], dict[int, str]]:
    """完整执行首轮，再按原顺序补查技术失败的子端口。"""
    stage = "端口信息录入" if target_page == ENTRY_PAGE else "端口信息管理"
    results: list[dict | None] = [None] * len(lookups)
    errors: dict[int, str] = {}
    pending = list(range(len(lookups)))
    columns = expected_columns
    # 已准备好的录入表单在本轮及补查中复用，避免重置后把所选月份恢复为本月。
    entry_filters = EntryQueryFilters(entry_month) if target_page == ENTRY_PAGE and entry_month else None
    for attempt in range(1, CHILD_QUERY_ATTEMPTS + 1):
        if not pending:
            break
        if attempt > 1:
            log_event(f"延后重试{stage}", attempt=attempt, targets=len(pending))
        retry = []
        reset_filters = True
        for index in pending:
            main_port, child_port = lookups[index]
            try:
                with log_step(f"查询{stage}", item=index + 1, attempt=attempt) as logged:
                    async with asyncio.timeout(CHILD_QUERY_TIMEOUT if child_port else None):
                        result = await _query_port_table(
                            page, main_port, target_page, child_port=child_port,
                            reset_filters=reset_filters, max_rows=max_rows, entry_filters=entry_filters,
                        )
                    if columns and result["columns"] != columns:
                        raise PortManagementError(f"{stage}表头发生变化，请重新查询。")
                    logged["rows"] = result["total"]
            except EntryMonthError:
                raise
            except (PortManagementError, PlaywrightError, TimeoutError) as exc:
                if isinstance(exc, PortManagementError):
                    message = str(exc)
                elif isinstance(exc, TimeoutError):
                    message = "单条查询超时，请确认 VPN 和登录状态。"
                else:
                    message = "页面未就绪，请确认保持登录且 VPN 可用。"
                if child_port is None:
                    raise PortManagementError(f"{stage}查询失败：{message}") from exc
                errors[index] = f"{stage}查询未完成：{message}"
                retry.append(index)
                reset_filters = True
            else:
                columns = result["columns"]
                results[index] = result
                errors.pop(index, None)
                reset_filters = False
        pending = retry
    return results, errors


async def _query_management_items(
    page: Page, lookups: list[tuple[str | None, str | None]],
) -> tuple[list[dict | None], dict[int, str]]:
    results, errors = await _query_items(page, MANAGEMENT_PAGE, lookups)
    empty_results = {index: result for index, result in enumerate(results) if result is not None and not result["rows"]}
    if not empty_results:
        return results, errors

    with log_step("复查管理页首轮暂无数据的端口", targets=len(empty_results)) as step:
        columns = next(iter(empty_results.values()))["columns"]
        rechecked, recheck_errors = await _query_items(
            page, MANAGEMENT_PAGE, [lookups[index] for index in empty_results], expected_columns=columns,
        )
        for recheck_index, (index, result) in enumerate(zip(empty_results, rechecked, strict=True)):
            results[index] = result
            if recheck_index in recheck_errors:
                errors[index] = recheck_errors[recheck_index]
        step["found"] = sum(bool(result["rows"]) for result in rechecked if result is not None)
        step["awaiting_review"] = len(rechecked) - step["found"] - len(recheck_errors)
        step["errors"] = len(recheck_errors)
    return results, errors


async def query_port_workflow(
    page: Page, main_port: str | None, *, child_ports: list[str] | None = None,
    max_rows: int | None = None, entry_month: str | None = None, filename: str | None = None,
    uploaded_at: str | None = None,
) -> dict:
    """按文件历史或录入结果决定是否继续查询端口报备。"""
    requested_children = list(dict.fromkeys(child_ports or []))
    file_history = await _query_file_history(page, filename, uploaded_at=uploaded_at) if filename else None
    check_entry = file_history is None
    check_management = file_history is None
    query_main_port = main_port if file_history is None else None
    if file_history is not None:
        log_event("核对文件导入状态", reason=file_history["state"], success_count=file_history.get("success_count"),
                  failed_count=file_history.get("failed_count"), child_count=len(requested_children))
        if file_history["state"] == "completed":
            check_management = bool(requested_children)
            check_entry = check_management and file_history["failed_count"] > 0
            if not requested_children:
                file_history["message"] = "文件已导入完成。请提供文件中的子端口号以核对录入和报备结果。"
            if check_entry:
                history_month = re.match(r"[1-9]\d{3}-(?:0[1-9]|1[0-2])", file_history["created_at"])
                if history_month:
                    entry_month = history_month[0]

    entry_results = []
    entry_errors_by_index = {}
    if check_entry:
        entry_results, entry_errors_by_index = await _query_items(
            page, ENTRY_PAGE, [(query_main_port, port) for port in requested_children or [None]],
            max_rows=max_rows, entry_month=entry_month,
        )
    entry_errors = {requested_children[index]: message for index, message in entry_errors_by_index.items()}
    completed_entries = [result for result in entry_results if result is not None]
    entry_columns = completed_entries[0]["columns"] if completed_entries else []
    entry_rows = [row for result in completed_entries for row in result["rows"]]
    entry_hints = [hint for result in completed_entries for hint in result["row_hints"]]
    source_total = sum(result.get("source_total", result["total"]) for result in completed_entries)
    children = _summarize_children(entry_rows, entry_hints)
    if requested_children and (check_entry or check_management):
        by_port = {child["child_port"]: child for child in children}
        children = []
        for port in requested_children:
            child = by_port.get(port)
            if child is None:
                child = {
                    "child_port": port,
                    "main_ports": [query_main_port] if query_main_port else [],
                    "entry_status": "history_passed" if not check_entry else "error" if port in entry_errors else "missing",
                    "entry_statuses": [],
                    "entry_error": entry_errors.get(port),
                    "failure_reasons": [],
                    "management_found": False,
                    "management_status": "skipped",
                }
            children.append(child)

    eligible = [child for child in children if check_management and child["entry_status"] in {"passed", "history_passed"}]
    log_event("完成录入校验汇总", entry_rows=len(entry_rows), child_count=len(children), eligible=len(eligible),
              source_total=source_total, limited=source_total > len(entry_rows),
              import_failed=sum(child["entry_status"] == "failed" for child in children), entry_errors=len(entry_errors))
    lookups = []
    for child in eligible:
        child_main = query_main_port
        if file_history is None and not child_main and len(child["main_ports"]) == 1:
            child_main = child["main_ports"][0]
        lookups.append((child_main, child["child_port"]))
    management_results, management_errors = await _query_management_items(page, lookups)
    completed_management = [result for result in management_results if result is not None]
    columns = completed_management[0]["columns"] if completed_management else []
    management_rows = [row for result in completed_management for row in result["rows"]]
    management_hints = [hint for result in completed_management for hint in result["row_hints"]]
    for index, (child, result) in enumerate(zip(eligible, management_results, strict=True)):
        if result is None:
            child["management_status"] = "error"
            child["management_error"] = management_errors[index]
        elif result["rows"]:
            child["management_found"] = True
            child["management_status"] = "found"
            child["report_status"], child["report_failure_reasons"] = _report_result(result["rows"][0], result["row_hints"][0])
        else:
            child["management_status"] = "missing"
            child["report_status"] = "review"
            child["report_failure_reasons"] = []

    retry_ports = [
        child["child_port"] for child in children
        if child["entry_status"] == "error" or child["management_status"] == "error"
    ]
    if retry_ports:
        mark_operation_partial()
    log_event("汇总北京移动查询结果", management_rows=len(management_rows), management_errors=len(management_errors),
              awaiting_review=sum(child["management_status"] == "missing" for child in eligible), needs_retry=len(retry_ports))
    return {
        "main_port": main_port,
        "child_ports": requested_children,
        "max_rows": max_rows,
        "entry_month": entry_month,
        "file_history": file_history,
        "retry_ports": retry_ports,
        "entry": {
            "queried": check_entry,
            "main_port": main_port, "total": len(entry_rows), "columns": entry_columns,
            "rows": entry_rows, "row_hints": entry_hints, "source_total": source_total,
            "limited": source_total > len(entry_rows),
        },
        "entry_error": f"{len(entry_errors)} 个子端口录入重试后仍未完成。" if entry_errors else None,
        "management": {
            "main_port": main_port,
            "total": len(management_rows),
            "columns": columns,
            "rows": management_rows,
            "row_hints": management_hints,
            "target_count": len(eligible),
            "queried_count": len(eligible) - len(management_errors),
        },
        "management_error": f"{len(management_errors)} 个子端口管理重试后仍未完成。" if management_errors else None,
        "children": children,
    }
