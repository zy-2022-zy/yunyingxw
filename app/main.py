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


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 服务启动时只初始化 Playwright，不主动启动或弹出 Chrome。
    await browser_manager.start(
        cdp_url=settings.browser_cdp_url,
        user_data_dir=settings.browser_user_data_dir,
    )
    yield
    await browser_manager.close()



app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)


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


async def ensure_customer_site_reachable(url: str, timeout_seconds: float = 5.0) -> None:
    """在启动 Chrome 前探测客户系统 URL 对应的主机端口是否可达。"""
    try:
        parsed_url = urlsplit(url.strip())
        if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
            raise ValueError("URL 必须是有效的 http 或 https 地址。")
        port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
        host = parsed_url.hostname
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout_seconds,
        )
    except (OSError, asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if isinstance(exc, asyncio.CancelledError):
            raise
        safe_target = f"{host}:{port}"
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时无法连接客户系统（{safe_target}）。"
                "请先连接对应客户的 VPN，确认内网可访问后再重试。"
            ),
        ) from exc
    finally:
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass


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


@app.get("/api/health")
async def health():
    """接口用途：供部署平台或上游 Agent 检查 FastAPI 服务是否正常运行。"""
    return {"ok": True, "service": settings.app_name}


@app.get("/api/browser/status")
async def get_browser_status():
    """接口用途：查看专用 Chrome/CDP 连接状态；不会主动启动浏览器。"""
    return browser_manager.status()


@app.post("/api/product-order/batch-import")
async def receive_batch_import_task(
    url: str = Form(..., min_length=1, description="运营商系统登录页或入口 URL。"),
    username: str = Form(..., min_length=1, max_length=100, description="运营商系统登录账号，仅用于本次任务。"),
    password: str = Form(..., min_length=1, description="运营商系统登录密码，仅用于本次任务，不保存。"),
    excel_file: UploadFile = File(..., description="批量导入 Excel 文件。"),
    attachment_file: UploadFile = File(..., description="业务附件文件。"),
):
    """接口用途：接收上游 Agent 传入的目标 URL、登录凭据和两个业务文件，暂存文件并打开目标登录页；
    登录后进入产品订购申请页面，点击“批量导入订购申请”，在弹窗中上传 Excel 与附件并点击确认。
    """
    parsed_url = urlsplit(url.strip())
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise HTTPException(status_code=400, detail="url 必须是有效的 http 或 https 地址。")

    # 上游暂不需要传 task_id，由服务端生成独立任务编号。
    task_id = uuid.uuid4().hex

    allowed_excel = {".xlsx", ".xls"}
    allowed_attachment = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar", ".jpg", ".jpeg", ".png"}
    excel_suffix = Path(excel_file.filename or "").suffix.lower()
    attachment_suffix = Path(attachment_file.filename or "").suffix.lower()
    if excel_suffix not in allowed_excel:
        raise HTTPException(status_code=400, detail="批量导入文件仅支持 .xlsx 或 .xls 格式。")
    if attachment_suffix not in allowed_attachment:
        raise HTTPException(status_code=400, detail="附件格式暂不支持，请使用 PDF、Office、压缩包或常见图片格式。")

    task_dir = Path(tempfile.gettempdir()) / "yunyingxw_tasks" / task_id
    task_dir.mkdir(parents=True, exist_ok=False)

    async def save_upload(upload: UploadFile, destination: Path) -> int:
        """分块保存上游文件并限制单个文件大小，避免一次性读入内存。"""
        max_file_size = 50 * 1024 * 1024
        total = 0
        try:
            with destination.open("wb") as output:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_file_size:
                        raise HTTPException(status_code=413, detail="单个上传文件不能超过 50 MB。")
                    output.write(chunk)
        finally:
            await upload.close()
        if total == 0:
            raise HTTPException(status_code=400, detail="不允许上传空文件。")
        return total

    try:
        # 保留原始文件名：弹窗与业务列表会按文件名展示“批量导入文件名”，改名会影响业务展示。
        excel_path = task_dir / safe_original_name(excel_file.filename, "批量导入" + excel_suffix)
        attachment_path = task_dir / safe_original_name(attachment_file.filename, "业务附件" + attachment_suffix)
        excel_size = await save_upload(excel_file, excel_path)
        attachment_size = await save_upload(attachment_file, attachment_path)

        # 保存不含账号密码和敏感 URL 参数的任务元数据，供后续网页上传阶段读取。
        task_metadata = {
            "task_id": task_id,
            "target_origin": parsed_url.scheme + "://" + parsed_url.netloc,
            "excel_filename": excel_file.filename,
            "attachment_filename": attachment_file.filename,
            "excel_size_bytes": excel_size,
            "attachment_size_bytes": attachment_size,
            "status": "files_received",
        }
        (task_dir / "task.json").write_text(
            json.dumps(task_metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 完整任务独占 task_lock，避免上传与查询并发使用同一个 Chrome 会话。
        async with browser_manager.task_lock:
            # 先探测客户内网端口；VPN 未连通时不启动 Chrome，也不进入登录流程。
            await ensure_customer_site_reachable(url)
            async with browser_manager.operation_lock:
                try:
                    page = await browser_manager.get_page(settings.browser_timeout_ms)
        
                    await login_to_operator_system(page, url, username, password)
        
                    opened, message = await open_product_order_application(
                        page, settings.browser_timeout_ms
                    )
                    if not opened:
                        raise HTTPException(status_code=502, detail=message)
        
                    submitted, upload_message = await submit_batch_import_popup(
                        page, excel_path, attachment_path, settings.browser_timeout_ms
                    )
                    if not submitted:
                        raise HTTPException(status_code=502, detail=upload_message)
                finally:
                    await browser_manager.close_browser()

        # 更新任务元数据状态，不保存账号密码；文件保留在本机暂存目录以便排查。
        task_metadata["status"] = "submitted"
        (task_dir / "task.json").write_text(
            json.dumps(task_metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 不返回本机绝对路径，也不保存账号密码。
        return {
            "task_id": task_id,
            "status": "submitted",
            "message": upload_message,
            "files": {
                "excel": {"filename": excel_file.filename, "size_bytes": excel_size},
                "attachment": {"filename": attachment_file.filename, "size_bytes": attachment_size},
            },
        }
    except HTTPException:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(status_code=502, detail="任务接收或页面准备失败：" + str(exc)[:400]) from exc
    except Exception:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise


@app.get("/api/page/dom")
async def get_page_dom(
    include_html: bool = Query(
        default=False,
        description="是否返回完整 HTML。完整 HTML 可能包含业务数据，默认关闭。",
    ),
):
    """接口用途：调试时读取当前页面及所有 Frame 的可见文本、交互元素和页面容器；不会读取输入框 value。"""
    from urllib.parse import urlsplit, urlunsplit

    def safe_frame_url(raw_url: str) -> str:
        # Frame URL 可能在 query/hash 中携带 token、operId 等会话参数，只返回来源和路径。
        try:
            parsed = urlsplit(raw_url)
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        except Exception:
            return raw_url.split("?", 1)[0].split("#", 1)[0]

    async with browser_manager.operation_lock:
        page = await browser_manager.get_page(settings.browser_timeout_ms)

        async def inspect_frame(frame):
            result = await frame.evaluate(
                """() => {
                    const cleanText = (value, limit = 180) =>
                        (value || '').replace(/\\s+/g, ' ').trim().slice(0, limit);
                    const visible = el => {
                        const style = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' &&
                            style.visibility !== 'hidden' &&
                            Number(style.opacity) !== 0 &&
                            rect.width > 0 && rect.height > 0;
                    };
                    const selectorFor = el => {
                        if (el.id) return '#' + CSS.escape(el.id);
                        const testId = el.getAttribute('data-testid');
                        if (testId) return '[data-testid="' + CSS.escape(testId) + '"]';
                        const parts = [];
                        let node = el;
                        while (node && node.nodeType === 1 && parts.length < 5) {
                            let part = node.tagName.toLowerCase();
                            const cls = [...node.classList].filter(Boolean).slice(0, 2);
                            if (cls.length) part += '.' + cls.map(c => CSS.escape(c)).join('.');
                            const parent = node.parentElement;
                            if (parent) {
                                const same = [...parent.children].filter(x => x.tagName === node.tagName);
                                if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
                            }
                            parts.unshift(part);
                            if (node.id) break;
                            node = parent;
                        }
                        return parts.join(' > ');
                    };
                    const describe = (el, index) => ({
                        index,
                        tag: el.tagName.toLowerCase(),
                        type: el.getAttribute('type'),
                        id: el.id || null,
                        name: el.getAttribute('name'),
                        class_name: cleanText(typeof el.className === 'string' ? el.className : ''),
                        role: el.getAttribute('role'),
                        text: cleanText(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title')),
                        aria_label: el.getAttribute('aria-label'),
                        title: el.getAttribute('title'),
                        href: el.tagName === 'A' ? el.getAttribute('href') : null,
                        placeholder: el.getAttribute('placeholder'),
                        disabled: Boolean(el.disabled),
                        visible: visible(el),
                        selector: selectorFor(el)
                    });

                    const candidates = [...document.querySelectorAll(
                        'a,button,input,textarea,select,[role="button"],[role="link"],[role="menuitem"],[role="tab"],[onclick],[tabindex]'
                    )].filter(visible);
                    const unique = [...new Set(candidates)];
                    const interactive = unique.slice(0, 400).map(describe);

                    const controls = [...document.querySelectorAll(
                        'input,textarea,select,button,[role="button"],[role="combobox"]'
                    )].map(describe).slice(0, 300);

                    const containers = [...document.querySelectorAll(
                        'main,article,section,[class*="card"],[class*="product"],[class*="item"],[class*="panel"],[role="main"]'
                    )].filter(visible).map((el, index) => ({
                        index,
                        tag: el.tagName.toLowerCase(),
                        id: el.id || null,
                        class_name: cleanText(typeof el.className === 'string' ? el.className : ''),
                        text: cleanText(el.innerText, 500),
                        selector: selectorFor(el)
                    })).filter(item => item.text).slice(0, 150);

                    const bodyText = document.body ? cleanText(document.body.innerText, 20000) : '';
                    return {
                        title: document.title || '',
                        document_ready_state: document.readyState,
                        body_text: bodyText,
                        visible_text_length: bodyText.length,
                        controls,
                        control_count: controls.length,
                        interactive_elements: interactive,
                        interactive_count: unique.length,
                        containers,
                        container_count: containers.length
                    };
                }"""
            )
            return {
                "frame_url": safe_frame_url(frame.url),
                "frame_name": frame.name,
                "title": result["title"],
                "document_ready_state": result["document_ready_state"],
                "body_text": result["body_text"],
                "visible_text_length": result["visible_text_length"],
                "controls": result["controls"],
                "control_count": result["control_count"],
                "interactive_elements": result["interactive_elements"],
                "interactive_count": result["interactive_count"],
                "containers": result["containers"],
                "container_count": result["container_count"],
                # 完整 HTML 仅在显式请求时返回；常规采集不会暴露原始页面源码。
                "html": await frame.content() if include_html else None,
            }

        frames = []
        for frame in page.frames:
            try:
                frames.append(await inspect_frame(frame))
            except PlaywrightError as exc:
                frames.append({
                    "frame_url": safe_frame_url(frame.url),
                    "frame_name": frame.name,
                    "controls": [],
                    "control_count": 0,
                    "interactive_elements": [],
                    "interactive_count": 0,
                    "containers": [],
                    "container_count": 0,
                    "body_text": "",
                    "html": None,
                    "error": str(exc)[:300],
                })

        main_frame = frames[0] if frames else None
        return {
            "url": safe_frame_url(page.url),
            "title": await page.title(),
            "frame_count": len(page.frames),
            "iframe_count": max(len(page.frames) - 1, 0),
            "frames": frames,
            "html_included": include_html,
            "html": main_frame["html"] if main_frame else None,
            "message": (
                "已读取当前页面及所有 Frame 的可见文本、控件、可交互元素和页面容器；不会读取输入框 value，Frame URL 中的查询参数和片段已脱敏。"
            ),
        }



@app.get("/api/page/table")
async def get_page_table(
    page: int | None = Query(
        default=None,
        ge=1,
        description="可选页码；不传时只读取当前页，不改变网页当前分页。",
    ),
):
    """接口用途：读取当前业务 Frame 中可见表格的数据；可选指定页码，为后续批量翻页读取预留能力。"""
    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        frame = await find_batch_result_frame(page_obj)
        if frame is None:
            raise HTTPException(status_code=404, detail="未找到可见的“批量处理结果查询”页面；已检查所有 /adcesop Frame 的页面表头。")

        # 默认不切换页面；只有明确传入 page 参数时才执行分页跳转。
        if page is not None:
            # Ant Design 分页器只显示部分页码；逐页点击上一页/下一页，
            # 因此即使目标页码暂时不在可见页码按钮中，也能读取几十页的数据。
            active_page = frame.locator(".ant-pagination-item-active")
            active_text = (await active_page.first.inner_text()).strip() if await active_page.count() else "1"
            try:
                current_page = int(active_text)
            except ValueError:
                current_page = 1

            # 防止错误页码导致大量无意义点击；真实总页数稍后也会由表格元数据返回。
            if page > 500:
                raise HTTPException(status_code=400, detail="单次指定页码不能超过 500。")

            while current_page != page:
                direction = "next" if current_page < page else "prev"
                pager_button = frame.locator(f".ant-pagination-{direction}")
                if await pager_button.count() != 1 or "ant-pagination-disabled" in (await pager_button.get_attribute("class") or ""):
                    raise HTTPException(
                        status_code=404,
                        detail=f"当前列表无法继续翻页，未能到达第 {page} 页；已停留在第 {current_page} 页。",
                    )
                # 先记录当前页数据指纹。Ant Design 页码高亮可能先于接口数据更新，
                # 因此不能只等待 active page 变化，否则会把上一页数据误认为目标页。
                previous_fingerprint = await frame.evaluate(
                    """() => {
                        const table = document.querySelector('.ant-table-wrapper');
                        if (!table) return '';
                        return [...table.querySelectorAll('tbody tr')]
                            .filter(row => row.getBoundingClientRect().width > 0)
                            .map(row => (row.innerText || '').replace(/\\s+/g, ' ').trim())
                            .join('\\n');
                    }"""
                )
                await wait_between_actions()
                await pager_button.click()
                expected_page = current_page + (1 if direction == "next" else -1)
                try:
                    await frame.wait_for_function(
                        """({expected, previous}) => {
                            const active = document.querySelector('.ant-pagination-item-active');
                            const table = document.querySelector('.ant-table-wrapper');
                            if (!active || active.textContent.trim() !== String(expected) || !table) return false;
                            // 等待本次表格请求完成，不能在 loading 状态时读取。
                            if (table.querySelector('.ant-spin-spinning')) return false;
                            const fingerprint = [...table.querySelectorAll('tbody tr')]
                                .filter(row => row.getBoundingClientRect().width > 0)
                                .map(row => (row.innerText || '').replace(/\\s+/g, ' ').trim())
                                .join('\\n');
                            return fingerprint !== previous;
                        }""",
                        arg={"expected": expected_page, "previous": previous_fingerprint},
                        timeout=settings.browser_timeout_ms,
                    )
                    # 给 React/Ant Design 一次短暂的渲染稳定时间，再核验页码。
                    await page_obj.wait_for_timeout(350)
                    settled_page = await frame.locator(".ant-pagination-item-active").inner_text()
                    if settled_page.strip() != str(expected_page):
                        raise PlaywrightError("分页状态在数据更新后发生变化")
                except PlaywrightError:
                    raise HTTPException(
                        status_code=504,
                        detail=f"已触发翻页，但等待第 {expected_page} 页的新数据加载完成超时；为避免返回上一页数据，本次不返回表格结果。",
                    )
                current_page = expected_page

        try:
            result = await frame.evaluate(
                """() => {
                    const visible = el => {
                        const style = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                            rect.width > 0 && rect.height > 0;
                    };
                    const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                    const tables = [...document.querySelectorAll('.ant-table-wrapper table, table')]
                        .filter(visible);
                    const table = tables[0];
                    if (!table) {
                        return {found: false, columns: [], rows: [], pagination: null};
                    }

                    const headerRow = table.querySelector('thead tr:last-child');
                    const headerCells = headerRow ? [...headerRow.querySelectorAll('th')] : [];
                    const columns = headerCells.map((cell, index) => clean(cell.innerText) || ('列_' + (index + 1)));
                    const bodyRows = [...table.querySelectorAll('tbody tr')]
                        .filter(visible)
                        .filter(row => !row.classList.contains('ant-table-placeholder'));
                    const rows = bodyRows.map(row => {
                        const cells = [...row.querySelectorAll(':scope > td')];
                        const values = cells.map(cell => clean(cell.innerText));
                        const record = {};
                        values.forEach((value, index) => {
                            const key = columns[index] || ('列_' + (index + 1));
                            record[key] = value;
                        });
                        return record;
                    });

                    const active = document.querySelector('.ant-pagination-item-active');
                    const currentPage = active ? Number(clean(active.innerText)) || 1 : 1;
                    const totalText = clean(document.querySelector('.ant-pagination-total-text')?.innerText);
                    const totalMatch = totalText.match(/(?:共)?\\s*(\\d+)\\s*条/);
                    const total = totalMatch ? Number(totalMatch[1]) : null;
                    const sizeText = clean(document.querySelector('.ant-pagination-options-size-changer .ant-select-selection-selected-value')?.innerText ||
                        document.querySelector('.ant-pagination-options-size-changer .ant-select-selection')?.innerText);
                    const sizeMatch = sizeText.match(/(\\d+)/);
                    const pageSize = sizeMatch ? Number(sizeMatch[1]) : rows.length;
                    const pageItems = [...document.querySelectorAll('.ant-pagination-item')]
                        .map(item => Number(item.getAttribute('title') || clean(item.innerText)))
                        .filter(number => Number.isInteger(number) && number > 0);
                    const lastVisiblePage = pageItems.length ? Math.max(...pageItems) : currentPage;
                    const totalPages = total !== null && pageSize > 0
                        ? Math.ceil(total / pageSize)
                        : lastVisiblePage;
                    return {
                        found: true,
                        columns,
                        rows,
                        pagination: {
                            current_page: currentPage,
                            page_size: pageSize,
                            total,
                            total_pages: totalPages,
                            has_previous: currentPage > 1,
                            has_next: total !== null ? currentPage < totalPages : currentPage < lastVisiblePage
                        }
                    };
                }"""
            )
        except PlaywrightError as exc:
            raise HTTPException(status_code=502, detail="读取网页表格失败：" + str(exc)[:300]) from exc

        if not result.get("found"):
            raise HTTPException(status_code=404, detail="当前业务页面没有找到可见表格。")

        return {
            "url": page_obj.url.split("?", 1)[0].split("#", 1)[0],
            "frame": "adcesop",
            "columns": result["columns"],
            "rows": result["rows"],
            "row_count": len(result["rows"]),
            "pagination": result["pagination"],
            "message": "已读取当前激活标签页的表格数据；指定 page 时会等待目标页数据实际更新并退出加载状态后再读取，不传 page 参数不会切换网页分页。",
        }


@app.get("/api/page/table/pages")
async def get_page_table_pages(
    start_page: int = Query(default=1, ge=1, description="起始页码，默认第 1 页。"),
    end_page: int = Query(default=3, ge=1, description="结束页码，包含该页，默认第 3 页。"),
):
    """按顺序读取指定页码范围；每一页都复用单页接口的翻页等待与数据校验逻辑。"""
    if end_page < start_page:
        raise HTTPException(status_code=400, detail="结束页码不能小于起始页码。")
    if end_page - start_page > 19:
        raise HTTPException(status_code=400, detail="单次最多连续读取 20 页。")

    pages = []
    all_rows = []
    expected_columns = None

    # 按页顺序调用单页读取逻辑；每次调用都等待翻页完成和表格数据稳定后才返回。
    # 不在此处额外持有 operation_lock，避免与 get_page_table 内部锁发生重复加锁。
    for page_number in range(start_page, end_page + 1):
        result = await get_page_table(page=page_number)
        pagination = result.get("pagination") or {}
        actual_page = pagination.get("current_page")

        if actual_page != page_number:
            raise HTTPException(
                status_code=502,
                detail=f"请求读取第 {page_number} 页，但接口确认当前页为 {actual_page}；已停止汇总，避免混入错误页数据。",
            )

        columns = result.get("columns", [])
        if expected_columns is None:
            expected_columns = columns
        elif columns != expected_columns:
            raise HTTPException(
                status_code=502,
                detail=f"第 {page_number} 页表头与前面页面不一致，已停止汇总。",
            )

        page_rows = result.get("rows", [])
        pages.append({
            "page": page_number,
            "row_count": len(page_rows),
            "rows": page_rows,
        })
        all_rows.extend(page_rows)

        total_pages = pagination.get("total_pages")
        if total_pages is not None and page_number >= total_pages:
            break

    return {
        "columns": expected_columns or [],
        "pages": pages,
        "page_count": len(pages),
        "rows": all_rows,
        "row_count": len(all_rows),
        "page_range": {
            "requested_start_page": start_page,
            "requested_end_page": end_page,
            "actual_start_page": pages[0]["page"] if pages else None,
            "actual_end_page": pages[-1]["page"] if pages else None,
        },
        "message": "已按顺序读取各页；每页均经过单页接口的数据更新等待和页码核验。",
    }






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


@app.get("/api/page/product-order/query")
async def query_product_order_applications_by_date(
    start_date: str = Query(..., description="申请开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="申请结束日期，格式 YYYY-MM-DD。"),
):
    """进入“我的产品-产品订购申请”，按申请时间筛选并读取全部分页。"""
    try:
        start_value=date.fromisoformat(start_date)
        end_value=date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400,detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value<start_value:
        raise HTTPException(status_code=400,detail="结束日期不能早于开始日期。")

    async with browser_manager.operation_lock:
        page_obj=await browser_manager.get_page(settings.browser_timeout_ms)
        frame=await find_product_application_frame(page_obj,timeout_ms=2_000)
        if frame is None:
            try:
                opened,message=await open_product_order_application(page_obj,settings.browser_timeout_ms)
            except PlaywrightError as exc:
                raise HTTPException(status_code=504,detail="进入产品订购申请页面失败："+str(exc)[:300]) from exc
            if not opened:
                raise HTTPException(status_code=404,detail=message)
            frame=await find_product_application_frame(page_obj,timeout_ms=settings.browser_timeout_ms)
        if frame is None:
            raise HTTPException(status_code=404,detail="进入“我的产品-产品订购申请”后，未找到目标申请列表。")

        query_form=await fill_application_date_filter(frame,start_value,end_value)
        try:
            buttons=query_form.locator("button.ant-btn-primary:visible").filter(has_text=re.compile(r"查\s*询"))
            if await buttons.count()!=1:
                raise HTTPException(status_code=422,detail=f"申请列表查询按钮无法唯一定位，当前按钮：{await query_form.locator('button').all_inner_texts()!r}")
            await wait_between_actions()
            await buttons.click(timeout=settings.browser_timeout_ms)
            await wait_between_actions()
            await frame.wait_for_function("""()=>{
                const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                for(const w of document.querySelectorAll('.ant-table-wrapper')){
                    const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return h.includes('接入端口号')&&h.includes('申请时间')&&h.includes('申请状态')});
                    if(t&&!w.querySelector('.ant-spin-spinning'))return true;
                } return false;
            }""",timeout=settings.browser_timeout_ms)
            await page_obj.wait_for_timeout(800)
            previous=None
            stable=0
            for _ in range(10):
                fingerprint=await frame.evaluate("""()=>{
                    const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                    for(const w of document.querySelectorAll('.ant-table-wrapper')){
                        if(w.querySelector('.ant-spin-spinning'))continue;
                        const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return h.includes('接入端口号')&&h.includes('申请时间')&&h.includes('申请状态')});
                        if(t)return clean(t.innerText)+'|'+clean(w.querySelector('.ant-pagination-total-text')?.innerText);
                    } return null;
                }""")
                if fingerprint and fingerprint==previous:
                    stable+=1
                    if stable>=2:break
                else:stable=0
                previous=fingerprint
                await page_obj.wait_for_timeout(500)
            else:
                raise HTTPException(status_code=504,detail="申请时间查询后列表数据未能稳定，已停止读取。")
        except HTTPException:
            raise
        except PlaywrightError as exc:
            raise HTTPException(status_code=504,detail="设置申请时间或执行查询失败："+str(exc)[:300]) from exc

        pages,rows,columns=await read_all_product_application_pages(frame,page_obj)

        # 第一遍读取全部分页后，先在内存中完成状态判断并收集草稿端口号。
        # 后续详情处理直接用端口号筛选，不再为了寻找草稿记录反复切换原分页。
        application_results = []
        draft_results = []
        for page_info in pages:
            page_number = page_info.get("page") or 1
            for row in page_info.get("rows") or []:
                access_port = str(row.get("接入端口号") or "").strip()
                application_type = str(row.get("申请类型") or "").strip()
                application_status = str(row.get("申请状态") or "").strip()
                result = {
                    "接入端口号": access_port,
                    "申请类型": application_type,
                    "申请状态": application_status,
                    "申请页码": page_number,
                    "阶段结果": "待识别",
                    "报备标志": "",
                    "报备时间": "",
                    "错误码": "",
                    "失败原因": "",
                }

                if application_type == "新增" and application_status == "审核通过":
                    result["阶段结果"] = "成功"
                elif application_type == "新增" and application_status == "草稿":
                    result["阶段结果"] = "失败"
                    result["详情读取状态"] = "待处理"
                    draft_results.append(result)
                elif application_type == "注销" and application_status == "草稿":
                    result["阶段结果"] = "失败"
                    result["详情读取状态"] = "待处理"
                    draft_results.append(result)
                elif application_type == "注销" and application_status == "不需要审核":
                    result["阶段结果"] = "成功"
                else:
                    result["失败原因"] = (
                        f"暂不支持的申请类型与状态组合：{application_type or '空'} + "
                        f"{application_status or '空'}"
                    )
                application_results.append(result)

        # 逐个草稿：详情页返回后系统会执行默认查询并重置申请时间筛选，
        # 因此每个草稿查询前都重新填申请时间，再叠加端口号查询，确保只在目标记录上点详情。
        if draft_results:
            for draft in draft_results:
                access_port = draft["接入端口号"]
                if not access_port:
                    draft["失败原因"] = "草稿记录缺少接入端口号，无法查询详情。"
                    draft["详情读取状态"] = "失败"
                    continue

                try:
                    query_form = await fill_application_date_filter(frame, start_value, end_value)
                    port_input = await find_application_port_input(query_form)
                    if port_input is None:
                        raise HTTPException(
                            status_code=422,
                            detail="申请列表筛选表单中未能唯一定位“端口号”输入框。",
                        )
                    query_buttons = query_form.locator("button.ant-btn-primary:visible").filter(
                        has_text=re.compile(r"查\s*询")
                    )
                    if await query_buttons.count() != 1:
                        raise HTTPException(
                            status_code=422,
                            detail="按端口号查询时无法唯一定位申请列表的“查询”按钮。",
                        )
                    await port_input.fill(access_port, timeout=settings.browser_timeout_ms)
                    await wait_between_actions()
                    await query_buttons.click(timeout=settings.browser_timeout_ms)
                    await frame.wait_for_function(
                        """({port}) => {
                            const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                            for (const wrapper of document.querySelectorAll('.ant-table-wrapper')) {
                                if (wrapper.querySelector('.ant-spin-spinning')) continue;
                                const table = [...wrapper.querySelectorAll('table')].find(item => {
                                    const head = clean(item.querySelector('thead tr:last-child')?.innerText);
                                    return head.includes('接入端口号') && head.includes('申请时间') && head.includes('申请状态');
                                });
                                if (!table) continue;
                                const active = wrapper.querySelector('.ant-pagination-item-active');
                                if (active && active.textContent.trim() !== '1') continue;
                                const rows = [...table.querySelectorAll('tbody tr')].filter(row => !row.classList.contains('ant-table-placeholder'));
                                if (rows.length !== 1) continue;
                                if ([...rows[0].querySelectorAll(':scope > td')].some(cell => clean(cell.innerText) === port)) return true;
                            }
                            return false;
                        }""",
                        arg={"port": access_port},
                        timeout=settings.browser_timeout_ms,
                    )
                    table_result = await read_product_application_table(frame)
                    matching_rows = [
                        row for row in table_result["rows"]
                        if str(row.get("接入端口号") or "").strip() == access_port
                    ]
                    if len(table_result["rows"]) != 1 or len(matching_rows) != 1:
                        raise HTTPException(
                            status_code=422,
                            detail=f"端口号筛选后应只返回目标记录，实际返回 {len(table_result['rows'])} 条，其中目标端口匹配 {len(matching_rows)} 条。",
                        )

                    detail = await open_read_and_return_product_application_detail(
                        page_obj, frame, access_port
                    )
                    error_text = detail.get("错误码", "")
                    parsed = parse_error_code_text(error_text)
                    draft["报备标志"] = detail.get("报备标志", "")
                    draft["报备时间"] = detail.get("报备时间", "")
                    draft["错误码"] = parsed["错误码"]
                    draft["失败原因"] = parsed["失败原因"]
                    draft["详情读取状态"] = "成功"
                except HTTPException as exc:
                    try:
                        await read_product_application_table(frame)
                    except HTTPException as list_exc:
                        raise HTTPException(
                            status_code=502,
                            detail=(
                                f"端口号 {access_port} 的详情处理未能恢复申请列表，"
                                f"已停止后续记录处理。详情错误：{exc.detail}；列表状态：{list_exc.detail}"
                            ),
                        ) from list_exc
                    draft["失败原因"] = f"详情读取失败：{exc.detail}"
                    draft["详情读取状态"] = "失败"

    # 对接口实际拿到的数据做结构和关键字段校验，不依赖 PowerShell 的中文显示效果。
    required_columns = ["接入端口号", "申请时间", "申请状态"]
    missing_columns = [name for name in required_columns if name not in columns]
    issues = []
    invalid_rows = []
    page_checks = []

    for page_info in pages:
        page_number = page_info.get("page")
        page_rows = page_info.get("rows") or []
        declared_count = page_info.get("row_count")
        page_ok = declared_count == len(page_rows)
        page_checks.append({
            "page": page_number,
            "declared_row_count": declared_count,
            "actual_row_count": len(page_rows),
            "passed": page_ok,
        })
        if not page_ok:
            issues.append({
                "type": "page_row_count_mismatch",
                "page": page_number,
                "message": "分页声明的记录数与实际返回的记录数不一致。",
            })

    if missing_columns:
        issues.append({
            "type": "missing_required_columns",
            "columns": missing_columns,
            "message": "申请列表缺少必要字段列。",
        })

    for index, row in enumerate(rows, start=1):
        missing_fields = [
            field for field in required_columns
            if not str(row.get(field) or "").strip()
        ]
        if missing_fields:
            invalid_rows.append({
                "row_index": index,
                "missing_fields": missing_fields,
            })

    if invalid_rows:
        issues.append({
            "type": "empty_required_values",
            "count": len(invalid_rows),
            "details": invalid_rows[:100],
            "message": "部分记录的接入端口号、申请时间或申请状态为空。",
        })

    actual_page_row_count = sum(len(item.get("rows") or []) for item in pages)
    row_count_consistent = actual_page_row_count == len(rows)
    if not row_count_consistent:
        issues.append({
            "type": "aggregate_row_count_mismatch",
            "page_rows_count": actual_page_row_count,
            "returned_row_count": len(rows),
            "message": "分页记录汇总数量与接口总记录数不一致。",
        })

    validation_passed = not issues
    validation = {
        "status": "passed" if validation_passed else "failed",
        "passed": validation_passed,
        "checked_rows": len(rows),
        "valid_rows": len(rows) - len(invalid_rows),
        "invalid_row_count": len(invalid_rows),
        "required_columns": required_columns,
        "missing_columns": missing_columns,
        "row_count_consistent": row_count_consistent,
        "page_checks": page_checks,
        "issues": issues,
        "message": "数据结构及关键字段校验通过。" if validation_passed else "数据校验发现问题，请查看 issues。",
    }

    return {
        "filters":{"start_date":start_value.isoformat(),"end_date":end_value.isoformat(),"time_field":"申请时间"},
        "columns":columns,"pages":pages,"page_count":len(pages),"rows":rows,"row_count":len(rows),
        "pagination":{"total_pages":len(pages),"read_pages":len(pages)},
        "validation": validation,
        "application_results": application_results,
        "application_result_count": len(application_results),
        "success_count": sum(1 for item in application_results if item.get("阶段结果") == "成功"),
        "failure_count": sum(1 for item in application_results if item.get("阶段结果") == "失败"),
        "unrecognized_count": sum(1 for item in application_results if item.get("阶段结果") == "待识别"),
        "message":"已按申请时间筛选产品订购申请列表，读取全部分页，并按申请类型和申请状态完成阶段判断；新增或注销的草稿记录已逐条读取详情错误码。"
    }


@app.get("/api/page/order-relation/query")
async def query_order_relations_by_date(
    start_date: str = Query(..., description="订购开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="订购结束日期，格式 YYYY-MM-DD。"),
):
    """进入“我的产品-订购关系管理”，按订购时间筛选并读取全部分页的端口号与报备标志。

    报备标志为“报备成功”即代表该订单最终成功。
    """
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    required_columns = ["接入端口号", "订购时间", "报备标志"]
    not_found_detail = "未找到包含接入端口号、订购时间和报备标志的可见订购关系列表。"

    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        try:
            opened, message = await open_my_products_entry(
                page_obj, settings.browser_timeout_ms, "订购关系管理"
            )
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail="进入订购关系管理页面失败：" + str(exc)[:300]) from exc
        if not opened:
            raise HTTPException(status_code=404, detail=message)

        frame = await find_adcesop_frame_with_columns(
            page_obj, tuple(required_columns), timeout_ms=settings.browser_timeout_ms
        )
        if frame is None:
            raise HTTPException(status_code=404, detail="进入“我的产品-订购关系管理”后，未找到目标订购关系列表。")

        # 订购时间范围控件：查询表单中唯一的 span.ant-calendar-picker（开始/结束两个输入框）。
        query_form = frame.locator("form.ant-form.ant-form-vertical")
        picker = query_form.locator("span.ant-calendar-picker")
        if await picker.count() != 1:
            raise HTTPException(
                status_code=422,
                detail=f"订购时间控件应唯一，实际找到 {await picker.count()} 个 span.ant-calendar-picker。",
            )
        await fill_range_date_filter(frame, picker, start_value, end_value, "订购时间")

        buttons = query_form.locator("button.ant-btn-primary:visible").filter(
            has_text=re.compile(r"查\s*询")
        )
        if await buttons.count() != 1:
            raise HTTPException(
                status_code=422,
                detail=f"订购关系列表查询按钮无法唯一定位，当前按钮：{await query_form.locator('button').all_inner_texts()!r}",
            )
        try:
            await wait_between_actions()
            await buttons.click(timeout=settings.browser_timeout_ms)
            await wait_between_actions()
            await frame.wait_for_function(
                """(required)=>{
                    const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                    for(const w of document.querySelectorAll('.ant-table-wrapper')){
                        const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return required.every(x=>h.includes(x))});
                        if(t&&!w.querySelector('.ant-spin-spinning'))return true;
                    } return false;
                }""",
                arg=required_columns,
                timeout=settings.browser_timeout_ms,
            )
            # 等列表数据稳定后再读取，避免查询请求尚未完成时读到旧数据。
            previous = None
            stable = 0
            for _ in range(10):
                fingerprint = await frame.evaluate(
                    """(required)=>{
                        const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                        for(const w of document.querySelectorAll('.ant-table-wrapper')){
                            if(w.querySelector('.ant-spin-spinning'))continue;
                            const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return required.every(x=>h.includes(x))});
                            if(t)return clean(t.innerText)+'|'+clean(w.querySelector('.ant-pagination-total-text')?.innerText);
                        } return null;
                    }""",
                    arg=required_columns,
                )
                if fingerprint and fingerprint == previous:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                previous = fingerprint
                await page_obj.wait_for_timeout(500)
            else:
                raise HTTPException(status_code=504, detail="订购时间查询后列表数据未能稳定，已停止读取。")
        except HTTPException:
            raise
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail="执行订购时间查询失败：" + str(exc)[:300]) from exc

        pages, rows, columns = await read_all_visible_table_pages(
            frame, page_obj, required_columns, not_found_detail
        )

    # 关键信息：端口号 + 报备标志；报备标志为“报备成功”即订单最终成功。
    records = []
    for index, row in enumerate(rows, start=1):
        port = str(row.get("接入端口号") or "").strip()
        flag = str(row.get("报备标志") or "").strip()
        records.append({
            "序号": index,
            "接入端口号": port,
            "报备标志": flag,
            "订购时间": str(row.get("订购时间") or "").strip(),
            "订购状态": str(row.get("订购状态") or "").strip(),
            "最终成功": flag == "报备成功",
        })

    # 同一端口号可能有多条订购记录：任一条报备成功即视为该端口最终成功。
    port_summary = {}
    for record in records:
        port = record["接入端口号"]
        info = port_summary.setdefault(
            port, {"接入端口号": port, "记录数": 0, "报备成功数": 0, "最终成功": False, "报备标志": []}
        )
        info["记录数"] += 1
        info["报备标志"].append(record["报备标志"])
        if record["最终成功"]:
            info["报备成功数"] += 1
            info["最终成功"] = True
    port_list = list(port_summary.values())
    for info in port_list:
        info["报备标志"] = sorted(set(x for x in info["报备标志"] if x))
    success_ports = [info["接入端口号"] for info in port_list if info["最终成功"]]
    failed_ports = [info for info in port_list if not info["最终成功"]]

    missing_columns = [name for name in required_columns if name not in columns]

    return {
        "filters": {"start_date": start_value.isoformat(), "end_date": end_value.isoformat(), "time_field": "订购时间"},
        "columns": columns,
        "pages": pages,
        "page_count": len(pages),
        "rows": rows,
        "row_count": len(rows),
        "records": records,
        "record_count": len(records),
        "port_summary": {
            "total_ports": len(port_list),
            "success_port_count": len(success_ports),
            "success_ports": success_ports,
            "failed_ports": failed_ports,
        },
        "missing_columns": missing_columns,
        "message": (
            "已按订购时间筛选订购关系管理列表并读取全部分页；"
            "报备标志为“报备成功”的记录代表订单最终成功，"
            f"本次共 {len(records)} 条记录、{len(port_list)} 个端口，其中 {len(success_ports)} 个端口已报备成功。"
        ) if not missing_columns else f"订购关系列表缺少必要字段列：{'、'.join(missing_columns)}。",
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


async def _pipeline_report_status_impl(start_date: str, end_date: str):
    """整合链路：批量处理结果 → 订购关系管理核验 → 产品订购申请补查。

    1. 批量处理结果查询按状态时间筛选，以待处理文件原文件名为父项，
       下载并解析结果 Excel 得到成功/失败子项；
    2. 成功子项端口先到“我的产品-订购关系管理”按订购时间核验报备标志，
       报备成功即订单完成，不再查产品订购申请；
    3. 未报备成功的端口再到“我的产品-产品订购申请”按申请时间补查：
       未出现草稿即运营商审核中（打标记），出现草稿则提取详情错误原因记录。
    """
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    # 第一步：批量处理结果查询 + 逐父项下载解析 Excel（成功/失败子项）。
    try:
        step1 = await query_page_table_failures_by_date(start_date=start_date, end_date=end_date)
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"第一步（批量处理结果下载解析）失败：{exc.detail}") from exc
    files = step1.get("results") or []

    # 第二步：订购关系管理按订购时间核验报备标志。
    try:
        step2 = await query_order_relations_by_date(start_date=start_date, end_date=end_date)
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"第二步（订购关系管理核验）失败：{exc.detail}") from exc
    relation_by_port = {}
    for record in step2.get("records") or []:
        relation_by_port.setdefault(record["接入端口号"], []).append(record)

    # 第三步：产品订购申请按申请时间补查（草稿详情错误原因已在内部提取）。
    try:
        step3 = await query_product_order_applications_by_date(start_date=start_date, end_date=end_date)
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"第三步（产品订购申请补查）失败：{exc.detail}") from exc
    application_by_port = {}
    for row in step3.get("application_results") or []:
        application_by_port.setdefault(str(row.get("接入端口号") or "").strip(), []).append(row)

    # 汇总：把核验结果写回每个父项的成功明细；失败明细保持导入侧错单原因不变。
    status_counts = {"最终成功": 0, "运营商同步中": 0, "运营商审核中": 0, "申请失败": 0, "导入失败": 0}
    total_success_children = 0
    total_failure_children = 0
    for parent in files:
        for item in parent.get("失败明细") or []:
            item["核验状态"] = "导入失败"
            status_counts["导入失败"] += 1
        total_failure_children += len(parent.get("失败明细") or [])

        for item in parent.get("成功明细") or []:
            port = str(item.get("接入端口号") or "").strip()
            if not port:
                item.update({
                    "核验状态": "运营商审核中",
                    "订购关系报备标志": "未找到记录",
                    "申请状态": "",
                    "错误码": "",
                    "错误原因": "",
                    "核验说明": "导入成功但缺少接入端口号，无法核验，请人工确认。",
                })
            else:
                item.update(await _verify_port_status(port, relation_by_port, application_by_port))
            status_counts[item["核验状态"]] += 1
        total_success_children += len(parent.get("成功明细") or [])

    return {
        "filters": {
            "start_date": start_value.isoformat(),
            "end_date": end_value.isoformat(),
            "说明": "同一日期范围用于三个环节：批量处理结果（状态时间）、订购关系管理（订购时间）、产品订购申请（申请时间）。",
        },
        "files": files,
        "file_count": len(files),
        "summary": {
            "total_success_children": total_success_children,
            "total_failure_children": total_failure_children,
            "status_counts": status_counts,
            "order_relation_row_count": step2.get("row_count", 0),
            "application_row_count": step3.get("row_count", 0),
            "application_draft_count": step3.get("failure_count", 0),
            "application_unrecognized_count": step3.get("unrecognized_count", 0),
        },
        "message": (
            "整合链路完成：已按原文件名分组批量处理结果并下载解析 Excel；"
            "成功子项先经订购关系管理核验（报备成功即完成），"
            "未报备成功的再到产品订购申请补查（无草稿=运营商审核中，有草稿=提取错误原因）。"
        ),
    }


@app.post("/api/pipeline/report-status")
async def pipeline_report_status(
    url: str = Form(..., min_length=1, description="运营商系统登录地址。"),
    username: str = Form(..., min_length=1, max_length=100, description="运营商系统登录账号。"),
    password: str = Form(..., min_length=1, description="运营商系统登录密码。"),
    start_date: str = Form(..., description="开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Form(..., description="结束日期，格式 YYYY-MM-DD。"),
):
    """每次查询使用独立登录会话；整条三阶段核验完成或失败后都关闭 Chrome。"""
    async with browser_manager.task_lock:
        try:
            # 与上传共用同一检测逻辑；无法连接客户内网时直接提示用户连接 VPN。
            await ensure_customer_site_reachable(url)
            async with browser_manager.operation_lock:
                page = await browser_manager.get_page(settings.browser_timeout_ms)
                await login_to_operator_system(page, url, username, password)

            return await _pipeline_report_status_impl(
                start_date=start_date,
                end_date=end_date,
            )
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502,
                detail="查询任务登录或浏览器执行失败：" + str(exc)[:400],
            ) from exc
        finally:
            # 无论登录、任一查询阶段或最终汇总是否成功，都关闭本次任务的浏览器。
            async with browser_manager.operation_lock:
                await browser_manager.close_browser()


@app.get("/api/page/table/query")
async def query_page_table_by_date(
    start_date: str = Query(..., description="开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="结束日期，格式 YYYY-MM-DD。"),
):
    """按用户指定的状态时间范围查询，并自动读取查询结果的全部分页。"""
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    # 先在当前激活的查询页面设置时间范围并执行查询；标签页未打开时自动点击菜单打开。
    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        frame = await ensure_batch_result_frame(page_obj, settings.browser_timeout_ms)

        date_inputs = frame.locator("#batchImportQuery_stateDate input")
        input_count = await date_inputs.count()
        if input_count != 2:
            raise HTTPException(
                status_code=422,
                detail=f"状态时间范围控件预期有 2 个日期输入框，实际找到 {input_count} 个；未执行查询。",
            )

        try:
            # Ant Design RangePicker 的输入框为 readonly，必须通过日历面板选择日期。
            picker = frame.locator("#batchImportQuery_stateDate")
            await picker.click(timeout=settings.browser_timeout_ms)
            await frame.locator(".ant-calendar-picker-container").wait_for(
                state="visible", timeout=settings.browser_timeout_ms
            )

            async def choose_calendar_date(target_date: date, panel_index: int):
                popup = frame.locator(".ant-calendar-picker-container:visible")
                panels = popup.locator(".ant-calendar-range-part")
                panel_count = await panels.count()
                if panel_count != 2:
                    raise HTTPException(
                        status_code=422,
                        detail=f"日期弹窗左右面板数量异常：实际找到 {panel_count} 个。",
                    )

                # 左侧只操作开始时间，右侧只操作结束时间。
                panel = panels.nth(panel_index)
                panel_name = "开始" if panel_index == 0 else "结束"
                year_text_pattern = re.compile(r"\d{4}")
                month_labels = [
                    "一月", "二月", "三月", "四月", "五月", "六月",
                    "七月", "八月", "九月", "十月", "十一月", "十二月",
                ]

                # 第一步：选择年份。月份面板展开时，年份入口位于
                # .ant-calendar-month-panel-year-select；普通日期面板则位于
                # .ant-calendar-year-select。
                month_panel = panel.locator(".ant-calendar-month-panel:visible")
                month_year_node = month_panel.locator(".ant-calendar-month-panel-year-select")
                year_node = panel.locator(".ant-calendar-year-select")
                if await month_year_node.count() == 1:
                    current_year_text = await month_year_node.inner_text()
                    year_node_for_click = month_year_node
                elif await year_node.count() == 1:
                    current_year_text = await year_node.inner_text()
                    year_node_for_click = year_node
                else:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间面板中未找到年份选择入口。",
                    )

                current_year_match = year_text_pattern.search(current_year_text)
                if not current_year_match or int(current_year_match.group()) != target_date.year:
                    await year_node_for_click.click(timeout=settings.browser_timeout_ms)
                    year_panel = panel.locator(".ant-calendar-year-panel:visible")
                    await year_panel.wait_for(state="visible", timeout=settings.browser_timeout_ms)
                    year_option = year_panel.locator(".ant-calendar-year-panel-year").filter(
                        has_text=str(target_date.year)
                    )
                    if await year_option.count() != 1:
                        raise HTTPException(
                            status_code=422,
                            detail=f"{panel_name}状态时间年份面板中未找到 {target_date.year} 年。",
                        )
                    await year_option.click(timeout=settings.browser_timeout_ms)
                    await wait_between_actions()

                # 第二步：确保月份面板打开。若刚才从普通日期面板选择年份，
                # 需要点击年月标题中的月份入口；若本来就在月份面板则直接选择。
                month_panel = panel.locator(".ant-calendar-month-panel:visible")
                if await month_panel.count() == 0:
                    month_node = panel.locator(".ant-calendar-month-select")
                    if await month_node.count() != 1:
                        raise HTTPException(
                            status_code=422,
                            detail=f"{panel_name}状态时间面板中未找到月份选择入口。",
                        )
                    await month_node.click(timeout=settings.browser_timeout_ms)
                    month_panel = panel.locator(".ant-calendar-month-panel:visible")
                    await month_panel.wait_for(state="visible", timeout=settings.browser_timeout_ms)

                month_option = month_panel.locator(
                    f'.ant-calendar-month-panel-cell[title="{month_labels[target_date.month - 1]}"]'
                )
                if await month_option.count() != 1:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间月份面板中未找到 {target_date.month} 月。",
                    )
                if "ant-calendar-month-panel-cell-disabled" in ((await month_option.get_attribute("class")) or ""):
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间的 {target_date.month} 月不可选择。",
                    )
                await month_option.locator(".ant-calendar-month-panel-month").click(
                    timeout=settings.browser_timeout_ms
                )
                await wait_between_actions()

                # 第三步：按 DOM 中真实的中文 title 定位完整日期，避免点到相邻月份。
                date_title = f"{target_date.year}年{target_date.month}月{target_date.day}日"
                date_cell = panel.locator(f'td[title="{date_title}"]')
                if await date_cell.count() != 1:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间已选定年月，但日期面板中未找到 {date_title}。",
                    )
                if "ant-calendar-disabled-cell" in ((await date_cell.get_attribute("class")) or ""):
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间的日期 {date_title} 不可选择。",
                    )
                await date_cell.locator(".ant-calendar-date").click(timeout=settings.browser_timeout_ms)
                await wait_between_actions()

            await choose_calendar_date(start_value, 0)

            # 选择开始日期后，范围日历仍可能保持打开；若关闭则再次点击结束输入框。
            popup = frame.locator(".ant-calendar-picker-container:visible")
            if await popup.count() == 0:
                await date_inputs.nth(1).click(timeout=settings.browser_timeout_ms)
                await frame.locator(".ant-calendar-picker-container").wait_for(
                    state="visible", timeout=settings.browser_timeout_ms
                )
            await choose_calendar_date(end_value, 1)

            # 确认控件内部值已由日历交互更新，绝不直接改写 readonly 输入框。
            start_display = await date_inputs.nth(0).input_value()
            end_display = await date_inputs.nth(1).input_value()
            # Ant Design 控件实际显示格式为 YYYY/MM/DD；统一转换后再与请求日期比较。
            try:
                selected_start = date.fromisoformat(start_display.strip().replace("/", "-"))
                selected_end = date.fromisoformat(end_display.strip().replace("/", "-"))
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"日期选择后控件返回了无法识别的日期格式：开始值={start_display!r}，结束值={end_display!r}。",
                ) from exc
            if selected_start != start_value or selected_end != end_value:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"日期选择后控件值与请求不一致："
                        f"请求开始={start_value.isoformat()}，实际开始={start_display!r}；"
                        f"请求结束={end_value.isoformat()}，实际结束={end_display!r}。"
                    ),
                )
            await wait_between_actions()

            # 页面实际按钮文案为“查 询”（中间有空格），而不是严格的“查询”。
            # 限定在查询表单内，并兼容按钮文案中的空白字符。
            query_form = frame.locator("form.ant-form.ant-form-vertical")
            query_buttons = query_form.locator("button.ant-btn-primary").filter(
                has_text=re.compile(r"查\s*询")
            )
            query_button_count = await query_buttons.count()
            if query_button_count != 1:
                visible_button_texts = await query_form.locator("button").all_inner_texts()
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"查询表单中的查询按钮匹配数量不是 1（实际 {query_button_count}）；"
                        f"表单按钮文案={visible_button_texts!r}。"
                    ),
                )

            await query_buttons.click(timeout=settings.browser_timeout_ms)
            await wait_between_actions()

            # 查询可能异步刷新表格。等待加载动画结束、分页回到第 1 页，
            # 并连续两次读取到相同的表格指纹，避免读取刷新过程中的旧数据。
            await frame.wait_for_function(
                """() => {
                    const wrapper = document.querySelector('.ant-table-wrapper');
                    if (!wrapper || wrapper.querySelector('.ant-spin-spinning')) return false;
                    const active = document.querySelector('.ant-pagination-item-active');
                    return !active || active.textContent.trim() === '1';
                }""",
                timeout=settings.browser_timeout_ms,
            )
            await page_obj.wait_for_timeout(1_000)
            previous_fingerprint = None
            stable_count = 0
            for _ in range(10):
                fingerprint = await frame.evaluate(
                    """() => {
                        const wrapper = document.querySelector('.ant-table-wrapper');
                        if (!wrapper || wrapper.querySelector('.ant-spin-spinning')) return null;
                        const table = wrapper.querySelector('table');
                        if (!table) return null;
                        return (table.innerText || '').replace(/\\s+/g, ' ').trim() +
                            '|' + (document.querySelector('.ant-pagination-total-text')?.innerText || '');
                    }"""
                )
                if fingerprint and fingerprint == previous_fingerprint:
                    stable_count += 1
                    if stable_count >= 2:
                        break
                else:
                    stable_count = 0
                previous_fingerprint = fingerprint
                await page_obj.wait_for_timeout(500)
            else:
                raise HTTPException(status_code=504, detail="时间范围查询后，表格数据未能稳定；为避免读取旧数据，已停止。")

        except HTTPException:
            raise
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail="设置时间范围或执行查询失败：" + str(exc)[:300]) from exc

    # 由查询后的真实分页元数据决定读取页数，不写死页数或记录条数。
    first_result = await get_page_table(page=1)
    first_pagination = first_result.get("pagination") or {}
    total_pages = first_pagination.get("total_pages")
    if not isinstance(total_pages, int) or total_pages < 1:
        total_pages = 1
    if total_pages > 500:
        raise HTTPException(status_code=400, detail=f"查询结果共 {total_pages} 页，超过单次安全上限 500 页；未继续批量读取。")

    pages = [{
        "page": 1,
        "row_count": first_result.get("row_count", 0),
        "rows": first_result.get("rows", []),
    }]
    all_rows = list(first_result.get("rows", []))
    expected_columns = first_result.get("columns", [])

    for page_number in range(2, total_pages + 1):
        result = await get_page_table(page=page_number)
        pagination = result.get("pagination") or {}
        if pagination.get("current_page") != page_number:
            raise HTTPException(
                status_code=502,
                detail=f"请求读取第 {page_number} 页，但实际页码为 {pagination.get('current_page')}；已停止，避免混入旧页数据。",
            )
        if result.get("columns", []) != expected_columns:
            raise HTTPException(status_code=502, detail=f"第 {page_number} 页表头发生变化，已停止汇总。")
        page_rows = result.get("rows", [])
        pages.append({"page": page_number, "row_count": len(page_rows), "rows": page_rows})
        all_rows.extend(page_rows)

    return {
        "filters": {
            "start_date": start_value.isoformat(),
            "end_date": end_value.isoformat(),
            "time_field": "状态时间",
        },
        "columns": expected_columns,
        "pages": pages,
        "page_count": len(pages),
        "rows": all_rows,
        "row_count": len(all_rows),
        "pagination": {
            "total_pages": total_pages,
            "read_pages": len(pages),
        },
        "message": "已按指定状态时间范围执行查询，并根据实际分页总数顺序读取全部数据。",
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


@app.get("/api/page/table/query-failures")
async def query_page_table_failures_by_date(
    start_date: str = Query(..., description="开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="结束日期，格式 YYYY-MM-DD。"),
):
    """按状态时间查询全部分页，并下载失败记录的 Excel，返回按原文件名分组的成功/失败明细。"""
    # 复用现有状态时间查询、表格刷新等待和动态分页逻辑，不重复实现日期控件操作。
    query_result = await query_page_table_by_date(start_date=start_date, end_date=end_date)
    pages = query_result.get("pages") or []
    download_root = Path(tempfile.gettempdir()) / "yunyingxw_downloads"
    download_root.mkdir(parents=True, exist_ok=True)

    processed_parents = []
    skipped_without_failures = 0

    for page_info in pages:
        page_number = page_info.get("page")
        # 先切换并确认当前页数据已更新，再在该页逐行触发下载。
        await get_page_table(page=page_number)

        async with browser_manager.operation_lock:
            page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
            frame = await find_batch_result_frame(page_obj)
            if frame is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"读取第 {page_number} 页下载按钮时，未找到批量处理结果查询 Frame。",
                )

            table = frame.locator(".ant-table-wrapper table:visible, table:visible").first
            header_cells = table.locator("thead tr:last-child th")
            header_names = [
                re.sub(r"\s+", " ", (await header_cells.nth(i).inner_text()).strip())
                for i in range(await header_cells.count())
            ]
            # 最后一列是操作列，当前页面该列的表头实际为空，但单元格内有“下载”按钮。
            # 因此只校验业务数据列名称，不依赖操作列标题。
            required_columns = ["待处理文件原文件名", "失败记录数", "结果文件标识"]
            missing = [name for name in required_columns if name not in header_names]
            if missing:
                raise HTTPException(
                    status_code=422,
                    detail=f"第 {page_number} 页表格缺少必要列：{missing}；实际表头：{header_names}",
                )
            if len(header_names) < 4:
                raise HTTPException(
                    status_code=422,
                    detail=f"第 {page_number} 页表格列数异常，无法定位下载操作列；实际表头：{header_names}",
                )

            filename_index = header_names.index("待处理文件原文件名")
            failed_index = header_names.index("失败记录数")
            result_id_index = header_names.index("结果文件标识")
            action_index = len(header_names) - 1
            rows = page_info.get("rows") or []

            for row_data in rows:
                # 不再按失败记录数筛选：成功、失败记录都需要下载 Excel，
                # 后续还要将成功明细交给审核页面匹配流程。
                filename = str(row_data.get("待处理文件原文件名") or "").strip()
                result_id = str(row_data.get("结果文件标识") or "").strip()
                parent = {
                    **row_data,
                    "成功数量": 0,
                    "失败数量": 0,
                    "成功明细": [],
                    "失败明细": [],
                }

                if not result_id:
                    parent["下载解析状态"] = "下载失败"
                    parent["处理错误"] = "该记录缺少结果文件标识，无法定位下载文件。"
                    processed_parents.append(parent)
                    continue

                # Ant Design 固定列会把普通数据列与右侧操作列渲染到不同 table，
                # 两边的 tr 通常通过相同的 data-row-key 关联，不能只在数据行内部找下载按钮。
                visible_rows = frame.locator("tr.ant-table-row:visible")
                matching_rows = []
                for row_index in range(await visible_rows.count()):
                    candidate = visible_rows.nth(row_index)
                    cells = candidate.locator(":scope > td")
                    cell_texts = [
                        re.sub(r"\\s+", " ", (await cells.nth(cell_index).inner_text()).strip())
                        for cell_index in range(await cells.count())
                    ]
                    if filename in cell_texts and result_id in cell_texts:
                        matching_rows.append(candidate)

                visible_download_buttons = []
                matched_row_keys = []
                for candidate in matching_rows:
                    row_key = await candidate.get_attribute("data-row-key")
                    if row_key:
                        matched_row_keys.append(row_key)
                        linked_rows = frame.locator("tr.ant-table-row:visible").filter(
                            has=frame.locator(f'tr.ant-table-row[data-row-key="{row_key}"]')
                        )
                        # 直接扫描所有可见行并按 data-row-key 关联，兼容固定列独立 table。
                        linked_rows = []
                        all_visible_rows = frame.locator("tr.ant-table-row:visible")
                        for linked_index in range(await all_visible_rows.count()):
                            linked_row = all_visible_rows.nth(linked_index)
                            if await linked_row.get_attribute("data-row-key") == row_key:
                                linked_rows.append(linked_row)
                        for linked_row in linked_rows:
                            row_downloads = linked_row.get_by_text("下载", exact=True)
                            for download_index in range(await row_downloads.count()):
                                button = row_downloads.nth(download_index)
                                if await button.is_visible():
                                    visible_download_buttons.append(button)

                # 去重：同一个按钮可能通过重复固定列 DOM 被扫描到多次。
                unique_download_buttons = []
                seen_button_handles = set()
                for button in visible_download_buttons:
                    handle = await button.element_handle()
                    if handle is not None:
                        identity = await handle.evaluate("(element) => element")
                        if identity not in seen_button_handles:
                            seen_button_handles.add(identity)
                            unique_download_buttons.append(button)

                if len(unique_download_buttons) != 1:
                    parent["下载解析状态"] = "下载失败"
                    parent["处理错误"] = (
                        f"按文件名和结果文件标识匹配到 {len(matching_rows)} 行，"
                        f"对应 data-row-key：{matched_row_keys}；"
                        f"关联固定列后找到 {len(unique_download_buttons)} 个可见“下载”入口；"
                        "无法安全确定唯一下载目标。"
                    )
                    processed_parents.append(parent)
                    continue

                download_button = unique_download_buttons[0]

                saved_path = download_root / f"{uuid.uuid4().hex}.xlsx"
                try:
                    await wait_between_actions()
                    async with page_obj.expect_download(timeout=30_000) as download_event:
                        await download_button.click(timeout=settings.browser_timeout_ms)
                    download = await download_event.value
                    await download.save_as(str(saved_path))

                    parsed_details = _parse_batch_result_excel(saved_path)
                    parent.update(parsed_details)
                    parent["下载解析状态"] = "成功"
                    parent["下载文件名"] = download.suggested_filename or filename
                    # 与列表页失败记录数交叉核对，防止结果文件格式变化导致分类漂移。
                    expected_failures = _to_nonnegative_int(row_data.get("失败记录数"))
                    if expected_failures != parsed_details["失败数量"]:
                        parent["解析核对提示"] = (
                            f"列表页失败记录数为 {expected_failures}，Excel 解析失败数量为 "
                            f"{parsed_details['失败数量']}，请人工复核该文件。"
                        )
                except Exception as exc:
                    parent["下载解析状态"] = "解析失败" if saved_path.exists() else "下载失败"
                    parent["处理错误"] = str(exc)[:500]
                finally:
                    try:
                        saved_path.unlink(missing_ok=True)
                    except OSError:
                        pass

                processed_parents.append(parent)

    return {
        "filters": query_result.get("filters"),
        "page_count": query_result.get("page_count", 0),
        "query_row_count": query_result.get("row_count", 0),
        "processed_file_count": len(processed_parents),
        "skipped_without_failures": skipped_without_failures,
        "results": processed_parents,
        "message": "已按状态时间查询全部分页；对所有具有结果文件标识的记录下载并解析 Excel；错单原因为空或含“处理成功”/“导入成功”归入成功明细，其余（如“导入失败: 原因”）归入失败明细并记录错单原因；解析结果与列表页失败记录数交叉核对，不一致时会标注解析核对提示。",
    }

# Serve the browser-based management UI after registering all API routes.
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "static", html=True), name="frontend")
