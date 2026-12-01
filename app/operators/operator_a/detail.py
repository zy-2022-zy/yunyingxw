"""运营商 A：detail 自动化能力。"""

"""运营商 A 的页面自动化辅助能力；本模块不注册 HTTP 路由。"""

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





async def wait_for_application_list_settled(frame, page_obj, expected_port: str | None = None):
    """等待申请列表及筛选控件恢复，并要求表格业务数据连续稳定。"""
    started = asyncio.get_running_loop().time()
    previous = None
    stable_samples = 0
    stable_since = None
    timeout_ms = settings.browser_timeout_ms
    while (asyncio.get_running_loop().time() - started) * 1000 < timeout_ms:
        try:
            snapshot = await frame.evaluate(
                """(expectedPort) => {
                    const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                    const visible = element => {
                        if (!element) return false;
                        const style = getComputedStyle(element);
                        const rect = element.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                    };
                    const form = [...document.querySelectorAll('form.ant-form.ant-form-vertical')].find(visible);
                    const datePicker = document.querySelector('#cardinformation_applyDate');
                    if (!form || !visible(datePicker)) return null;
                    const portItem = [...form.querySelectorAll('.ant-form-item')].find(item =>
                        clean(item.querySelector('.ant-form-item-label')?.innerText).replace(/[：:]$/, '') === '端口号'
                    );
                    const portInput = portItem?.querySelector('input');
                    if (!portInput || !visible(portInput) || portInput.disabled) return null;
                    const wrapper = [...document.querySelectorAll('.ant-table-wrapper')].find(visible);
                    if (!wrapper || wrapper.querySelector('.ant-spin-spinning')) return null;
                    const table = [...wrapper.querySelectorAll('table')].find(item => {
                        const head = clean(item.querySelector('thead tr:last-child')?.innerText);
                        return head.includes('接入端口号') && head.includes('申请时间') && head.includes('申请状态');
                    });
                    if (!table) return null;
                    const rows = [...table.querySelectorAll('tbody tr')].filter(visible)
                        .filter(row => !row.classList.contains('ant-table-placeholder'));
                    const rowData = rows.map(row => [...row.querySelectorAll(':scope > td')].map(cell => clean(cell.innerText)).join('|'));
                    if (expectedPort && rows.length && !rows.some(row => [...row.querySelectorAll(':scope > td')].some(cell => clean(cell.innerText) === expectedPort))) return null;
                    return {fingerprint: clean(table.querySelector('thead')?.innerText) + '::' + rowData.join('\\n') + '::' + clean(wrapper.querySelector('.ant-pagination-total-text')?.innerText)};
                }""",
                expected_port,
            )
        except PlaywrightError:
            snapshot = None
        fingerprint = snapshot.get("fingerprint") if snapshot else None
        if fingerprint:
            if fingerprint == previous:
                stable_samples += 1
            else:
                previous = fingerprint
                stable_samples = 1
                stable_since = asyncio.get_running_loop().time()
            elapsed = (asyncio.get_running_loop().time() - stable_since) * 1000 if stable_since else 0
            if stable_samples >= 3 and elapsed >= 700:
                return
        else:
            previous = None
            stable_samples = 0
            stable_since = None
        await page_obj.wait_for_timeout(250)
    raise HTTPException(
        status_code=504,
        detail=("返回后申请列表、查询控件或表格数据未能稳定" +
                (f"（目标端口：{expected_port}）" if expected_port else "") + "，已停止后续查询。"),
    )

async def read_product_application_detail_fields(frame):
    """从详情页描述表格中按字段名称读取错误码和报备标志。"""
    return await frame.evaluate(
        """() => {
            const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
            const visible = element => {
                const style = getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' &&
                    rect.width > 0 && rect.height > 0;
            };
            const findContentCell = label => {
                const labelCell = label.closest('td');
                const labelRow = labelCell?.closest('tr');
                if (!labelCell || !labelRow) return null;

                // 优先找同一行标签单元格后面的内容单元格。
                let sibling = labelCell.nextElementSibling;
                while (sibling) {
                    if (sibling.querySelector('.ant-descriptions-item-content')) return sibling;
                    sibling = sibling.nextElementSibling;
                }

                // 垂直布局中，标签行与内容行分开，按列位置对应；
                // 必须确认目标单元格里确实存在 content 节点，不能把下一行的标签误当成值。
                const index = [...labelRow.children].indexOf(labelCell);
                const nextRow = labelRow.nextElementSibling;
                const candidate = nextRow?.children?.[index] || null;
                if (candidate?.querySelector('.ant-descriptions-item-content')) return candidate;
                return labelCell.querySelector('.ant-descriptions-item-content') ? labelCell : null;
            };
            const readField = name => {
                const labels = [...document.querySelectorAll('.ant-descriptions-item-label')]
                    .filter(visible)
                    .filter(element => clean(element.innerText) === name);
                if (labels.length !== 1) {
                    return {value: null, matches: labels.length};
                }
                const valueCell = findContentCell(labels[0]);
                const content = valueCell?.querySelector('.ant-descriptions-item-content');
                if (!content) {
                    return {value: null, matches: 1, content_found: false};
                }
                // antd 会把完整文本放进单元格内元素的 title 属性；可见文本可能因
                // 省略号或换行被截断，因此同时读取 title，取更完整的那个作为值。
                const inner_text = clean(content.innerText);
                const titled = content.querySelector('[title]');
                const title_text = titled ? clean(titled.getAttribute('title') || '') : '';
                const value = title_text.length >= inner_text.length ? title_text : inner_text;
                return {value, matches: 1, content_found: true};
            };
            return {
                error_code: readField('错误码'),
                report_flag: readField('报备标志'),
                report_time: readField('报备时间')
            };
        }"""
    )

async def open_read_and_return_product_application_detail(
    page_obj, frame, access_port: str
):
    """按端口号关联普通数据列与固定操作列，打开详情读取错误字段后返回列表。"""
    # 先在所有可见表格行中按端口号找到数据行。固定列与普通列可能是两个独立 table，
    # 固定列行有时不带 ant-table-row 类，因此这里不限定该 class。
    visible_rows = frame.locator("tr:visible")
    matching_row_keys = []
    fallback_rows = []

    for row_index in range(await visible_rows.count()):
        row = visible_rows.nth(row_index)
        cells = row.locator(":scope > td")
        cell_values = []
        for cell_index in range(await cells.count()):
            cell_values.append(
                re.sub(r"\s+", " ", (await cells.nth(cell_index).inner_text()).strip())
            )
        if access_port not in cell_values:
            continue

        row_key = await row.get_attribute("data-row-key")
        if row_key:
            if row_key not in matching_row_keys:
                matching_row_keys.append(row_key)
        else:
            fallback_rows.append(row)

    # 操作入口在部分页面中是纯 span/div 文本，并非 button、a 或 role=button。
    # 因此直接在同 data-row-key 的固定列行中查找精确文本“详情”。
    candidate_rows = []
    for row_key in matching_row_keys:
        linked_rows = frame.locator(f'tr[data-row-key="{row_key}"]:visible')
        for linked_index in range(await linked_rows.count()):
            candidate_rows.append(linked_rows.nth(linked_index))
    candidate_rows.extend(fallback_rows)

    matching_detail_buttons = []
    for candidate_row in candidate_rows:
        detail_texts = candidate_row.get_by_text("详情", exact=True)
        for detail_index in range(await detail_texts.count()):
            detail = detail_texts.nth(detail_index)
            if not await detail.is_visible():
                continue
            label = re.sub(r"\s+", "", (await detail.inner_text()).strip())
            if label == "详情":
                matching_detail_buttons.append(detail)

    # 固定列可能存在重复渲染，按 DOM 节点路径去重。
    unique_detail_buttons = []
    seen_paths = set()
    for button in matching_detail_buttons:
        path = await button.evaluate(
            """element => {
                const parts = [];
                let node = element;
                while (node && node.nodeType === 1) {
                    let index = 0;
                    for (let sibling = node.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
                        if (sibling.tagName === node.tagName) index++;
                    }
                    parts.unshift(node.tagName + ':' + index);
                    node = node.parentElement;
                }
                return parts.join('/');
            }"""
        )
        if path not in seen_paths:
            seen_paths.add(path)
            unique_detail_buttons.append(button)
    matching_detail_buttons = unique_detail_buttons

    if len(matching_detail_buttons) != 1:
        raise HTTPException(
            status_code=422,
            detail=(
                f"端口号 {access_port} 对应的列表行无法唯一定位“详情”入口，"
                f"匹配到 {len(matching_detail_buttons)} 个。"
            ),
        )

    await wait_between_actions()
    await matching_detail_buttons[0].click(timeout=settings.browser_timeout_ms)

    detail_error = None
    fields = {}
    try:
        # 等待详情描述区域就绪：错误码字段及其内容必须真实存在，
        # 同时排除详情区域仍在转圈/骨架屏的情况。
        await frame.wait_for_function(
            """() => {
                const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                const visible = element => {
                    const style = getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        rect.width > 0 && rect.height > 0;
                };
                const findContentCell = label => {
                    const cell = label.closest('td');
                    const row = cell?.closest('tr');
                    if (!cell || !row) return null;
                    let sibling = cell.nextElementSibling;
                    while (sibling) {
                        if (sibling.querySelector('.ant-descriptions-item-content')) return sibling;
                        sibling = sibling.nextElementSibling;
                    }
                    const index = [...row.children].indexOf(cell);
                    const candidate = row.nextElementSibling?.children?.[index] || null;
                    if (candidate?.querySelector('.ant-descriptions-item-content')) return candidate;
                    return cell.querySelector('.ant-descriptions-item-content') ? cell : null;
                };
                const labels = [...document.querySelectorAll('.ant-descriptions-item-label')]
                    .filter(visible);
                const errorLabels = labels.filter(item => clean(item.innerText) === '错误码');
                const reportLabels = labels.filter(item => clean(item.innerText) === '报备标志');
                if (errorLabels.length !== 1 || reportLabels.length !== 1) return false;
                const errorContent = findContentCell(errorLabels[0])
                    ?.querySelector('.ant-descriptions-item-content');
                const reportContent = findContentCell(reportLabels[0])
                    ?.querySelector('.ant-descriptions-item-content');
                if (!errorContent || !clean(errorContent.innerText)) return false;
                if (!reportContent) return false;

                const detailRoot = errorLabels[0].closest('.ant-descriptions');
                if (!detailRoot || !visible(detailRoot)) return false;
                const busyRoot = detailRoot.closest(
                    '.ant-spin-nested-loading, .ant-modal-body, .ant-drawer-body, .ant-card'
                ) || detailRoot.parentElement;
                if (busyRoot?.querySelector('.ant-spin-spinning, .ant-skeleton')) return false;
                return true;
            }""",
            timeout=settings.browser_timeout_ms,
        )

        # 页面就绪后，连续采样详情区域的完整文本；内容连续 4 次一致才认为渲染结束。
        previous_snapshot = None
        stable_reads = 0
        max_polls = max(12, min(60, settings.browser_timeout_ms // 500))
        for _ in range(max_polls):
            fields = await read_product_application_detail_fields(frame)
            current_error = (fields.get("error_code") or {}).get("value") or ""
            snapshot = await frame.locator(".ant-descriptions:visible").filter(
                has=frame.locator(".ant-descriptions-item-label").filter(has_text="错误码")
            ).first.inner_text()
            if current_error and (fields.get("error_code") or {}).get("content_found") and snapshot:
                if snapshot == previous_snapshot:
                    stable_reads += 1
                    if stable_reads >= 5:
                        break
                else:
                    stable_reads = 0
                previous_snapshot = snapshot
            else:
                stable_reads = 0
                previous_snapshot = None
            await page_obj.wait_for_timeout(500)
        else:
            raise PlaywrightError("详情页面内容在等待时间内未稳定，未读取错误码。")
    except Exception as exc:
        detail_error = f"详情页面渲染或字段读取失败：{str(exc)[:300]}"

    error_info = fields.get("error_code") or {}
    report_info = fields.get("report_flag") or {}
    error_code = error_info.get("value")
    report_flag = report_info.get("value")

    # 详情页可能是独立页面，也可能是弹窗/抽屉；优先点击明确的返回入口。
    return_controls = []
    candidates = frame.locator("button:visible, a:visible, [role='button']:visible")
    for index in range(await candidates.count()):
        candidate = candidates.nth(index)
        label = re.sub(r"\s+", "", (await candidate.inner_text()).strip())
        if "返回" in label:
            return_controls.append(candidate)

    if len(return_controls) == 1:
        await wait_between_actions()
        await return_controls[0].click(timeout=settings.browser_timeout_ms)
    else:
        close_controls = frame.locator(
            ".ant-modal-close:visible, .ant-drawer-close:visible"
        )
        if await close_controls.count() == 1:
            await wait_between_actions()
            await close_controls.click(timeout=settings.browser_timeout_ms)
        else:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"端口号 {access_port} 的详情已打开，但未找到唯一的“返回”按钮，"
                    "也未找到可唯一关闭的详情弹窗/抽屉；为避免误操作，已停止后续详情处理。"
                ),
            )

    try:
        await wait_for_application_list_settled(frame, page_obj)
    except HTTPException as exc:
        raise HTTPException(
            status_code=504,
            detail=f"端口号 {access_port} 详情读取后未能完整恢复产品订购申请列表：{exc.detail}",
        ) from exc

    if detail_error:
        raise HTTPException(status_code=422, detail=f"端口号 {access_port}：{detail_error}")
    if error_info.get("matches") != 1:
        raise HTTPException(
            status_code=422,
            detail=f"端口号 {access_port} 的详情页未能唯一定位“错误码”字段。",
        )
    if report_info.get("matches") != 1:
        raise HTTPException(
            status_code=422,
            detail=f"端口号 {access_port} 的详情页未能唯一定位“报备标志”字段。",
        )
    if not error_code:
        raise HTTPException(
            status_code=422,
            detail=f"端口号 {access_port} 的详情页“错误码”内容为空。",
        )

    await page_obj.wait_for_timeout(250)
    report_time = (fields.get("report_time") or {}).get("value") or ""
    return {
        "错误码": error_code,
        "报备标志": report_flag or "",
        "报备时间": report_time,
    }
