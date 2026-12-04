"""在业务人员已登录的北京移动页面操作材料和真实发送端口文件导入。"""

import asyncio
import json
import re
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from urllib.parse import unquote_plus, urlsplit

from playwright.async_api import (
    ElementHandle, Error as PlaywrightError, FileChooser, Locator, Page, Request, TimeoutError as PlaywrightTimeout,
)

from app.core.operation_log import log_event, log_step
from app.operators.beijing_mobile.import_workbook import CONSENT_TYPE, SIGNATURE_TYPE
from app.operators.beijing_mobile.port_management import (
    ENTRY_PAGE, PORTAL_TIMEZONE, TABLE_SELECTOR, PortManagementError, _read_paginated_table, _read_table,
    _submit_table_search, is_business_page,
)


class PortalImportError(RuntimeError):
    """页面或运营商响应不满足本次操作的条件。"""


@dataclass(frozen=True)
class MaterialPage:
    label: str
    column: str
    fragment: str
    archive_label: str
    types: tuple[str, ...]


@dataclass(frozen=True)
class MaterialMatch:
    filename: str | None = None
    problem: str | None = None
    notice: str | None = None


SIGNATURE_PAGE = MaterialPage("签名核验材料", SIGNATURE_TYPE, "/signCheckEvidence", "证件材料压缩包",
                              ("营业执照", "商标", "APP", "其它"))
CONSENT_PAGE = MaterialPage("承诺书", CONSENT_TYPE, "/commercialSmsConsentFile", "接收意愿文件压缩包",
                            ("承诺书", "证明材料"))
NOTICE_SELECTOR = ':is([role="alert"], .to-message, .to-toast, .to-notification, .to-tip):visible'
FAILURE = re.compile(r"(?:上传|导入|提交|操作|处理|校验)(?:文件)?(?:失败|异常|出错)|上传.{0,24}(?:不支持|不能为空)")
ACCEPTED = re.compile(r"(?:成功(?:上传|提交|导入)|(?:上传|提交|导入|操作)(?:文件)?成功|已提交|提交完成|正在导入|已受理)")
ACTIVE_MATERIAL_STATUS = "正常生效"
MATERIAL_BATCH_NOTICE = re.compile(r"批次(?:号|ID)\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9_-]{5,})", re.I)
MATERIAL_FAILED_STATUS = re.compile(r"失败|异常|驳回|未通过|作废|停用|失效")
MATERIAL_WAIT_SECONDS = 300
MATERIAL_POLL_SECONDS = 4
MATERIAL_READY_TIMEOUT = 60
MATERIAL_FILE_SETTLE_SECONDS = 1
MATERIAL_CONFIRM_SETTLE_SECONDS = 3
MATERIAL_SWITCH_PAUSE_SECONDS = 5
MATERIAL_LIST_SETTLE_SECONDS = 2
MATERIAL_FORM_REJECTION = re.compile(
    r"缺少必要条件|必填项.{0,12}(?:未填写|缺失|不能为空)|请先(?:选择|上传).{0,30}(?:文件|材料|压缩包|Excel|ZIP)"
    r"|(?:单次|每次|一次)(?:只(?:能|可)?|仅(?:能|可)?|最多)(?:上传|导入)\s*(?:一|1)\s*个文件",
    re.I,
)
MATERIAL_BUSY_TEXT = re.compile(r"^(?:正在)?(?:上传|处理|读取|校验)(?:中|文件中)[\s.…]*$")
PORT_FILE_TYPE = "真实发送端口文件"
PORT_FILE_BUTTON = f"{PORT_FILE_TYPE}导入"
PORT_FILE_BUTTON_SELECTOR = ".to-button-import > button.to-button:visible"


@dataclass
class MaterialActivity:
    pending: set[Request]
    last_change: float
    request_count: int = 0


@contextmanager
def _observe_material_requests(page: Page):
    activity = MaterialActivity(set(), monotonic())
    host = urlsplit(page.url).netloc

    def started(request: Request) -> None:
        if (request.method in {"POST", "PUT", "PATCH"} and request.resource_type in {"xhr", "fetch"}
                and urlsplit(request.url).netloc == host):
            activity.pending.add(request)
            activity.last_change = monotonic()
            activity.request_count += 1

    def finished(request: Request) -> None:
        if request in activity.pending:
            activity.pending.remove(request)
            activity.last_change = monotonic()

    page.on("request", started)
    page.on("requestfinished", finished)
    page.on("requestfailed", finished)
    try:
        yield activity
    finally:
        page.remove_listener("request", started)
        page.remove_listener("requestfinished", finished)
        page.remove_listener("requestfailed", finished)


@contextmanager
def _material_step(stage: str, failure_message: str):
    with log_step(stage) as metrics:
        try:
            yield metrics
        except (PlaywrightError, TimeoutError) as exc:
            raise PortalImportError(failure_message) from exc


def _assert_business_page(page: Page) -> None:
    if not is_business_page(page):
        raise PortalImportError("专用 Chrome 当前未停留在北京移动行业短信实名制系统，请进入业务页面后重试。")


def _portal_button(page: Page, name: str, *, selector: str = "button.to-button.to-box-link:visible") -> Locator:
    # 图标的 SVG title 可能被算入无障碍名称，使用门户按钮自己的文字定位。
    by_text = page.locator(selector).locator(
        f"xpath=self::button[.//text()[normalize-space(.)='{name}' and "
        "not(ancestor::*[local-name()='svg'])]]"
    )
    by_role = page.get_by_role("button", name=name, exact=True).and_(page.locator(":visible"))
    return by_text.or_(by_role)


def _material_table(page: Page, kind: MaterialPage) -> Locator:
    return page.locator(TABLE_SELECTOR).filter(has=page.get_by_role("columnheader", name=kind.column, exact=True))


async def open_material_page(page: Page, kind: MaterialPage) -> Locator:
    _assert_business_page(page)
    current = urlsplit(page.url)
    table = _material_table(page, kind)
    upload_form = page.locator(".to-upload:visible").or_(_port_import_panel_controls(page))
    with _material_step("打开材料业务页面", f"无法打开「{kind.label}」的门户页面。"):
        if current.fragment != kind.fragment:
            await page.goto(current._replace(fragment=kind.fragment).geturl(), wait_until="domcontentloaded", timeout=15000)
        if await upload_form.count():
            await page.reload(wait_until="domcontentloaded", timeout=15000)
    _assert_business_page(page)
    with _material_step("等待材料列表加载", f"已打开「{kind.label}」页面，但未定位到对应的材料列表。") as step:
        try:
            await table.wait_for(state="visible", timeout=6000)
        except PlaywrightTimeout:
            step["reloaded"] = True
            await page.reload(wait_until="domcontentloaded", timeout=15000)
            _assert_business_page(page)
            await table.wait_for(state="visible", timeout=10000)
        if urlsplit(page.url).fragment != kind.fragment:
            raise PortalImportError(f"门户未停留在「{kind.label}」对应的业务页面。")
    return table


async def _read_material_snapshot(table: Locator, metrics: dict, previous: dict | None = None) -> dict:
    last = None
    async with asyncio.timeout(12):
        while True:
            try:
                snapshot = await _read_table(table, allow_empty_marker=True)
            except PlaywrightTimeout:
                metrics["table_read_timeouts"] = metrics.get("table_read_timeouts", 0) + 1
                last = None
                await asyncio.sleep(0.25)
                continue
            total = snapshot["total"]
            rows = snapshot["rows"]
            metrics.update(table_columns=len(snapshot["headers"]), visible_rows=len(rows), total_known=total is not None)
            if total is not None:
                metrics["reported_total"] = total
            else:
                metrics.pop("reported_total", None)
            if (snapshot == last and snapshot != previous and total is not None
                    and ((0 < len(rows) <= total) if rows else total == 0)):
                return snapshot
            last = snapshot
            await asyncio.sleep(0.25)


async def find_material_rows(page: Page, kind: MaterialPage, name: str) -> list[dict]:
    label = f"「{kind.label}」"
    with _material_step("进入材料查询页面", f"未能打开{label}查询页面，请确认门户页面是否加载完成。"):
        table = await open_material_page(page, kind)
    container = table.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
    search = page.get_by_role("button", name="查询", exact=True)
    company_label = page.get_by_text(re.compile(r"^[*＊]?\s*(?:企业名称|单位名称)\s*[:：*＊]?\s*$"))
    form_selector = ".to-form.to-form-col-3:visible"
    with _material_step("定位材料查询表单", f"未能定位{label}查询表单，请核对页面筛选区域。"):
        form = container.locator(form_selector).filter(has=search)
        if not await form.count():
            form = page.locator(form_selector).filter(has=search).filter(has=company_label)
        await form.wait_for(state="visible", timeout=5000)
    with _material_step("重置材料查询条件", f"无法点击{label}查询表单的「重置」。"):
        await form.get_by_role("button", name="重置", exact=True).click(timeout=5000)
    with _material_step("填写材料查询的企业名称", f"在{label}查询表单中未能定位或填写「企业名称」输入框。"):
        company = form.locator("li").filter(has=company_label).locator("input:visible")
        await company.fill(name, timeout=5000)
        if await company.input_value(timeout=2000) != name:
            raise PortalImportError(f"{label}查询表单未接受输入的企业名称。")
    escaped = json.dumps(name)[1:-1]

    def matches_query(response) -> bool:
        target = urlsplit(response.url)
        if target.netloc != urlsplit(page.url).netloc or response.request.resource_type not in {"xhr", "fetch"}:
            return False
        parameters = unquote_plus(target.query + "\n" + (response.request.post_data or ""))
        return name in parameters or escaped in parameters

    with _material_step("等待材料查询响应", f"已点击{label}的「查询」，但没有收到与企业名称匹配的响应。") as step:
        async with page.expect_response(matches_query, timeout=15000) as pending:
            with _material_step("点击材料查询", f"无法点击{label}查询表单的「查询」。"):
                await form.get_by_role("button", name="查询", exact=True).click(timeout=5000)
        response = await pending.value
        step["http_status"] = response.status
        if not response.ok:
            raise PortalImportError(f"{label}查询收到运营商 HTTP {response.status}。")
    with _material_step("接收完整材料查询响应", f"{label}查询响应未完整返回。"):
        if await asyncio.wait_for(response.finished(), timeout=15):
            raise PortalImportError(f"{label}查询响应未完整返回。")

    with _material_step("读取材料查询结果", f"{label}查询已收到响应，但未能读取完整结果表。") as step:
        snapshot = await _read_material_snapshot(table, step)
        headers = snapshot["headers"]
        total = snapshot["total"]
        rows = list(zip(snapshot["rows"], snapshot["hints"], strict=True))
        while len(rows) < total:
            await container.get_by_role("button", name="下一页", exact=True).click(timeout=5000)
            snapshot = await _read_material_snapshot(table, step, snapshot)
            if snapshot["total"] != total or snapshot["headers"] != headers:
                raise PortalImportError(f"{label}查询结果在翻页时发生变化。")
            rows.extend(zip(snapshot["rows"], snapshot["hints"], strict=True))
        if len(rows) != total or not {"企业名称", "文件名称", kind.column} <= set(headers):
            raise PortalImportError(f"{label}查询未读到完整结果。")
    company_index = headers.index("企业名称")
    filename_index = headers.index("文件名称")
    matched = []
    seen_mask = False
    for values, hints in rows:
        company = values[company_index].strip()
        masked = "*" in company or "＊" in company
        seen_mask |= masked
        owner = re.sub(r"_\d+_\d+_[0-9A-Za-z]+$", "", Path(values[filename_index]).stem)
        mask_pattern = r".+".join(re.escape(part) for part in re.split(r"[*＊]+", company)) if masked else None
        if company == name or name in hints[company_index] or (owner == name and mask_pattern and re.fullmatch(mask_pattern, name)):
            matched.append(dict(zip(headers, values, strict=True)))
    if not matched and seen_mask:
        raise PortalImportError(f"{label}列表的企业名称已脱敏，暂无法通过完整名称或文件名核实匹配结果。")
    return matched


def material_type(kind: MaterialPage, value: str) -> str:
    value = value.strip().upper().replace("其他", "其它")
    for number, label in enumerate(kind.types, 1):
        if value == str(number) or label in value or re.match(rf"^{number}\s*[-.、]", value):
            return str(number)
    return ""


def resolve_material(kind: MaterialPage, rows: list[dict], required_type: str) -> MaterialMatch:
    required = material_type(kind, required_type)
    candidates: list[tuple[str, str]] = []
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
            candidates.append((filename, row.get("创建时间", "").strip()))
        else:
            active_without_filename = True

    status_note = ""
    if other_statuses:
        status_note = f"「{kind.label}」查到以下状态：{'、'.join(sorted(other_statuses))}。"
    filenames = {filename for filename, _ in candidates}
    if len(filenames) == 1:
        notice = status_note + "已使用正常生效的文件。" if status_note else None
        return MaterialMatch(filename=filenames.pop(), notice=notice)
    if filenames:
        try:
            dated = []
            for filename, created_at in candidates:
                timestamp = datetime.fromisoformat(created_at)
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=PORTAL_TIMEZONE)
                dated.append((timestamp, filename, created_at))
        except ValueError:
            problem = f"「{kind.label}」有多份正常生效的文件，其中有记录的创建时间无法识别，请在门户核对。"
        else:
            # 同一创建时间时，max 保留门户列表中先出现的记录。
            _, filename, created_at = max(dated, key=lambda item: item[0])
            notice = f"{status_note}「{kind.label}」已按创建时间使用最新文件 {filename}（{created_at}）。"
            return MaterialMatch(filename=filename, notice=notice)
    elif active_without_filename:
        problem = f"「{kind.label}」有正常生效的记录，但未取得完整文件名，请在运营商系统核对。"
    else:
        problem = f"缺少正常生效的「{kind.label}」，请核对材料状态或补传。"
    return MaterialMatch(problem=problem + status_note)


async def _notices(page: Page) -> set[str]:
    return {value.strip()[:300] for value in await page.locator(NOTICE_SELECTOR).all_inner_texts() if value.strip()}


async def _material_form_errors(page: Page) -> set[str]:
    inline = page.get_by_text(MATERIAL_FORM_REJECTION).and_(page.locator(":visible"))
    notices = await _notices(page)
    return {notice for notice in notices if FAILURE.search(notice) or MATERIAL_FORM_REJECTION.search(notice)} | {
        value.strip()[:300] for value in await inline.all_inner_texts() if value.strip()
    }


async def _outcome(page: Page, previous: set[str]) -> dict:
    for _ in range(60):
        _assert_business_page(page)
        for notice in sorted(await _notices(page) - previous):
            if FAILURE.search(notice):
                return {"status": "failed", "message": notice}
            if ACCEPTED.search(notice):
                return {"status": "submitted", "message": notice}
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


async def _select_labeled_material_file(page: Page, field: Locator, label: str, file: Path) -> None:
    with _material_step(f"选择{label}", f"已打开导入表单，但未能在「{label}」选择文件。"):
        native = field.locator('input[type="file"]:enabled')
        _assert_business_page(page)
        if await native.count() == 1:
            await native.set_input_files(str(file), timeout=5000)
        else:
            trigger = field.locator(".to-upload button:visible")
            if not await trigger.count():
                trigger = field.locator("button:visible")
            async with page.expect_file_chooser(timeout=5000) as pending:
                await trigger.click(timeout=5000)
            _assert_business_page(page)
            await (await pending.value).set_files(str(file), timeout=5000)


async def _wait_for_material_ready(
    page: Page, dialog: Locator, activity: MaterialActivity, previous_errors: set[str],
    fields: list[tuple[Locator, Path]], *, confirm: Locator | None = None, metrics: dict,
) -> None:
    settle = MATERIAL_CONFIRM_SETTLE_SECONDS if confirm is not None else MATERIAL_FILE_SETTLE_SECONDS
    stable_since = None
    busy = dialog.locator(':is([aria-busy="true"], [role="progressbar"], progress, .to-loading, .to-upload-loading):visible')
    busy_text = dialog.get_by_text(MATERIAL_BUSY_TEXT).and_(page.locator(":visible"))
    async with asyncio.timeout(MATERIAL_READY_TIMEOUT):
        while True:
            _assert_business_page(page)
            errors = await _material_form_errors(page) - previous_errors
            if errors:
                raise PortalImportError(sorted(errors)[0])
            waiting = 0
            for field, file in fields:
                displayed = field.locator('.to-upload input:not([type="file"]):visible')
                if await displayed.count() and not await displayed.evaluate_all(
                    "(inputs, name) => inputs.some(input => [input.value, input.title].some(value => value.endsWith(name)))",
                    file.name,
                ):
                    waiting += 1
            processing = await busy.first.count() > 0 or await busy_text.first.count() > 0
            enabled = confirm is None or (await confirm.count() == 1 and await confirm.is_enabled(timeout=1000))
            metrics.update(files_waiting_for_name=waiting, upload_indicator_visible=processing, confirm_enabled=enabled,
                           file_requests=activity.request_count, pending_file_requests=len(activity.pending))
            now = monotonic()
            if waiting or processing or not enabled or activity.pending:
                stable_since = None
            elif stable_since is None or activity.last_change > stable_since:
                stable_since = now
            elif now - stable_since >= settle:
                return
            await asyncio.sleep(0.2)


async def _select_material_files(
    page: Page, dialog: Locator, kind: MaterialPage, excel: Path, archive: Path,
    activity: MaterialActivity, previous_errors: set[str],
) -> list[tuple[Locator, Path]]:
    labeled = []
    for label, file in (("企业信息文件导入", excel), (kind.archive_label, archive)):
        pattern = re.compile(rf"^[*＊]?\s*{re.escape(label)}\s*[:：]?$")
        field = dialog.locator("li:visible").filter(has=page.get_by_text(pattern))
        if await field.count() == 1:
            labeled.append((field, label, file))
    if len(labeled) == 2:
        for field, label, file in labeled:
            await _select_labeled_material_file(page, field, label, file)
            with _material_step(f"等待{label}就绪", f"「{label}」仍未上传或校验完成，已暂停导入。") as step:
                await _wait_for_material_ready(page, dialog, activity, previous_errors, [(field, file)], metrics=step)
        return [(field, file) for field, _, file in labeled]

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
            with _material_step("等待材料文件就绪", "门户仍未确认选中的材料文件，已暂停导入。") as step:
                await _wait_for_material_ready(page, dialog, activity, previous_errors, [], metrics=step)
        return []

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
        with _material_step("等待材料文件就绪", "门户仍未确认选中的材料文件，已暂停导入。") as step:
            await _wait_for_material_ready(page, dialog, activity, previous_errors, [], metrics=step)
    return []


async def _click_bulk_import(page: Page, table: Locator, label: str, *, stage: str) -> None:
    with _material_step(stage, f"已打开{label}列表，但点击「批量导入」时页面发生变化。") as step:
        section = table.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
        # 工具栏与表格可能在不同的面板内，优先定位当前列表同一个面板中的按钮。
        visible_buttons = _portal_button(page, "批量导入")
        try:
            await visible_buttons.first.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeout as exc:
            step["button_matches"] = 0
            raise PortalImportError(f"已打开{label}列表，但未找到可见的「批量导入」按钮。") from exc

        scoped = section.locator(visible_buttons)
        scoped_count = await scoped.count()
        button = scoped if scoped_count else visible_buttons
        count = scoped_count or await visible_buttons.count()
        step.update(button_matches=count, within_list=bool(scoped_count))
        if not count:
            raise PortalImportError(f"{label}的「批量导入」按钮在页面刷新时消失。")
        if count != 1:
            raise PortalImportError(f"{label}页面找到 {count} 个「批量导入」按钮，无法确认应点击哪个。")

        _assert_business_page(page)
        try:
            await button.click(timeout=5000)
        except PlaywrightTimeout as exc:
            matches = await button.count()
            step["button_matches"] = matches
            if matches == 1:
                try:
                    state = await button.evaluate(
                        """button => {
                            const rect = button.getBoundingClientRect();
                            const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
                            return {
                                disabled: button.matches(':disabled') || !!button.closest('[aria-disabled="true"]'),
                                covered: !!hit && !button.contains(hit)
                            };
                        }""",
                        timeout=1000,
                    )
                except PlaywrightError:
                    state = {}
                step.update({f"button_{key}": value for key, value in state.items()})
                if state.get("disabled"):
                    raise PortalImportError(f"{label}的「批量导入」按钮当前不可用。") from exc
                if state.get("covered"):
                    raise PortalImportError(f"{label}的「批量导入」按钮被页面内容遮挡，请关掉门户弹窗后重试。") from exc
                raise PortalImportError(f"已定位{label}的「批量导入」按钮，但在等待点击时超时。") from exc
            raise PortalImportError(f"{label}的「批量导入」按钮在等待点击时发生变化。") from exc


async def _material_batch_hints(page: Page) -> set[str]:
    elements = page.get_by_text(MATERIAL_BATCH_NOTICE).and_(page.locator(":visible"))
    return {match[1] for text in await elements.all_inner_texts() for match in MATERIAL_BATCH_NOTICE.finditer(text)}


async def _submit_material_form(page: Page, confirm: Locator, metrics: dict) -> tuple[str, str]:
    previous = await _material_form_errors(page)
    previous_batches = await _material_batch_hints(page)
    with _observe_material_requests(page) as activity:
        try:
            await confirm.click(timeout=10000)
        except PlaywrightTimeout:
            errors = await _material_form_errors(page) - previous
            if not errors:
                raise
            metrics.update(failure_code="material_form_rejected", submit_requests=activity.request_count)
            return "", sorted(errors)[0]
        started_at = monotonic()
        batch_id = ""
        while True:
            errors = await _material_form_errors(page) - previous
            if errors:
                metrics.update(failure_code="material_form_rejected", submit_requests=activity.request_count)
                return "", sorted(errors)[0]
            batches = await _material_batch_hints(page) - previous_batches
            if len(batches) == 1:
                batch_id = next(iter(batches))
            elapsed = monotonic() - started_at
            if not activity.pending and (batch_id or (elapsed >= 1 and not await confirm.count()) or elapsed >= 10):
                break
            if elapsed >= 60:
                raise PortalImportError("材料提交仍在处理，操作已暂停。请在门户核对本次上传后再决定是否重传。")
            await asyncio.sleep(0.25)
        metrics.update(batch_hint_found=bool(batch_id), submit_requests=activity.request_count)

    if await confirm.count():
        back = _portal_button(page, "新增", selector=".to-header .back button.to-button:visible")
        await back.click(timeout=5000)
        await confirm.first.wait_for(state="hidden", timeout=5000)
    return batch_id, ""


def _batch_rows(snapshot: dict) -> list[dict]:
    return [dict(zip(snapshot["headers"], row, strict=True)) for row in snapshot["rows"]]


def _new_material_batches(snapshot: dict, previous: set[str], submitted: datetime) -> set[str]:
    batches = set()
    for row in _batch_rows(snapshot):
        batch = row.get("批次号", "")
        if not batch or batch in previous:
            continue
        try:
            created = datetime.fromisoformat(row.get("创建时间", ""))
        except ValueError:
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=PORTAL_TIMEZONE)
        if submitted - timedelta(seconds=15) <= created <= datetime.now(PORTAL_TIMEZONE) + timedelta(seconds=15):
            batches.add(batch)
    return batches


def _matches_uploaded_filenames(rows: list[dict], filenames: tuple[str, ...]) -> bool:
    def normalized(name: str) -> str:
        path = Path(name.strip())
        return (re.sub(r"_\d+_\d+_[0-9A-Za-z]+$", "", path.stem) + path.suffix).casefold()

    return bool(rows) and not (Counter(normalized(row["文件名称"]) for row in rows) - Counter(map(normalized, filenames)))


async def _show_all_material_states(page: Page, form: Locator) -> bool:
    widget = form.locator("li").filter(has=page.get_by_text("状态", exact=True)).locator(".to-select:visible")
    if await widget.count() != 1:
        return False
    all_options = re.compile(r"^(请选择|全部|全部状态|不限)$")
    if await widget.get_by_text(all_options).count():
        return True
    await widget.click(timeout=2500)
    option = page.get_by_text(all_options).and_(page.locator("body :not(.to-form *):visible"))
    try:
        await option.click(timeout=1800)
        return True
    except PlaywrightTimeout:
        await page.keyboard.press("Escape")
        return False


async def _wait_for_material_batch(
    page: Page, kind: MaterialPage, filenames: tuple[str, ...], batch_id: str, previous: set[str], submitted: datetime,
) -> dict:
    table = await open_material_page(page, kind)
    batch_field = page.locator("li").filter(has=page.get_by_text("批次号", exact=True)).locator("input:visible")
    form = page.locator(".to-form:visible").filter(has=batch_field).filter(has=page.get_by_role("button", name="查询", exact=True))
    await form.wait_for(state="visible", timeout=5000)
    await form.get_by_role("button", name="重置", exact=True).click(timeout=5000)
    log_event("设置材料状态筛选", all_statuses=await _show_all_material_states(page, form))
    container = table.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
    next_page = container.get_by_role("button", name="下一页", exact=True)
    expected = len(filenames)
    columns = {"文件名称", "状态", "批次号"}
    result = {"batch_id": batch_id, "active_count": 0, "records": []}
    deadline = monotonic() + MATERIAL_WAIT_SECONDS
    errors = 0
    while monotonic() < deadline:
        try:
            with log_step("查询本次材料批次", expected_rows=expected) as step:
                candidates = {batch_id} if batch_id else set()
                if not candidates:
                    await _submit_table_search(page, form, {"批次号": ""})
                    snapshot = await _read_material_snapshot(table, step)
                    candidates = _new_material_batches(snapshot, previous, submitted)
                matches = []
                for candidate in sorted(candidates):
                    await _submit_table_search(page, form, {"批次号": candidate})
                    data = await _read_paginated_table(
                        table, next_page, columns, filters={"批次号": candidate}, allow_empty_marker=True,
                    )
                    rows = data["rows"]
                    if batch_id or _matches_uploaded_filenames(rows, filenames):
                        matches.append((candidate, rows))
                if len(matches) == 1:
                    candidate, rows = matches[0]
                    records = [{"filename": row["文件名称"], "status": row["状态"]} for row in rows]
                    active = sum("".join(row["status"].split()) == ACTIVE_MATERIAL_STATUS for row in records)
                    step.update(batch_found=True, rows=len(records), active_rows=active)
                    result = {"batch_id": candidate, "active_count": active, "records": records}
                    if len(rows) == expected:
                        if active == expected and all(record["filename"] for record in records):
                            return {**result, "status": "submitted", "message": f"本次上传的 {expected} 条材料均已正常生效。"}
                        if any(MATERIAL_FAILED_STATUS.search(row["status"]) for row in records):
                            return {**result, "status": "failed", "message": "本次材料批次有未生效的记录，请查看状态。"}
                else:
                    step.update(batch_found=False, candidate_batches=len(candidates))
            errors = 0
        except (PlaywrightError, PortManagementError, TimeoutError) as exc:
            errors += 1
            log_event("重新查询本次材料批次", outcome="warning", error=exc, consecutive_errors=errors)
            if errors >= 3:
                return {**result, "status": "unconfirmed", "message": "已提交表单，材料列表连续查询失败，请在门户核对本次上传。"}
        await asyncio.sleep(MATERIAL_POLL_SECONDS)
    if result["batch_id"]:
        return {**result, "status": "processing", "message": f"已生效 {result['active_count']}/{expected} 条，门户可能仍在解析。"}
    return {**result, "status": "unconfirmed", "message": "材料列表暂未识别出本次上传批次，请在门户核对后再决定是否重传。"}


async def upload_materials(
    page: Page, kind: MaterialPage, excel: Path, archive: Path, filenames: tuple[str, ...],
    *, follows_material: bool = False,
) -> dict:
    label = f"「{kind.label}」"
    if follows_material:
        with log_step("等待上一批材料释放上传流程", wait_seconds=MATERIAL_SWITCH_PAUSE_SECONDS):
            await asyncio.sleep(MATERIAL_SWITCH_PAUSE_SECONDS)
    with _material_step("进入材料上传页面", f"未能打开{label}列表。"):
        table = await open_material_page(page, kind)
        if follows_material:
            with _material_step("等待下一类材料列表就绪", f"{label}列表切换后尚未就绪。") as step:
                step["wait_seconds"] = MATERIAL_LIST_SETTLE_SECONDS
                await asyncio.sleep(MATERIAL_LIST_SETTLE_SECONDS)
                _assert_business_page(page)
                if urlsplit(page.url).fragment != kind.fragment:
                    raise PortalImportError(f"门户已离开{label}列表，已暂停上传。")
                await table.wait_for(state="visible", timeout=5000)
        before = await _read_table(table, allow_empty_marker=True)
        existing_batches = {row.get("批次号", "") for row in _batch_rows(before)}
    await _click_bulk_import(page, table, label, stage="点击材料批量导入")
    confirm = _portal_button(page, "确定", selector=".to-submit button.to-button:visible")
    with _material_step("等待材料导入表单", f"已点击{label}的「批量导入」，但导入表单尚未就绪。") as step:
        await confirm.wait_for(state="visible", timeout=8000)
        await _wait_for_port_import_panel(confirm, step)
    # 文件区和确认按钮可能分别位于弹窗内的两个面板，向上找到同时包含二者的区域。
    dialog = confirm.locator("xpath=ancestor::div[.//input[@type='file'] or "
                             ".//*[contains(concat(' ',normalize-space(@class),' '),' to-upload ')]][1]")
    previous_errors = await _material_form_errors(page)
    with _observe_material_requests(page) as activity:
        with _material_step("选择材料 Excel 和 ZIP", f"已打开{label}导入表单，但未能选取 Excel 或 ZIP。"):
            await dialog.wait_for(state="visible", timeout=5000)
            fields = await _select_material_files(page, dialog, kind, excel, archive, activity, previous_errors)
        with _material_step("确认两份材料已就绪", f"{label}的文件仍在上传或校验，或「确定」不可用，已暂停导入。") as step:
            await _wait_for_material_ready(page, dialog, activity, previous_errors, fields, confirm=confirm, metrics=step)
    _assert_business_page(page)
    submitted = datetime.now(PORTAL_TIMEZONE)
    with _material_step("提交材料并返回列表", f"{label}表单已开始提交，但未能返回列表，请先查看门户记录。") as step:
        batch_id, error = await _submit_material_form(page, confirm, step)
    if error:
        return {"status": "failed", "message": error}
    with _material_step("确认本批材料状态", f"无法读取本次{label}的材料状态，请先在门户核对。") as step:
        result = await _wait_for_material_batch(page, kind, filenames, batch_id, existing_batches, submitted)
        step["active_rows"] = result["active_count"]
        if result["status"] != "submitted":
            step["failure_code"] = "material_batch_not_active"
        return result


async def _wait_for_port_import_panel(control: Locator, metrics: dict) -> None:
    last_layout = None
    async with asyncio.timeout(8):
        while True:
            layout = await control.evaluate(
                """field => {
                    const panel = field.closest('.to-gridItem-side') || field.closest('.to-boxContent') || field;
                    const rect = panel.getBoundingClientRect();
                    const control = field.getBoundingClientRect();
                    const width = document.documentElement.clientWidth;
                    const visible = Math.max(0, Math.min(rect.right, width) - Math.max(rect.left, 0));
                    let animating = false;
                    for (let el = field; el; el = el.parentElement) {
                        animating ||= el.getAnimations().some(animation =>
                            (animation.pending || animation.playState === 'running') &&
                            Number.isFinite(animation.effect?.getComputedTiming().endTime));
                    }
                    return {
                        panel_left_px: Math.round(rect.left),
                        panel_width_px: Math.round(rect.width),
                        panel_visible_width_px: Math.round(visible),
                        control_left_px: Math.round(control.left),
                        panel_animating: animating,
                        panel_in_view: visible > 0 && visible >= Math.min(rect.width, width) - 2 &&
                            control.left >= -2 && control.right <= width + 2
                    };
                }""",
                timeout=2000,
            )
            metrics.update(layout)
            if layout == last_layout and layout["panel_in_view"] and not layout["panel_animating"]:
                return
            last_layout = layout
            await asyncio.sleep(0.12)


async def _port_file_picker(page: Page, button: Locator, prompt: Locator, metrics: dict) -> FileChooser | Locator:
    dialog = button.locator("xpath=ancestor::div[contains(@class,'to-boxContent')][1]")
    dialog_field = dialog.locator('input[type="file"]:enabled')
    dialog_trigger = dialog.get_by_role("button", name=re.compile(r"^(?:选择|浏览)(?:文件)?$"))
    widget = button.locator("xpath=ancestor::*[contains(@class,'to-button-import')][1]")
    widget_trigger = widget.locator("button:visible").filter(has_not_text=PORT_FILE_BUTTON)
    await prompt.or_(dialog_field).or_(dialog_trigger).or_(widget_trigger).first.wait_for(state="attached", timeout=5000)

    prompt_count = await prompt.count()
    metrics["file_prompts"] = prompt_count
    fields = dialog_field
    trigger = dialog_trigger
    if prompt_count > 1:
        raise PortalImportError("端口导入窗口出现多个文件输入框，无法确认应使用哪个。")
    if prompt_count:
        picker = prompt.locator("xpath=ancestor::*[contains(concat(' ',normalize-space(@class),' '),' to-input ')][1]")
        if not await picker.count():
            picker = prompt.locator("xpath=..")
        suffix = picker.locator(".to-inputSuffix:visible")
        trigger = picker.locator('button:visible, [role="button"]:visible, label[for]:visible')
        if await suffix.count() == 1:
            trigger = suffix.locator('button:visible, [role="button"]:visible, label[for]:visible')
            if not await trigger.count():
                trigger = suffix
        picker_fields = picker.locator('input[type="file"]:enabled')
        if await picker_fields.count():
            fields = picker_fields
    if not await trigger.count():
        trigger = widget_trigger
    trigger_count = await trigger.count()
    field_count = await fields.count()
    metrics.update(chooser_triggers=trigger_count, native_file_fields=field_count)
    if trigger_count != 1:
        if field_count == 1:
            return fields
        raise PortalImportError("已打开真实发送端口文件导入窗口，未定位到唯一的文件选择控件。")
    _assert_business_page(page)
    async with page.expect_file_chooser(timeout=6000) as pending:
        await trigger.click(timeout=5000)
    return await pending.value


def _port_file_type_field(page: Page) -> Locator:
    return page.locator("li").filter(has=page.get_by_text("文件类型", exact=True)).locator(".to-select:visible")


def _port_import_prompt(page: Page) -> Locator:
    return page.get_by_placeholder("请选择要导入的文件", exact=True).and_(page.locator(":visible"))


def _port_import_panel_controls(page: Page) -> Locator:
    return _port_file_type_field(page).or_(_port_import_prompt(page)).or_(
        _portal_button(page, PORT_FILE_BUTTON, selector=PORT_FILE_BUTTON_SELECTOR)
    ).or_(_portal_button(page, "局数据端口文件导入", selector=PORT_FILE_BUTTON_SELECTOR))


async def _select_port_file_type(page: Page, field: Locator) -> Locator:
    button = _portal_button(page, PORT_FILE_BUTTON, selector=PORT_FILE_BUTTON_SELECTOR)
    selected = field.filter(has_text=re.compile(rf"^\s*{PORT_FILE_TYPE}\s*$"))
    with _material_step("选择真实发送端口文件", "未能确认「真实发送端口文件」类型，端口 Excel 尚未提交。") as step:
        changed = not await selected.count()
        if changed:
            await field.click(timeout=5000)
            option = page.get_by_text(PORT_FILE_TYPE, exact=True).and_(page.locator(":visible"))
            await option.click(timeout=5000)
            await selected.wait_for(state="visible", timeout=5000)
        await button.wait_for(state="visible", timeout=8000)
        await _wait_for_port_import_panel(button, step)
        step["changed_file_type"] = changed
    return button


async def close_port_import_panel(page: Page) -> None:
    panel_controls = _port_import_panel_controls(page)
    if not await panel_controls.count():
        return
    with _material_step("退出端口文件导入面板", "门户导入面板仍未关闭，请在 Chrome 中点击「文件导入」左侧的返回箭头。"):
        _assert_business_page(page)
        back = _portal_button(page, "文件导入", selector=".to-header .back button.to-button:visible")
        if await back.count() == 1:
            try:
                await back.click(timeout=4000)
                await panel_controls.first.wait_for(state="hidden", timeout=4000)
                return
            except PlaywrightError:
                log_event("门户返回未清除端口导入面板", reason="port_import_back_incomplete")
        # 同一业务页重新加载可清除残留在页面根节点上的选文件下拉框。
        _assert_business_page(page)
        await page.reload(wait_until="domcontentloaded", timeout=10000)
        _assert_business_page(page)
        await panel_controls.first.wait_for(state="hidden", timeout=4000)


async def upload_port_file(page: Page, workbook: Path, *, before_send: Callable[[], None]) -> dict:
    _assert_business_page(page)
    with _material_step("进入端口信息录入页", "未能进入门户的「端口信息录入」页面。"):
        url = urlsplit(page.url)
        if url.fragment != ENTRY_PAGE.fragment:
            await page.goto(url._replace(fragment=ENTRY_PAGE.fragment).geturl(),
                            wait_until="domcontentloaded", timeout=15000)
        _assert_business_page(page)
    prompt = _port_import_prompt(page)
    if await prompt.count():
        await close_port_import_panel(page)
    if not await _port_import_panel_controls(page).count():
        table = page.locator(TABLE_SELECTOR).filter(
            has=page.get_by_role("columnheader", name=ENTRY_PAGE.identifying_column, exact=True)
        )
        with _material_step("等待端口录入列表", "已进入端口信息录入页，但未等到录入列表。"):
            await table.wait_for(state="visible", timeout=10000)
        await _click_bulk_import(page, table, "「端口信息录入」", stage="点击端口批量导入")
    file_type = _port_file_type_field(page)
    with _material_step("等待端口文件导入表单", "未在端口文件导入表单中找到「文件类型」下拉框。"):
        await file_type.wait_for(state="visible", timeout=8000)
    with _material_step("等待端口导入面板就位", "端口导入面板未完整展开，请在门户确认面板是否仍被裁切。") as step:
        await _wait_for_port_import_panel(file_type, step)
    button = await _select_port_file_type(page, file_type)
    previous = await _notices(page)
    chooser = None
    if not await prompt.count():
        with _material_step("打开真实发送端口文件选择区", "已定位「真实发送端口文件导入」按钮，但未能点开。") as step:
            _assert_business_page(page)
            clicked = False
            try:
                async with page.expect_file_chooser(timeout=2500) as pending:
                    await button.click(timeout=5000)
                    clicked = True
                chooser = await pending.value
            except PlaywrightTimeout:
                if not clicked:
                    raise
            step["native_chooser_opened"] = chooser is not None
    if chooser is None:
        with _material_step("定位端口导入文件选择器", "已打开真实发送端口文件导入窗口，但文件选择控件未就绪。") as step:
            chooser = await _port_file_picker(page, button, prompt, step)
    with _material_step("发送端口 Excel", "已选定端口文件，上传结果待确认，请先到门户核对。"):
        _assert_business_page(page)
        before_send()
        if isinstance(chooser, Locator):
            await chooser.set_input_files(str(workbook), timeout=5000)
        else:
            await chooser.set_files(str(workbook), timeout=5000)
    with _material_step("等待端口导入回执", "已触发端口文件上传，未取得回执，请先到门户核对。"):
        result = await _outcome(page, previous)
    if result["status"] == "submitted":
        try:
            await close_port_import_panel(page)
        except (PortalImportError, PlaywrightError):
            result["portal_warning"] = "文件已提交。门户未能自动退出导入面板，请点击「文件导入」左侧的返回箭头。"
    return result


PORTAL_ERRORS = (PortalImportError, PlaywrightError, TimeoutError)
