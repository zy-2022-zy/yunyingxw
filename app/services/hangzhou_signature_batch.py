"""Read the signature workbook and keep receipts for submitted Excel batches."""

import hashlib
import io
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from time import time
from typing import Literal
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel

from app.operators.hangzhou_telecom import Attachments


MAX_ROWS = 100
MAX_BATCH_BYTES = 100 * 1024 * 1024
STALE_SECONDS = 180
TYPES = {"商标类": 1, "专利类": 2, "软著类": 3, "网站类": 4, "公司简称类": 5, "管控类": 6}
HEADERS = {
    "企业名称": "company_name", "统一社会信用代码": "credit_code", "签名": "signature", "签名类型": "signature_type",
    **{f"活动字段{i}": f"custom_field{i}" for i in range(1, 7)},
    "单位证件文件名": "attach_file1", "签名证明文件名": "attach_file2",
}
SHEET = "签名申请"
ROW_HEADERS = 5
RowStatus = Literal["ready", "invalid", "queued", "sending", "submitted", "rejected", "unknown", "not_sent"]


class BatchError(ValueError):
    pass


class BatchRow(BaseModel):
    row_number: int
    company_name: str = ""
    signature: str = ""
    signature_type: int | None = None
    status: RowStatus = "ready"
    message: str = ""


class BatchPreview(BaseModel):
    file_name: str
    batch_id: str | None = None
    rows: list[BatchRow]


class BatchResult(BaseModel):
    batch_id: str
    state: Literal["running", "finished", "interrupted"]
    rows: list[BatchRow]


@dataclass
class Application:
    row_number: int
    params: dict
    attachments: Attachments


def _value(cell) -> str:
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def read_workbook(content: bytes) -> list[tuple[int, dict[str, str], str]]:
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > MAX_BATCH_BYTES:
                raise BatchError("Excel 解压后超过 100 MB，请使用精简的申请模板。")
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
    except BatchError:
        raise
    except (BadZipFile, InvalidFileException, KeyError, ValueError, SyntaxError, OSError) as exc:
        raise BatchError("无法读取 Excel，请使用签名批量申请模板（.xlsx）。") from exc
    try:
        if SHEET not in workbook.sheetnames:
            raise BatchError(f"Excel 缺少「{SHEET}」工作表。请使用批量申请模板。")
        sheet = workbook[SHEET]
        if sheet.max_row is not None and sheet.max_row > 10_000:
            raise BatchError("工作表范围过大。请将申请数据复制到新下载的模板中。")
        columns = next(sheet.iter_rows(min_row=ROW_HEADERS, max_row=ROW_HEADERS, min_col=2, max_col=13), ())
        headers = [_value(cell) for cell in columns]
        if set(headers) != set(HEADERS) or len(set(headers)) != len(headers):
            raise BatchError("模板表头已变更。请保留「签名申请」表第 5 行的全部字段。")
        keys = [HEADERS[label] for label in headers]
        rows = []
        for number, cells in enumerate(sheet.iter_rows(min_row=ROW_HEADERS + 1, min_col=2, max_col=13), ROW_HEADERS + 1):
            if number > 10_000:
                raise BatchError("工作表范围过大。请将申请数据复制到新下载的模板中。")
            values = {key: _value(cell) for key, cell in zip(keys, cells)}
            if not any(values.values()):
                continue
            has_formula = any(cell.data_type == "f" for cell in cells)
            code_cell = cells[keys.index("credit_code")]
            numeric_code = code_cell.value is not None and not isinstance(code_cell.value, str)
            message = "请将公式替换为实际值。" if has_formula else "请将统一社会信用代码设为文本后重新填写。" if numeric_code else ""
            rows.append((number, values, message))
            if len(rows) > MAX_ROWS:
                raise BatchError(f"每批最多 {MAX_ROWS} 条签名申请。请分批填写。")
        if not rows:
            raise BatchError("Excel 中没有申请数据。请从第 6 行开始填写。")
        return rows
    except BatchError:
        raise
    except (BadZipFile, SyntaxError, ValueError) as exc:
        raise BatchError("无法读取工作表，请重新保存 Excel 后上传。") from exc
    finally:
        workbook.close()


def application_batch_id(applications: list[Application], namespace: tuple[str, str]) -> str:
    digests = {}
    items = []
    for item in applications:
        files = {}
        for field, (name, data, media_type) in item.attachments.items():
            if id(data) not in digests:
                digests[id(data)] = hashlib.sha256(data).hexdigest()
            files[field] = (name, media_type, digests[id(data)])
        items.append((item.row_number, item.params, files))
    data = json.dumps((namespace, items), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


class BatchReceipts:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY, state TEXT NOT NULL, changed REAL NOT NULL, rows TEXT NOT NULL
            )""")
            yield db

    @staticmethod
    def _rows(rows: list[BatchRow]) -> str:
        return json.dumps([row.model_dump() for row in rows], ensure_ascii=False)

    def create(self, batch_id: str, rows: list[BatchRow]) -> bool:
        pending = [row.model_copy(update={"status": "queued"}) for row in rows]
        with self._connect() as db:
            return db.execute(
                "INSERT OR IGNORE INTO batches VALUES (?, 'running', ?, ?)", (batch_id, time(), self._rows(pending)),
            ).rowcount == 1

    def save(self, batch_id: str, rows: list[BatchRow], state: Literal["running", "finished"]) -> bool:
        with self._connect() as db:
            return db.execute(
                "UPDATE batches SET state=?, changed=?, rows=? WHERE id=? AND state='running'",
                (state, time(), self._rows(rows), batch_id),
            ).rowcount == 1

    def get(self, batch_id: str) -> BatchResult | None:
        with self._connect() as db:
            record = db.execute("SELECT state,changed,rows FROM batches WHERE id=?", (batch_id,)).fetchone()
            if record is None:
                return None
            state, changed, payload = record
            rows = [BatchRow.model_validate(row) for row in json.loads(payload)]
            if state == "running" and time() - changed > STALE_SECONDS:
                for row in rows:
                    if row.status == "sending":
                        row.status, row.message = "unknown", "提交中断，请先在签名申请列表核对是否已受理。"
                    elif row.status == "queued":
                        row.status, row.message = "not_sent", "批次中断，本行未提交。"
                updated = db.execute(
                    "UPDATE batches SET state='interrupted',changed=?,rows=? WHERE id=? AND state='running' AND changed=?",
                    (time(), self._rows(rows), batch_id, changed),
                )
                if updated.rowcount:
                    state = "interrupted"
                else:
                    state, _, payload = db.execute("SELECT state,changed,rows FROM batches WHERE id=?", (batch_id,)).fetchone()
                    rows = [BatchRow.model_validate(row) for row in json.loads(payload)]
            return BatchResult(batch_id=batch_id, state=state, rows=rows)
