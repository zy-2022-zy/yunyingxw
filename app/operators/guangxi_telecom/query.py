"""广西电信：按入库时间查校验状态，回填台账。

查询怎么查（用户口径）
----------------------
和导入是**同一个页面**（集团实名 `/linghang/minorport`），区别只在筛选条件：

    导入：点「导入」选文件提交
    查询：填「入库时间」范围 → 点「搜索」

时间填的是**文件的上传日期那一整天**：
上传 12 月 8 日 → 入库时间筛 `2026-12-08` ~ `2026-12-08`。

为什么要双键匹配
----------------
按日期筛会带出**同一天别的批次**。实测筛 2026-12-08 出来 4 条：
我们那 3 条（入库 17:44:26）+ 宁波慈溪 1 条（入库 16:07:40，站点自己导的）。

所以光靠日期不够，必须用「**入库时间 + 子端口号**」双键锁定：

    台账明细的 (入库时间, 子端口号) == 页面行的 (入库时间, 子端口号)

两个字段都精确到秒，加起来足以唯一定位一条记录。
只用子端口号不行 —— 端口会复用，同一子端口可能有多条历史记录。

状态回填
--------
匹配上之后，把页面上的「校验状态」「失败原因」写回台账明细，
并在「状态历史」里追加一条（状态真的变了才追加）。

没匹配上的页面行说明不是我们这批的，忽略；
台账里有但页面查不到的，说明这批数据在站点上没了，要单独报出来。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from playwright.async_api import Page

from app.operators.guangxi_telecom import ledger as lg
from app.operators.guangxi_telecom import page_ops as po

logger = logging.getLogger("gx_telecom.query")

#: 匹配用的双键字段。
MATCH_KEYS: tuple[str, str] = ("入库时间", "子端口号")

#: 回填到台账的字段（页面有变化就覆盖台账）。
SYNC_FIELDS: tuple[str, ...] = ("校验状态", "失败原因", "上传文件名")


def date_text(value: str) -> str:
    """把各种日期写法归一成 `YYYY-MM-DD`。

    台账里记的入库时间是 `2026-12-08 17:44:26`，取日期部分即可。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    return text.split(" ")[0].replace("/", "-")


def row_key(row: dict) -> tuple[str, str]:
    """取一条记录的匹配键（入库时间, 子端口号），都做去空格处理。"""
    return (
        str(row.get("入库时间") or "").strip(),
        str(row.get("子端口号") or "").strip(),
    )


def match_rows(
    page_rows: list[dict[str, str]],
    ledger_rows: list[dict],
) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """按双键把页面行和台账明细配对。

    返回 (配对列表[(台账明细, 页面行)], 未匹配的页面行, 未匹配的台账明细)
    """
    page_map: dict[tuple[str, str], dict] = {}
    for row in page_rows:
        key = row_key(row)
        if key[1]:  # 子端口号为空的不参与匹配
            page_map.setdefault(key, row)

    matched: list[tuple[dict, dict]] = []
    unmatched_ledger: list[dict] = []
    used: set[tuple[str, str]] = set()

    for detail in ledger_rows:
        key = row_key(detail)
        page_row = page_map.get(key)
        if page_row is None:
            unmatched_ledger.append(detail)
            continue
        used.add(key)
        matched.append((detail, page_row))

    unmatched_page = [r for k, r in page_map.items() if k not in used]
    return matched, unmatched_page, unmatched_ledger


def apply_page_row(detail: dict, page_row: dict) -> bool:
    """把页面行上的状态写回台账明细，返回状态是否真的变了。

    只覆盖 SYNC_FIELDS 里页面有值的字段 —— 页面某列为 `-` 或空时
    不去清掉台账里已有的值（站点用 `-` 表示「无」，不是真的空）。
    """
    changed = False
    for field in SYNC_FIELDS:
        new = str(page_row.get(field) or "").strip()
        if not new or new == "-":
            continue
        old = str(detail.get(field) or "").strip()
        if field == "校验状态" and new != old:
            changed = True
        if new != old:
            detail[field] = new

    if changed:
        history = detail.setdefault("状态历史", [])
        history.append({"时间": lg.now_text(), "状态": detail.get("校验状态", "")})
    return changed


async def query_file_status(
    page: Page,
    filename: str,
    read_all: bool = True,
) -> dict:
    """查一个文件的校验状态并回填台账。

    时间范围取台账里记的「批次入库时间」那一整天 ——
    也就是这个文件上传那天。
    """
    ledger = lg.load_ledger()
    entry = lg.find_file_entry(ledger, filename)
    if entry is None:
        raise LookupError(
            f"台账里没有文件「{filename}」，无法查询。"
            "请先导入，或确认文件名是否和导入时一致。"
        )

    details = entry.get("明细", [])
    if not details:
        raise LookupError(f"文件「{filename}」在台账里没有明细记录。")

    batch_time = str(entry.get("批次入库时间") or "").strip()
    if not batch_time:
        # 兜底：取明细里出现最多的入库时间
        counts: dict[str, int] = {}
        for d in details:
            day = date_text(d.get("入库时间", ""))
            if day:
                counts[day] = counts.get(day, 0) + 1
        if not counts:
            raise LookupError(
                f"文件「{filename}」的明细里没有入库时间，无法确定查询日期。"
            )
        day = max(counts, key=lambda k: counts[k])
        logger.warning("台账没记批次入库时间，按明细里最多的日期 %s 查询", day)
    else:
        day = date_text(batch_time)

    logger.info("查询文件「%s」，入库时间筛 %s 一整天", filename, day)
    page_rows = await po.query_by_date(page, day, day, read_all=read_all)

    matched, unmatched_page, unmatched_ledger = match_rows(page_rows, details)

    result = {
        "文件名": filename,
        "查询日期": day,
        "页面查到行数": len(page_rows),
        "台账明细数": len(details),
        "匹配数": len(matched),
        "状态变化数": 0,
        "未匹配页面行": len(unmatched_page),
        "未匹配台账明细": len(unmatched_ledger),
        "明细": [],
    }

    for detail, page_row in matched:
        changed = apply_page_row(detail, page_row)
        if changed:
            result["状态变化数"] += 1
        result["明细"].append({
            "子端口号": detail.get("子端口号"),
            "入库时间": detail.get("入库时间"),
            "校验状态": detail.get("校验状态"),
            "失败原因": detail.get("失败原因"),
            "状态变化": changed,
        })

    if unmatched_ledger:
        result["未匹配台账清单"] = [
            {"子端口号": d.get("子端口号"), "入库时间": d.get("入库时间")}
            for d in unmatched_ledger
        ]
        logger.warning(
            "有 %s 条台账明细在页面上查不到（可能数据被删或时间不对）：%s",
            len(unmatched_ledger),
            [d.get("子端口号") for d in unmatched_ledger],
        )

    entry["更新时间"] = lg.now_text()
    entry["最近查询时间"] = lg.now_text()
    lg.save_ledger(ledger)

    logger.info(
        "查询完成：匹配 %s/%s，状态变化 %s，未匹配页面 %s 行",
        len(matched), len(details), result["状态变化数"], len(unmatched_page),
    )
    return result


async def query_all_pending(page: Page, read_all: bool = True) -> list[dict]:
    """查台账里所有还有待校验明细的文件。

    按文件为单位查（每个文件用自己那天的入库时间筛）。
    """
    ledger = lg.load_ledger()
    results: list[dict] = []
    for entry in ledger.get("files", []):
        pending = [
            d for d in entry.get("明细", [])
            if str(d.get("校验状态") or "") in lg.PENDING_STATUSES
            or not str(d.get("校验状态") or "").strip()
        ]
        if not pending:
            logger.info("文件「%s」没有待校验明细，跳过", entry.get("文件名"))
            continue
        try:
            res = await query_file_status(page, entry["文件名"], read_all=read_all)
            results.append(res)
        except LookupError as exc:
            logger.warning("跳过文件「%s」：%s", entry.get("文件名"), exc)
            results.append({
                "文件名": entry.get("文件名"),
                "错误": str(exc),
            })
    return results


def summary(results: list[dict]) -> dict:
    """把多个文件的查询结果汇总成一句话能看懂的数字。"""
    total_matched = sum(r.get("匹配数", 0) for r in results)
    total_changed = sum(r.get("状态变化数", 0) for r in results)
    total_missing = sum(r.get("未匹配台账明细", 0) for r in results)
    by_status: dict[str, int] = {}
    for r in results:
        for d in r.get("明细", []):
            status = str(d.get("校验状态") or "未知")
            by_status[status] = by_status.get(status, 0) + 1
    return {
        "查询文件数": len(results),
        "匹配明细数": total_matched,
        "状态变化数": total_changed,
        "台账查不到数": total_missing,
        "状态分布": by_status,
    }
