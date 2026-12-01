"""运营商 A：page_locator 自动化能力。"""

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
from app.operators.operator_a.navigation import open_batch_result_query_tab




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
