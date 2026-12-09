"""广西电信：两阶段查状态，回填台账。

为什么分两阶段（用户口径 + 实测印证）
------------------------------------
站点的两个页面给的是**两个不同视角**的状态，数据在两者之间流转有延迟：

    集团实名 `/linghang/minorport`   报备提交视角 → 校验状态 / 失败原因
    子端口   `/port/subPort`          审核流转视角 → 审核状态 / 审核意见 / 同步状态 / 终审时间

实测：同一天（2026-12-08）的数据，我们导入的 3 条**只在集团实名页**（校验通过），
子端口页当天只有宁波慈溪那 1 条别的批次。也就是说刚报备的数据还没流转到子端口页。

所以查询按用户要求分两阶段：

    阶段一：进「领航接口 → 子端口」页，按入库时间筛文件上传那一整天，
            用「入库时间 + 子端口号」双键匹配回填台账。
            匹配上就能拿到审核状态 / 同步状态 / 审核意见 —— 集团实名页没有这些。

    阶段二：**仅当阶段一有未匹配时**，回「领航接口 → 集团实名」页，
            同样时间筛选 + 双键匹配，补查还没流转过去的那些。

为什么要双键匹配
----------------
按日期筛会带出**同一天别的批次**。实测筛 2026-12-08 出来 4 条：
我们那 3 条（入库 17:44:26）+ 宁波慈溪 1 条（入库 16:07:40，站点自己导的）。

所以光靠日期不够，必须用「**入库时间 + 子端口号**」双键锁定。
只用子端口号也不行 —— 端口会复用，同一子端口可能有多条历史记录。

⚠️ 两个页面的「入库时间」格式不同（实测）：
    集团实名  `2026-12-08 17:44:26`   带时分秒
    子端口    `2026-12-08`            只有日期

所以匹配键里的入库时间一律用 ``date_text`` 归一成 `YYYY-MM-DD` 再比。
"""

from __future__ import annotations

import logging

from playwright.async_api import Page

from app.operators.guangxi_telecom import ledger as lg
from app.operators.guangxi_telecom import page_ops as po

logger = logging.getLogger("gx_telecom.query")

#: 匹配用的双键字段。
MATCH_KEYS: tuple[str, str] = ("入库时间", "子端口号")

#: 阶段一（子端口页）回填到台账的字段。
#: 「同步状态」也在里面 —— 它是审核通过后才有的附属字段，照样回填，
#: 只是不参与「是否还要查」的判据（见 needs_query）。
SUBPORT_SYNC_FIELDS: tuple[str, ...] = (
    "审核状态",
    "审核意见",
    "同步状态",
    "终审时间",
)

#: 阶段二（集团实名页）回填到台账的字段。
MINORPORT_SYNC_FIELDS: tuple[str, ...] = ("校验状态", "失败原因", "上传文件名")

#: 这两个字段变了要往「状态历史」里追加一条。
STATUS_FIELDS: tuple[str, ...] = ("校验状态", "审核状态")

#: 阶段一 / 阶段二的页面 key（对应 page_ops.PAGE_SPECS）。
STAGE_SUBPORT = "subport"
STAGE_MINORPORT = "minorport"

#: 阶段中文名，写进结果里给前端和日志用。
STAGE_LABEL = {STAGE_SUBPORT: "子端口", STAGE_MINORPORT: "集团实名"}


def date_text(value: str) -> str:
    """把各种日期写法归一成 `YYYY-MM-DD`。

    台账和集团实名页记的是 `2026-12-08 17:44:26`，取日期部分；
    子端口页本来就只有 `2026-12-08`。斜杠写法也一起归一。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    return text.split(" ")[0].replace("/", "-")


def row_key(row: dict) -> tuple[str, str]:
    """取一条记录的匹配键（入库日期, 子端口号）。

    入库时间**必须归一成日期** —— 两个页面的格式不一样，
    直接拿原字符串比会导致阶段一全部匹配不上。
    """
    return (
        date_text(row.get("入库时间")),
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


def apply_page_row(
    detail: dict,
    page_row: dict,
    fields: tuple[str, ...],
) -> bool:
    """把页面行上的字段写回台账明细，返回状态是否真的变了。

    只覆盖 fields 里页面有值的字段 —— 页面某列为 `-` 或空时
    不去清掉台账里已有的值（站点用 `-` 表示「无」，不是真的空）。

    「状态变化」只看 STATUS_FIELDS（校验状态 / 审核状态），
    同步状态、审核意见这些变了不算状态变化，但照样回填。
    """
    changed = False
    changed_fields: list[str] = []
    for field in fields:
        new = str(page_row.get(field) or "").strip()
        if not new or new == "-":
            continue
        old = str(detail.get(field) or "").strip()
        if new == old:
            continue
        detail[field] = new
        if field in STATUS_FIELDS:
            changed = True
            changed_fields.append(field)

    if changed:
        history = detail.setdefault("状态历史", [])
        # 「状态」键保留给前端兼容（旧条目就是 {"时间","状态"}），
        # 另外记清是哪个字段变了、从哪个阶段来的。
        history.append({
            "时间": lg.now_text(),
            "状态": detail.get(changed_fields[0], ""),
            "字段": changed_fields[0],
            "来源": "子端口" if changed_fields[0] == "审核状态" else "集团实名",
        })
    return changed


def needs_query(detail: dict) -> bool:
    """这条明细还要不要继续查。

    判据只有一条：**业务状态没到终态就要查**（见 ``ledger.stage_of``）。

    业务链路是前后关系，不是并列维度：

        待校验 → 校验通过待同步 → 审核中 → 审核通过 / 审核不通过
                     └→ 校验不通过（终态，数据不会同步到子端口页）

    所以：
    - 「校验通过」**不是终态** —— 它只说明站点校验完了，
      数据还要过一段时间才同步到子端口页进入审核。这段等待期会一直查到。
    - 「校验不通过」**是终态** —— 数据不会流转到子端口页，再查也是白查。
    - 「同步状态」**不参与判据** —— 它是审核通过之后才有的附属字段，
      审核没过之前一直空着，没意义。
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


async def _run_stage(
    page: Page,
    spec_key: str,
    day: str,
    targets: list[dict],
    fields: tuple[str, ...],
    read_all: bool,
) -> dict:
    """跑一个阶段：查页面 → 双键匹配 → 回填 ``targets`` 里的明细。

    只动 ``targets`` 里的明细（阶段二只补阶段一没匹配上的），
    但页面查询仍按整天筛 —— 一次查询，多条复用，不额外多查。
    """
    label = STAGE_LABEL[spec_key]
    page_rows = await po.query_by_date(
        page, day, day, read_all=read_all, spec_key=spec_key
    )
    matched, unmatched_page, unmatched_ledger = match_rows(page_rows, targets)

    changed = 0
    changed_ports: set[str] = set()
    for detail, page_row in matched:
        if apply_page_row(detail, page_row, fields):
            changed += 1
            changed_ports.add(str(detail.get("子端口号") or "").strip())

    logger.info(
        "阶段「%s」：页面 %s 行，匹配 %s/%s，状态变化 %s，未匹配页面 %s 行",
        label, len(page_rows), len(matched), len(targets),
        changed, len(unmatched_page),
    )
    return {
        "阶段": label,
        "页面": spec_key,
        "页面查到行数": len(page_rows),
        "本阶段目标数": len(targets),
        "匹配数": len(matched),
        "状态变化数": changed,
        "未匹配页面行": len(unmatched_page),
        "未匹配台账明细": len(unmatched_ledger),
        "_matched": matched,
        "_unmatched": unmatched_ledger,
        "_changed_ports": changed_ports,
    }


async def query_file_status(
    page: Page,
    filename: str,
    read_all: bool = True,
) -> dict:
    """查一个文件的状态并回填台账（两阶段）。

    阶段一查子端口页拿审核/同步状态；只有有未匹配时才进阶段二查集团实名页。
    时间范围取台账里记的「批次入库时间」那一整天 —— 也就是文件上传那天。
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

    day = _batch_day(entry)
    logger.info("查询文件「%s」，入库时间筛 %s 一整天", filename, day)

    # ---------- 阶段一：子端口页 ----------
    stage1 = await _run_stage(
        page, STAGE_SUBPORT, day, details, SUBPORT_SYNC_FIELDS, read_all
    )
    stages = [_public_stage(stage1)]

    # ---------- 阶段二：集团实名页（仅当阶段一有未匹配） ----------
    leftover = stage1["_unmatched"]
    stage2: dict | None = None
    if leftover:
        logger.info("阶段一有 %s 条未匹配，进入阶段二查集团实名页", len(leftover))
        stage2 = await _run_stage(
            page, STAGE_MINORPORT, day, leftover, MINORPORT_SYNC_FIELDS, read_all
        )
        stages.append(_public_stage(stage2))
    else:
        logger.info("阶段一全部匹配，跳过阶段二")

    still_missing = stage2["_unmatched"] if stage2 else leftover
    matched_all = list(stage1["_matched"]) + (list(stage2["_matched"]) if stage2 else [])
    _changed_ports = set(stage1["_changed_ports"])
    if stage2:
        _changed_ports |= stage2["_changed_ports"]

    result = {
        "文件名": filename,
        "查询日期": day,
        "阶段": stages,
        "页面查到行数": sum(s["页面查到行数"] for s in stages),
        "台账明细数": len(details),
        "匹配数": len(matched_all),
        "状态变化数": sum(s["状态变化数"] for s in stages),
        "未匹配页面行": sum(s["未匹配页面行"] for s in stages),
        "未匹配台账明细": len(still_missing),
        "明细": [],
    }

    # 明细按台账顺序输出（前端表格和台账视图列一致）
    # 「匹配阶段」= 哪个阶段命中；「状态变化」= 这次查询真的改了状态（重查同一批应为 False）
    stage_of: dict[str, str] = {}
    changed_ports: set[str] = set()
    for stage_label, pairs in (
        (STAGE_LABEL[STAGE_SUBPORT], stage1["_matched"]),
        (STAGE_LABEL[STAGE_MINORPORT], stage2["_matched"] if stage2 else []),
    ):
        for detail, _ in pairs:
            port = str(detail.get("子端口号") or "").strip()
            stage_of[port] = stage_label
            if port in _changed_ports:
                changed_ports.add(port)

    for detail in details:
        port = str(detail.get("子端口号") or "").strip()
        result["明细"].append({
            "子端口号": detail.get("子端口号"),
            "入库时间": detail.get("入库时间"),
            # 综合状态：业务视角的前后链路，原始字段另存
            "综合状态": lg.stage_of(detail),
            "校验状态": detail.get("校验状态"),
            "失败原因": detail.get("失败原因"),
            "审核状态": detail.get("审核状态", ""),
            "审核意见": detail.get("审核意见", ""),
            "同步状态": detail.get("同步状态", ""),
            "终审时间": detail.get("终审时间", ""),
            "匹配阶段": stage_of.get(port, ""),
            "状态变化": port in changed_ports,
        })

    if still_missing:
        result["未匹配台账清单"] = [
            {"子端口号": d.get("子端口号"), "入库时间": d.get("入库时间")}
            for d in still_missing
        ]
        logger.warning(
            "有 %s 条台账明细两个页面都查不到（可能数据被删或时间不对）：%s",
            len(still_missing),
            [d.get("子端口号") for d in still_missing],
        )

    entry["更新时间"] = lg.now_text()
    entry["最近查询时间"] = lg.now_text()
    lg.save_ledger(ledger)

    logger.info(
        "查询完成：匹配 %s/%s，状态变化 %s，两页面都查不到 %s",
        len(matched_all), len(details), result["状态变化数"], len(still_missing),
    )
    return result


def _public_stage(stage: dict) -> dict:
    """去掉内部字段（下划线开头），只留能对外展示的。"""
    return {k: v for k, v in stage.items() if not k.startswith("_")}


async def query_all_pending(page: Page, read_all: bool = True) -> list[dict]:
    """查台账里所有还有未终态明细的文件。

    按文件为单位查（每个文件用自己那天的入库时间筛）。
    """
    ledger = lg.load_ledger()
    results: list[dict] = []
    for entry in ledger.get("files", []):
        pending = [d for d in entry.get("明细", []) if needs_query(d)]
        if not pending:
            logger.info("文件「%s」明细都已是终态，跳过", entry.get("文件名"))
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
    by_stage: dict[str, int] = {}
    by_verify: dict[str, int] = {}
    by_match: dict[str, int] = {}
    for r in results:
        for d in r.get("明细", []):
            # 业务状态（前后链路）
            stage = str(d.get("综合状态") or "未知")
            by_stage[stage] = by_stage.get(stage, 0) + 1
            # 站点原始校验状态
            verify = str(d.get("校验状态") or "未知")
            by_verify[verify] = by_verify.get(verify, 0) + 1
            # 哪个阶段匹配上的
            match = str(d.get("匹配阶段") or "未匹配")
            by_match[match] = by_match.get(match, 0) + 1
    return {
        "查询文件数": len(results),
        "匹配明细数": total_matched,
        "状态变化数": total_changed,
        "台账查不到数": total_missing,
        "状态分布": by_stage,
        "校验状态分布": by_verify,
        "匹配阶段分布": by_match,
    }
