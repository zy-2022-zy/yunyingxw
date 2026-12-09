"""读取报备表、上传失败明细和门户审核导出。"""

from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import xlrd
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

MAX_REPORTS = 10_000
PORT = "子端口号"
FAILURE = "失败原因"
AUDIT = "审核状态"
IDENTITY_FIELDS = (
    "签名", "归属省", "消息类型", "局数据范围", "报备链接", "示例链接", "报备号码1", "报备号码2",
)
ALIASES = {"报备短链": "报备链接", "长链接": "示例链接", "报备网址": "报备链接", "审核结果": AUDIT}


@dataclass
class ReportRow:
    number: int
    values: dict[str, str]

    @property
    def port(self) -> str:
        return self.values[PORT]


def _text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def _header(value: object) -> str:
    label = "".join(_text(value).strip("*＊").split())
    return ALIASES.get(label, label)


def _parse(rows, required: set[str], *, limit: int | None, ports: set[str] | None) -> list[ReportRow]:
    numbered = enumerate(rows, 1)
    for _, row in numbered:
        names = [_header(value) for value in row]
        if required.issubset(names):
            break
    else:
        raise ValueError("表格中缺少所需字段（" + "、".join(sorted(required)) + "）。")

    records = []
    port_column = names.index(PORT)
    for number, row in numbered:
        if ports is not None and (port_column >= len(row) or _text(row[port_column]) not in ports):
            continue
        if not any(_text(value) for value in row):
            continue
        if limit is not None and len(records) >= limit:
            raise ValueError("每批报备最多 1 万条。")
        values = {name: _text(row[index]) if index < len(row) else "" for index, name in enumerate(names) if name}
        records.append(ReportRow(number, values))
    return records


def _xls_row(cells, date_mode: int):
    return tuple(
        xlrd.xldate_as_datetime(cell.value, date_mode) if cell.ctype == xlrd.XL_CELL_DATE else cell.value
        for cell in cells
    )


def read_rows(
    path: Path, *columns: str, limit: int | None = None, ports: set[str] | None = None,
) -> list[ReportRow]:
    required = {PORT, *columns}
    try:
        if path.suffix.lower() == ".xls":
            workbook = xlrd.open_workbook(str(path), on_demand=True)
            try:
                sheet = workbook.sheet_by_index(0)
                rows = (_xls_row(sheet.row(i), workbook.datemode) for i in range(sheet.nrows))
                return _parse(rows, required, limit=limit, ports=ports)
            finally:
                workbook.release_resources()
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            return _parse(workbook.worksheets[0].iter_rows(values_only=True), required, limit=limit, ports=ports)
        finally:
            workbook.close()
    except (BadZipFile, IndexError, InvalidFileException, KeyError, OSError, ParseError, xlrd.XLRDError) as exc:
        raise ValueError("无法读取表格，请使用有效的 Excel 文件。") from exc


def read_original(path: Path) -> list[ReportRow]:
    records = read_rows(path, limit=MAX_REPORTS)
    if not records:
        raise ValueError("报备表没有数据行。")
    return records


def validate_proof(path: Path) -> None:
    try:
        with ZipFile(path) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            allowed = {".png", ".jpg", ".jpeg"}
            if not files or any(Path(item.filename).suffix.lower() not in allowed for item in files):
                raise ValueError("证明材料 ZIP 至少包含一张图片，仅支持 PNG、JPG、JPEG。")
    except BadZipFile as exc:
        raise ValueError("证明材料无法读取，请使用有效的 ZIP 压缩包。") from exc


def identity_score(original: ReportRow, evidence: dict[str, str], *, audit: bool) -> int | None:
    score = 0
    for field in IDENTITY_FIELDS:
        left, right = original.values.get(field), evidence.get(field)
        if not left or not right:
            continue
        if audit and field in {"报备号码1", "报备号码2"} and "*" in right:
            continue
        if left != right:
            if not audit or field == "签名":
                return None
            continue
        score += 1
    return score
