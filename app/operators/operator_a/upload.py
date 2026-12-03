"""广东移动：upload 自动化能力。"""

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
from app.core.operation_log import log_step
from app.operators.operator_a.page_locator import find_product_order_frame




def safe_original_name(raw: str | None, fallback: str) -> str:
    """保留上游原始文件名并去掉路径和非法字符；弹窗和业务列表会展示该文件名。"""
    name = Path(raw or "").name.strip()
    name = "".join(ch for ch in name if ch not in '\\/:*?"<>|\r\n\t')
    name = name.strip()
    return (name[:120]) if name else fallback

async def submit_batch_import_popup(page, excel_path: Path, attachment_path: Path, timeout_ms: int):
    """在产品订购申请页面点击“批量导入订购申请”，上传 Excel 与附件并点击确认。

    页面结构来自 /api/page/dom 实测：
    - 业务内容在 /adcesop iframe 内，入口为文本“批量导入订购申请”的按钮；
    - 弹窗标题“批量新增产品订购申请”，内含两个 input[type=file]（Excel 在前、附件在后）；
    - 底部为“确 认”主按钮和“取 消”按钮。
    """
    with log_step("定位上传业务页面") as step:
        frame = await find_product_order_frame(page, timeout_ms)
        if frame is None:
            diagnostic = getattr(page, "_product_order_frame_diagnostic", "")
            detail = "未找到包含唯一可见“批量导入订购申请”入口的业务 iframe（/adcesop）。"
            if diagnostic:
                detail += "页面诊断：" + diagnostic
            step["failure_code"] = "upload_frame_missing"
            return False, detail

    with log_step("定位并点击批量导入入口") as step:
        # 1. 点击列表页的“批量导入订购申请”入口按钮。
        entry = frame.get_by_role("button", name="批量导入订购申请")
        try:
            await entry.wait_for(state="visible", timeout=timeout_ms)
        except PlaywrightError:
            step["failure_code"] = "upload_entry_missing"
            return False, "产品订购申请列表页上未找到“批量导入订购申请”按钮。"
        entry_count = await entry.count()
        if entry_count != 1:
            step["failure_code"] = "upload_entry_not_unique"
            return False, f"“批量导入订购申请”按钮匹配到 {entry_count} 个元素，避免误点已中止。"
        await entry.click(timeout=timeout_ms)
        await wait_between_actions()

    with log_step("等待上传弹窗") as step:
        # 2. 等待“批量新增产品订购申请”弹窗出现；hash 类名不稳定，用标题文本定位。
        modal = frame.locator(".ant-modal", has=frame.get_by_text("批量新增产品订购申请", exact=True))
        try:
            await modal.wait_for(state="visible", timeout=timeout_ms)
        except PlaywrightError:
            step["failure_code"] = "upload_dialog_missing"
            return False, "点击入口按钮后未出现“批量新增产品订购申请”弹窗。"

    with log_step("选择 Excel 和附件") as step:
        # 3. 填入两个文件：第一个是批量导入 Excel，第二个是附件。
        file_inputs = modal.locator('input[type="file"]')
        input_count = await file_inputs.count()
        if input_count < 2:
            step["failure_code"] = "upload_file_input_missing"
            return False, f"弹窗内只找到 {input_count} 个文件输入框，预期 2 个（Excel 和附件）。"
        try:
            await file_inputs.nth(0).set_input_files(str(excel_path), timeout=timeout_ms)
            await wait_between_actions()
            await file_inputs.nth(1).set_input_files(str(attachment_path), timeout=timeout_ms)
        except PlaywrightError as exc:
            step["failure_code"] = "upload_file_input_error"
            return False, "向弹窗文件输入框写入文件失败：" + str(exc)[:300]

    with log_step("确认两个文件已选中") as step:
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
            step["failure_code"] = "upload_files_timeout"
            return False, "等待 60 秒后弹窗仍显示“未选择任何文件”，文件可能上传失败。"

        # 确认弹窗中能同时看到两个文件名，避免只传成功一个就提交。
        if excel_path.name not in await modal.inner_text():
            step["failure_code"] = "excel_not_confirmed"
            return False, f"弹窗中未看到 Excel 文件名（{excel_path.name}），上传结果未知，已中止提交。"
        if attachment_path.name not in await modal.inner_text():
            step["failure_code"] = "attachment_not_confirmed"
            return False, f"弹窗中未看到附件文件名（{attachment_path.name}），上传结果未知，已中止提交。"
        await wait_between_actions()

    with log_step("点击确认提交") as step:
        # 5. 点击弹窗底部“确 认”按钮提交。
        confirm = modal.locator(".ant-modal-footer button", has_text="确 认")
        confirm_count = await confirm.count()
        if confirm_count != 1:
            step["failure_code"] = "confirm_not_unique"
            return False, f"弹窗底部“确 认”按钮匹配到 {confirm_count} 个元素，避免误点已中止。"
        await confirm.click(timeout=timeout_ms)

    with log_step("检查提交结果") as step:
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

        step["notice_count"] = len(notice_texts)
        if not closed:
            detail = "；".join(notice_texts) or "弹窗未关闭，可能存在校验错误。"
            step["failure_code"] = "submit_dialog_not_closed"
            return False, "点击确认后 30 秒弹窗仍未关闭：" + detail[:400]

    message = "已上传 Excel 与附件并点击确认，弹窗已关闭。"
    if notice_texts:
        message += "页面提示：" + "；".join(notice_texts)[:300]
    return True, message
