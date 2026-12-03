"""在业务人员已登录的北京移动页面操作材料和局数据端口导入。"""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

from playwright.async_api import ElementHandle, Error as PlaywrightError, Locator, Page, TimeoutError as PlaywrightTimeout

from app.core.operation_log import log_step
from app.operators.beijing_mobile.import_workbook import CONSENT_TYPE, SIGNATURE_TYPE
from app.operators.beijing_mobile.port_management import ENTRY_PAGE, TABLE_SELECTOR, _read_table, is_business_page


class PortalImportError(RuntimeError):
    """页面或运营商响应不满足本次操作的条件。"""


@dataclass(frozen=True)
class MaterialPage:
    label: str
    column: str
    menu: re.Pattern
    types: tuple[str, ...]


@dataclass(frozen=True)
class MaterialMatch:
    filename: str | None = None
    problem: str | None = None
    notice: str | None = None


SIGNATURE_PAGE = MaterialPage("签名核验材料", SIGNATURE_TYPE, re.compile(r"^签名(?:稽核|核验)(?:正常)?材料(?:信息)?(?:录入)?$"),
                              ("营业执照", "商标", "APP", "其它"))
CONSENT_PAGE = MaterialPage("承诺书", CONSENT_TYPE, re.compile(r"^商业性?短信(?:接收|接受)意愿(?:文件)?(?:信息)?(?:录入)?$"),
                            ("承诺书", "证明材料"))
NOTICE_SELECTOR = ':is([role="alert"], .to-message, .to-toast, .to-notification, .to-tip):visible'
FAILURE = re.compile(r"(?:上传|导入|提交|操作|处理|校验)(?:文件)?(?:失败|异常|出错)|上传.{0,24}(?:不支持|不能为空)")
ACCEPTED = re.compile(r"(?:成功(?:上传|提交|导入)|(?:上传|提交|导入|操作)(?:文件)?成功|已提交|提交完成|正在导入|已受理)")
ACTIVE_MATERIAL_STATUS = "正常生效"


def _assert_business_page(page: Page) -> None:
    if not is_business_page(page):
        raise PortalImportError("请在专用 Chrome 中进入北京移动行业短信实名制系统，并确认登录和 VPN 仍然有效。")


def _material_table(page: Page, kind: MaterialPage) -> Locator:
    return page.locator(TABLE_SELECTOR).filter(has=page.get_by_role("columnheader", name=kind.column, exact=True))


async def open_material_page(page: Page, kind: MaterialPage) -> Locator:
    _assert_business_page(page)
    table = _material_table(page, kind)
    if not await table.count():
        menu = page.get_by_text(kind.menu).and_(page.locator(":visible"))
        for parent in ("前置资料核验", "特殊信息录入", "实名信息录入", "其他"):
            if await menu.count():
                break
            section = page.get_by_text(parent, exact=True).and_(page.locator(":visible"))
            if await section.count():
                await section.first.click(timeout=3000)
        if not await menu.count():
            raise PortalImportError(f"未找到「{kind.label}」菜单，请在专用 Chrome 中确认该功能可见。")
        await menu.first.click(timeout=5000)
        await table.wait_for(state="visible", timeout=10000)
    _assert_business_page(page)
    return table


async def _read_material_snapshot(table: Locator, previous: dict | None = None) -> dict:
    last = None
    async with asyncio.timeout(12):
        while True:
            snapshot = await _read_table(table)
            total = snapshot["total"]
            rows = snapshot["rows"]
            if (snapshot == last and snapshot != previous and total is not None
                    and ((0 < len(rows) <= total) if rows else total == 0)):
                return snapshot
            last = snapshot
            await asyncio.sleep(0.25)


async def find_material_rows(page: Page, kind: MaterialPage, name: str) -> list[dict]:
    table = await open_material_page(page, kind)
    container = table.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
    form = container.locator(".to-form.to-form-col-3:visible")
    await form.get_by_role("button", name="重置", exact=True).click(timeout=5000)
    company = form.locator("li").filter(has=page.get_by_text("企业名称", exact=True)).locator("input")
    await company.fill(name, timeout=5000)
    escaped = json.dumps(name)[1:-1]

    def matches_query(response) -> bool:
        target = urlsplit(response.url)
        if target.netloc != urlsplit(page.url).netloc or response.request.resource_type not in {"xhr", "fetch"}:
            return False
        parameters = unquote_plus(target.query + "\n" + (response.request.post_data or ""))
        return name in parameters or escaped in parameters

    async with page.expect_response(matches_query, timeout=15000) as pending:
        await form.get_by_role("button", name="查询", exact=True).click(timeout=5000)
    response = await pending.value
    if not response.ok or await asyncio.wait_for(response.finished(), timeout=15):
        raise PortalImportError(f"「{kind.label}」查询响应未正常返回。")

    snapshot = await _read_material_snapshot(table)
    headers = snapshot["headers"]
    total = snapshot["total"]
    rows = list(snapshot["rows"])
    while len(rows) < total:
        await container.get_by_role("button", name="下一页", exact=True).click(timeout=5000)
        snapshot = await _read_material_snapshot(table, snapshot)
        if snapshot["total"] != total or snapshot["headers"] != headers:
            raise PortalImportError(f"「{kind.label}」查询结果在翻页时发生变化。")
        rows.extend(snapshot["rows"])
    if len(rows) != total or not {"企业名称", "文件名称", kind.column} <= set(headers):
        raise PortalImportError(f"「{kind.label}」查询未读到完整结果。")
    return [row for values in rows if (row := dict(zip(headers, values)))["企业名称"].strip() == name]


def material_type(kind: MaterialPage, value: str) -> str:
    value = value.strip().upper().replace("其他", "其它")
    for number, label in enumerate(kind.types, 1):
        if value == str(number) or label in value or re.match(rf"^{number}\s*[-.、]", value):
            return str(number)
    return ""


def resolve_material(kind: MaterialPage, rows: list[dict], required_type: str) -> MaterialMatch:
    required = material_type(kind, required_type)
    filenames = set()
    other_statuses = set()
    active_without_filename = False
    for row in rows:
        actual = material_type(kind, row[kind.column])
        if required and required != actual:
            continue
        status = row.get("状态", "").strip()
        if "".join(status.split()) != ACTIVE_MATERIAL_STATUS:
            other_statuses.add(status or "未显示状态")
            continue
        filename = row["文件名称"].strip()
        if filename and filename not in {"-", "—", "--"} and not filename.endswith(("…", "...")):
            filenames.add(filename)
        else:
            active_without_filename = True

    status_note = ""
    if other_statuses:
        status_note = f"「{kind.label}」查到以下状态：{'、'.join(sorted(other_statuses))}。"
    if len(filenames) == 1:
        notice = status_note + "已使用正常生效的文件。" if status_note else None
        return MaterialMatch(filename=filenames.pop(), notice=notice)
    if filenames:
        problem = f"找到多个正常生效的「{kind.label}」文件，请在运营商系统确认对应材料。"
    elif active_without_filename:
        problem = f"「{kind.label}」有正常生效的记录，但未取得完整文件名，请在运营商系统核对。"
    else:
        problem = f"缺少正常生效的「{kind.label}」，请核对材料状态或补传。"
    return MaterialMatch(problem=problem + status_note)


async def _notices(page: Page) -> set[str]:
    return {value.strip()[:300] for value in await page.locator(NOTICE_SELECTOR).all_inner_texts() if value.strip()}


async def _outcome(page: Page, previous: set[str], *, closed: Locator | None = None) -> dict:
    for _ in range(60):
        _assert_business_page(page)
        for notice in sorted(await _notices(page) - previous):
            if FAILURE.search(notice):
                return {"status": "failed", "message": notice}
            if ACCEPTED.search(notice):
                return {"status": "submitted", "message": notice}
        if closed is not None and not await closed.is_visible():
            return {"status": "submitted", "message": "已点确定，材料是否可用以下方查询结果为准。"}
        await asyncio.sleep(0.25)
    return {"status": "unconfirmed", "message": "已触发上传，未取得明确回执，请先在运营商系统核对再决定是否重传。"}


async def _file_kind(field: Locator | ElementHandle) -> str:
    async with asyncio.timeout(3):
        hints = await field.evaluate("""input => [input.accept, [input.name, input.title].join(' '),
            input.closest('li')?.innerText || '']""")
    for hint in hints:
        excel = bool(re.search(r"\.xlsx?\b|spreadsheet|ms-excel|企业信息文件|Excel", hint, re.I))
        archive = bool(re.search(r"\.zip\b|application/(?:x-)?zip|压缩包|附件文件", hint, re.I))
        if excel != archive:
            return "excel" if excel else "zip"
    return ""


async def _select_material_files(page: Page, dialog: Locator, excel: Path, archive: Path) -> None:
    files = {"excel": excel, "zip": archive}
    inputs = {}
    for field in await dialog.locator('input[type="file"]').all():
        file_kind = await _file_kind(field)
        if file_kind and file_kind not in inputs:
            inputs[file_kind] = field
    if inputs.keys() == files.keys():
        for kind, field in inputs.items():
            _assert_business_page(page)
            await field.set_input_files(str(files[kind]), timeout=5000)
        return

    # 两个上传控件外观相同，按照文件选择器声明的类型分配，避免把 ZIP 和 Excel 传反。
    buttons = dialog.locator(".to-upload button:visible")
    if await buttons.count() != 2:
        raise PortalImportError("无法识别材料弹窗里的 Excel 和 ZIP 上传控件。")
    for button in await buttons.all():
        async with page.expect_file_chooser(timeout=4000) as pending:
            await button.click(timeout=4000)
        chooser = await pending.value
        kind = await _file_kind(chooser.element)
        if kind not in files:
            raise PortalImportError("材料弹窗的文件选择器没有可区分的 Excel 或 ZIP 类型，请现场核对控件。")
        _assert_business_page(page)
        await chooser.set_files(str(files.pop(kind)), timeout=5000)


async def upload_materials(page: Page, kind: MaterialPage, excel: Path, archive: Path) -> dict:
    await open_material_page(page, kind)
    await page.get_by_role("button", name="批量导入", exact=True).click(timeout=5000)
    confirm = page.get_by_role("button", name="确定", exact=True)
    if not await confirm.is_visible():
        await page.get_by_role("button", name="新增", exact=True).click(timeout=5000)
    await confirm.wait_for(state="visible", timeout=5000)
    dialog = confirm.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
    previous = await _notices(page)
    with log_step("选择材料 Excel 和 ZIP"):
        await _select_material_files(page, dialog, excel, archive)
    for notice in sorted(await _notices(page) - previous):
        if FAILURE.search(notice):
            return {"status": "failed", "message": notice}
    _assert_business_page(page)
    with log_step("提交材料并查看回执"):
        previous = await _notices(page)
        await confirm.click(timeout=10000)
        return await _outcome(page, previous, closed=confirm)


async def upload_port_file(page: Page, workbook: Path, *, before_send: Callable[[], None]) -> dict:
    _assert_business_page(page)
    url = urlsplit(page.url)
    if url.fragment != ENTRY_PAGE.fragment:
        await page.goto(url._replace(fragment=ENTRY_PAGE.fragment).geturl(), wait_until="domcontentloaded", timeout=15000)
    table = page.locator(TABLE_SELECTOR).filter(has=page.get_by_role("columnheader", name="导入校验状态", exact=True))
    await table.wait_for(state="visible", timeout=10000)
    await page.get_by_role("button", name="批量导入", exact=True).click(timeout=5000)
    button = page.get_by_role("button", name="局数据端口文件导入", exact=True)
    dialog = button.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
    previous = await _notices(page)
    field = None
    chooser = None
    try:
        async with page.expect_file_chooser(timeout=2500) as pending:
            await button.click(timeout=5000)
        chooser = await pending.value
    except PlaywrightTimeout:
        fields = dialog.locator('input[type="file"]:enabled')
        if await fields.count() == 1:
            field = fields
        else:
            trigger = dialog.get_by_role("button", name=re.compile(r"^(?:选择|浏览)(?:文件)?$"))
            if not await trigger.count():
                widget = button.locator("xpath=ancestor::*[contains(@class,'to-button-import')][1]")
                trigger = widget.locator("button:visible").filter(has_not_text="局数据端口文件导入")
            if await trigger.count() != 1:
                raise PortalImportError("已打开局数据端口导入窗口，未定位到唯一的文件选择控件。") from None
            async with page.expect_file_chooser(timeout=5000) as pending:
                await trigger.click(timeout=5000)
            chooser = await pending.value
    _assert_business_page(page)
    before_send()
    if chooser is not None:
        await chooser.set_files(str(workbook), timeout=5000)
    else:
        await field.set_input_files(str(workbook), timeout=5000)
    return await _outcome(page, previous)


PORTAL_ERRORS = (PortalImportError, PlaywrightError, TimeoutError)
