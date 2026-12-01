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



async def find_unique_visible_text(page, text):
    """跨主页面和所有 Frame 查找唯一可见的精确文本，避免误点重复入口。"""
    matches = []
    for frame in page.frames:
        try:
            locator = frame.get_by_text(text, exact=True)
            count = await locator.count()
            for index in range(count):
                item = locator.nth(index)
                if await item.is_visible():
                    matches.append((frame, item))
        except PlaywrightError:
            continue
    if len(matches) == 1:
        return matches[0]
    return None, len(matches)

async def click_visible_return_button(page) -> bool:
    """点击当前唯一可见的“返 回”按钮，从业务子页面回到“我的产品”功能列表。

    订购关系管理、产品订购申请等子页面停留时，功能入口文本不可见，
    需要先返回列表。跨 Frame 只有一个可见“返 回”按钮时才点击。
    """
    matches = []
    for frame in page.frames:
        try:
            buttons = frame.locator("button:visible").filter(has_text=re.compile(r"返\s*回"))
            count = await buttons.count()
            for index in range(count):
                item = buttons.nth(index)
                if await item.is_visible():
                    matches.append(item)
        except PlaywrightError:
            continue
    if len(matches) != 1:
        return False
    await matches[0].click(timeout=settings.browser_timeout_ms)
    await wait_between_actions()
    return True

async def open_my_products_entry(page, timeout_ms: int, entry_text: str):
    """从主页面左侧菜单进入“我的产品”，再打开指定的子入口页面。

    DOM 已确认“我的产品”是主页面中的 Ant Design 菜单 li，且具有稳定的 title 属性。
    子入口文本必须全页面唯一可见才点击，避免误选。
    若“我的产品”停留在其他功能子页面（如订购关系管理），先点击“返 回”回到列表。
    """
    my_products = page.locator('li.ant-menu-item[title="我的产品"]')
    await my_products.first.wait_for(state="visible", timeout=timeout_ms)
    my_products_count = await my_products.count()
    if my_products_count != 1:
        return False, f"主页面中找到 {my_products_count} 个“我的产品”菜单项，无法安全确定点击目标。"

    await my_products.click(timeout=timeout_ms)
    await wait_between_actions()

    # 点击菜单后业务内容可能异步加载到 Frame，继续跨 Frame 等待目标入口。
    # 入口迟迟不出现时，通常是停留在其他功能子页面，点一次“返 回”回到列表。
    deadline_ms = 25_000
    elapsed_ms = 0
    return_clicked = False
    while elapsed_ms < deadline_ms:
        target_frame, target = await find_unique_visible_text(page, entry_text)
        if target_frame is not None:
            await wait_between_actions()
            await target.click(timeout=timeout_ms)
            return True, f"已点击主页面“我的产品”，并打开“{entry_text}”。"
        if target > 1:
            return False, f"“{entry_text}”出现多个匹配入口，暂未点击，避免误选。"
        if not return_clicked and elapsed_ms >= 3_000:
            if await click_visible_return_button(page):
                return_clicked = True
        await page.wait_for_timeout(500)
        elapsed_ms += 500

    # 将实际页面状态带回接口响应，便于下一轮根据真实页面结构定位，
    # 不输出 URL 查询参数，避免泄露会话信息。
    frame_summary = []
    for frame in page.frames:
        try:
            text = (await frame.locator("body").inner_text(timeout=2_000)).strip()
            frame_summary.append(f"{frame.name or '主页面'}: {text[:180]}")
        except PlaywrightError:
            frame_summary.append(frame.name or "页面 Frame")
    summary = "；".join(frame_summary)[:700]
    return False, f"已点击“我的产品”，但等待 25 秒仍未找到“{entry_text}”入口。当前页面内容：{summary}"

async def login_to_operator_system(page, url: str, username: str, password: str):
    """统一登录入口：打开目标运营商地址，必要时填写账号密码并等待登录结果。"""
    parsed_url = urlsplit(url.strip())
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise HTTPException(status_code=400, detail="url 必须是有效的 http 或 https 地址。")

    await page.goto(
        url.strip(),
        wait_until="domcontentloaded",
        timeout=settings.browser_timeout_ms,
    )

    if "login" in page.url.lower():
        await page.locator("#loginNumber").wait_for(
            state="visible", timeout=settings.browser_timeout_ms
        )
        await page.locator("#loginNumber").fill(username)
        await wait_between_actions()
        await page.locator("#password").fill(password)
        await wait_between_actions()
        await page.locator('button[type="submit"]').click()
        try:
            await page.wait_for_url(
                lambda current_url: "login" not in str(current_url).lower(),
                timeout=15_000,
            )
        except PlaywrightError:
            # 登录失败会在下面统一判断；部分系统登录后不改变 URL，不能只依赖 URL 等待。
            pass

    if "login" in page.url.lower():
        raise HTTPException(
            status_code=401,
            detail="登录未成功，页面仍停留在登录页；请检查账号或完成页面验证。",
        )

async def open_product_order_application(page, timeout_ms: int):
    """从主页面左侧菜单进入“我的产品”，再打开“产品订购申请”。"""
    return await open_my_products_entry(page, timeout_ms, "产品订购申请")

    # 将实际页面状态带回接口响应，便于下一轮根据真实页面结构定位，
    # 不输出 URL 查询参数，避免泄露会话信息。
    frame_summary = []
    for frame in page.frames:
        try:
            text = (await frame.locator("body").inner_text(timeout=2_000)).strip()
            frame_summary.append(f"{frame.name or '主页面'}: {text[:180]}")
        except PlaywrightError:
            frame_summary.append(frame.name or "页面 Frame")
    summary = "；".join(frame_summary)[:700]
    return False, f"已点击“我的产品”，但等待 25 秒仍未找到“产品订购申请”入口。当前页面内容：{summary}"

async def find_adcesop_frame_with_columns(page, required_texts, timeout_ms: int = 20_000):
    """识别当前可见且包含指定关键文本的业务 Frame（/adcesop，且所在 Tab 处于激活状态）。"""
    elapsed = 0
    while elapsed <= timeout_ms:
        for frame in list(page.frames):
            if "/adcesop" not in frame.url:
                continue
            try:
                element = await frame.frame_element()
                if not await element.is_visible():
                    continue
                active = await element.evaluate("""el => {
                    let n=el;
                    while(n && n!==document.body) {
                        if(n.classList && [...n.classList].some(x=>x.includes('tabpane')))
                            return n.classList.contains('ant-tabs-tabpane-active') &&
                                !n.classList.contains('ant-tabs-tabpane-hidden');
                        n=n.parentElement;
                    }
                    return true;
                }""")
                if not active:
                    continue
                body = await frame.locator("body").inner_text(timeout=1_500)
                if all(x in body for x in required_texts):
                    return frame
            except PlaywrightError:
                continue
        if elapsed >= timeout_ms:
            break
        await page.wait_for_timeout(500)
        elapsed += 500
    return None

async def find_product_application_frame(page, timeout_ms: int = 20_000):
    """识别当前可见的产品订购申请列表 Frame。"""
    return await find_adcesop_frame_with_columns(
        page, ("接入端口号", "申请时间", "申请状态"), timeout_ms
    )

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
                const active=wrapper.querySelector('.ant-pagination-item-active');
                const current=active?Number(clean(active.innerText))||1:1;
                const totalText=clean(wrapper.querySelector('.ant-pagination-total-text')?.innerText);
                const m=totalText.match(/(?:共)?\\s*(\\d+)\\s*条/), total=m?Number(m[1]):null;
                const sizeText=clean(wrapper.querySelector('.ant-pagination-options-size-changer .ant-select-selection-selected-value')?.innerText||wrapper.querySelector('.ant-pagination-options-size-changer .ant-select-selection')?.innerText);
                const sm=sizeText.match(/(\\d+)/), size=sm?Number(sm[1]):rows.length;
                const pages=total!==null&&size>0?Math.ceil(total/size):current;
                return {found:true,columns,rows,pagination:{current_page:current,page_size:size,total,total_pages:Math.max(1,pages)}};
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

async def read_all_visible_table_pages(frame, page_obj, required_columns, not_found_detail, max_pages: int = 500):
    first = await read_visible_table(frame, required_columns, not_found_detail)
    total_pages = (first.get("pagination") or {}).get("total_pages") or 1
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
        try:
            await frame.wait_for_function("""({expected,previous,required})=>{
                const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                for(const w of document.querySelectorAll('.ant-table-wrapper')){
                    const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return required.every(x=>h.includes(x))});
                    if(!t||w.querySelector('.ant-spin-spinning'))continue;
                    const a=w.querySelector('.ant-pagination-item-active');
                    if(a&&a.textContent.trim()===String(expected)&&clean(t.innerText)!==previous)return true;
                } return false;
            }""",arg={"expected":target,"previous":previous,"required":required_columns},timeout=settings.browser_timeout_ms)
            await page_obj.wait_for_timeout(350)
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail=f"第 {target} 页翻页后未确认新数据加载完成，已停止读取。") from exc
        result=await read_visible_table(frame, required_columns, not_found_detail)
        if (result.get("pagination") or {}).get("current_page")!=target:
            raise HTTPException(status_code=502,detail=f"请求读取第 {target} 页，但当前页码不一致。")
        if result["columns"]!=columns:
            raise HTTPException(status_code=502,detail=f"第 {target} 页表头发生变化，已停止汇总。")
        rows=result["rows"]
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

def safe_original_name(raw: str | None, fallback: str) -> str:
    """保留上游原始文件名并去掉路径和非法字符；弹窗和业务列表会展示该文件名。"""
    name = Path(raw or "").name.strip()
    name = "".join(ch for ch in name if ch not in '\\/:*?"<>|\r\n\t')
    name = name.strip()
    return (name[:120]) if name else fallback

async def find_product_order_frame(page, timeout_ms: int = 20_000):
    """等待并识别产品订购申请页面的可见业务 Frame。

    点击“产品订购申请”后，外层菜单会先完成切换，/adcesop iframe 内的
    React 页面可能稍后才渲染导入按钮。这里不能只扫描一次，否则会把正常的
    页面加载时差误判为“未找到 iframe”。
    """
    deadline_ms = max(5_000, min(timeout_ms, 30_000))
    elapsed_ms = 0
    last_candidates = []

    while elapsed_ms <= deadline_ms:
        last_candidates = []
        for frame in list(page.frames):
            if "/adcesop" not in frame.url:
                continue
            try:
                iframe_element = await frame.frame_element()
                if not await iframe_element.is_visible():
                    continue

                # 保留原有业务入口和角色定位，不改变已经实现的导入点击流程；
                # 只允许当前可见 Frame 中唯一且可见的入口作为命中条件。
                entry = frame.get_by_role("button", name="批量导入订购申请")
                entry_count = await entry.count()
                visible_entries = 0
                for index in range(entry_count):
                    if await entry.nth(index).is_visible():
                        visible_entries += 1

                if visible_entries == 1:
                    return frame

                body_text = (await frame.locator("body").inner_text(timeout=1_000)).strip()
                last_candidates.append({
                    "frame": frame.name or "adcesop",
                    "url": frame.url.split("?", 1)[0].split("#", 1)[0],
                    "button_count": entry_count,
                    "visible_button_count": visible_entries,
                    "body_preview": body_text[:160],
                })
            except PlaywrightError:
                continue

        if elapsed_ms >= deadline_ms:
            break
        await page.wait_for_timeout(500)
        elapsed_ms += 500

    # 不输出完整 URL 或页面源码，避免把会话参数带入错误响应。
    if last_candidates:
        summaries = [
            f"{item['frame']}：按钮总数 {item['button_count']}，可见 {item['visible_button_count']}，页面内容 {item['body_preview']}"
            for item in last_candidates
        ]
        page._product_order_frame_diagnostic = "；".join(summaries)[:700]
    else:
        page._product_order_frame_diagnostic = "等待期间未发现可见的 /adcesop iframe。"
    return None

async def find_batch_result_frame(page):
    """只定位当前激活的“批量处理结果查询”标签页中的结果列表 Frame。"""
    required_headers = ("待处理文件原文件名", "状态", "状态时间", "结果文件标识")

    # 主页面标签栏是当前业务视图的权威状态，不能仅凭 Frame URL 或残留内容判断。
    active_tab = page.locator(".ant-tabs-tab-active")
    try:
        active_count = await active_tab.count()
        active_tab_texts = []
        for index in range(active_count):
            try:
                active_tab_texts.append((await active_tab.nth(index).inner_text()).strip())
            except PlaywrightError:
                continue
        if active_count and not any("批量处理结果查询" in text for text in active_tab_texts):
            return None
    except PlaywrightError:
        return None

    for frame in page.frames:
        if "/adcesop" not in frame.url:
            continue
        try:
            iframe_element = await frame.frame_element()
            if not await iframe_element.is_visible():
                continue

            # 排除被 Ant Design 隐藏的历史标签页内容，即使其 iframe 仍保留旧 DOM。
            tab_state = await iframe_element.evaluate(
                """el => {
                    let node = el;
                    while (node && node !== document.body) {
                        if (node.classList && [...node.classList].some(c => c.includes('tabpane'))) {
                            return node.classList.contains('ant-tabs-tabpane-active') &&
                                !node.classList.contains('ant-tabs-tabpane-hidden');
                        }
                        node = node.parentElement;
                    }
                    return true;
                }"""
            )
            if not tab_state:
                continue

            body_text = await frame.locator("body").inner_text(timeout=2_000)
            if not all(header in body_text for header in required_headers):
                continue
            table = frame.locator(".ant-table-wrapper table:visible, table:visible")
            if await table.count() == 0:
                continue
            return frame
        except PlaywrightError:
            continue
    return None

async def open_batch_result_query_tab(page, timeout_ms: int) -> tuple[bool, str]:
    """点击主页面左侧菜单“批量处理结果查询”，打开对应标签页。

    该菜单是主页面中的 Ant Design 菜单项，具有稳定的 title 属性。
    """
    menu = page.locator('li.ant-menu-item[title="批量处理结果查询"]')
    try:
        await menu.first.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightError:
        return False, "主页面左侧菜单中未找到“批量处理结果查询”菜单项。"
    menu_count = await menu.count()
    if menu_count != 1:
        return False, f"“批量处理结果查询”菜单项匹配到 {menu_count} 个元素，避免误点已中止。"
    await menu.click(timeout=timeout_ms)
    await wait_between_actions()
    return True, "已点击左侧菜单“批量处理结果查询”。"

async def ensure_batch_result_frame(page, timeout_ms: int):
    """定位“批量处理结果查询”Frame；标签页未打开时自动点击左侧菜单打开。"""
    frame = await find_batch_result_frame(page)
    if frame is not None:
        return frame

    opened, message = await open_batch_result_query_tab(page, timeout_ms)
    if not opened:
        raise HTTPException(status_code=404, detail=message)

    # 菜单点击后标签页和业务 Frame 异步加载，轮询等待其就绪。
    deadline_ms = 15_000
    elapsed_ms = 0
    while elapsed_ms < deadline_ms:
        frame = await find_batch_result_frame(page)
        if frame is not None:
            return frame
        await page.wait_for_timeout(500)
        elapsed_ms += 500
    raise HTTPException(
        status_code=404,
        detail=f"已点击“批量处理结果查询”菜单，但等待 15 秒仍未找到可用的结果列表页面。菜单状态：{message}",
    )

async def submit_batch_import_popup(page, excel_path: Path, attachment_path: Path, timeout_ms: int):
    """在产品订购申请页面点击“批量导入订购申请”，上传 Excel 与附件并点击确认。

    页面结构来自 /api/page/dom 实测：
    - 业务内容在 /adcesop iframe 内，入口为文本“批量导入订购申请”的按钮；
    - 弹窗标题“批量新增产品订购申请”，内含两个 input[type=file]（Excel 在前、附件在后）；
    - 底部为“确 认”主按钮和“取 消”按钮。
    """
    frame = await find_product_order_frame(page, timeout_ms)
    if frame is None:
        diagnostic = getattr(page, "_product_order_frame_diagnostic", "")
        detail = "未找到包含唯一可见“批量导入订购申请”入口的业务 iframe（/adcesop）。"
        if diagnostic:
            detail += "页面诊断：" + diagnostic
        return False, detail

    # 1. 点击列表页的“批量导入订购申请”入口按钮。
    entry = frame.get_by_role("button", name="批量导入订购申请")
    try:
        await entry.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightError:
        return False, "产品订购申请列表页上未找到“批量导入订购申请”按钮。"
    entry_count = await entry.count()
    if entry_count != 1:
        return False, f"“批量导入订购申请”按钮匹配到 {entry_count} 个元素，避免误点已中止。"
    await entry.click(timeout=timeout_ms)
    await wait_between_actions()

    # 2. 等待“批量新增产品订购申请”弹窗出现；hash 类名不稳定，用标题文本定位。
    modal = frame.locator(".ant-modal", has=frame.get_by_text("批量新增产品订购申请", exact=True))
    try:
        await modal.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightError:
        return False, "点击入口按钮后未出现“批量新增产品订购申请”弹窗。"

    # 3. 填入两个文件：第一个是批量导入 Excel，第二个是附件。
    file_inputs = modal.locator('input[type="file"]')
    input_count = await file_inputs.count()
    if input_count < 2:
        return False, f"弹窗内只找到 {input_count} 个文件输入框，预期 2 个（Excel 和附件）。"
    try:
        await file_inputs.nth(0).set_input_files(str(excel_path), timeout=timeout_ms)
        await wait_between_actions()
        await file_inputs.nth(1).set_input_files(str(attachment_path), timeout=timeout_ms)
    except PlaywrightError as exc:
        return False, "向弹窗文件输入框写入文件失败：" + str(exc)[:300]

    # 4. 等待两个文件都上传完成：antd 的“未选择任何文件”提示消失、文件名出现在弹窗内。
    deadline_ms = 60_000
    elapsed_ms = 0
    while elapsed_ms < deadline_ms:
        modal_text = await modal.inner_text()
        if "未选择任何文件" not in modal_text:
            break
        await page.wait_for_timeout(500)
        elapsed_ms += 500
    else:
        return False, "等待 60 秒后弹窗仍显示“未选择任何文件”，文件可能上传失败。"

    # 确认弹窗中能同时看到两个文件名，避免只传成功一个就提交。
    if excel_path.name not in await modal.inner_text():
        return False, f"弹窗中未看到 Excel 文件名（{excel_path.name}），上传结果未知，已中止提交。"
    if attachment_path.name not in await modal.inner_text():
        return False, f"弹窗中未看到附件文件名（{attachment_path.name}），上传结果未知，已中止提交。"
    await wait_between_actions()

    # 5. 点击弹窗底部“确 认”按钮提交。
    confirm = modal.locator(".ant-modal-footer button", has_text="确 认")
    confirm_count = await confirm.count()
    if confirm_count != 1:
        return False, f"弹窗底部“确 认”按钮匹配到 {confirm_count} 个元素，避免误点已中止。"
    await confirm.click(timeout=timeout_ms)

    # 6. 等待弹窗关闭，并收集页面提示（成功或错误信息）。
    try:
        await modal.wait_for(state="hidden", timeout=30_000)
        closed = True
    except PlaywrightError:
        closed = False
    await page.wait_for_timeout(1_000)

    notice_texts = []
    notices = frame.locator(".ant-message-notice, .ant-modal-confirm")
    try:
        notice_count = await notices.count()
        for index in range(min(notice_count, 5)):
            text = (await notices.nth(index).inner_text()).strip()
            if text:
                notice_texts.append(text[:200])
    except PlaywrightError:
        pass

    if not closed:
        detail = "；".join(notice_texts) or "弹窗未关闭，可能存在校验错误。"
        return False, "点击确认后 30 秒弹窗仍未关闭：" + detail[:400]

    message = "已上传 Excel 与附件并点击确认，弹窗已关闭。"
    if notice_texts:
        message += "页面提示：" + "；".join(notice_texts)[:300]
    return True, message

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

        previous_text = await frame.locator(
            ".ant-table-wrapper:visible table:visible"
        ).first.inner_text()
        await wait_between_actions()
        await button.click(timeout=settings.browser_timeout_ms)
        expected = current_page + (1 if direction == "next" else -1)
        try:
            await frame.wait_for_function(
                """({expected, previousText}) => {
                    const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                    for (const wrapper of document.querySelectorAll('.ant-table-wrapper')) {
                        if (wrapper.querySelector('.ant-spin-spinning')) continue;
                        const active = wrapper.querySelector('.ant-pagination-item-active');
                        const table = [...wrapper.querySelectorAll('table')].find(item => {
                            const head = clean(item.querySelector('thead tr:last-child')?.innerText);
                            return head.includes('接入端口号') && head.includes('申请时间') && head.includes('申请状态');
                        });
                        if (active && Number(clean(active.innerText)) === expected &&
                            table && clean(table.innerText) !== previousText) return true;
                    }
                    return false;
                }""",
                arg={"expected": expected, "previousText": previous_text},
                timeout=settings.browser_timeout_ms,
            )
        except PlaywrightError as exc:
            raise HTTPException(
                status_code=504,
                detail=f"申请列表切换到第 {expected} 页后未确认新数据加载完成。",
            ) from exc
        await page_obj.wait_for_timeout(350)
        current_page = expected

def parse_error_code_text(raw: str) -> dict:
    """把详情页“错误码”的复合文本拆成错误码和失败原因。

    页面中的典型格式：“0:【风险库校验】企业证件为高风险企业证件，不允许录入，来源：集团管控”。
    只保留错误码编号和失败原因，来源等信息直接丢弃。
    格式不匹配时，错误码留空，原文整体作为失败原因保留。
    """
    text = re.sub(r"\s+", " ", (raw or "").strip())
    result = {"错误码": "", "失败原因": text}

    code_match = re.match(r"^(\S+?)\s*[:：]\s*(.*)$", text)
    reason = text
    if code_match and code_match.group(2):
        result["错误码"] = code_match.group(1)
        reason = code_match.group(2).strip()

    # 丢弃结尾的“，来源：xxx”片段，不单独输出也不保留在原因里。
    source_match = re.search(r"[，,、]\s*来源\s*[:：]\s*[^，,、]+$", reason)
    if source_match:
        reason = reason[: source_match.start()].strip().rstrip("，,、；;")
    result["失败原因"] = reason or text
    return result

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
        await frame.wait_for_function(
            """() => {
                const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                return [...document.querySelectorAll('.ant-table-wrapper')].some(wrapper => {
                    if (wrapper.querySelector('.ant-spin-spinning')) return false;
                    return [...wrapper.querySelectorAll('table')].some(table => {
                        const head = clean(table.querySelector('thead tr:last-child')?.innerText);
                        return head.includes('接入端口号') && head.includes('申请时间') && head.includes('申请状态');
                    });
                });
            }""",
            timeout=settings.browser_timeout_ms,
        )
    except PlaywrightError as exc:
        raise HTTPException(
            status_code=504,
            detail=f"端口号 {access_port} 详情读取后未能返回产品订购申请列表。",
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

async def _verify_port_status(port: str, relation_by_port: dict, application_by_port: dict) -> dict:
    """对单个导入成功的子项端口做最终状态核验。

    优先看订购关系管理的报备标志：报备成功即最终成功；
    否则到产品订购申请里看该端口号的申请状态：
    - 有草稿即申请失败（提取详情错误原因）；
    - 已审核通过但订购关系未显示报备成功，即运营商同步中（不能判成败，建议稍后复查）；
    - 其余无草稿情况即运营商审核中。
    """
    relation_rows = relation_by_port.get(port) or []
    relation_flags = sorted({r["报备标志"] for r in relation_rows if r["报备标志"]})

    if any(r["最终成功"] for r in relation_rows):
        return {
            "核验状态": "最终成功",
            "订购关系报备标志": "报备成功",
            "申请状态": "",
            "错误码": "",
            "错误原因": "",
            "核验说明": "订购关系管理中报备标志为“报备成功”，订单完成。",
        }

    application_rows = application_by_port.get(port) or []
    application_states = sorted({str(r.get("申请状态") or "").strip() for r in application_rows} - {""})

    draft_rows = [r for r in application_rows if str(r.get("申请状态") or "").strip() == "草稿"]
    if draft_rows:
        reasons = [            str(r.get("失败原因") or "").strip()
            for r in draft_rows
            if str(r.get("失败原因") or "").strip()
        ]
        codes = sorted({str(r.get("错误码") or "").strip() for r in draft_rows} - {""})
        read_failed = [r for r in draft_rows if str(r.get("详情读取状态") or "") == "失败"]
        if reasons:
            return {
                "核验状态": "申请失败",
                "订购关系报备标志": relation_flags[0] if relation_flags else "未找到记录",
                "申请状态": "草稿",
                "错误码": "；".join(codes),
                "错误原因": "；".join(dict.fromkeys(reasons)),
                "核验说明": "产品订购申请中存在草稿记录，错误原因来自申请详情页。",
            }
        detail_hint = f"；{len(read_failed)} 条草稿详情读取失败" if read_failed else ""
        return {
            "核验状态": "申请失败",
            "订购关系报备标志": relation_flags[0] if relation_flags else "未找到记录",
            "申请状态": "草稿",
            "错误码": "",
            "错误原因": f"存在草稿记录但未能提取到错误原因{detail_hint}",
            "核验说明": "产品订购申请中存在草稿记录，但详情错误原因未能读取。",
        }

    state_text = "、".join(application_states) if application_states else "未查询到申请记录"

    # 申请已审核通过但订购关系还没显示报备成功：结果在运营商内部同步中，
    # 此时尚不能判定最终成败，单独标记提醒，不建议直接当作成功或失败。
    if "审核通过" in application_states:
        return {
            "核验状态": "运营商同步中",
            "订购关系报备标志": relation_flags[0] if relation_flags else "未找到记录",
            "申请状态": "；".join(application_states),
            "错误码": "",
            "错误原因": "",
            "核验说明": "产品订购申请已审核通过，但订购关系管理尚未显示报备成功，运营商结果同步中，建议稍后复查订购关系管理。",
        }

    return {
        "核验状态": "运营商审核中",
        "订购关系报备标志": relation_flags[0] if relation_flags else "未找到记录",
        "申请状态": "；".join(application_states),
        "错误码": "",
        "错误原因": "",
        "核验说明": f"未出现草稿且尚未审核通过，运营商仍在审核（产品订购申请当前状态：{state_text}）。",
    }

def _excel_value_to_text(value):
    """将 Excel 单元格值转换为文本，避免端口号被格式化为科学计数法。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else format(value, ".15g")
    return str(value).strip()

def _parse_batch_result_excel(file_path: Path) -> dict:
    """解析批量处理结果 Excel：A/H/I/BD 列分别为客户名、接入端口、网关端口、错单原因。

    成功行：错单原因以“处理成功”开头（括号内可能附带预处理警告，仍属成功），
    或错单原因为空（导入成功时该列可为空）；
    失败行：错单原因含“导入失败”等其他内容，需要记录错单原因。
    """
    workbook = load_workbook(filename=file_path, data_only=True, read_only=False)
    try:
        worksheet = workbook[workbook.sheetnames[0]]
        success_details = []
        failure_details = []

        for row_number in range(2, worksheet.max_row + 1):
            customer_name = _excel_value_to_text(worksheet.cell(row=row_number, column=1).value)
            access_port = _excel_value_to_text(worksheet.cell(row=row_number, column=8).value)
            gateway_port = _excel_value_to_text(worksheet.cell(row=row_number, column=9).value)
            error_reason = re.sub(
                r"\s+", " ", _excel_value_to_text(worksheet.cell(row=row_number, column=56).value)
            ).strip()

            if not any((customer_name, access_port, gateway_port, error_reason)):
                continue

            detail = {
                "集团客户名称": customer_name,
                "接入端口号": access_port,
                "网关开通端口号": gateway_port,
            }
            if "处理成功" in error_reason or "导入成功" in error_reason or not error_reason:
                success_details.append(detail)
            else:
                failure_details.append({
                    **detail,
                    "错单原因": error_reason,
                })

        return {
            "成功数量": len(success_details),
            "失败数量": len(failure_details),
            "成功明细": success_details,
            "失败明细": failure_details,
        }
    finally:
        workbook.close()

def _to_nonnegative_int(value) -> int:
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0
