"""北京移动本地任务持久化：使用 SQLite 保存任务及状态。"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_db_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "yunyingxw"
    base.mkdir(parents=True, exist_ok=True)
    return base / "beijing_mobile_tasks.sqlite3"


class BeijingMobileTaskStore:
    """轻量级 SQLite 仓库。每次操作独立连接，适用于本地单机服务。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or _default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS beijing_mobile_tasks (
                    task_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    system_url TEXT NOT NULL,
                    callback_url TEXT,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bj_mobile_tasks_created "
                "ON beijing_mobile_tasks(created_at DESC)"
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS beijing_mobile_browser_session (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    task_id TEXT NOT NULL REFERENCES beijing_mobile_tasks(task_id),
                    endpoint TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS beijing_mobile_port_imports (
                    upload_id INTEGER PRIMARY KEY,
                    filename TEXT NOT NULL,
                    portal_filename TEXT,
                    workbook_id TEXT,
                    status TEXT NOT NULL CHECK (status IN ('unconfirmed', 'submitted', 'failed')),
                    child_ports_json TEXT NOT NULL,
                    child_port_count INTEGER NOT NULL,
                    uploaded_at TEXT NOT NULL
                )"""
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(beijing_mobile_port_imports)")}
            if "portal_filename" not in columns:
                conn.execute("ALTER TABLE beijing_mobile_port_imports ADD COLUMN portal_filename TEXT")
            if "workbook_id" not in columns:
                conn.execute("ALTER TABLE beijing_mobile_port_imports ADD COLUMN workbook_id TEXT")

    def port_workbook_directory(self, workbook_id: UUID) -> Path:
        return self.db_path.parent / "beijing_mobile_workbooks" / workbook_id.hex

    def get_port_workbook(self, workbook_id: UUID) -> Path | None:
        directory = self.port_workbook_directory(workbook_id)
        if not directory.is_dir():
            return None
        files = [path for path in directory.iterdir() if path.suffix.lower() == ".xlsx" and path.is_file()]
        return files[0] if len(files) == 1 else None

    def record_port_import(
        self, filename: str, child_ports: list[str], *, portal_filename: str | None = None, workbook_id: str | None = None,
    ) -> int:
        with self._connection() as conn:
            cursor = conn.execute(
                """INSERT INTO beijing_mobile_port_imports
                (filename,portal_filename,workbook_id,status,child_ports_json,child_port_count,uploaded_at)
                VALUES (?,?,?,'unconfirmed',?,?,?)""",
                (filename, portal_filename, workbook_id, json.dumps(child_ports, ensure_ascii=False), len(child_ports), _now()),
            )
            return cursor.lastrowid

    def update_port_import(self, upload_id: int, status: str) -> None:
        with self._connection() as conn:
            conn.execute("UPDATE beijing_mobile_port_imports SET status=? WHERE upload_id=?", (status, upload_id))

    def recent_port_imports(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT upload_id, filename, portal_filename, workbook_id, status, child_port_count, uploaded_at
                FROM beijing_mobile_port_imports ORDER BY upload_id DESC LIMIT 10"""
            ).fetchall()
        return [dict(row) for row in rows]

    def get_port_import(self, upload_id: int) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                """SELECT portal_filename, workbook_id, child_ports_json, uploaded_at
                FROM beijing_mobile_port_imports WHERE upload_id=?""", (upload_id,),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["child_ports"] = json.loads(record.pop("child_ports_json"))
        return record

    def find_portal_filenames(self, filename: str, child_ports: list[str]) -> list[str]:
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT portal_filename, child_ports_json FROM beijing_mobile_port_imports
                WHERE portal_filename IS NOT NULL AND (portal_filename = ? COLLATE NOCASE
                    OR (filename = ? COLLATE NOCASE AND child_port_count = ?))
                ORDER BY upload_id DESC""",
                (filename, filename, len(child_ports)),
            ).fetchall()
        ports = set(child_ports)
        for row in rows:
            if row["portal_filename"].casefold() == filename.casefold():
                return [row["portal_filename"]]
        return list(dict.fromkeys(row["portal_filename"] for row in rows if set(json.loads(row["child_ports_json"])) == ports))

    def get_browser_session(self) -> tuple[str, str] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT task_id, endpoint FROM beijing_mobile_browser_session WHERE id = 1"
            ).fetchone()
        return (row["task_id"], row["endpoint"]) if row else None

    def save_browser_session(self, task_id: str, endpoint: str) -> None:
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO beijing_mobile_browser_session (id, task_id, endpoint) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET task_id=excluded.task_id, endpoint=excluded.endpoint",
                (task_id, endpoint),
            )

    def clear_browser_session(self, endpoint: str) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM beijing_mobile_browser_session WHERE id = 1 AND endpoint = ?", (endpoint,))

    @staticmethod
    def _to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        result_json = item.pop("result_json")
        item["result"] = json.loads(result_json) if result_json else None
        return item

    def create(self, task: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        with self._connection() as conn:
            conn.execute(
                """INSERT INTO beijing_mobile_tasks
                (task_id,title,system_url,callback_url,payload_json,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (task["task_id"], task["title"], task["system_url"],
                 task.get("callback_url"), json.dumps(task.get("payload", {}), ensure_ascii=False),
                 "waiting_vpn", now, now),
            )
        return self.get(task["task_id"])

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM beijing_mobile_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return self._to_dict(row)

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM beijing_mobile_tasks ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._to_dict(row) for row in rows]

    def find_openable(self, *, title: str, system_url: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM beijing_mobile_tasks WHERE title=? AND system_url=? "
                "AND status IN ('waiting_vpn', 'ready', 'waiting_manual_login') "
                "ORDER BY created_at DESC LIMIT 1",
                (title, system_url),
            ).fetchone()
        return self._to_dict(row)

    def update(self, task_id: str, *, status: str | None = None,
               result: dict[str, Any] | None = None,
               error_message: str | None = None) -> dict[str, Any] | None:
        fields = ["updated_at=?"]
        values: list[Any] = [_now()]
        if status is not None:
            fields.append("status=?")
            values.append(status)
        if result is not None:
            fields.append("result_json=?")
            values.append(json.dumps(result, ensure_ascii=False))
        if error_message is not None:
            fields.append("error_message=?")
            values.append(error_message[:1000])
        values.append(task_id)
        with self._connection() as conn:
            conn.execute(
                "UPDATE beijing_mobile_tasks SET " + ", ".join(fields) + " WHERE task_id=?",
                values,
            )
        return self.get(task_id)


task_store = BeijingMobileTaskStore()
