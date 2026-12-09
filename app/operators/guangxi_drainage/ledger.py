"""广西电信引流报备：台账。

和集团实名台账（``guangxi_telecom.ledger``）**完全分开存** ——
两套业务的批次边界、状态语义、列结构都不同，混在一份 json 里
以后想单独清理或迁移都做不到。

存储
----
    %LOCALAPPDATA%\\yunyingxw\\guangxi_drainage\\ledger.json

数据结构
--------
    {
      "files": [
        {
          "文件名": "xxx.xlsx",
          "导入时间": "2026-12-09 11:00:00",
          "首次导入时间": "...",
          "更新时间": "...",
          "批次入库时间": "2026-12-09 10:58:12",
          "最近查询时间": "...",
          "明细": [ {...19 列 + 状态历史...} ]
        }
      ]
    }

状态语义（实测，和实名页不同）
------------------------------
引流页**没有跨页流转** —— 状态全在这一个页面上，所以不用两阶段查询：

    状态      审核通过 / 审核失败      ← 终态判据只看这一列
    处理状态  已处理 / 未处理          ← 附属信息，不入判据
    审核意见  失败时给原因（如「签名请先在公信云平台申报」）

⚠️ 实测「审核通过」的记录处理状态是「已处理」，但**不能假设必然如此** ——
审核通过但还没处理完是可能的，所以终态只看「状态」，处理状态只展示。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from app.operators.guangxi_drainage import config as cfg

#: 台账文件。
LEDGER_DIR = cfg.DATA_DIR
LEDGER_FILE = LEDGER_DIR / "ledger.json"

#: 引流页表格列（去掉第 0 列 checkbox）。实测 20 列 → 19 列。
#: 和集团实名的 12 列完全不同，**不要复用那边的定义**。
TABLE_COLUMNS: tuple[str, ...] = (
    "主端口号",
    "子端口号",
    "子端口企业名称",
    "业务大类",
    "业务细类",
    "企业签名",
    "模板名称",
    "模板内容是否含变量参数",
    "模板内容",
    "参数类型",
    "参数长度",
    "号码1",
    "号码2",
    "链接1",
    "入库时间",
    "状态",
    "处理状态",
    "审核意见",
    "操作",
)

#: 台账对外展示的列（去掉「操作」这种页面动作列，加「状态历史」）。
DISPLAY_COLUMNS: tuple[str, ...] = (
    "序号",
    "综合状态",
    "子端口号",
    "主端口号",
    "子端口企业名称",
    "企业签名",
    "业务大类",
    "业务细类",
    "模板名称",
    "状态",
    "处理状态",
    "审核意见",
    "入库时间",
    "状态历史",
)

#: 业务终态。
FINAL_STATUSES: tuple[str, ...] = cfg.FINAL_STATUSES


def now_text() -> str:
    """当前时间，精确到秒。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def stage_of(record: dict) -> str:
    """算一条明细的业务状态（综合状态）。

    引流页没有跨页流转，所以判据很简单 —— 只看「状态」列：

        待审核    状态为空 / 未知（站点还没审）
        审核通过  终态
        审核失败  终态（看「审核意见」拿原因）

    「处理状态」（已处理/未处理）**不入判据** —— 它是附属信息，
    审核通过但还没处理完是可能的，混进判据会让终态永远到不了。
    """
    status = str(record.get("状态") or "").strip()
    if status == cfg.STATUS_AUDIT_PASSED:
        return cfg.STATUS_AUDIT_PASSED
    if status == cfg.STATUS_AUDIT_FAILED:
        return cfg.STATUS_AUDIT_FAILED
    return "待审核"


#: 综合状态的三个取值。
STAGE_PENDING = "待审核"
STAGE_PASSED = cfg.STATUS_AUDIT_PASSED
STAGE_FAILED = cfg.STATUS_AUDIT_FAILED

#: 业务终态。
STAGE_FINAL: tuple[str, ...] = (STAGE_PASSED, STAGE_FAILED)


def is_final(record: dict) -> bool:
    """这条明细是否已到业务终态（到终态就不用再查了）。"""
    return stage_of(record) in STAGE_FINAL


def load_ledger() -> dict:
    """读取台账；不存在或损坏时返回空结构。"""
    if not LEDGER_FILE.exists():
        return {"files": []}
    try:
        data = json.loads(LEDGER_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"files": []}
    if not isinstance(data, dict):
        return {"files": []}
    data.setdefault("files", [])
    return data


def save_ledger(ledger: dict) -> None:
    """写回台账。先写临时文件再原子替换，避免写一半断电把台账搞坏。"""
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, LEDGER_FILE)


def find_file_entry(ledger: dict, filename: str) -> dict | None:
    """按文件名找台账里的文件条目。"""
    for entry in ledger.get("files", []):
        if entry.get("文件名") == filename:
            return entry
    return None


class DuplicateFileError(RuntimeError):
    """台账里已有同名文件，拒绝再次导入。"""

    def __init__(self, filename: str, imported_at: str, same_ports: bool):
        self.filename = filename
        self.imported_at = imported_at
        self.same_ports = same_ports
        same = "，且本次子端口集合与上次完全一致" if same_ports else ""
        super().__init__(
            f"台账里已有同名文件「{filename}」（导入时间 {imported_at}）{same}。"
            "同一份数据在台账里只留一条记录，请勿重复导入；"
            "如需重新报备，请把文件名改成新批次（例如加「-第2批」），"
            "或先删除台账里的这份文件再导入。"
        )


def ensure_import_name_free(filename: str, sub_ports: list[str]) -> None:
    """导入前校验文件名是否已被台账占用。

    直接拒绝而不是覆盖 —— 和集团实名同一个理由：重传会让
    「这批数据到底报过几次、当前状态是哪次的结果」无法分辨。
    """
    ledger = load_ledger()
    entry = find_file_entry(ledger, filename)
    if entry is None:
        return
    old_ports = {str(i.get("子端口号") or "").strip() for i in entry.get("明细", [])}
    new_ports = {str(p or "").strip() for p in sub_ports}
    old_ports.discard("")
    new_ports.discard("")
    raise DuplicateFileError(
        filename,
        str(entry.get("导入时间") or "未知时间"),
        bool(old_ports) and old_ports == new_ports,
    )


def delete_file_entry(filename: str) -> bool:
    """删除一个文件条目，返回是否删到了。"""
    ledger = load_ledger()
    before = len(ledger.get("files", []))
    ledger["files"] = [
        e for e in ledger.get("files", []) if e.get("文件名") != filename
    ]
    if len(ledger["files"]) == before:
        return False
    save_ledger(ledger)
    return True


def upsert_file_entry(
    ledger: dict,
    filename: str,
    imported_at: str,
    updated_at: str = "",
) -> dict:
    """登记（或复用）一个导入文件的条目。"""
    stamp = updated_at or now_text()
    entry = find_file_entry(ledger, filename)
    if entry is None:
        entry = {
            "文件名": filename,
            "导入时间": imported_at,
            "首次导入时间": imported_at,
            "更新时间": stamp,
            "明细": [],
        }
        ledger.setdefault("files", []).append(entry)
    else:
        entry["首次导入时间"] = entry.get("首次导入时间") or entry.get("导入时间") or imported_at
        entry["导入时间"] = imported_at
        entry["更新时间"] = stamp
    return entry


def upsert_record(
    entry: dict,
    record: dict,
    key_fields: tuple[str, ...] = ("子端口号", "模板名称"),
) -> dict:
    """写入或更新一条明细。

    key_fields 默认按「子端口号 + 模板名称」去重 ——
    引流业务里同一个子端口可能有多个不同模板，只按子端口号去重会误合并。
    """
    details = entry.setdefault("明细", [])
    key = tuple(str(record.get(f) or "").strip() for f in key_fields)
    for existing in details:
        if tuple(str(existing.get(f) or "").strip() for f in key_fields) == key:
            old_status = str(existing.get("状态") or "")
            new_status = str(record.get("状态") or "")
            existing.update({k: v for k, v in record.items() if v not in (None, "")})
            if new_status and new_status != old_status:
                existing.setdefault("状态历史", []).append({
                    "时间": now_text(),
                    "状态": new_status,
                    "字段": "状态",
                    "来源": "引流报备",
                })
            return existing

    record = dict(record)
    record.setdefault("状态历史", [])
    status = str(record.get("状态") or "")
    if status:
        record["状态历史"].append({
            "时间": now_text(),
            "状态": status,
            "字段": "状态",
            "来源": "引流报备",
        })
    details.append(record)
    return record


def register_import(
    filename: str,
    records: list[dict],
    imported_at: str = "",
    batch_time: str = "",
) -> dict:
    """导入后登记：文件一条、明细按「子端口号 + 模板名称」展开。

    batch_time 是这批记录在站点上的入库时间 —— 查询时回页面匹配靠它。
    """
    stamp = imported_at or now_text()
    ledger = load_ledger()
    entry = upsert_file_entry(ledger, filename, stamp)
    if batch_time:
        entry["批次入库时间"] = batch_time
    for index, record in enumerate(records, 1):
        row = dict(record)
        row.setdefault("序号", str(index))
        upsert_record(entry, row)
    entry["更新时间"] = now_text()
    save_ledger(ledger)
    return entry


def stats() -> dict:
    """台账统计，供前端统计卡片用（按业务状态分布）。"""
    ledger = load_ledger()
    total = 0
    counts = {STAGE_PENDING: 0, STAGE_PASSED: 0, STAGE_FAILED: 0}
    for entry in ledger.get("files", []):
        for record in entry.get("明细", []):
            total += 1
            counts[stage_of(record)] += 1
    final = counts[STAGE_PASSED] + counts[STAGE_FAILED]
    return {
        "文件数": len(ledger.get("files", [])),
        "明细总数": total,
        STAGE_PENDING: counts[STAGE_PENDING],
        STAGE_PASSED: counts[STAGE_PASSED],
        STAGE_FAILED: counts[STAGE_FAILED],
        "未终态": total - final,
        "已终态": final,
    }


def pending_records() -> list[dict]:
    """取出所有还需要跟进的明细（业务状态不是终态的）。"""
    ledger = load_ledger()
    out: list[dict] = []
    for entry in ledger.get("files", []):
        for record in entry.get("明细", []):
            if not is_final(record):
                row = dict(record)
                row["文件名"] = entry.get("文件名", "")
                out.append(row)
    return out
