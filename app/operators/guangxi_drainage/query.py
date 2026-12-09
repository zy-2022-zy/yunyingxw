"""广西电信引流报备：查状态，回填台账。

和集团实名最大的区别：**不用两阶段**。
--------------------------------------
集团实名要两阶段，是因为校验状态在 `/linghang/minorport`、审核状态在 `/port/subPort`，
两个页面给的是不同视角，数据在两者之间流转有延迟。

引流报备**没有跨页流转** —— 「状态」「处理状态」「审核意见」全在
`/linghang/drainage` 这一个页面上。所以一次查询就够：

    进引流页 → 按入库时间筛文件上传那一整天 → 双键匹配 → 回填台账

匹配键（用户口径：只用子端口号对应）
------------------------------------
用户明确要求「用上传文件的子端口号对应后获取实际状态」，所以匹配键是
**「入库日期 + 子端口号」双键**，和集团实名一样：

- 入库日期：按文件上传那天的入库时间筛一整天（和实名同一规则）
- 子端口号：台账里这批明细的子端口号

⚠️ 已知的歧义场景（**不自动处理，只警告**）：
同一个子端口在页面上有多条记录时（引流业务里同一个子端口报多个模板是可能的），
双键只能配到**第一条**，同端口的其它台账明细会拿到同一个状态。
按用户要求不做三级键兜底，但 `match_rows` 会把这类冲突**显式报出来**
（结果里的「键冲突」字段 + WARNING 日志），不静默出错。
"""

from __future__ import annotations

import logging

from playwright.async_api import Page

from app.operators.guangxi_drainage import ledger as lg
from app.operators.guangxi_drainage import page_ops as po

logger = logging.getLogger("gx_drainage.query")

#: 从页面回填到台账的字段。
#: 「处理状态」也在里面 —— 它是附属信息，照样回填，只是不入终态判据。
SYNC_FIELDS: tuple[str, ...] = (
    "状态",
    "处理状态",
    "审核意见",
)

#: 这些字段变了要往「状态历史」里追加一条。只有「状态」算真正的状态变化。
STATUS_FIELDS: tuple[str, ...] = ("状态",)

#: 页面中文名，写进结果里给前端和日志用。
STAGE_LABEL = "引流报备"


def date_text(value: str) -> str:
    """把各种日期写法归一成 `YYYY-MM-DD`。

    台账和页面记的可能是 `2026-12-09 11:00:00` 也可能只有 `2026-12-09`，
    斜杠写法也一起归一 —— 匹配前不归一会整批匹配不上。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    return text.split(" ")[0].replace("/", "-")


def _port(row: dict) -> str:
    return str(row.get("子端口号") or "").strip()


def _template(row: dict) -> str:
    text = str(row.get("模板名称") or "").strip()
    # 站点用 `-` 表示「无」，不当成有效模板名
    return "" if text == "-" else text


def match_key(row: dict) -> tuple[str, str]:
    """匹配键：入库日期 + 子端口号（双键，用户口径）。"""
    return (date_text(row.get("入库时间")), _port(row))


def match_rows(
    page_rows: list[dict[str, str]],
    ledger_rows: list[dict],
) -> tuple[list[tuple[dict, dict]], list[dict], list[dict], list[dict]]:
    """按双键把页面行和台账明细配对。

    返回 (配对列表[(台账明细, 页面行)], 未匹配的页面行, 未匹配的台账明细, 键冲突列表)

    「键冲突」= 同一个双键在页面上有多行，或在台账里有多条明细 ——
    这时双键只能配到第一条，其余的会拿到同一个状态。
    按用户要求不做三级键兜底，但**必须报出来**，不能静默出错。
    """
    page_by_key: dict[tuple[str, str], dict] = {}
    page_count: dict[tuple[str, str], int] = {}
    for row in page_rows:
        if not _port(row):
            continue  # 子端口号为空的不参与匹配
        key = match_key(row)
        page_count[key] = page_count.get(key, 0) + 1
        page_by_key.setdefault(key, row)  # 同键只留第一条

    ledger_count: dict[tuple[str, str], int] = {}
    for detail in ledger_rows:
        if _port(detail):
            key = match_key(detail)
            ledger_count[key] = ledger_count.get(key, 0) + 1

    matched: list[tuple[dict, dict]] = []
    unmatched_ledger: list[dict] = []
    used_keys: set[tuple[str, str]] = set()

    for detail in ledger_rows:
        key = match_key(detail)
        page_row = page_by_key.get(key)
        if page_row is None:
            unmatched_ledger.append(detail)
            continue
        used_keys.add(key)
        matched.append((detail, page_row))

    unmatched_page = [
        r for r in page_rows
        if _port(r) and match_key(r) not in used_keys
    ]

    # 键冲突：页面上同键多行，或台账里同键多条 —— 双键只能配到第一条
    conflict_keys = sorted(
        {k for k, c in page_count.items() if c > 1}
        | {k for k, c in ledger_count.items() if c > 1}
    )
    conflicts: list[dict] = []
    for key in conflict_keys:
        page_n = page_count.get(key, 0)
        ledger_n = ledger_count.get(key, 0)
        conflicts.append({
            "入库日期": key[0],
            "子端口号": key[1],
            "页面行数": page_n,
            "台账条数": ledger_n,
        })
        logger.warning(
            "匹配键冲突：入库 %s 子端口 %s 在页面上有 %s 行、台账里有 %s 条 —— "
            "双键只能配到第一条，其余会拿到同一个状态。",
            key[0], key[1], page_n, ledger_n,
        )

    return matched, unmatched_page, unmatched_ledger, conflicts



def apply_page_row(detail: dict, page_row: dict) -> bool:
    """把页面行上的字段写回台账明细，返回「状态」是否真的变了。

    只覆盖页面有值的字段 —— 页面某列为 `-` 或空时不去清掉台账里已有的值
    （站点用 `-` 表示「无」，不是真的空）。

    「状态变化」只看「状态」列：处理状态、审核意见变了照样回填，但不算状态变化。
    """
    changed = False
    changed_field = ""
    for field in SYNC_FIELDS:
        new = str(page_row.get(field) or "").strip()
        if not new or new == "-":
            continue
        old = str(detail.get(field) or "").strip()
        if new == old:
            continue
        detail[field] = new
        if field in STATUS_FIELDS:
            changed = True
            changed_field = field

    if changed:
        history = detail.setdefault("状态历史", [])
        history.append({
            "时间": lg.now_text(),
            "状态": detail.get(changed_field, ""),
            "字段": changed_field,
            "来源": STAGE_LABEL,
        })
    return changed


def needs_query(detail: dict) -> bool:
    """这条明细还要不要继续查。

    判据只有一条：**业务状态没到终态就要查**（见 ``ledger.stage_of``）。

    引流页没有跨页流转，所以终态很简单：
        待审核 → 审核通过（终态）/ 审核失败（终态）
    「处理状态」（已处理/未处理）**不入判据** ——
    审核通过但还没处理完是可能的，混进判据会让终态永远到不了。
    """
    return not lg.is_final(detail)


def _batch_day(entry: dict) -> str:
    """确定这个文件该按哪一天筛。

    优先用台账记的「批次入库时间」；没记就取明细里出现最多的日期。
    """
    batch_time = str(entry.get("批次入库时间") or "").strip()
    if batch_time:
        return date_text(batch_time)

    counts: dict[str, int] = {}
    for d in entry.get("明细", []):
        day = date_text(d.get("入库时间", ""))
        if day:
            counts[day] = counts.get(day, 0) + 1
    if not counts:
        raise LookupError("明细里没有入库时间，无法确定查询日期。")
    day = max(counts, key=lambda k: counts[k])
    logger.warning("台账没记批次入库时间，按明细里最多的日期 %s 查询", day)
    return day


def _row_id(row: dict) -> tuple[str, str]:
    """给一条明细一个可比较的身份（双键：入库日期 + 子端口号）。"""
    return match_key(row)


async def query_file_status(
    page: Page,
    filename: str,
    read_all: bool = True,
) -> dict:
    """查一个文件的状态并回填台账（单阶段）。

    时间范围取台账里记的「批次入库时间」那一整天 —— 也就是文件上传那天。
    匹配用「入库日期 + 子端口号」双键。
    """
    ledger = lg.load_ledger()
    entry = lg.find_file_entry(ledger, filename)
    if entry is None:
        raise LookupError(
            f"引流台账里没有文件「{filename}」，无法查询。"
            "请先导入，或确认文件名是否和导入时一致。"
        )

    details = entry.get("明细", [])
    if not details:
        raise LookupError(f"文件「{filename}」在引流台账里没有明细记录。")

    day = _batch_day(entry)
    logger.info("查询引流文件「%s」，入库时间筛 %s 一整天", filename, day)

    page_rows = await po.query_by_date(page, day, day, read_all=read_all)
    matched, unmatched_page, unmatched_ledger, conflicts = match_rows(page_rows, details)

    changed = 0
    changed_ids: set[tuple[str, str]] = set()
    for detail, page_row in matched:
        if apply_page_row(detail, page_row):
            changed += 1
            changed_ids.add(_row_id(detail))

    logger.info(
        "引流报备：页面 %s 行，匹配 %s/%s，状态变化 %s，未匹配页面 %s 行，键冲突 %s 个",
        len(page_rows), len(matched), len(details), changed,
        len(unmatched_page), len(conflicts),
    )

    stage = {
        "阶段": STAGE_LABEL,
        "页面": "drainage",
        "页面查到行数": len(page_rows),
        "本阶段目标数": len(details),
        "匹配数": len(matched),
        "状态变化数": changed,
        "未匹配页面行": len(unmatched_page),
        "未匹配台账明细": len(unmatched_ledger),
        "键冲突数": len(conflicts),
    }

    result = {
        "文件名": filename,
        "查询日期": day,
        "阶段": [stage],
        "页面查到行数": len(page_rows),
        "台账明细数": len(details),
        "匹配数": len(matched),
        "状态变化数": changed,
        "未匹配页面行": len(unmatched_page),
        "未匹配台账明细": len(unmatched_ledger),
        "键冲突": conflicts,
        "明细": [],
    }

    matched_ids = {_row_id(detail) for detail, _ in matched}
    for detail in details:
        rid = _row_id(detail)
        result["明细"].append({
            "子端口号": detail.get("子端口号"),
            "模板名称": detail.get("模板名称"),
            "入库时间": detail.get("入库时间"),
            "综合状态": lg.stage_of(detail),
            "状态": detail.get("状态", ""),
            "处理状态": detail.get("处理状态", ""),
            "审核意见": detail.get("审核意见", ""),
            "匹配阶段": STAGE_LABEL if rid in matched_ids else "",
            "状态变化": rid in changed_ids,
        })

    if conflicts:
        result["键冲突说明"] = (
            f"有 {len(conflicts)} 个子端口在同一天出现多条记录，"
            "双键只能配到第一条，其余明细会拿到同一个状态。"
            "请人工到站点核对这几条。"
        )

    if unmatched_ledger:
        result["未匹配台账清单"] = [
            {
                "子端口号": d.get("子端口号"),
                "模板名称": d.get("模板名称"),
                "入库时间": d.get("入库时间"),
            }
            for d in unmatched_ledger
        ]
        logger.warning(
            "有 %s 条引流台账明细页面上查不到（可能数据被删或时间不对）：%s",
            len(unmatched_ledger),
            [d.get("子端口号") for d in unmatched_ledger],
        )

    entry["更新时间"] = lg.now_text()
    entry["最近查询时间"] = lg.now_text()
    lg.save_ledger(ledger)

    logger.info(
        "引流查询完成：匹配 %s/%s，状态变化 %s，查不到 %s",
        len(matched), len(details), changed, len(unmatched_ledger),
    )
    return result


async def query_all_pending(page: Page, read_all: bool = True) -> list[dict]:
    """查引流台账里所有还有未终态明细的文件（按文件为单位查）。"""
    ledger = lg.load_ledger()
    results: list[dict] = []
    for entry in ledger.get("files", []):
        pending = [d for d in entry.get("明细", []) if needs_query(d)]
        if not pending:
            logger.info("引流文件「%s」明细都已是终态，跳过", entry.get("文件名"))
            continue
        try:
            res = await query_file_status(page, entry["文件名"], read_all=read_all)
            results.append(res)
        except LookupError as exc:
            logger.warning("跳过引流文件「%s」：%s", entry.get("文件名"), exc)
            results.append({"文件名": entry.get("文件名"), "错误": str(exc)})
    return results


def summary(results: list[dict]) -> dict:
    """把多个文件的查询结果汇总成一句话能看懂的数字。"""
    total_matched = sum(r.get("匹配数", 0) for r in results)
    total_changed = sum(r.get("状态变化数", 0) for r in results)
    total_missing = sum(r.get("未匹配台账明细", 0) for r in results)
    total_conflicts = sum(len(r.get("键冲突") or []) for r in results)
    by_stage: dict[str, int] = {}
    by_mark: dict[str, int] = {}
    by_match: dict[str, int] = {}
    for r in results:
        for d in r.get("明细", []):
            stage = str(d.get("综合状态") or "未知")
            by_stage[stage] = by_stage.get(stage, 0) + 1
            mark = str(d.get("处理状态") or "未知")
            by_mark[mark] = by_mark.get(mark, 0) + 1
            match = str(d.get("匹配阶段") or "未匹配")
            by_match[match] = by_match.get(match, 0) + 1
    return {
        "查询文件数": len(results),
        "匹配明细数": total_matched,
        "状态变化数": total_changed,
        "台账查不到数": total_missing,
        "键冲突数": total_conflicts,
        "状态分布": by_stage,
        "处理状态分布": by_mark,
        "匹配阶段分布": by_match,
    }
