"""Validate import files and interpret the two Hangzhou Telecom CSV logs."""

import base64
import binascii
import csv
import io
import stat
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel


MAX_UPLOAD_BYTES = 50 * 1024 * 1024
EXCEL_SUFFIXES = {".xls", ".xlsx"}
LogStage = Literal["province", "group"]
LOG_FIELDS = {
    "province": ("errorLogFileName", "errorLogFile"),
    "group": ("groupErrorLogFileName", "groupErrorLogFile"),
}
PORT_HEADERS = ("主端口号", "所属主端口", "所属主端口号")
CHILD_HEADERS = ("子端口号", "子端口")


class ImportFileError(ValueError):
    pass


def platform_basename(value: str) -> str:
    return PurePosixPath(value.strip().replace("\\", "/")).name


def prepare_import(filename: str, content: bytes) -> tuple[str, bytes, list[str]]:
    name = platform_basename(filename)
    suffix = PurePosixPath(name).suffix.lower()
    if not content:
        raise ImportFileError("上传文件为空。")
    if suffix not in EXCEL_SUFFIXES | {".zip"} or any(ord(c) < 32 for c in name):
        raise ImportFileError("请上传平台模板 Excel（.xls、.xlsx）或包含 Excel 的 ZIP。")

    if suffix == ".xls":
        if not content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            raise ImportFileError("文件内容与 .xls 格式不匹配。")
    else:
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                if suffix == ".zip":
                    files = []
                    total_size = 0
                    for entry in archive.infolist():
                        path = PurePosixPath(entry.filename.replace("\\", "/"))
                        if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]):
                            raise ImportFileError("ZIP 中包含无效路径。")
                        if entry.is_dir():
                            continue
                        if entry.flag_bits & 1 or stat.S_ISLNK(entry.external_attr >> 16):
                            raise ImportFileError("ZIP 中包含加密文件或链接。")
                        if path.suffix.lower() not in EXCEL_SUFFIXES or not entry.file_size:
                            raise ImportFileError("ZIP 内应包含有效的 .xls 或 .xlsx 文件。")
                        total_size += entry.file_size
                        if total_size > MAX_UPLOAD_BYTES:
                            raise ImportFileError("ZIP 内 Excel 文件合计不能超过 50 MB。")
                        files.append(path.name)
                    if not files:
                        raise ImportFileError("ZIP 中没有 Excel 文件。")
                    return name, content, files
                if not {"[Content_Types].xml", "xl/workbook.xml"} <= set(archive.namelist()):
                    raise ImportFileError("文件内容与 .xlsx 格式不匹配。")
        except zipfile.BadZipFile as exc:
            raise ImportFileError("无法读取 Excel 或 ZIP 文件，请核对文件格式。") from exc

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, content)
    return PurePosixPath(name).stem + ".zip", buffer.getvalue(), [name]


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _integer(value) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 12:
        return int(value)
    return None


def read_log_file(row: dict, stage: LogStage) -> bytes | None:
    _, content_key = LOG_FIELDS[stage]
    content = row.get(content_key)
    if not isinstance(content, str) or not content.strip():
        return None
    try:
        return base64.b64decode("".join(content.split()), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ImportFileError("平台返回的 CSV 文件编码无效。") from exc


@dataclass
class CsvEntry:
    row_number: int | None
    pport: str
    cport: str
    field: str
    reason: str

    @property
    def port_key(self) -> tuple[str, str] | None:
        return (self.pport, self.cport) if self.pport and self.cport else None


def _read_csv(content: bytes) -> list[CsvEntry]:
    encodings = ("utf-16",) if content.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            decoded = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ImportFileError("无法识别平台 CSV 的字符编码。")

    def text_at(row: list[str], positions: list[int], *, digits: bool = False) -> str:
        for pos in positions:
            value = row[pos].strip().strip("'") if pos < len(row) else ""
            if value and (not digits or value.isascii() and value.isdecimal()):
                return value
        return ""

    try:
        rows = csv.reader(io.StringIO(decoded, newline=""), strict=True)
        header = [h.strip() for h in next(rows, [])]
        if not header:
            return []
        positions = {
            name: [i for i, column in enumerate(header) if column in aliases]
            for name, aliases in {
                "row": ("错误数据行号", "数据行号", "行号"),
                "pport": PORT_HEADERS,
                "cport": CHILD_HEADERS,
                "field": ("错误字段名", "错误字段"),
                "reason": ("错误原因", "失败原因", "处理结果"),
            }.items()
        }
        if not positions["cport"] or not positions["reason"]:
            raise ImportFileError("平台 CSV 缺少子端口号或结果列。")
        return [
            CsvEntry(
                _integer(text_at(row, positions["row"], digits=True)),
                text_at(row, positions["pport"], digits=True),
                text_at(row, positions["cport"], digits=True),
                text_at(row, positions["field"]),
                text_at(row, positions["reason"]),
            )
            for row in rows if any(value.strip() for value in row)
        ]
    except csv.Error as exc:
        raise ImportFileError("平台 CSV 内容格式无效。") from exc


class ImportPortResult(BaseModel):
    row_number: int | None
    pport: str
    cport: str
    status: Literal["province_failed", "awaiting_group", "group_failed", "group_passed", "unknown"]
    province_field: str = ""
    province_reason: str = ""
    group_field: str = ""
    group_reason: str = ""


class ImportLog(BaseModel):
    file_name: str
    operator: str
    operated_at: str
    province_state: int | None
    province_status: str
    group_state: int | None
    group_status: str
    status: Literal["province_processing", "province_failed", "awaiting_group", "group_completed", "unknown"]
    province_file: str | None
    group_file: str | None
    records: list[ImportPortResult]
    warnings: list[str]


def _stage_entries(row: dict, stage: LogStage, warnings: list[str]) -> tuple[str | None, list[CsvEntry], bool]:
    name_key, content_key = LOG_FIELDS[stage]
    title = "省侧" if stage == "province" else "集团"
    filename = platform_basename(_text(row.get(name_key)))
    try:
        data = read_log_file(row, stage)
    except ImportFileError as exc:
        warnings.append(title + "文件：" + str(exc))
        return None, [], False
    if not data:
        return None, [], not (filename or row.get(content_key))
    filename = filename or title + "处理日志.csv"
    try:
        return filename, _read_csv(data), True
    except ImportFileError as exc:
        warnings.append(title + "文件：" + str(exc))
        return filename, [], False


def build_import_log(row: dict) -> ImportLog:
    province_state = _integer(row.get("importStatus"))
    group_state = _integer(row.get("groupProcessState"))
    warnings: list[str] = []
    province_file, province, province_readable = _stage_entries(row, "province", warnings)
    group_file, group, group_readable = _stage_entries(row, "group", warnings)
    group_by_port: dict[tuple[str, str], list[CsvEntry]] = {}
    for entry in group:
        if entry.port_key:
            group_by_port.setdefault(entry.port_key, []).append(entry)
    group_readable = group_readable and all(entry.port_key and entry.reason for entry in group)

    records: list[ImportPortResult] = []
    matched: set[tuple[str, str]] = set()
    for entry in province:
        values = dict(row_number=entry.row_number, pport=entry.pport, cport=entry.cport,
                      province_field=entry.field, province_reason=entry.reason)
        if "录入成功" not in entry.reason:
            records.append(ImportPortResult(status="province_failed" if entry.reason else "unknown", **values))
            continue
        failures = group_by_port.get(entry.port_key, [])
        if failures:
            matched.add(entry.port_key)
            reasons = "；".join(dict.fromkeys(item.reason for item in failures if item.reason))
            fields = "；".join(dict.fromkeys(item.field for item in failures if item.field))
            records.append(ImportPortResult(status="group_failed" if reasons else "unknown",
                                            group_field=fields, group_reason=reasons, **values))
        elif group_state == 3:
            records.append(ImportPortResult(status="group_passed" if group_readable and entry.port_key else "unknown", **values))
        else:
            records.append(ImportPortResult(status="awaiting_group", **values))
    for entry in group:
        if entry.port_key not in matched:
            records.append(ImportPortResult(row_number=entry.row_number, pport=entry.pport, cport=entry.cport,
                                            status="group_failed" if entry.reason else "unknown",
                                            group_field=entry.field, group_reason=entry.reason))

    status = "unknown"
    if province_state in (1, 2):
        status = "province_processing"
    elif province_state == 3:
        if group_state == 3:
            status = "group_completed"
        elif group_state in (None, 0, 1) and province_readable and records and all(
            record.status == "province_failed" for record in records
        ):
            status = "province_failed"
        elif group_state in (1, 2) or any(record.status == "awaiting_group" for record in records):
            status = "awaiting_group"
    return ImportLog(
        file_name=_text(row.get("fileName")), operator=_text(row.get("operator")),
        operated_at=_text(row.get("operateTime")), province_state=province_state, group_state=group_state,
        province_status=_text(row.get("importStatusName")) or {1: "未执行", 2: "执行中", 3: "执行完成"}.get(province_state, "—"),
        group_status=_text(row.get("groupProcessStateName")) or {1: "未发送集团", 2: "集团处理中", 3: "集团处理完成"}.get(group_state, "—"),
        status=status, province_file=province_file, group_file=group_file, records=records, warnings=warnings,
    )
