"""上海移动：业务页面通用交互（弹窗、查询表单、表格读取）。

当前已确认可用的能力：
  · 重要提示弹窗 —— 勾选「我已确认知晓」后「确 定」才可点击
  · 端口信息查询列表 —— 25 列表格，Element UI 技术栈
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from app.core.action_pacing import wait_between_actions


# ── 重要提示弹窗 ────────────────────────────────────────────────
NOTICE_DIALOG_TITLE = "重要提示"
NOTICE_CHECKBOX_TEXT = "我已确认知晓"
NOTICE_CONFIRM_TEXT = "确 定"   # Element UI 按钮文字中间带空格，不能写成「确定」

# 业务页面上预置但默认隐藏的弹窗模板，共 9 个。
DIALOG_TITLES = [
    "编辑", "查看详情", "批量导入", "回执信息字段对照",
    "审核驳回", "人像验真比对", "导出", "导入失败原因", "重要提示",
]


async def dismiss_notice_dialog(page: Page, timeout_ms: int = 15_000) -> bool:
    """处理首次进入业务页面时的「重要提示」弹窗。

    弹窗要求先勾选「我已确认知晓」，否则「确 定」按钮处于 is-disabled 状态无法点击。
    返回 True 表示本次确实处理了弹窗，False 表示弹窗本就未出现。
    """
    dialog = page.locator(".el-dialog:visible").filter(has_text=NOTICE_DIALOG_TITLE)
    try:
        if await dialog.count() == 0:
            return False
    except PlaywrightError:
        return False

    dialog = dialog.first
    checkbox = dialog.locator("label.el-checkbox")
    if await checkbox.count() != 1:
        raise RuntimeError(
            f"「{NOTICE_DIALOG_TITLE}」弹窗中的勾选项未唯一定位，"
            f"实际匹配 {await checkbox.count()} 个。"
        )

    # 已经是勾选状态就不用重复点，避免反选。
    already = await checkbox.evaluate(
        "el => el.classList.contains('is-checked')"
    )
    if not already:
        await checkbox.click(timeout=timeout_ms)
        await wait_between_actions()

    confirm = dialog.get_by_role("button", name=NOTICE_CONFIRM_TEXT)
    if await confirm.count() != 1:
        raise RuntimeError(
            f"「{NOTICE_DIALOG_TITLE}」弹窗的「{NOTICE_CONFIRM_TEXT}」按钮未唯一定位。"
        )

    # 勾选后按钮才解除禁用，这里再确认一次状态。
    disabled = await confirm.evaluate(
        "el => el.disabled || el.classList.contains('is-disabled')"
    )
    if disabled:
        raise RuntimeError(
            f"勾选「{NOTICE_CHECKBOX_TEXT}」后，「{NOTICE_CONFIRM_TEXT}」按钮仍为禁用状态。"
        )

    await confirm.click(timeout=timeout_ms)
    await asyncio.sleep(1.0)
    return True


async def get_visible_dialog_titles(page: Page) -> list:
    """返回当前可见弹窗的标题文本，用于调试。"""
    return await page.evaluate(
        """() => [...document.querySelectorAll('.el-dialog')]
              .filter(d => d.getBoundingClientRect().width > 0)
              .map(d => (d.innerText || '').trim().split('\\n')[0])"""
    )


# ── 端口信息查询列表 ────────────────────────────────────────────
# 主表格表头（25 列）。列名以实际页面为准，系统改版时需同步更新。
PORT_TABLE_HEADERS = [
    "主端口", "子主端口", "端口类型", "接入地市", "企业名称",
    "信息报送单位", "企业签名", "是否需要自行扩展", "是否免企业签名",
    "驳回原因", "码号使用范围", "驳回时间", "上传时间", "审批时间",
    "同步网关时间", "同步集团时间", "集团回执时间", "集团回执信息",
    "网关回执时间", "网关回执信息", "同步垃短时间", "垃短回执时间",
    "垃短回执信息", "操作类型", "备注",
]

# 查询表单里的输入框定位标识（按 placeholder 区分，页面未给 id）。
PORT_QUERY_FIELDS = {
    "主端口号": "请输入主端口号",
    "企业签名": "请输入企业签名",
    "子端口号": "请输入子端口号",
    "企业名称": "请输入企业名称",
}


async def fill_port_query(page: Page, values: dict) -> None:
    """按字段名填写端口查询表单。

    values 的键取自 PORT_QUERY_FIELDS；下拉类字段（查询类型/操作类型/
    接入地市/审批状态）暂未自动化，需按实际选项补充。
    """
    for field, placeholder in PORT_QUERY_FIELDS.items():
        value = values.get(field)
        if value in (None, ""):
            continue
        locator = page.locator(
            f'input.el-input__inner[placeholder="{placeholder}"]'
        )
        if await locator.count() != 1:
            raise RuntimeError(
                f"查询字段「{field}」（placeholder={placeholder}）未唯一定位，"
                f"实际匹配 {await locator.count()} 个。"
            )
        await locator.fill(str(value), timeout=15_000)
        await wait_between_actions()


async def read_port_table(page: Page) -> dict:
    """读取端口信息查询列表的当前页数据。

    返回 {"headers": [...], "rows": [[...]], "row_count": N}
    """
    table = page.locator("table:visible").filter(
        has=page.locator("thead th", has_text="主端口")
    )
    if await table.count() == 0:
        # 退路：取第一个有表头的可见表格
        tables = page.locator("table:visible")
        for i in range(await tables.count()):
            headers = await tables.nth(i).locator("thead th").all_inner_texts()
            cleaned = [h.strip() for h in headers if h.strip()]
            if "主端口" in cleaned:
                table = tables.nth(i)
                break
        else:
            raise RuntimeError("未找到包含「主端口」列的可见表格。")

    table = table.first
    headers = [h.strip() for h in await table.locator("thead th").all_inner_texts() if h.strip()]
    row_locator = table.locator("tbody tr")
    row_count = await row_locator.count()

    rows = []
    for index in range(row_count):
        cells = await row_locator.nth(index).locator("td").all_inner_texts()
        rows.append([c.strip() for c in cells])

    return {"headers": headers, "rows": rows, "row_count": row_count}


async def query_ports(page: Page, values: dict, timeout_ms: int = 20_000) -> dict:
    """填写查询条件并执行查询，然后读取结果表格。"""
    await fill_port_query(page, values)

    buttons = page.locator("button:visible").filter(
        has_text=re.compile(r"^\s*查\s*询\s*$")
    )
    if await buttons.count() != 1:
        raise RuntimeError(
            f"查询按钮未唯一定位，实际匹配 {await buttons.count()} 个。"
        )
    await buttons.click(timeout=timeout_ms)
    await wait_between_actions()

    # 等表格出现数据或加载动画结束
    try:
        await page.locator(".el-loading-mask:visible").first.wait_for(
            state="hidden", timeout=timeout_ms
        )
    except PlaywrightError:
        pass

    return await read_port_table(page)
