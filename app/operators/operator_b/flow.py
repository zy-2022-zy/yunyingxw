"""上海移动报备：批量导入 + 逐条状态核对。

核心流程
--------
1. 读取待报备 Excel，取每行「真实发送端口号」（去非数字字符）
2. 打开「批量导入」弹窗，上传 ZIP(授权书图片) + XLSX(数据文件)，提交
3. 逐条按真实发送端口号查询状态：
     审批状态=待审批 → 查不到则切「导入失败」→ 再查 → 仍无则记空值
4. 输出核对结果（编码字段转中文）

技术要点
--------
页面端口列表表格使用 Element UI 虚拟滚动，DOM 中不渲染 <tr>，
真实数据必须从 ElTable 组件实例的 tableData 读取。
"""

from __future__ import annotations

import asyncio
import glob
import os
import re
from contextlib import closing
from pathlib import Path

from openpyxl import load_workbook
from playwright.async_api import Page

from app.operators.operator_b.config import (
    EXCEL_COL_CITY,
    EXCEL_COL_INFO_UNIT,
    EXCEL_COL_LOCAL_PORT,
    EXCEL_COL_OPER_TYPE,
    EXCEL_COL_PORT_TYPE,
    EXCEL_COL_PROVINCE,
    EXCEL_COL_REAL_PORT,
    EXCEL_COL_SERIAL,
    EXCEL_COL_UNIT_NAME,
    EXCEL_COL_USAGE_RANGE,
    EXCEL_FIRST_DATA_ROW,
    EXCEL_OPER_TYPE_TEXT,
    EXCEL_PORT_TYPE_MAP,
    EXCEL_SHEET_INDEX,
    EXCEL_USAGE_RANGE_TEXT,
    OPER_TYPE_MAP,
    PORT_TYPE_MAP,
    STATE_MAP,
    USAGE_RANGE_MAP,
)

# ── 页面交互常量 ────────────────────────────────────────────────
CITY_OPTION = "渠道管理部"
STATUS_PENDING = "待审批"
STATUS_IMPORT_FAILED = "导入失败"

WAIT_AFTER_QUERY = 8
WAIT_AFTER_SELECT = 1.5
WAIT_AFTER_UPLOAD = 3

#: 批量导入弹窗的标题。
BATCH_IMPORT_DIALOG = "批量导入"

#: 数据文件上传接口校验失败时弹出的「导入失败原因」弹窗标题。
IMPORT_FAILED_DIALOG = "导入失败原因"

#: 页面提示消息里代表成功的文案。
IMPORT_SUCCESS_TEXT = "文件信息导入成功"

# 从 ElTable 组件取数（DOM 中无行）
READ_TABLE_JS = """() => {
    const seen = new Set();
    for (const el of document.querySelectorAll('*')) {
        const vm = el.__vue__;
        if (!vm || seen.has(vm)) continue;
        seen.add(vm);
        if ((vm.$options && vm.$options.name) !== 'ElTable') continue;
        const td = vm.tableData;
        if (!Array.isArray(td)) continue;
        const cols = (vm.columns || []).map(c => ({property: c.property, label: c.label}));
        return {rows: td, cols};
    }
    return null;
}"""


def digits_only(text) -> str:
    """只保留数字，用于端口号比对（Excel 该列可能混入标点）。"""
    return re.sub(r"\D", "", str(text or ""))


def _within_window(report_time: str, imported_at: str) -> bool:
    """页面上传时间是否落在端口复用的 7 天窗口内。

    上传时间为空表示没有可比的落库时间，不满足窗口规则，一律不采纳。
    """
    from app.operators.operator_b.ledger import within_reuse_window

    return within_reuse_window(str(report_time or ""), str(imported_at or ""))


# ── Excel 读取 ───────────────────────────────────────────────────

def _excel_data_rows(path: str):
    if Path(path).suffix.lower() == ".xls":
        from xlrd import open_workbook

        with open_workbook(path, on_demand=True) as workbook:
            sheet = workbook.sheet_by_index(EXCEL_SHEET_INDEX)
            for index in range(EXCEL_FIRST_DATA_ROW - 1, sheet.nrows):
                yield sheet.row_values(index)
    else:
        with closing(load_workbook(path, data_only=True, read_only=True)) as workbook:
            sheet = workbook.worksheets[EXCEL_SHEET_INDEX]
            yield from sheet.iter_rows(min_row=EXCEL_FIRST_DATA_ROW, values_only=True)


def read_excel_file(path: str) -> list:
    """读取单个 Excel 文件，返回其中所有真实数据行。"""
    records = []
    for row, values in enumerate(_excel_data_rows(path), EXCEL_FIRST_DATA_ROW):
        def text(column: int) -> str:
            value = values[column - 1] if column <= len(values) else None
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            return str(value).strip() if value is not None else ""

        # 序号列在模板里是字符串（'1'、'2'…），纯数字才是真实数据行
        serial_text = text(EXCEL_COL_SERIAL)
        if not serial_text.isdigit():
            continue
        raw_port = text(EXCEL_COL_REAL_PORT)
        port_type_raw = text(EXCEL_COL_PORT_TYPE)
        oper_type_raw = text(EXCEL_COL_OPER_TYPE)
        usage_raw = text(EXCEL_COL_USAGE_RANGE)
        records.append({
            "file": os.path.basename(path),
            "path": path,
            "row": row,
            "序号": serial_text,
            "局数据端口": text(EXCEL_COL_LOCAL_PORT),
            "真实发送端口号_原始": raw_port,
            "真实发送端口号": digits_only(raw_port),
            # Excel 第 9 列端口类型填 1/2，第 3、5 列填中文，
            # 三者口径与页面返回的编码不同，这里各自翻译。
            "端口类型": EXCEL_PORT_TYPE_MAP.get(port_type_raw, port_type_raw),
            "端口类型_原始": port_type_raw,
            "操作类型": oper_type_raw if oper_type_raw in EXCEL_OPER_TYPE_TEXT else OPER_TYPE_MAP.get(oper_type_raw, oper_type_raw),
            "操作类型_原始": oper_type_raw,
            "码号使用范围": usage_raw if usage_raw in EXCEL_USAGE_RANGE_TEXT else USAGE_RANGE_MAP.get(usage_raw, usage_raw),
            "码号使用范围_原始": usage_raw,
            # 以下四列 Excel 里就有，不用等查询回填——
            # 尤其是「企业名称」，它对应的就是第 10 列「真实发送端口号的单位名称」。
            "信息报送单位": text(EXCEL_COL_INFO_UNIT),
            "接入省": text(EXCEL_COL_PROVINCE),
            "接入地市": text(EXCEL_COL_CITY),
            "企业名称": text(EXCEL_COL_UNIT_NAME),
        })
    return records


def read_excel_records(excel_dir: str) -> list:
    """读取待报备目录内的 Excel，返回每条待核对记录。"""
    files = sorted(
        p for p in glob.glob(os.path.join(excel_dir, "*.xls*"))
        if not os.path.basename(p).startswith("~$")   # 排除 Excel 打开时的锁文件
    )
    if not files:
        raise FileNotFoundError(f"目录内没有 Excel 文件：{excel_dir}")

    records = []
    for path in files:
        records.extend(read_excel_file(path))
    return records


def find_zip_attachment(excel_dir: str) -> str | None:
    """待报备目录内的 ZIP 授权书。"""
    zips = sorted(
        p for p in glob.glob(os.path.join(excel_dir, "*.zip"))
        if not os.path.basename(p).startswith("~$")
    )
    return zips[0] if zips else None


# ── 页面基础操作 ─────────────────────────────────────────────────

async def select_option(page: Page, placeholder: str, option: str) -> None:
    """通过 Element UI 下拉框选择选项。"""
    box = page.locator(f'input.el-input__inner[placeholder="{placeholder}"]')
    count = await box.count()
    if count != 1:
        raise RuntimeError(f"下拉 {placeholder} 未唯一定位，实际 {count} 个。")
    await box.click(timeout=15000)
    await asyncio.sleep(WAIT_AFTER_SELECT)

    dropdown = page.locator(".el-select-dropdown:visible").last
    item = dropdown.locator(".el-select-dropdown__item").filter(
        has_text=re.compile(f"^{re.escape(option)}$")
    )
    if await item.count() != 1:
        options = await dropdown.locator(".el-select-dropdown__item").all_inner_texts()
        raise RuntimeError(
            f"下拉 {placeholder} 选项「{option}」未唯一定位；现有选项：{options}"
        )
    await item.click(timeout=15000)
    await asyncio.sleep(WAIT_AFTER_SELECT)


async def fill_text(page: Page, placeholder: str, value: str) -> None:
    box = page.locator(f'input.el-input__inner[placeholder="{placeholder}"]')
    count = await box.count()
    if count != 1:
        raise RuntimeError(f"输入框 {placeholder} 未唯一定位，实际 {count} 个。")
    await box.fill(value, timeout=15000)
    await asyncio.sleep(0.5)


async def click_button(page: Page, name: str) -> None:
    """按文本点击按钮（比对时去掉空格）。"""
    buttons = page.locator("button.el-button:visible")
    for i in range(await buttons.count()):
        if (await buttons.nth(i).inner_text()).strip().replace(" ", "") == name:
            await buttons.nth(i).click(timeout=15000)
            return
    raise RuntimeError(f"未找到按钮「{name}」")


async def dismiss_notice_dialog(page: Page) -> bool:
    """处理「重要提示」弹窗：勾选「我已确认知晓」后点确定。

    必须在**任何上传动作之前**调用。业务页静态源码里
    `showDialog: true` 是 data 的初始值，页面一渲染这个弹窗就在；
    它 `:show-close="false"`（没有右上角 X）、`:close-on-click-modal="false"`
    （点遮罩也关不掉），未勾选时「确 定」还是 is-disabled 状态。
    不处理它，「批量导入」按钮根本点不到。

    弹窗只在页面初始化时出现一次（源码里 showDialog 仅被 handleConfirm /
    handleCancel 置 false），导入成功不会重新弹它。
    """
    dialog = page.locator(".el-dialog:visible").filter(has_text="重要提示")
    if await dialog.count() == 0:
        return False
    dialog = dialog.first
    checkbox = dialog.locator("label.el-checkbox")
    if await checkbox.count() != 1:
        raise RuntimeError("重要提示弹窗勾选项未唯一定位。")
    if not await checkbox.evaluate("el => el.classList.contains('is-checked')"):
        await checkbox.click(timeout=15000)
        await asyncio.sleep(1.0)
    confirm = dialog.get_by_role("button", name="确 定")
    if await confirm.count() != 1:
        raise RuntimeError("重要提示弹窗确定按钮未唯一定位。")
    await confirm.click(timeout=15000)
    await asyncio.sleep(1.2)
    return True


# ── 业务动作 ─────────────────────────────────────────────────────

async def read_import_failed_dialog(page: Page) -> list[str]:
    """读取「导入失败原因」弹窗里的内容。

    数据文件上传接口校验不通过时（响应里 X_RESULTCODE='-1'），
    页面会弹出这个弹窗，内容是服务端给的文件级失败原因，
    形如「文件中实际数据条数与文件名称中的数据条数不一致」。

    这是**文件级**结论，跟记录级的「备注」(REMARKS) 是两回事。
    """
    dialog = page.locator(".el-dialog:visible").filter(has_text=IMPORT_FAILED_DIALOG)
    if await dialog.count() == 0:
        return []
    dialog = dialog.first
    items = await dialog.locator(".inp_exp").all_inner_texts()
    reasons = [t.strip() for t in items if t.strip()]
    if reasons:
        return reasons
    text = (await dialog.inner_text()).strip()
    return [text] if text else []


async def close_import_failed_dialog(page: Page) -> bool:
    """关闭「导入失败原因」弹窗（它会挡住后续操作）。"""
    dialog = page.locator(".el-dialog:visible").filter(has_text=IMPORT_FAILED_DIALOG)
    if await dialog.count() == 0:
        return False
    dialog = dialog.first
    close = dialog.locator(".el-dialog__headerbtn")
    if await close.count() == 1:
        await close.first.click(timeout=15000)
    else:
        await page.keyboard.press("Escape")
    await asyncio.sleep(1.0)
    return True


async def submit_batch_import(
    page: Page, excel_path: str, zip_path: str
) -> dict:
    """批量导入：打开弹窗 → 上传 ZIP 与 XLSX → 提交。

    弹窗内两个 file input：
      [0] accept=".zip"    授权书（码号证书或合同）图片文件导入
      [1] accept=".xls,.xlsx" 数据文件导入

    两个上传框是各自独立调接口的：
      · 授权书上传失败 → 弹窗直接不出现确定可点的状态
      · 数据文件上传接口返回 X_RESULTCODE='-1' → 弹「导入失败原因」弹窗

    所以这里分两步校验：
      1) 文件上传阶段——看 el-upload-list 的 is-success
      2) 提交阶段——页面提示「文件信息导入成功！」才算成功

    提交失败时抛异常，不让上层继续把记录当成功写台账。
    """
    await click_button(page, BATCH_IMPORT_DIALOG)
    await asyncio.sleep(1.5)

    dialog = page.locator(".el-dialog:visible").filter(has_text=BATCH_IMPORT_DIALOG).first
    files = dialog.locator("input[type=file]")
    count = await files.count()
    if count != 2:
        raise RuntimeError(f"批量导入弹窗内 file input 应为 2 个，实际 {count} 个。")

    await files.nth(0).set_input_files(zip_path, timeout=60000)
    await asyncio.sleep(WAIT_AFTER_UPLOAD)
    await files.nth(1).set_input_files(excel_path, timeout=60000)
    await asyncio.sleep(WAIT_AFTER_UPLOAD)

    # 数据文件上传接口可能直接判失败并弹「导入失败原因」。
    fail_reasons = await read_import_failed_dialog(page)
    if fail_reasons:
        await close_import_failed_dialog(page)
        raise RuntimeError("数据文件上传校验失败：" + "；".join(fail_reasons))

    statuses = await dialog.evaluate(
        """el => [...el.querySelectorAll('.el-upload-list__item')]
              .map(i => ({name: i.querySelector('.el-upload-list__item-name')?.innerText || '',
                          ok: i.classList.contains('is-success')}))"""
    )
    if not statuses or not all(s["ok"] for s in statuses):
        raise RuntimeError(f"文件上传未全部成功：{statuses}")

    await dialog.get_by_role("button", name="确 定").click(timeout=15000)
    await asyncio.sleep(5)

    messages = await page.evaluate(
        """() => [...document.querySelectorAll('.el-message')]
              .map(m => ({cls: m.className, text: (m.innerText || '').trim()}))"""
    )

    # 提交结果校验：只有「文件信息导入成功！」才代表服务端真的导进去了。
    # 文件级失败若放过，后面逐条查状态会全部查不到，
    # 记录会被误记成「空值」（待复查），掩盖了「压根没上传成功」的事实。
    texts = [m["text"] for m in messages]
    if not any(IMPORT_SUCCESS_TEXT in t for t in texts):
        detail = "；".join(t for t in texts if t) or "页面未给出提示"
        raise RuntimeError(f"批量导入提交失败：{detail}")

    return {"upload_status": statuses, "messages": messages}


async def read_table_rows(page: Page) -> list:
    """从 ElTable 组件实例读取当前表格数据，映射为中文列名。"""
    payload = await page.evaluate(READ_TABLE_JS)
    if not payload:
        return []
    label_to_prop = {c["label"]: c["property"] for c in payload["cols"]}
    rows = []
    for raw in payload["rows"]:
        row = {label: raw.get(prop, "") for label, prop in label_to_prop.items()}
        row["_raw"] = raw
        rows.append(row)
    return rows


async def query_port_status(page: Page, port: str, status: str) -> list:
    """按真实发送端口号 + 审批状态查询。"""
    await select_option(page, "请选择接入地市", CITY_OPTION)
    await select_option(page, "审批状态", status)
    await fill_text(page, "请输入子端口号", port)
    await click_button(page, "查询")
    await asyncio.sleep(WAIT_AFTER_QUERY)
    return await read_table_rows(page)


def translate_row(row: dict) -> dict:
    """把页面返回的编码字段翻译成中文。"""
    raw = row.get("_raw", {})
    reject_reason = str(row.get("驳回原因") or "").strip()
    remarks = str(row.get("备注") or "").strip()
    # 失败原因：导入失败的原因写在「备注」(REMARKS)，人工审核驳回的原因
    # 写在「驳回原因」(REJECT_REASON)。实测导入失败记录的驳回原因恒为空，
    # 原因全在备注里；两个都取，备注优先。
    failure_reason = remarks or reject_reason
    return {
        "主端口": row.get("主端口", ""),
        "子主端口": row.get("子主端口", ""),
        "端口类型": PORT_TYPE_MAP.get(str(raw.get("FILE_PORT_TYPE", "")), row.get("端口类型", "")),
        "接入地市": row.get("接入地市", ""),
        "企业名称": row.get("企业名称", ""),
        "信息报送单位": row.get("信息报送单位", ""),
        "企业签名": row.get("企业签名", ""),
        "是否需要自行扩展": row.get("是否需要自行扩展", ""),
        "是否免企业签名": row.get("是否免企业签名", ""),
        "操作类型": OPER_TYPE_MAP.get(str(raw.get("OPER_TYPE_NO", "")), row.get("操作类型", "")),
        "码号使用范围": USAGE_RANGE_MAP.get(str(raw.get("USAGE_RANGE", raw.get("USAGE_RANGE_NO", ""))), row.get("码号使用范围", "")),
        "驳回原因": reject_reason,
        "驳回时间": row.get("驳回时间", ""),
        "失败原因": failure_reason,
        "上传时间": row.get("上传时间", ""),
        "审批时间": row.get("审批时间", ""),
        "审批状态": STATE_MAP.get(str(raw.get("STATE", "")), raw.get("STATE", "")),
        # 同步相关：回执信息才是判定依据，时间列只说明何时同步。
        "同步集团时间": row.get("同步集团时间", ""),
        "同步网关时间": row.get("同步网关时间", ""),
        "集团回执信息": row.get("集团回执信息", ""),
        "网关回执信息": row.get("网关回执信息", ""),
        "备注": remarks,
        "原始编码": {
            "FILE_PORT_TYPE": raw.get("FILE_PORT_TYPE"),
            "OPER_TYPE_NO": raw.get("OPER_TYPE_NO"),
            "USAGE_RANGE": raw.get("USAGE_RANGE"),
            "STATE": raw.get("STATE"),
        },
    }


async def verify_all(
    page: Page, records: list, imported_at: str = ""
) -> list:
    """逐条核对端口状态。

    每条记录：先按「待审批」查，未命中则切「导入失败」再查，
    两轮都没命中记为空值——上传阶段到此完结。

    imported_at 是本次导入的服务端时间，给了才做时间窗过滤：
    同一子端口号可能存在历史复用记录，只认上传时间落在 7 天窗口内的那条，
    免得把老记录当成本次上传的结果。
    """
    results = []
    for rec in records:
        port = rec["真实发送端口号"]
        found = None
        for status in (STATUS_PENDING, STATUS_IMPORT_FAILED):
            rows = await query_port_status(page, port, status)
            hit = next(
                (r for r in rows if digits_only(r.get("子主端口")) == port), None
            )
            if hit is None:
                continue
            # 时间窗过滤：命中端口号但上传时间不在窗口内的，不算本次上报。
            if imported_at and not _within_window(hit.get("上传时间"), imported_at):
                hit = None
            if hit:
                found = (status, hit)
                break
        results.append({
            "excel_row": rec["row"],
            "序号": rec["序号"],
            "真实发送端口号": port,
            "状态": found[0] if found else "空值",
            "详情": translate_row(found[1]) if found else None,
        })
    return results
