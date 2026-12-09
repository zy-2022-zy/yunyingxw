"""按当前门户工作区域保存和导出查询快照。"""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter

from app.operators import mobile_yinliu as portal

RECENT_LIMIT = 10
COLUMNS = (
    ("子端口号", "port"), ("签名", "signature"), ("审核状态", "audit_status"),
    ("报备时间", "audit_time"), ("驳回原因", "audit_reason"), ("消息类型", "message_type"),
    ("报备链接", "report_link"), ("示例链接", "example_link"), ("报备人", "reporter"),
)
MODE_NAMES = {"file": "文件", "port": "子端口号", "time": "报备时间"}
AUDIT_INDEX = tuple(label for label, _ in COLUMNS).index("审核状态")
DATABASE = "queries.sqlite3"
REJECTION_SUMMARY = "驳回原因总结"
REASON_SEGMENT = re.compile(r"[，,；;。｜|]")
REMARK = re.compile(r"(?:^|[｜|])\s*备注\s*[：:]\s*([^｜|]*)")


def _rejection_summary(reason: str) -> str:
    parts = []
    for line in reason.splitlines():
        fields = re.split(r"[：:]", line, maxsplit=1)
        if len(fields) != 2:
            continue
        label, detail = (field.strip() for field in fields)
        if label.endswith("校验"):
            part = REASON_SEGMENT.split(detail, maxsplit=1)[0].strip()
            if part == "示例链接类型不支持":
                part = "链接类型不支持"
        elif label == "报备电话号码":
            part = detail
        elif label == "操作日志" and (remark := REMARK.search(detail)):
            part = REASON_SEGMENT.split(remark[1], maxsplit=1)[0].strip()
        else:
            continue
        if part.strip("-—"):
            parts.append(part)
    return "；".join(dict.fromkeys(parts))


def _with_rejection_summary(view: dict) -> dict:
    columns = view["columns"]
    if REJECTION_SUMMARY in columns:
        return view
    reason_index = columns.index(portal.REJECTION_COLUMN)
    after_reason = reason_index + 1
    rows = []
    for row in view["rows"]:
        summary = _rejection_summary(row[reason_index]) if row[AUDIT_INDEX] == portal.REJECTED else ""
        rows.append([*row[:after_reason], summary, *row[after_reason:]])
    return {
        **view, "columns": [*columns[:after_reason], REJECTION_SUMMARY, *columns[after_reason:]], "rows": rows,
    }


def snapshot(mode: str, condition: str, data: dict) -> dict:
    columns = [label for label, _ in COLUMNS]
    messages = list(data.get("messages", []))
    if mode == "time":
        positions = {label: index for index, label in enumerate(data["columns"])}
        rows = [[row[positions[label]] if label in positions else "" for label in columns] for row in data["rows"]]
        messages.insert(0, data.get("error") or f"查到 {len(rows)} 条审核记录。")
    else:
        rows = []
        for record in data["rows"]:
            values = dict(record)
            if record.get("upload_status") == "上传失败":
                values["audit_status"] = "上传失败"
                if reason := record.get("upload_failure"):
                    values["audit_reason"] = "上传失败：" + reason
            elif not record.get("audit_status"):
                values["audit_status"] = "未查到" if record.get("note") else "待查询"
            rows.append([values.get(field) or "" for _, field in COLUMNS])
        if mode == "file" and (task := data.get("task")):
            messages.insert(0, " · ".join(item for item in [task["status"], task["time"]] if item))
        if missing := sum(bool(row.get("note")) for row in data["rows"]):
            messages.append(f"有 {missing} 个原表行或子端口未查到，请确认子端口号是否正确或上传是否成功。")
    stage = {
        "not_found": "上传中心暂未显示对应批次，可稍后再次查询。",
        "processing": "文件仍在处理中，完成后可再次查询。",
        "unknown": "上传中心状态暂未进入审核查询阶段，可稍后刷新。",
    }.get(data.get("stage"))
    if stage:
        messages.append(stage)
    if mode == "file" and (date_range := data.get("audit_range")):
        messages.append(f"报备时间 {date_range['start']} 至 {date_range['end']}")
    date_index = columns.index("报备时间")
    for row in rows:
        row[date_index] = re.sub(r"(?<=\d{2}:\d{2}:\d{2})\.\d+$", "", row[date_index])
    return _with_rejection_summary({
        "query_id": str(uuid4()),
        "queried_at": datetime.now(portal.CHINA_TIME).isoformat(timespec="seconds"),
        "mode": mode, "mode_name": MODE_NAMES[mode], "condition": condition,
        "columns": columns, "rows": rows, "row_count": len(rows), "messages": messages,
    })


def save(directory: Path, view: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / DATABASE)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS queries (
                query_id TEXT PRIMARY KEY, queried_at TEXT, mode_name TEXT, condition TEXT,
                row_count INTEGER, result TEXT
            )
        """)
        db.execute(
            "INSERT INTO queries VALUES (?, ?, ?, ?, ?, ?)",
            (view["query_id"], view["queried_at"], view["mode_name"], view["condition"],
             view["row_count"], json.dumps(view, ensure_ascii=False)),
        )
        db.execute(
            "DELETE FROM queries WHERE rowid IN (SELECT rowid FROM queries ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
            (RECENT_LIMIT,),
        )


def recent(directory: Path) -> list[dict]:
    path = directory / DATABASE
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT query_id, queried_at, mode_name, condition, row_count FROM queries ORDER BY rowid DESC LIMIT ?",
            (RECENT_LIMIT,),
        )]


def get(directory: Path, query_id: UUID) -> dict | None:
    path = directory / DATABASE
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path)) as db:
        row = db.execute("SELECT result FROM queries WHERE query_id = ?", (str(query_id),)).fetchone()
        return _with_rejection_summary(json.loads(row[0])) if row else None


def excel(view: dict, statuses: list[str]) -> bytes:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("报备查询")
    sheet.freeze_panes = "A2"
    for index, width in enumerate((22, 20, 12, 23, 62, 42, 12, 40, 40, 30), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.append(view["columns"])
    alignment = Alignment(wrap_text=True, vertical="top")
    for row in view["rows"]:
        if statuses and row[AUDIT_INDEX] not in statuses:
            continue
        cells = [WriteOnlyCell(sheet, value=value) for value in row]
        for cell in cells:
            cell.data_type = "s"
            cell.alignment = alignment
        sheet.append(cells)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
