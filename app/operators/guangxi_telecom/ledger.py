"""广西电信：报备台账。

台账的作用
----------
记录每次导入的文件及其每条明细的完整生命周期：
导入 → 未校验 → 校验通过 / 校验不通过。

分工：导入只做文件导入并登记明细（`register_upload`），校验状态原样记录页面上的值；
后续查询再拿着这些明细去页面上查，查到什么就把状态改写成什么。

存储方式
--------
和上海移动一样放系统临时目录下的独立子目录，**累积不清空**：

    %TEMP%\\gx_telecom_ledger\\ledger.json

数据结构
--------
    {
      "files": [
        {
          "文件名": "已补充_1208-流程单1-广西电信4530-报备文件.xlsx",
          "导入时间": "2026-12-08 17:40:22",
          "首次导入时间": "2026-12-08 17:40:22",
          "更新时间": "2026-12-08 17:41:10",
          "明细": [
            {
              "序号": "1",
              "所属主端口": "10684530",
              "用途": "通知提醒",
              "子端口号": "1068453096111",
              "授权书开始时间": "2022/1/30",
              "授权书结束时间": "2028/8/25",
              "企业名称": "陕西秦农农村商业银行股份有限公司",
              "子端口签名": "秦农银行",
              "入网时间": "2026/7/1",
              "校验状态": "未校验",
              "入库时间": "2026-12-08 17:40:22",
              "失败原因": "",
              "上传文件名": "已补充_1208-流程单1-广西电信4530-报备文件.xlsx",
              "状态历史": [
                {"时间": "2026-12-08 17:40:22", "状态": "未校验"}
              ]
            }
          ]
        }
      ]
    }

明细字段来源
------------
全部来自页面表格的 13 列（见 `tools_probe/gx_勘察结果.py`）：
    [checkbox] 所属主端口 用途 子端口号 授权书开始时间 授权书结束时间
    企业名称 子端口签名 入网时间 校验状态 入库时间 失败原因 上传文件名

**「上传文件名」这一列不能用做批次对齐**（实测纠正）：
页面上它的真实取值是站点自己生成的 `minorport_<雪花ID>.xlsx`，
刚导入还没校验的记录这一列是 `-`。我们传上去的文件名根本不会出现在页面上，
所以「台账靠上传文件名和页面对齐」是错的。

批次对齐实际靠**入库时间**：同一批导入的记录入库时间完全相同
（实测 3 条全是 `2026-12-08 17:44:26`），表格按入库时间倒序。
导入流程用「导入前水位线」筛新增，见 `page_ops.filter_new_rows`。

台账自己仍然按**我们上传的文件名**建条目 —— 因为那是业务侧唯一的批次标识，
站点不给就自己记。查询时靠「子端口号 + 入库时间」回页面匹配。
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from app.operators.guangxi_telecom.page_ops import MINORPORT_COLUMNS

# 台账根目录，与上海移动（sh_mobile_ledger）分开。
LEDGER_DIR = Path(tempfile.gettempdir()) / "gx_telecom_ledger"
LEDGER_FILE = LEDGER_DIR / "ledger.json"

#: 页面表格的列顺序（不含 checkbox）。导入后按这个顺序读行。
#: 单一事实来源在 page_ops.MINORPORT_COLUMNS —— 这里只做转出，避免两处各改一份。
#: 子端口页列不同（没有「用途」，多出审核/同步状态），见 page_ops.SUBPORT_COLUMNS。
TABLE_COLUMNS: tuple[str, ...] = MINORPORT_COLUMNS

#: 校验状态的三个取值（页面上 select 的选项）。
STATUS_UNVERIFIED = "未校验"
STATUS_PASSED = "校验通过"
STATUS_FAILED = "校验不通过"

#: 审核状态的五个取值（子端口页 select 实测）。
AUDIT_FIRST = "初审"
AUDIT_SECOND = "二审"
AUDIT_REVIEW = "开通复核"
AUDIT_PASSED = "审核通过"
AUDIT_REJECTED = "不通过"

#: 审核状态里的中间态（站点还在审）。
AUDIT_IN_PROGRESS: tuple[str, ...] = (AUDIT_FIRST, AUDIT_SECOND, AUDIT_REVIEW)

#: 审核状态里的终态。
AUDIT_FINAL: tuple[str, ...] = (AUDIT_PASSED, AUDIT_REJECTED)

#: 综合状态（业务视角）的取值 —— 台账对外呈现的就是这个。
#:
#: 业务上这些状态是**一条前后链路**，不是并列维度：
#:     待校验 → 校验通过待同步 → 审核中 → 审核通过 / 审核不通过
#:                  └→ 校验不通过（终态，数据不会同步到子端口页）
#:
#: 「同步状态」是审核通过之后才有的附属字段，不参与判据：
#: 审核没过之前它一直空着，没意义。
STAGE_PENDING = "待校验"
STAGE_VERIFIED = "校验通过待同步"
STAGE_AUDITING = "审核中"
STAGE_AUDIT_PASSED = "审核通过"
STAGE_AUDIT_REJECTED = "审核不通过"
STAGE_VERIFY_FAILED = "校验不通过"

#: 业务终态 —— 到这一步就不用再查了。
#: 校验不通过算终态：数据不会流转到子端口页，查了也是白查。
STAGE_FINAL: tuple[str, ...] = (
    STAGE_VERIFY_FAILED,
    STAGE_AUDIT_PASSED,
    STAGE_AUDIT_REJECTED,
)

#: 需要继续跟进的状态（旧字段，保留给还在读的调用方）。
PENDING_STATUSES = (STATUS_UNVERIFIED,)


def stage_of(record: dict) -> str:
    """算一条明细的业务状态（综合状态）。

    判定顺序就是业务链路的先后顺序：

    1. 校验状态不是「校验通过」→ 还在集团实名页阶段
       - 未校验 / 空 → 待校验
       - 校验不通过 → 终态（不会同步到子端口页）
    2. 校验通过但子端口页还没这条 → 校验通过待同步（等站点流转）
    3. 子端口页有了 → 看审核状态
       - 初审 / 二审 / 开通复核 → 审核中
       - 审核通过 / 不通过 → 终态
       - 审核状态空（子端口页有行但列空）→ 仍按审核中算

    注意「校验通过」本身**不是终态** —— 它只说明站点校验完了，
    数据还要过一段时间才同步到子端口页进入审核。
    """
    verify = str(record.get("校验状态") or "").strip()
    audit = str(record.get("审核状态") or "").strip()

    if verify != STATUS_PASSED:
        return STAGE_VERIFY_FAILED if verify == STATUS_FAILED else STAGE_PENDING

    if not audit:
        return STAGE_VERIFIED

    if audit == AUDIT_PASSED:
        return STAGE_AUDIT_PASSED
    if audit == AUDIT_REJECTED:
        return STAGE_AUDIT_REJECTED
    return STAGE_AUDITING


def is_final(record: dict) -> bool:
    """这条明细是否已到业务终态（到终态就不用再查了）。"""
    return stage_of(record) in STAGE_FINAL


def now_text() -> str:
    """当前时间，精确到秒。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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

    为什么直接拒绝而不是覆盖：同一文件名重传会让「这批数据到底报过几次、
    当前状态是哪次的结果」无法分辨 —— 上海移动踩过这个坑，
    重传一次明细整份翻倍（22 行变 44 行），统计和待复查全部虚高。
    与其在台账里猜哪条最新，不如在入口拦住，让批次边界保持清晰。

    子端口集合是否一致只用来把提示写得更准确。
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
    """删除一个文件条目，返回是否删到了。

    同名导入被拦之后用户需要一个出口处理「传错了」的文件，
    否则那份错数据会永远留在台账里，既不能再传同名文件，也去不掉。
    """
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
    """登记（或复用）一个导入文件的条目。

    同一文件名再次导入时复用原条目，保留既有明细与状态历史；
    「导入时间」刷新为本次导入时刻，首次导入时刻记在「首次导入时间」里。
    """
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
    key_fields: tuple[str, ...] = ("子端口号",),
) -> dict:
    """写入或更新一条明细。

    key_fields 指定去重依据。默认按子端口号去重 ——
    同一个文件里子端口号不会重复，跨批次则靠「上传文件名」区分。

    状态发生变化时往「状态历史」里追加一条，方便回溯。
    """
    details = entry.setdefault("明细", [])
    key = tuple(str(record.get(f) or "").strip() for f in key_fields)
    for existing in details:
        if tuple(str(existing.get(f) or "").strip() for f in key_fields) == key:
            old_status = str(existing.get("校验状态") or "")
            new_status = str(record.get("校验状态") or "")
            existing.update({k: v for k, v in record.items() if v not in (None, "")})
            if new_status and new_status != old_status:
                existing.setdefault("状态历史", []).append(
                    {"时间": now_text(), "状态": new_status}
                )
            return existing

    record = dict(record)
    record.setdefault("状态历史", [])
    status = str(record.get("校验状态") or "")
    if status:
        record["状态历史"].append({"时间": now_text(), "状态": status})
    details.append(record)
    return record


def register_import(
    filename: str,
    records: list[dict],
    imported_at: str = "",
    batch_time: str = "",
) -> dict:
    """导入后登记：文件一条、明细按子端口号展开。

    records 是从页面表格读出来的本批新增行（已按 TABLE_COLUMNS 映射成中文键）。
    batch_time 是这批记录在站点上的入库时间 —— 查询时回页面匹配靠它。
    返回台账里的文件条目。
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
    """台账统计，供前端统计卡片用。

    按业务状态（``stage_of``）分布，不是按原始字段分布 ——
    「校验通过」和「审核中」是前后关系，混在一起看会误判进度。
    """
    ledger = load_ledger()
    total = 0
    counts = {
        STAGE_PENDING: 0,
        STAGE_VERIFY_FAILED: 0,
        STAGE_VERIFIED: 0,
        STAGE_AUDITING: 0,
        STAGE_AUDIT_PASSED: 0,
        STAGE_AUDIT_REJECTED: 0,
    }
    for entry in ledger.get("files", []):
        for record in entry.get("明细", []):
            total += 1
            counts[stage_of(record)] += 1

    final = sum(counts[s] for s in STAGE_FINAL)
    return {
        "文件数": len(ledger.get("files", [])),
        "明细总数": total,
        # 业务状态分布
        STAGE_PENDING: counts[STAGE_PENDING],
        STAGE_VERIFY_FAILED: counts[STAGE_VERIFY_FAILED],
        STAGE_VERIFIED: counts[STAGE_VERIFIED],
        STAGE_AUDITING: counts[STAGE_AUDITING],
        STAGE_AUDIT_PASSED: counts[STAGE_AUDIT_PASSED],
        STAGE_AUDIT_REJECTED: counts[STAGE_AUDIT_REJECTED],
        # 汇总
        "未终态": total - final,
        "已终态": final,
        # 保留旧键给还在读的调用方 —— 注意这三个是**原始字段口径**，
        # 和上面的业务状态分布不是一回事：「校验通过」按原始字段算会把
        # 待同步 / 审核中 / 审核通过全算进去（它们原始校验状态都是「校验通过」）。
        # 前端统计卡片请用业务状态那几个键。
        "校验通过": sum(
            1 for e in ledger.get("files", [])
            for r in e.get("明细", [])
            if str(r.get("校验状态") or "") == STATUS_PASSED
        ),
        "校验不通过": counts[STAGE_VERIFY_FAILED],
        "待校验": counts[STAGE_PENDING],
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
