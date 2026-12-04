"""先导入可选材料，再按业务行补齐端口模板并提交。"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from fastapi import HTTPException, UploadFile
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from playwright.async_api import Page

from app.core.operation_log import log_event, log_step, mark_operation_partial
from app.operators.beijing_mobile.import_portal import (
    CONSENT_PAGE, PORTAL_ERRORS, SIGNATURE_PAGE, MaterialMatch, MaterialPage, PortalImportError,
    find_material_rows, resolve_material, upload_materials, upload_port_file,
)
from app.operators.beijing_mobile.import_workbook import ImportWorkbookError, PortRow, PortWorkbook, material_filenames
from app.services.beijing_mobile_task_store import BeijingMobileTaskStore


FILE_LIMIT = 50 * 1024 * 1024
WORKBOOK_ERRORS = (BadZipFile, InvalidFileException, KeyError, ParseError, ValueError)


@dataclass(frozen=True)
class MaterialFiles:
    excel: Path
    archive: Path
    filenames: tuple[str, ...]


async def stage_import_file(upload: UploadFile, path: Path) -> Path:
    if Path(upload.filename or "").suffix.lower() != path.suffix:
        raise HTTPException(422, f"「{path.stem}」需要 {path.suffix} 文件。")
    size = 0
    with log_step("暂存导入文件") as step, path.open("wb") as output:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > FILE_LIMIT:
                raise HTTPException(413, "单个导入文件不能超过 50 MB。")
            output.write(chunk)
        if not size:
            raise HTTPException(422, f"「{path.stem}」不能为空文件。")
        step["bytes"] = size
    return path


async def stage_material_files(
    folder: Path, kind: MaterialPage, excel: UploadFile | None, archive: UploadFile | None
) -> MaterialFiles | None:
    if excel is None and archive is None:
        return None
    if excel is None or archive is None:
        raise HTTPException(422, f"补传「{kind.label}」时请同时选择 Excel 和 ZIP。")
    excel_path = await stage_import_file(excel, folder / (kind.label + ".xlsx"))
    zip_path = await stage_import_file(archive, folder / (kind.label + ".zip"))
    with log_step(f"核对{kind.label} Excel 和 ZIP") as step:
        try:
            filenames = await asyncio.to_thread(material_filenames, excel_path, zip_path, kind.column)
        except ImportWorkbookError as exc:
            raise HTTPException(422, str(exc)) from exc
        except WORKBOOK_ERRORS as exc:
            raise HTTPException(422, "上传的材料 Excel 或 ZIP 无法读取，请检查文件格式。") from exc
        step["rows"] = len(filenames)
    return MaterialFiles(excel_path, zip_path, filenames)


def read_port_workbook(path: Path) -> PortWorkbook:
    workbook = load_workbook(path)
    try:
        return PortWorkbook(workbook)
    except BaseException:
        workbook.close()
        raise


def _save_port_workbook(book: PortWorkbook, output: Path) -> None:
    output.parent.mkdir(parents=True)
    temporary = output.parent / "workbook.part"
    try:
        book.workbook.save(temporary)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)


async def import_material(
    page: Page, kind: MaterialPage, files: MaterialFiles | None, *, follows_material: bool = False,
) -> dict:
    if files is None:
        return {"material": kind.label, "status": "skipped", "message": "使用运营商系统中已有的材料。"}
    stage = "导入签名核验材料" if kind == SIGNATURE_PAGE else "导入承诺书"
    with log_step(stage) as step:
        try:
            result = await upload_materials(
                page, kind, files.excel, files.archive, files.filenames, follows_material=follows_material,
            )
        except PORTAL_ERRORS as error:
            result = {"status": "unconfirmed", "message": str(error) if isinstance(error, PortalImportError) else
                      "材料导入未完成确认，请在运营商系统核对结果后再重传。"}
        if result["status"] != "submitted":
            step["failure_code"] = "material_import_not_confirmed"
    return {"material": kind.label, "expected_count": len(files.filenames), **result}


async def run_port_import(
    page: Page, book: PortWorkbook, rows: list[PortRow], signature_files: MaterialFiles | None,
    consent_files: MaterialFiles | None, *, original_filename: str, store: BeijingMobileTaskStore,
) -> dict:
    signature_result = await import_material(page, SIGNATURE_PAGE, signature_files)
    if consent_files is not None and signature_result["status"] not in {"submitted", "skipped"}:
        log_event("暂缓导入承诺书", outcome="skipped", reason="signature_batch_not_active")
        consent_result = {
            "material": CONSENT_PAGE.label, "status": "deferred",
            "expected_count": len(consent_files.filenames), "message": "签名材料尚未确认全部生效，本次承诺书未开始上传。",
        }
    else:
        consent_result = await import_material(
            page, CONSENT_PAGE, consent_files, follows_material=signature_result["status"] == "submitted",
        )
    material_results = [signature_result, consent_result]
    if any(item["status"] not in {"submitted", "skipped"} for item in material_results):
        mark_operation_partial()
        return {
            "row_count": len(rows), "issues": [], "warnings": [], "materials": material_results,
            "status": "blocked", "message": "本次补传的材料尚未全部正常生效，端口 Excel 尚未提交。",
        }
    portal_rows: dict[tuple[MaterialPage, str], list[dict] | MaterialMatch] = {}
    issues = []
    warnings = []

    async def lookup(kind: MaterialPage, name: str, required_type: str) -> MaterialMatch:
        if not name:
            field = "企业签名" if kind == SIGNATURE_PAGE else "真实发送端口号的单位名称"
            return MaterialMatch(problem=f"缺少「{field}」，无法查找{kind.label}。")
        key = (kind, name)
        if key not in portal_rows:
            try:
                with log_step("按企业查询签名材料" if kind == SIGNATURE_PAGE else "按单位名称查询承诺书") as step:
                    portal_rows[key] = await find_material_rows(page, kind, name)
                    step["rows"] = len(portal_rows[key])
            except PORTAL_ERRORS as error:
                message = str(error) if isinstance(error, PortalImportError) else f"{kind.label}查询未完成，请查看对应日志编号定位失败步骤。"
                portal_rows[key] = MaterialMatch(problem=message)
        candidates = portal_rows[key]
        if isinstance(candidates, MaterialMatch):
            return candidates
        return resolve_material(kind, candidates, required_type)

    with log_step("逐行核对并回填材料", rows=len(rows)) as step:
        for row in rows:
            signature = await lookup(SIGNATURE_PAGE, row.signature, row.signature_type)
            consent = await lookup(CONSENT_PAGE, row.company, "1") if row.needs_consent else MaterialMatch()
            problems = [reason for reason in ("缺少真实发送端口号。" if not row.port else None,
                                              signature.problem, consent.problem) if reason]
            notices = [notice for notice in (signature.notice, consent.notice) if notice]
            row_info = {"row": row.row, "port": row.port, "signature": row.signature, "company": row.company}
            if problems:
                issues.append({**row_info, "reasons": problems + notices})
                continue
            if notices:
                warnings.append({**row_info, "reasons": notices})
            book.fill(row, signature.filename, consent.filename)
        step["blocked_rows"] = len(issues)
        step["warning_rows"] = len(warnings)

    result = {"row_count": len(rows), "issues": issues, "warnings": warnings, "materials": material_results}
    if issues:
        mark_operation_partial()
        return {**result, "status": "blocked", "message": "请根据问题清单补齐材料或核对查询状态，端口 Excel 尚未提交。"}

    workbook_id = uuid4()
    output = store.port_workbook_directory(workbook_id) / original_filename
    with log_step("生成补齐后的端口 Excel", rows=len(rows)):
        await asyncio.to_thread(_save_port_workbook, book, output)

    upload_id = None

    def record_upload() -> None:
        nonlocal upload_id
        child_ports = list(dict.fromkeys(row.port for row in rows))
        with log_step("保存端口上传记录", child_ports=len(child_ports)) as step:
            upload_id = store.record_port_import(
                original_filename, child_ports, portal_filename=output.name, workbook_id=workbook_id.hex,
            )
            step["upload_id"] = upload_id

    with log_step("提交真实发送端口文件") as step:
        try:
            submitted = await upload_port_file(page, output, before_send=record_upload)
        except PORTAL_ERRORS as error:
            submitted = {"status": "unconfirmed", "message": str(error) if isinstance(error, PortalImportError) else
                         "未能确认端口导入结果，请先在运营商系统核对再决定是否重传。"}
        if submitted["status"] != "submitted":
            step["failure_code"] = "port_import_not_confirmed"
            mark_operation_partial()
    if upload_id is not None:
        store.update_port_import(upload_id, submitted["status"])
        result["upload_id"] = upload_id
    return {**result, **submitted, "filename": output.name, "workbook_id": workbook_id.hex}
