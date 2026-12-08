"""解析北京移动模板，补齐运营商系统返回的材料文件名。"""

import re
from dataclasses import dataclass
from pathlib import Path
from unicodedata import normalize
from zipfile import ZipFile

from openpyxl import load_workbook


PORT = "真实发送端口号"
COMPANY = "真实发送端口号的单位名称"
SIGNATURE = "企业签名"
SIGNATURE_TYPE = "签名核验类型"
SIGNATURE_FILE = "签名核验证明材料"
CONSENT_TYPE = "商业性短信接收意愿类型"
CONSENT_FILE = "商业性短信接收意愿文件"
PORT_HEADERS = {PORT, COMPANY, SIGNATURE, SIGNATURE_TYPE, SIGNATURE_FILE, CONSENT_TYPE, CONSENT_FILE}
FIRST_PORT_ROW = 6  # 官方模板第一行是表头，第二至五行是说明和示例。


class ImportWorkbookError(ValueError):
    """业务文件缺少处理所需的数据或结构。"""


def cell_text(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


@dataclass(frozen=True)
class PortRow:
    row: int
    port: str
    signature: str
    signature_type: str
    company: str
    needs_consent: bool


class PortWorkbook:
    def __init__(self, workbook):
        self.workbook = workbook
        for sheet in workbook.worksheets:
            columns = {cell_text(cell.value): cell.column for cell in sheet[1] if cell.value is not None}
            if PORT_HEADERS <= columns.keys():
                self.sheet = sheet
                self.columns = columns
                return
        raise ImportWorkbookError("端口导入文件缺少模板表头，请使用北京移动局数据端口模板。")

    def rows(self) -> list[PortRow]:
        rows = []
        for number, values in enumerate(self.sheet.iter_rows(min_row=FIRST_PORT_ROW, values_only=True), FIRST_PORT_ROW):
            if not any(cell_text(value) for value in values):
                continue
            fields = {key: cell_text(values[self.columns[key] - 1]) for key in PORT_HEADERS}
            rows.append(PortRow(number, fields[PORT], fields[SIGNATURE], fields[SIGNATURE_TYPE], fields[COMPANY],
                                fields[CONSENT_TYPE] == "1"))
        if not rows:
            raise ImportWorkbookError("端口导入文件没有业务记录。")
        return rows

    def fill(self, row: PortRow, signature: str, consent: str | None) -> None:
        for column, filename in ((SIGNATURE_FILE, signature), (CONSENT_FILE, consent)):
            if filename is not None:
                cell = self.sheet.cell(row.row, self.columns[column], filename)
                cell.data_type = "s"


def read_query_child_ports(excel: Path) -> tuple[list[str], list[str]]:
    """读取端口导入模板或带子端口号表头的清单。"""
    workbook = load_workbook(excel, read_only=True, data_only=True)
    try:
        template_sheets = []
        simple_sheets = []
        for sheet in workbook.worksheets:
            header = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            columns = {re.sub(r"\s+", "", cell_text(value)): index for index, value in enumerate(header, 1) if value is not None}
            if PORT_HEADERS <= columns.keys():
                template_sheets.append((sheet, columns[PORT], FIRST_PORT_ROW))
            elif PORT in columns or "子端口号" in columns:
                simple_sheets.append((sheet, columns.get(PORT) or columns["子端口号"], 2))

        sheets = template_sheets or simple_sheets
        if not sheets:
            raise ImportWorkbookError("Excel 首行未找到「真实发送端口号」或「子端口号」列。")

        ports: dict[str, None] = {}
        invalid_rows: list[str] = []
        for sheet, column, first_row in sheets:
            cells = sheet.iter_rows(min_row=first_row, min_col=column, max_col=column)
            for number, (cell,) in enumerate(cells, first_row):
                value = cell.value
                port = normalize("NFKC", cell_text(value))
                if not port:
                    continue
                if isinstance(value, (int, float)) and not isinstance(value, bool) and port.isascii() and port.isdecimal():
                    zero_format = getattr(cell, "number_format", "") or ""
                    if re.fullmatch(r"0+", zero_format):
                        port = port.zfill(len(zero_format))
                if re.fullmatch(r"[0-9]{1,64}", port):
                    ports[port] = None
                else:
                    invalid_rows.append(f"{sheet.title} 第 {number} 行")
        if not ports:
            raise ImportWorkbookError("Excel 的子端口列未找到有效号码，请核对数据行。")
        return list(ports), invalid_rows
    finally:
        workbook.close()


def material_filenames(excel: Path, archive: Path, type_header: str) -> tuple[str, ...]:
    workbook = load_workbook(excel, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            first = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            headers = [cell_text(value) for value in first]
            if {"企业名称", "文件名称"} <= set(headers) and any(key.startswith(type_header) for key in headers):
                filenames = [cell_text(row[headers.index("文件名称")])
                             for row in sheet.iter_rows(min_row=2, values_only=True)
                             if any(cell_text(value) for value in row)]
                break
        else:
            raise ImportWorkbookError(f"材料 Excel 不包含「{type_header}」对应的模板表头。")
    finally:
        workbook.close()

    with ZipFile(archive) as zipped:
        archive_names = set()
        for member in zipped.infolist():
            if not member.is_dir():
                archive_names.add(Path(member.filename).name)
                if not member.flag_bits & 0x800:
                    try:
                        archive_names.add(Path(member.filename.encode("cp437").decode("gb18030")).name)
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        pass
    if not filenames:
        raise ImportWorkbookError(f"「{type_header}」材料 Excel 没有业务记录。")
    missing = sum(name not in archive_names or not name for name in filenames)
    if missing:
        raise ImportWorkbookError(f"「{type_header}」材料 Excel 有 {missing} 条记录的文件名称为空或未在 ZIP 中找到。")
    return tuple(filenames)


def validate_material_files(excel: Path, archive: Path, type_header: str) -> int:
    return len(material_filenames(excel, archive, type_header))
