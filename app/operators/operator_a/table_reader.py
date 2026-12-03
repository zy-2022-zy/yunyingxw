"""广东移动：table_reader 自动化能力。"""

"""广东移动 的页面自动化辅助能力；本模块不注册 HTTP 路由。"""

import asyncio
import json
import re
import shutil
import uuid
from datetime import date
from urllib.parse import urlsplit

import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.staticfiles import StaticFiles
from openpyxl import load_workbook
from playwright.async_api import Error as PlaywrightError

from app.browser import browser_manager
from app.action_pacing import wait_between_actions
from app.config import settings
from app.core.operation_log import log_event, trace_async_step
from app.operators.operator_a.page_locator import find_batch_result_frame




async def choose_application_calendar_date(frame, target_date: date, panel_index: int):
    """在申请时间 RangePicker 的左右日历面板中选择日期。"""
    popup = frame.locator(".ant-calendar-picker-container:visible")
    panels = popup.locator(".ant-calendar-range-part")
    if await panels.count() != 2:
        raise HTTPException(status_code=422, detail="申请时间日历未显示左右两个面板。")
    panel = panels.nth(panel_index)
    panel_name = "开始" if panel_index == 0 else "结束"
    months = ["一月","二月","三月","四月","五月","六月","七月","八月","九月","十月","十一月","十二月"]

    month_panel = panel.locator(".ant-calendar-month-panel:visible")
    month_year = month_panel.locator(".ant-calendar-month-panel-year-select")
    year_node = panel.locator(".ant-calendar-year-select")
    if await month_year.count() == 1:
        current_year = await month_year.inner_text()
        year_click = month_year
    elif await year_node.count() == 1:
        current_year = await year_node.inner_text()
        year_click = year_node
    else:
        raise HTTPException(status_code=422, detail=f"{panel_name}时间面板中未找到年份入口。")
    match = re.search(r"\d{4}", current_year)
    if not match or int(match.group()) != target_date.year:
        await year_click.click(timeout=settings.browser_timeout_ms)
        year_panel = panel.locator(".ant-calendar-year-panel:visible")
        await year_panel.wait_for(state="visible", timeout=settings.browser_timeout_ms)
        option = year_panel.locator(".ant-calendar-year-panel-year").filter(has_text=str(target_date.year))
        if await option.count() != 1:
            raise HTTPException(status_code=422, detail=f"{panel_name}时间面板中未找到 {target_date.year} 年。")
        await option.click(timeout=settings.browser_timeout_ms)
        await wait_between_actions()

    month_panel = panel.locator(".ant-calendar-month-panel:visible")
    if await month_panel.count() == 0:
        month_node = panel.locator(".ant-calendar-month-select")
        if await month_node.count() != 1:
            raise HTTPException(status_code=422, detail=f"{panel_name}时间面板中未找到月份入口。")
        await month_node.click(timeout=settings.browser_timeout_ms)
        month_panel = panel.locator(".ant-calendar-month-panel:visible")
        await month_panel.wait_for(state="visible", timeout=settings.browser_timeout_ms)
    option = month_panel.locator(f'.ant-calendar-month-panel-cell[title="{months[target_date.month - 1]}"]')
    if await option.count() != 1:
        raise HTTPException(status_code=422, detail=f"{panel_name}时间面板中未找到 {target_date.month} 月。")
    if "ant-calendar-month-panel-cell-disabled" in ((await option.get_attribute("class")) or ""):
        raise HTTPException(status_code=422, detail=f"{panel_name}时间的 {target_date.month} 月不可选。")
    await option.locator(".ant-calendar-month-panel-month").click(timeout=settings.browser_timeout_ms)
    await wait_between_actions()

    title = f"{target_date.year}年{target_date.month}月{target_date.day}日"
    cell = panel.locator(f'td[title="{title}"]')
    if await cell.count() != 1:
        raise HTTPException(status_code=422, detail=f"{panel_name}时间日历中未找到 {title}。")
    if "ant-calendar-disabled-cell" in ((await cell.get_attribute("class")) or ""):
        raise HTTPException(status_code=422, detail=f"{panel_name}时间的 {title} 不可选。")
    await cell.locator(".ant-calendar-date").click(timeout=settings.browser_timeout_ms)
    await wait_between_actions()

@trace_async_step("设置日期查询条件")
async def fill_range_date_filter(frame, picker, start_value: date, end_value: date, field_label: str = "时间"):
    """在指定的日期范围控件中填入开始/结束日期并校验输入框实际值；只填写、不点击查询。"""
    try:
        inputs = picker.locator("input")
        if await inputs.count() != 2:
            raise HTTPException(status_code=422, detail=f"{field_label}控件未找到预期的开始、结束两个输入框。")
        await picker.click(timeout=settings.browser_timeout_ms)
        await frame.locator(".ant-calendar-picker-container").wait_for(state="visible", timeout=settings.browser_timeout_ms)
        await choose_application_calendar_date(frame, start_value, 0)
        if await frame.locator(".ant-calendar-picker-container:visible").count() == 0:
            await inputs.nth(1).click(timeout=settings.browser_timeout_ms)
            await frame.locator(".ant-calendar-picker-container").wait_for(state="visible", timeout=settings.browser_timeout_ms)
        await choose_application_calendar_date(frame, end_value, 1)

        start_display = await inputs.nth(0).input_value()
        end_display = await inputs.nth(1).input_value()
        try:
            selected_start = date.fromisoformat(start_display.strip().replace("/", "-"))
            selected_end = date.fromisoformat(end_display.strip().replace("/", "-"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{field_label}控件返回日期格式无法识别：{start_display!r} 至 {end_display!r}。") from exc
        if selected_start != start_value or selected_end != end_value:
            raise HTTPException(status_code=422, detail=f"{field_label}选择值不匹配：实际为 {start_display!r} 至 {end_display!r}。")
    except HTTPException:
        raise
    except PlaywrightError as exc:
        raise HTTPException(status_code=504, detail=f"填写{field_label}筛选失败：" + str(exc)[:300]) from exc

async def fill_application_date_filter(frame, start_value: date, end_value: date):
    """在产品订购申请列表的筛选表单中填入申请时间范围；只填写、不点击查询。

    详情页返回后系统会执行一次默认查询并重置日期筛选，
    所以每次（包括逐个草稿的端口号查询前）都要重新填时间。
    返回包含该时间控件（以及“展开”后的其余筛选项）的查询表单 locator。
    """
    picker = frame.locator("#cardinformation_applyDate")
    # 申请时间控件在高级筛选里，默认折叠；必要时先点“展开”。
    if not await picker.is_visible():
        hidden_form = frame.locator("form.ant-form.ant-form-vertical").filter(has=picker)
        expand_text = hidden_form.get_by_text("展开", exact=True)
        visible_expand = []
        for index in range(await expand_text.count()):
            item = expand_text.nth(index)
            if await item.is_visible():
                visible_expand.append(item)
        if len(visible_expand) != 1:
            raise HTTPException(
                status_code=422,
                detail=f"申请时间筛选项当前处于折叠状态，但无法唯一定位可见的“展开”入口（找到 {len(visible_expand)} 个）。",
            )
        await wait_between_actions()
        await visible_expand[0].click(timeout=settings.browser_timeout_ms)
        await wait_between_actions()
        await picker.wait_for(state="visible", timeout=settings.browser_timeout_ms)

    await fill_range_date_filter(frame, picker, start_value, end_value, "申请时间")
    return frame.locator("form.ant-form.ant-form-vertical").filter(has=picker)

async def find_application_port_input(query_form):
    """在查询表单中按标签“端口号”唯一定位输入框；找不到返回 None。"""
    form_items = query_form.locator(".ant-form-item")
    for item_index in range(await form_items.count()):
        item = form_items.nth(item_index)
        label = item.locator(".ant-form-item-label")
        if await label.count() == 0:
            continue
        label_text = re.sub(r"\s+", "", (await label.inner_text()).strip()).rstrip(":：")
        if label_text == "端口号":
            inputs = item.locator("input:visible")
            if await inputs.count() == 1:
                return inputs.first
            return None
    return None

async def read_visible_table(frame, required_columns, not_found_detail):
    """按表头关键字识别可见表格并读取当前页全部行。"""
    result = await frame.evaluate(
        """(required) => {
        const visible=e=>{const s=getComputedStyle(e),r=e.getBoundingClientRect();return s.display!=='none'&&s.visibility!=='hidden'&&r.width>0&&r.height>0};
        const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
        for(const wrapper of [...document.querySelectorAll('.ant-table-wrapper')].filter(visible)){
            for(const table of [...wrapper.querySelectorAll('table')].filter(visible)){
                const hr=table.querySelector('thead tr:last-child'); if(!hr) continue;
                const th=[...hr.querySelectorAll('th')];
                const columns=th.map((x,i)=>clean(x.innerText)||('列_'+(i+1)));
                if(!required.every(x=>columns.includes(x))) continue;
                const trs=[...table.querySelectorAll('tbody tr')].filter(visible).filter(x=>!x.classList.contains('ant-table-placeholder'));
                const rows=trs.map(tr=>{const o={};[...tr.querySelectorAll(':scope > td')].forEach((td,i)=>o[columns[i]||('列_'+(i+1))]=clean(td.innerText));return o;});
                const pager=wrapper.querySelector('.ant-pagination');
                const active=wrapper.querySelector('.ant-pagination-item-active');
                const current=active?Number(clean(active.innerText))||1:1;
                const totalText=clean(wrapper.querySelector('.ant-pagination-total-text')?.innerText);
                const m=totalText.match(/(?:共)?\\s*(\\d+)\\s*条/), total=m?Number(m[1]):null;
                const sizeNode=wrapper.querySelector('.ant-pagination-options-size-changer .ant-select-selection-selected-value')
                    ||wrapper.querySelector('.ant-pagination-options-size-changer .ant-select-selection');
                const sizeText=clean(sizeNode?.innerText||sizeNode?.getAttribute('title'));
                const sm=sizeText.match(/(\\d+)/), size=sm?Number(sm[1]):null;
                const next=wrapper.querySelector('.ant-pagination-next');
                const hasNext=!!next&&!next.classList.contains('ant-pagination-disabled')&&!next.getAttribute('aria-disabled')?.includes('true');
                const numbered=[...wrapper.querySelectorAll('.ant-pagination-item')].map(x=>Number(clean(x.innerText))).filter(Number.isFinite);
                let pages=null;
                if(!pager) pages=1;
                else if(total!==null&&size&&size>0) pages=Math.max(1,Math.ceil(total/size));
                else if(!hasNext&&current===1) pages=1;
                else if(!wrapper.querySelector('.ant-pagination-jump-last')&&numbered.length) pages=Math.max(...numbered);
                return {found:true,columns,rows,pagination:{current_page:current,page_size:size,total,total_pages:pages,has_next:hasNext,pagination_present:!!pager}};
            }
        }
        return {found:false};
    }""",
        required_columns,
    )
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=not_found_detail)
    return result

async def read_product_application_table(frame):
    """读取产品订购申请当前页，按表头识别目标表格。"""
    return await read_visible_table(
        frame,
        ["接入端口号", "申请时间", "申请状态"],
        "未找到包含接入端口号、申请时间和申请状态的可见申请列表。",
    )


async def wait_for_pagination_settled(frame, target_page: int, required_columns=None, timeout_ms: int | None = None):
    """等待目标页码、请求结束及表格内容稳定；允许相邻页数据文本相同。"""
    timeout_ms = timeout_ms or settings.browser_timeout_ms
    inspect_script = """(required) => {
        const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
        const visible = element => {
            const style = getComputedStyle(element);
            const rect = element.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
                rect.width > 0 && rect.height > 0;
        };
        for (const wrapper of [...document.querySelectorAll('.ant-table-wrapper')].filter(visible)) {
            const table = [...wrapper.querySelectorAll('table')].filter(visible).find(item => {
                if (!required || !required.length) return true;
                const header = clean(item.querySelector('thead tr:last-child')?.innerText);
                return required.every(column => header.includes(column));
            });
            if (!table) continue;
            const active = wrapper.querySelector('.ant-pagination-item-active');
            const current = active ? Number(clean(active.innerText)) || 1 : 1;
            const loading = !!wrapper.querySelector('.ant-spin-spinning');
            const header = [...(table.querySelectorAll('thead tr:last-child th') || [])]
                .map(cell => clean(cell.innerText)).join('|');
            const body = table.querySelector('tbody');
            if (!body) return {found: true, current, loading, ready: false, fingerprint: ''};
            const rows = [...body.querySelectorAll('tr')]
                .filter(row => visible(row) && !row.classList.contains('ant-table-placeholder'));
            // 忽略勾选框、操作按钮等非业务字段，避免按钮状态或动画导致指纹一直变化。
            const rowValues = rows.map(row => [...row.querySelectorAll(':scope > td')]
                .filter(cell => !cell.classList.contains('ant-table-selection-column'))
                .map(cell => {
                    const clone = cell.cloneNode(true);
                    clone.querySelectorAll('button, input, .ant-checkbox, .ant-radio').forEach(node => node.remove());
                    return clean(clone.innerText);
                }).join('\\u001f'));
            const fingerprint = header + '\\n' + rows.length + '\\n' + rowValues.join('\\n');
            return {found: true, current, loading, ready: true, fingerprint};
        }
        return {found: false, current: null, loading: false, fingerprint: ''};
    }""";

    started = asyncio.get_running_loop().time()
    stable_fingerprint = None
    stable_samples = 0
    stable_since = None
    latest = {"found": False, "current": None, "loading": False, "fingerprint": ""}
    while (asyncio.get_running_loop().time() - started) * 1000 < timeout_ms:
        try:
            latest = await frame.evaluate(inspect_script, required_columns or [])
        except PlaywrightError:
            await frame.wait_for_timeout(200)
            continue

        if latest.get("found") and latest.get("current") == target_page and latest.get("ready") and not latest.get("loading"):
            fingerprint = latest.get("fingerprint", "")
            if fingerprint == stable_fingerprint:
                stable_samples += 1
            else:
                stable_fingerprint = fingerprint
                stable_samples = 1
                stable_since = asyncio.get_running_loop().time()

            stable_duration = (
                (asyncio.get_running_loop().time() - stable_since) * 1000
                if stable_since is not None else 0
            )
            # 连续三次取得相同业务数据快照，并跨越至少 700ms；
            # 快照只包含表头和数据单元格，排除勾选框/按钮等易变化的 UI 元素。
            if stable_samples >= 3 and stable_duration >= 700:
                return latest
        else:
            stable_fingerprint = None
            stable_samples = 0
            stable_since = None

        await frame.wait_for_timeout(200)

    actual_page = latest.get("current") if latest.get("found") else "未知"
    state = "仍在加载" if latest.get("loading") else "表格未稳定"
    raise HTTPException(
        status_code=504,
        detail=f"已触发翻页，目标第 {target_page} 页；当前识别页码：{actual_page}，{state}。为避免重复点击造成跳页，本次停止读取。",
    )


@trace_async_step("顺序读取运营商列表分页")
async def read_all_visible_table_pages(frame, page_obj, required_columns, not_found_detail, max_pages: int = 500):
    first = await read_visible_table(frame, required_columns, not_found_detail)
    total_pages = (first.get("pagination") or {}).get("total_pages")
    if total_pages is None:
        raise HTTPException(
            status_code=502,
            detail="当前结果列表显示存在更多分页，但无法可靠识别总页数；为避免漏读数据，已停止读取。",
        )
    if total_pages > max_pages:
        raise HTTPException(status_code=400, detail=f"列表共 {total_pages} 页，超过单次安全上限 {max_pages} 页。")
    pages = [{"page":1,"row_count":len(first["rows"]),"rows":first["rows"]}]
    all_rows = list(first["rows"])
    columns = first["columns"]
    required_js = required_columns
    for target in range(2, total_pages + 1):
        previous = await frame.evaluate(
            """(required) => {
            const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
            for(const w of document.querySelectorAll('.ant-table-wrapper')){
                const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return required.every(x=>h.includes(x))});
                if(t)return clean(t.innerText);
            } return '';
        }""",
            required_js,
        )
        next_button = frame.locator(".ant-table-wrapper:visible .ant-pagination-next:visible")
        if await next_button.count()!=1 or "ant-pagination-disabled" in ((await next_button.get_attribute("class")) or ""):
            raise HTTPException(status_code=502, detail=f"无法从第 {target-1} 页切换到第 {target} 页。")
        await wait_between_actions()
        await next_button.click(timeout=settings.browser_timeout_ms)
        await wait_for_pagination_settled(frame, target, required_columns)
        result=await read_visible_table(frame, required_columns, not_found_detail)
        if (result.get("pagination") or {}).get("current_page")!=target:
            raise HTTPException(status_code=502,detail=f"请求读取第 {target} 页，但当前页码不一致。")
        if result["columns"]!=columns:
            raise HTTPException(status_code=502,detail=f"第 {target} 页表头发生变化，已停止汇总。")
        rows=result["rows"]
        log_event("读取列表分页", page=target, rows=len(rows))
        pages.append({"page":target,"row_count":len(rows),"rows":rows})
        all_rows.extend(rows)
    return pages,all_rows,columns

async def read_all_product_application_pages(frame, page_obj):
    return await read_all_visible_table_pages(
        frame,
        page_obj,
        ["接入端口号", "申请时间", "申请状态"],
        "未找到包含接入端口号、申请时间和申请状态的可见申请列表。",
    )

async def switch_product_application_page(frame, page_obj, target_page: int):
    """按实际分页状态切换到指定申请列表页，并等待新页数据稳定。"""
    active = frame.locator(".ant-table-wrapper:visible .ant-pagination-item-active")
    if await active.count() != 1:
        raise HTTPException(status_code=502, detail="无法唯一识别产品订购申请列表当前页码。")
    current_page = int((await active.inner_text()).strip())
    if target_page < 1:
        raise HTTPException(status_code=400, detail="申请列表页码必须大于 0。")

    while current_page != target_page:
        direction = "next" if current_page < target_page else "prev"
        button = frame.locator(
            f".ant-table-wrapper:visible .ant-pagination-{direction}:visible"
        )
        if await button.count() != 1:
            raise HTTPException(
                status_code=502,
                detail=f"无法从申请列表第 {current_page} 页切换到第 {target_page} 页。",
            )
        button_class = (await button.get_attribute("class")) or ""
        if "ant-pagination-disabled" in button_class:
            raise HTTPException(
                status_code=502,
                detail=f"申请列表分页控件在第 {current_page} 页已禁用，无法切换到第 {target_page} 页。",
            )

        await wait_between_actions()
        await button.click(timeout=settings.browser_timeout_ms)
        expected = current_page + (1 if direction == "next" else -1)
        await wait_for_pagination_settled(
            frame,
            expected,
            ["接入端口号", "申请时间", "申请状态"],
        )
        current_page = expected


async def read_batch_result_page(page: int | None = None):
    """读取批量处理结果当前页；翻页范围严格由本次查询后的总页数决定。"""
    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        frame = await find_batch_result_frame(page_obj)
        if frame is None:
            raise HTTPException(status_code=404, detail="未找到可见的“批量处理结果查询”页面；已检查所有 /adcesop Frame 的页面表头。")

        # 使用业务字段锁定批量处理结果表格，避免误读同一 Frame 中其他表格的分页器。
        required_columns = ["待处理文件原文件名", "状态", "状态时间", "结果文件标识"]

        async def inspect_target_table():
            try:
                result = await frame.evaluate(
                    """(required) => {
                        const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                        const visible = element => {
                            const style = getComputedStyle(element);
                            const rect = element.getBoundingClientRect();
                            return style.display !== 'none' && style.visibility !== 'hidden' &&
                                rect.width > 0 && rect.height > 0;
                        };
                        const wrappers = [...document.querySelectorAll('.ant-table-wrapper')].filter(visible);
                        for (let wrapperIndex = 0; wrapperIndex < wrappers.length; wrapperIndex++) {
                            const wrapper = wrappers[wrapperIndex];
                            const tables = [...wrapper.querySelectorAll('table')].filter(visible);
                            for (const table of tables) {
                                const headerRow = table.querySelector('thead tr:last-child');
                                if (!headerRow) continue;
                                const headerCells = [...headerRow.querySelectorAll('th')];
                                const columns = headerCells.map((cell, index) =>
                                    clean(cell.innerText) || ('列_' + (index + 1))
                                );
                                if (!required.every(column => columns.includes(column))) continue;

                                const body = table.querySelector('tbody');
                                if (!body) return {found: true, wrapper_index: wrapperIndex, ready: false};
                                const bodyRows = [...body.querySelectorAll('tr')]
                                    .filter(visible)
                                    .filter(row => !row.classList.contains('ant-table-placeholder'));
                                const rows = bodyRows.map(row => {
                                    const record = {};
                                    [...row.querySelectorAll(':scope > td')].forEach((cell, index) => {
                                        record[columns[index] || ('列_' + (index + 1))] = clean(cell.innerText);
                                    });
                                    return record;
                                });

                                const pager = wrapper.querySelector('.ant-pagination');
                                const active = wrapper.querySelector('.ant-pagination-item-active');
                                const currentPage = active ? Number(clean(active.innerText)) || 1 : 1;
                                const totalText = clean(wrapper.querySelector('.ant-pagination-total-text')?.innerText);
                                const totalMatch = totalText.match(/(?:共)?\\s*(\\d+)\\s*条/);
                                const total = totalMatch ? Number(totalMatch[1]) : null;
                                const sizeNode = wrapper.querySelector(
                                    '.ant-pagination-options-size-changer .ant-select-selection-selected-value'
                                ) || wrapper.querySelector('.ant-pagination-options-size-changer .ant-select-selection');
                                const sizeMatch = clean(sizeNode?.innerText || sizeNode?.getAttribute('title')).match(/(\\d+)/);
                                const pageSize = sizeMatch ? Number(sizeMatch[1]) : null;
                                const next = wrapper.querySelector('.ant-pagination-next');
                                const hasNext = !!next && !next.classList.contains('ant-pagination-disabled')
                                    && !next.getAttribute('aria-disabled')?.includes('true');
                                const numbered = [...wrapper.querySelectorAll('.ant-pagination-item')]
                                    .map(item => Number(clean(item.innerText))).filter(Number.isFinite);
                                let totalPages = null;
                                if (!pager) totalPages = 1;
                                else if (total !== null && pageSize && pageSize > 0)
                                    totalPages = Math.max(1, Math.ceil(total / pageSize));
                                else if (!hasNext && currentPage === 1) totalPages = 1;
                                else if (!wrapper.querySelector('.ant-pagination-jump-last') && numbered.length)
                                    totalPages = Math.max(...numbered);
                                return {
                                    found: true,
                                    ready: !wrapper.querySelector('.ant-spin-spinning'),
                                    wrapper_index: wrapperIndex,
                                    columns,
                                    rows,
                                    pagination: {
                                        current_page: currentPage,
                                        page_size: pageSize,
                                        total,
                                        total_pages: totalPages,
                                        has_previous: currentPage > 1,
                                        has_next: hasNext
                                    }
                                };
                            }
                        }
                        return {found: false};
                    }""",
                    required_columns,
                )
            except PlaywrightError as exc:
                raise HTTPException(status_code=502, detail="读取批量处理结果表格失败：" + str(exc)[:300]) from exc

            if not result.get("found"):
                raise HTTPException(
                    status_code=404,
                    detail="未找到包含待处理文件原文件名、失败记录数和结果文件标识的批量处理结果表格。",
                )
            if not result.get("ready"):
                raise HTTPException(status_code=504, detail="批量处理结果表格仍在加载，暂时不能读取分页信息。")
            return result

        # 先读取本次查询结果的真实分页元数据。只有总页数大于 1 时才会触发翻页。
        result = await inspect_target_table()
        pagination = result.get("pagination") or {}
        total_pages = pagination.get("total_pages")
        if total_pages is None:
            raise HTTPException(
                status_code=502,
                detail="批量处理结果列表存在分页，但无法可靠识别总页数；为避免漏读数据，已停止读取。",
            )
        if total_pages > 500:
            raise HTTPException(status_code=400, detail=f"查询结果共 {total_pages} 页，超过单次安全上限 500 页。")

        if page is not None:
            if page < 1:
                raise HTTPException(status_code=400, detail="指定页码必须大于或等于 1。")
            if page > total_pages:
                raise HTTPException(
                    status_code=400,
                    detail=f"本次查询实际只有 {total_pages} 页，不能读取第 {page} 页。",
                )

            while pagination.get("current_page", 1) != page:
                current_page = pagination.get("current_page", 1)
                direction = "next" if current_page < page else "prev"
                wrapper = frame.locator(".ant-table-wrapper:visible").nth(result["wrapper_index"])
                pager_button = wrapper.locator(
                    f".ant-pagination-{direction}:visible"
                )
                if await pager_button.count() != 1:
                    raise HTTPException(
                        status_code=502,
                        detail=f"批量处理结果列表无法从第 {current_page} 页切换到第 {page} 页。",
                    )
                button_class = (await pager_button.get_attribute("class")) or ""
                if "ant-pagination-disabled" in button_class:
                    raise HTTPException(
                        status_code=502,
                        detail=f"批量处理结果列表第 {current_page} 页的翻页按钮已禁用，无法到达第 {page} 页。",
                    )

                await wait_between_actions()
                await pager_button.click(timeout=settings.browser_timeout_ms)
                expected_page = current_page + (1 if direction == "next" else -1)
                await wait_for_pagination_settled(
                    frame,
                    expected_page,
                    required_columns=required_columns,
                )
                result = await inspect_target_table()
                pagination = result.get("pagination") or {}
                if pagination.get("current_page") != expected_page:
                    raise HTTPException(
                        status_code=502,
                        detail=(
                            f"请求读取第 {expected_page} 页，但批量处理结果表格实际页码为 "
                            f"{pagination.get('current_page')}；已停止，避免混入旧页数据。"
                        ),
                    )
                # 每次翻页后重新核对总页数，防止查询结果更新或分页元数据变化。
                if pagination.get("total_pages") != total_pages:
                    raise HTTPException(
                        status_code=502,
                        detail="翻页过程中批量处理结果总页数发生变化，已停止读取，请重新执行查询。",
                    )

        return {
            "url": page_obj.url.split("?", 1)[0].split("#", 1)[0],
            "frame": "adcesop",
            "columns": result["columns"],
            "rows": result["rows"],
            "row_count": len(result["rows"]),
            "pagination": result["pagination"],
            "message": (
                f"已根据本次查询实际总页数 {total_pages} 页读取批量处理结果；"
                "仅在总页数大于 1 且目标页不等于当前页时才执行翻页。"
            ),
        }
