"""保存本机提交的移动集团原始报备表，供后续直接查询。"""

import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from app.config import settings

RECENT_LIMIT = 10


@dataclass(frozen=True)
class UploadRecord:
    upload_id: UUID
    workbook: Path
    filename: str
    uploaded_at: str
    status: str = "已提交"

    def public(self) -> dict[str, str]:
        return {
            "upload_id": str(self.upload_id), "filename": self.filename,
            "uploaded_at": self.uploaded_at, "status": self.status,
        }


def account_directory(network: str, account: str) -> Path:
    scope = hashlib.sha256(f"{network}\0{account}".encode()).hexdigest()
    return settings.mobile_yinliu_upload_history_dir / scope


def prepare_upload(directory: Path, excel: Path) -> Path:
    folder = directory / uuid4().hex
    folder.mkdir(parents=True)
    try:
        shutil.copyfile(excel, folder / "original.xlsx")
    except OSError:
        discard_upload(folder)
        raise
    return folder


def save_upload_receipt(folder: Path, filename: str, uploaded_at: str, status: str = "已提交") -> UploadRecord:
    workbook = folder / "original.xlsx"
    record = UploadRecord(UUID(hex=folder.name), workbook, filename, uploaded_at, status)
    pending = folder / "receipt.tmp"
    pending.write_text(json.dumps(record.public(), ensure_ascii=False), encoding="utf-8")
    pending.replace(folder / "receipt.json")
    return record


def discard_upload(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def get_upload(directory: Path, upload_id: UUID) -> UploadRecord | None:
    folder = directory / upload_id.hex
    workbook = folder / "original.xlsx"
    try:
        data = json.loads((folder / "receipt.json").read_text(encoding="utf-8"))
        if workbook.is_file():
            return UploadRecord(upload_id, workbook, data["filename"], data["uploaded_at"], data.get("status", "已提交"))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _saved_uploads(directory: Path) -> list[UploadRecord]:
    records = []
    for receipt in directory.glob("*/receipt.json"):
        try:
            upload_id = UUID(hex=receipt.parent.name)
        except ValueError:
            continue
        record = get_upload(directory, upload_id)
        if record is not None:
            records.append(record)
    records.sort(key=lambda record: record.uploaded_at, reverse=True)
    return records


def next_named_upload_time(directory: Path, record: UploadRecord) -> str | None:
    return next(
        (entry.uploaded_at for entry in reversed(_saved_uploads(directory))
         if entry.filename == record.filename and entry.uploaded_at > record.uploaded_at),
        None,
    )


def recent_uploads(directory: Path) -> list[dict[str, str]]:
    return [record.public() for record in _saved_uploads(directory)[:RECENT_LIMIT]]
