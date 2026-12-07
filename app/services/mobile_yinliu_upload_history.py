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

    def public(self) -> dict[str, str]:
        return {"upload_id": str(self.upload_id), "filename": self.filename, "uploaded_at": self.uploaded_at}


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


def confirm_upload(folder: Path, filename: str, uploaded_at: str) -> UploadRecord:
    workbook = folder / "original.xlsx"
    record = UploadRecord(UUID(hex=folder.name), workbook, filename, uploaded_at)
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
            return UploadRecord(upload_id, workbook, data["filename"], data["uploaded_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def recent_uploads(directory: Path) -> list[dict[str, str]]:
    receipts = sorted(
        directory.glob("*/receipt.json"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    records = []
    for receipt in receipts:
        try:
            upload_id = UUID(hex=receipt.parent.name)
        except ValueError:
            continue
        record = get_upload(directory, upload_id)
        if record is not None:
            records.append(record.public())
            if len(records) == RECENT_LIMIT:
                break
    return records
