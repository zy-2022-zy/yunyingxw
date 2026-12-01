"""运营商 A：login 自动化能力。"""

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
