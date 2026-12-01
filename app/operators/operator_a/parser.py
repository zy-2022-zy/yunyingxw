"""运营商 A：parser 自动化能力。"""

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
