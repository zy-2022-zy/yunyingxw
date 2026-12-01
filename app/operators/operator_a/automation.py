"""运营商 A 自动化能力的兼容聚合入口。

具体实现按登录、导航、页面定位、表格、上传、详情和解析职责拆分。
其他模块可逐步改为直接导入对应子模块。
"""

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




from app.operators.operator_a.login import login_to_operator_system
from app.operators.operator_a.navigation import *  # noqa: F401,F403
from app.operators.operator_a.page_locator import *  # noqa: F401,F403
from app.operators.operator_a.table_reader import *  # noqa: F401,F403
from app.operators.operator_a.upload import *  # noqa: F401,F403
from app.operators.operator_a.detail import *  # noqa: F401,F403
from app.operators.operator_a.parser import parse_error_code_text, _excel_value_to_text, _parse_batch_result_excel, _to_nonnegative_int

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
