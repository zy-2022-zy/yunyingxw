"""上海移动：报备台账。

台账的作用
----------
记录每次上传的文件及其每条明细的完整生命周期：
上传 → 待审核 → 同步中 → 同步成功，或上传失败。

分工：上传只做文件导入并登记明细（`register_upload`），状态统一「待审核」；
查询再拿着这些明细去页面上逐条查，查到什么就把状态改写成什么。

存储方式
--------
参考广东移动的目录约定（系统临时目录下的独立子目录），但**累积不清空**：

    %TEMP%\\sh_mobile_ledger\\ledger.json

广东移动实际上没有持久化台账（上传只写临时 task.json，
查询下载的结果 Excel 用完即删），因此这里的台账是上海移动独立新建的。

数据结构
--------
    {
      "files": [
        {
          "文件名": "1120-流程单-上海移动5G.xlsx",
          "授权书": "图片资料.zip",
          "导入时间": "2026-12-02 10:31:22",
          "更新时间": "2026-12-02 11:05:10",
          "明细": [
            {
              "序号": "1",
              "子端口号": "1069368977173393",
              "主端口": "10693689",
              "端口类型": "5G消息端口",
              "接入省": "上海",
              "接入地市": "渠道管理部",
              "信息报送单位": "广州正拓信息科技有限公司",
              "企业名称": "深圳魔力数娱网络科技有限公司",
              "操作类型": "新增",
              "码号使用范围": "全国",
              "状态": "待审核",
              "失败原因": "",
              "集团同步": "",
              "网关同步": "",
              "上报时间": "2026-12-02 10:31:22",
              "状态历史": [
                {"时间": "2026-12-02 10:31:22", "状态": "待审核"}
              ]
            }
          ]
        }
      ]
    }
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from app.operators.operator_b.status import (
    STATUS_EMPTY,
    STATUS_SYNCING,
    STATUS_SYNC_SUCCESS,
    STATUS_UPLOAD_FAILED,
    is_terminal,
    needs_query,
)

# 台账根目录，与广东移动的任务目录分开。
LEDGER_DIR = Path(tempfile.gettempdir()) / "sh_mobile_ledger"
LEDGER_FILE = LEDGER_DIR / "ledger.json"

#: 端口复用的时间窗（天）。
# 子端口号是阶段性复用的，页面上按端口号查会命中历史记录，
# 只有上报时间与本次导入时间相差不超过这个天数才采纳。
REUSE_WINDOW_DAYS = 7


def now_text() -> str:
    """当前时间，精确到秒。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(text: str) -> datetime | None:
    """解析台账里的时间文本。"""
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(text).strip()[:19], fmt)
        except ValueError:
            continue
    return None


def within_reuse_window(report_time: str, imported_at: str) -> bool:
    """判断页面记录的上报时间是否落在端口复用时间窗内。

    超出窗口说明命中的是历史记录（该子端口号以前用过），不予采纳。
    时间无法解析时保守处理：不采纳。
    """
    report = _parse_time(report_time)
    imported = _parse_time(imported_at)
    if report is None or imported is None:
        return False
    delta = abs((imported - report).total_seconds())
    return delta <= REUSE_WINDOW_DAYS * 24 * 3600


def load_ledger() -> dict:
    """读取台账；不存在时返回空结构。"""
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
    """写回台账。"""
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
    """台账里已有同名文件，拒绝再次上传。"""

    def __init__(self, filename: str, imported_at: str, same_content: bool):
        self.filename = filename
        self.imported_at = imported_at
        self.same_content = same_content
        same = "，且本次内容与上次完全一致" if same_content else ""
        super().__init__(
            f"台账里已有同名文件「{filename}」（导入时间 {imported_at}）{same}。"
            "同一份数据在台账里只留一条记录，请勿重复上传；"
            "如需重新报备，请把文件名改成新批次（例如加「-第2批」），"
            "或先删除台账里的这份文件再上传。"
        )


def ensure_upload_name_free(excel_name: str, records: list[dict]) -> None:
    """上传前校验文件名是否已被台账占用。

    为什么直接拒绝而不是覆盖：同一文件名重传，会让「这批数据到底报过几次、
    当前状态是哪次的结果」变得无法分辨——早先按「子端口号 + 上报时间」
    做明细身份，重传一次整份翻倍（22 行变 44 行），统计和待复查全部虚高。
    与其在台账里猜哪条是最新的，不如在上传入口就拦住，让批次边界保持清晰。

    内容是否一致只用来把提示写得更准确（端口集合相同即视为同一份数据）。
    """
    ledger = load_ledger()
    entry = find_file_entry(ledger, excel_name)
    if entry is None:
        return
    old_ports = {str(i.get("子端口号") or "").strip() for i in entry.get("明细", [])}
    new_ports = {str(r.get("真实发送端口号") or "").strip() for r in records}
    old_ports.discard("")
    new_ports.discard("")
    raise DuplicateFileError(
        excel_name,
        str(entry.get("导入时间") or "未知时间"),
        bool(old_ports) and old_ports == new_ports,
    )


def delete_file_entry(filename: str) -> bool:
    """删除一个文件条目，返回是否删到了。

    同名上传被拦之后，用户需要一个出口处理「传错了」的文件：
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
    attachment_name: str,
    imported_at: str,
    updated_at: str = "",
) -> dict:
    """登记（或复用）一个上传文件的条目。

    同一文件名再次上传时复用原条目，保留既有明细与状态历史；
    「导入时间」刷新为本次导入时刻（这样重传后文件会排到最上面，
    也和明细的「上报时间」对得上），首次导入时刻记在「首次导入时间」里。

    imported_at 是本次导入的服务端时间（明细的「上报时间」用它）；
    updated_at 是台账条目的最后写入时刻，默认取当前时间。
    """
    stamp = updated_at or now_text()
    entry = find_file_entry(ledger, filename)
    if entry is None:
        entry = {
            "文件名": filename,
            "授权书": attachment_name,
            "导入时间": imported_at,
            "首次导入时间": imported_at,
            "更新时间": stamp,
            "明细": [],
        }
        ledger.setdefault("files", []).append(entry)
    else:
        entry["授权书"] = attachment_name or entry.get("授权书", "")
        entry["首次导入时间"] = entry.get("首次导入时间") or entry.get("导入时间") or imported_at
        entry["导入时间"] = imported_at
        entry["更新时间"] = stamp
    return entry


def upsert_record(entry: dict, record: dict, key_fields: tuple[str, ...] = ("子端口号",)) -> dict:
    """写入或更新一条明细。

    key_fields 指定去重依据。默认按子端口号去重；
    但同一个子端口号可能存在多条历史记录（端口号会被复用），
    这时要把「审批状态」「页面上传时间」一起作为键，
    否则新记录会覆盖旧记录、丢掉历史。
    """
    def _key_of(item: dict) -> tuple:
        return tuple(str(item.get(f) or "").strip() for f in key_fields)

    key = _key_of(record)
    for item in entry.setdefault("明细", []):
        if _key_of(item) == key:
            item.update({k: v for k, v in record.items() if k != "状态历史"})
            # 状态历史整份替换：调用方给的是这条明细的完整历史。
            # 逐条追加会与调用方给的重复，替换才不会越跑越长。
            if record.get("状态历史"):
                item["状态历史"] = list(record["状态历史"])
            return item

    item = dict(record)
    item.setdefault("状态历史", [])
    # 状态为空代表「还没查过」，不是一种状态，不记历史；
    # 第一次查询写入真实状态时才起一条。
    if item.get("状态"):
        item["状态历史"].append({"时间": record.get("上报时间") or now_text(),
                                 "状态": item["状态"]})
    entry.setdefault("明细", []).append(item)
    return item


#: Excel 记录 → 台账字段的映射（台账字段名, Excel 记录里的键）。
#:
#: 这张表是「哪些字段上传时就能填满」的唯一事实来源：
#:   · record_from_excel 按它建明细
#:   · tools/backfill_ledger_from_excel.py 按它回填历史台账
#: 以后 Excel 模板加列，只改这一处，两边自动跟上。
EXCEL_FIELD_MAP: tuple[tuple[str, str], ...] = (
    ("主端口", "局数据端口"),        # 第 4 列局数据端口就是页面上的主端口
    ("接入省", "接入省"),            # 第 6 列
    ("接入地市", "接入地市"),        # 第 7 列
    ("信息报送单位", "信息报送单位"),  # 第 2 列
    ("企业名称", "企业名称"),        # 第 10 列「真实发送端口号的单位名称」
)

#: 只能从页面读到、必须等查询回填的字段。
#: 与 EXCEL_FIELD_MAP 合起来 = 台账明细的全部业务字段。
PAGE_ONLY_FIELDS: tuple[str, ...] = (
    "企业签名",
    "审批状态",
    "审批时间",
    "同步集团时间",
    "同步网关时间",
    "集团回执",
    "网关回执",
    "失败原因",
    "页面上传时间",
)


def record_from_excel(rec: dict, imported_at: str) -> dict:
    """把一条 Excel 记录整理成台账明细（上传阶段的形态）。

    原则：**Excel 里有的，建台账时就要填满**，不要留给查询。
    Excel 侧字段走 EXCEL_FIELD_MAP 统一映射（主端口、接入省、接入地市、
    信息报送单位、企业名称），加上序号 / 子端口号 / 端口类型 /
    操作类型 / 码号使用范围。

    只有 PAGE_ONLY_FIELDS 那几项留空，等查询命中后回填。

    状态留空：上传只负责登记「这次报了哪些端口」，端口在运营商那边
    到底处于什么状态，只有查过页面才知道。这里若预先写个「待审核」，
    用户会当成真实状态，产生误导。
    """
    record = {
        "序号": rec.get("序号", ""),
        "子端口号": rec.get("真实发送端口号", ""),
        "端口类型": rec.get("端口类型", ""),
        "操作类型": rec.get("操作类型", ""),
        "码号使用范围": rec.get("码号使用范围", ""),
        # 状态由查询写入，上传阶段不猜。
        "状态": "",
        # 上报时间以服务端记录的导入时间为准，与页面上传时间分开存。
        "上报时间": imported_at,
    }
    # Excel 里就有的业务字段，一并填满。
    for ledger_field, excel_field in EXCEL_FIELD_MAP:
        record[ledger_field] = rec.get(excel_field, "")
    # 只有页面才有的字段，先占位为空。
    for field in PAGE_ONLY_FIELDS:
        record.setdefault(field, "")
    return record


def register_upload(
    excel_name: str,
    attachment_name: str,
    imported_at: str,
    records: list[dict],
) -> dict:
    """登记一次上传：生成当次的数据明细并落盘，返回该文件条目。

    上传后必须留下「这次报了哪些端口」的凭据——查询就是拿着这份明细
    去页面上查、再按查询结果更新状态。所以写台账是上传的收尾动作，
    Web 接口和 CLI 都走这里，保证两边口径一致。

    明细身份是「子端口号」：**同一文件重复上传只刷新、不新增**。
    早先用「子端口号 + 上报时间」做键，同一份 Excel 重传一次就整份翻倍
    （22 行变 44 行，每条端口各出现两次），统计和待复查数跟着虚高。
    同一端口号在不同文件里上报仍然是各自独立的明细条目，
    「端口号被复用」的历史保留在文件维度上，不会丢。

    重传时的口径：上报时间刷新为本次导入时间，页面侧字段（状态、
    审批状态、页面上传时间等）清空等重新查询——旧状态记在状态历史里。
    """
    ledger = load_ledger()
    entry = upsert_file_entry(
        ledger, excel_name, attachment_name, imported_at, updated_at=now_text()
    )
    for rec in records:
        item = record_from_excel(rec, imported_at)
        item["Excel行号"] = rec.get("row", "")
        upsert_record(entry, item, key_fields=("子端口号",))
    save_ledger(ledger)
    return entry


def update_record_status(
    entry: dict,
    port: str,
    new_status: str,
    changed_at: str | None = None,
    key_fields: tuple[str, ...] = ("子端口号",),
    target_item: dict | None = None,
    **fields: Any,
) -> dict | None:
    """更新一条明细的状态；状态变化时追加历史。

    key_fields 决定匹配哪一条——同一子端口号有多条历史记录时，
    需要带上审批状态、页面上传时间才能精确定位。

    target_item 传入时直接更新那一条，忽略键匹配——
    复合键在「查询未命中」时配不上（结果里没有上传时间），
    此时由调用方指定目标。
    """
    def _key_of(item: dict) -> tuple:
        return tuple(str(item.get(f) or "").strip() for f in key_fields)

    target = dict(fields)
    target["子端口号"] = port
    key = _key_of(target)

    candidates = entry.get("明细", [])
    if target_item is not None:
        candidates = [target_item]

    for item in candidates:
        if target_item is None and _key_of(item) != key:
            continue
        old_status = item.get("状态", "")
        item.update(fields)
        if new_status and new_status != old_status:
            item["状态"] = new_status
            item.setdefault("状态历史", []).append(
                {"时间": changed_at or now_text(), "状态": new_status}
            )
        elif new_status:
            item["状态"] = new_status
        return item
    return None


def collect_query_targets(ledger: dict) -> list[dict]:
    """收集查询对象：所有未达终态的明细。

    查询对象 = 状态为「待审核」「空值」「同步中」的记录。
    「上传失败」未进入同步阶段、「同步成功」已达标，都不再查。
    """
    targets = []
    for entry in ledger.get("files", []):
        for item in entry.get("明细", []):
            status = item.get("状态", "")
            if not needs_query(status):
                continue
            targets.append({
                "文件名": entry.get("文件名", ""),
                "导入时间": entry.get("导入时间", ""),
                "状态": status,
                **{k: v for k, v in item.items() if k != "状态历史"},
            })
    return targets


def apply_query_result(
    entry: dict,
    port: str,
    result: dict,
    key_fields: tuple[str, ...] = ("子端口号",),
) -> str:
    """把一次查询的结果回写到台账明细，返回新的状态。

    result 由 query.query_record 产出，包含「命中」「集团回执」「网关回执」
    「审批状态」「上传时间」等字段。

    key_fields 决定匹配哪一条——同一子端口号有多条历史记录时，
    需要带上审批状态、页面上传时间才能精确定位。

    状态判定口径（见 status.derive_status）：
      · 审批状态=导入失败/审批驳回 → 上传失败（带原因）
      · 审批状态=待审批/省管理员待审批 → 待审核（还没进同步阶段）
      · 已进同步阶段 → 按端口类型核对**同步时间列**是否都到位，达标才算同步成功
      · 普通短信：同步网关时间 + 同步集团时间 都要有值
      · 5G 短信：只需同步集团时间有值
      · 该有的时间列缺一个 → 同步中（空值代表尚未同步到，不是失败）
      · 时间列全空  → 空值
    """
    from app.operators.operator_b.status import (
        derive_status,
        receipt_error_code,
        sync_failure_reason,
    )

    def _key_of(item: dict) -> tuple:
        return tuple(str(item.get(f) or "").strip() for f in key_fields)

    # 复合键里的「页面上传时间」在查询结果里叫「上传时间」，这里做一次归一，
    # 否则键值对不上，永远匹配不到目标明细。
    target = dict(result)
    target["子端口号"] = str(port or "").strip()
    if "页面上传时间" not in target and "上传时间" in target:
        target["页面上传时间"] = target["上传时间"]

    # 匹配分两级：
    #   1) 完整复合键——命中页面记录时用，能区分同一端口号下的多条历史记录；
    #   2) 降级到「子端口号」——查询未命中时结果里没有上传时间，
    #      完整键必然配不上，这时要落回原来那一条明细上。
    def _match(keys: tuple[str, ...]) -> dict | None:
        key = tuple(str(target.get(f) or "").strip() for f in keys)
        for candidate in entry.get("明细", []):
            if tuple(str(candidate.get(f) or "").strip() for f in keys) == key:
                return candidate
        return None

    item = _match(key_fields)
    if item is None and len(key_fields) > 1:
        item = _match(("子端口号",))
    if item is None:
        return ""

    group_receipt = str(result.get("集团回执") or "").strip()
    gateway_receipt = str(result.get("网关回执") or "").strip()
    approval = str(result.get("审批状态") or "").strip()
    port_type = item.get("端口类型", "")
    group_time = str(result.get("同步集团时间") or "").strip()
    gateway_time = str(result.get("同步网关时间") or "").strip()

    new_status = derive_status(
        port_type=port_type,
        approval_state=approval,
        group_receipt=group_receipt,
        gateway_receipt=gateway_receipt,
        group_time=group_time,
        gateway_time=gateway_time,
    )

    fields: dict[str, Any] = {
        "集团回执": group_receipt,
        "网关回执": gateway_receipt,
        "同步集团时间": result.get("同步集团时间", ""),
        "同步网关时间": result.get("同步网关时间", ""),
        "审批状态": approval,
        # 上报时间只认服务端记录的导入时间，绝不用查询结果的上传时间兜底——
        # 那是页面上传时间（CREATE_DATE），两者含义不同，
        # 混用会让 7 天复用窗口的基准错掉。
        "上报时间": item.get("上报时间", ""),
        "最近查询时间": now_text(),
    }
    # 未命中时不改写页面上传时间——那字段记的是本次上报在页面上的落库时间，
    # 不是查询结果的时间。命中时才用查询结果刷新。
    if result.get("命中"):
        fields["页面上传时间"] = result.get("上传时间", "")
        # 页面上读到的业务字段一并补进台账。上传阶段已经用 Excel 填过
        # 主端口 / 企业名称 / 接入地市，这里用页面值再核一遍（页面是权威）；
        # 企业签名只有页面有，只能在这补。
        # 只覆盖非空值：某次查询读空不该把已经补好的信息抹掉。
        hit_row = result.get("行") or {}
        for field in ("主端口", "端口类型", "接入地市", "信息报送单位",
                      "企业名称", "企业签名", "操作类型", "码号使用范围"):
            value = str(hit_row.get(field) or "").strip()
            if value:
                fields[field] = value
    else:
        fields["页面上传时间"] = item.get("页面上传时间", "")

    if new_status == STATUS_UPLOAD_FAILED:
        # 上传失败的原因：优先用页面给的失败说明（导入失败在「备注」，
        # 审核驳回在「驳回原因」），没有就用回执错误码兜底。
        reason = str(
            result.get("失败原因")
            or result.get("备注")
            or result.get("驳回原因")
            or ""
        ).strip()
        if not reason and approval:
            reason = f"审批状态：{approval}"
        if not reason:
            reason = sync_failure_reason(
                port_type, group_receipt, gateway_receipt,
                group_time, gateway_time,
            )
        fields["失败原因"] = reason
    elif new_status == STATUS_SYNCING:
        fields["失败原因"] = sync_failure_reason(
            port_type, group_receipt, gateway_receipt, group_time, gateway_time
        )
    if not result.get("命中"):
        # 未命中要说明原因：不符合时间窗口规则的记录说明本次上报记录页面上
        # 还没出现，不写清楚就会和「查错了端口」混为一谈。
        out_of_window = result.get("超窗历史") or []
        if out_of_window:
            times = "、".join(
                f"{o.get('上传时间') or '（上传时间为空）'}"
                f"（{o.get('审批状态', '')}）"
                for o in out_of_window
            )
            fields["查询备注"] = (
                f"页面仅返回不符合时间窗口的记录（{times}），"
                f"上传时间须与本次上报相差不超过 {REUSE_WINDOW_DAYS} 天，未采纳"
            )
        else:
            fields["查询备注"] = f"查询未命中（尝试 {result.get('尝试次数', 0)} 次）"

    update_record_status(
        entry, port, new_status, key_fields=key_fields, target_item=item, **fields
    )
    return new_status


def ledger_overview(ledger: dict) -> dict:
    """台账概览：按状态统计。"""
    counts: dict[str, int] = {}
    total = 0
    for entry in ledger.get("files", []):
        for item in entry.get("明细", []):
            total += 1
            status = item.get("状态", STATUS_EMPTY)
            counts[status] = counts.get(status, 0) + 1
    return {
        "total": total,
        "status_counts": counts,
        "file_count": len(ledger.get("files", [])),
        "query_target_count": len(collect_query_targets(ledger)),
    }


def ledger_view(ledger: dict) -> list[dict]:
    """台账视图：按文件分组，供前端展示。

    每个文件条目含文件名、授权书、导入时间与逐条明细；
    明细按状态机字段原样输出（空值保持空字符串，不填充占位符）。
    """
    files = []
    # 新上传的文件排最前面：按导入时间倒序，没有导入时间的排最后。
    # 台账文件本身是追加写的，不排序展示就变成「越新越靠下」。
    entries = sorted(
        ledger.get("files", []),
        key=lambda e: str(e.get("导入时间") or ""),
        reverse=True,
    )
    for entry in entries:
        details = []
        for item in entry.get("明细", []):
            details.append({
                "序号": item.get("序号", ""),
                "子端口号": item.get("子端口号", ""),
                "主端口": item.get("主端口", ""),
                "端口类型": item.get("端口类型", ""),
                "接入省": item.get("接入省", ""),
                "接入地市": item.get("接入地市", ""),
                "信息报送单位": item.get("信息报送单位", ""),
                "企业名称": item.get("企业名称", ""),
                "企业签名": item.get("企业签名", ""),
                "操作类型": item.get("操作类型", ""),
                "码号使用范围": item.get("码号使用范围", ""),
                "状态": item.get("状态", ""),
                "失败原因": item.get("失败原因", ""),
                "集团回执": item.get("集团回执", ""),
                "网关回执": item.get("网关回执", ""),
                "同步集团时间": item.get("同步集团时间", ""),
                "同步网关时间": item.get("同步网关时间", ""),
                "审批状态": item.get("审批状态", ""),
                "上报时间": item.get("上报时间", ""),
                "页面上传时间": item.get("页面上传时间", ""),
                "查询备注": item.get("查询备注", ""),
                "最近查询时间": item.get("最近查询时间", ""),
                "状态历史": item.get("状态历史", []),
            })
        files.append({
            "文件名": entry.get("文件名", ""),
            "授权书": entry.get("授权书", ""),
            "导入时间": entry.get("导入时间", ""),
            "更新时间": entry.get("更新时间", ""),
            "明细": details,
        })
    return files
