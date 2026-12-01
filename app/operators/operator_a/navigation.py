"""运营商 A：navigation 自动化能力。"""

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
