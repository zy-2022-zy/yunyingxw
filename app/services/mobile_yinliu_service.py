"""核对原始报备表的上传任务及逐条审核状态。"""

import asyncio
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from playwright.async_api import Error as BrowserError

from app.core.operation_log import log_event, log_step, mark_operation_partial
from app.operators import mobile_yinliu as portal
from app.operators.mobile_yinliu_workbook import AUDIT, FAILURE, PORT, ReportRow, identity_score, read_rows

DIRECT_QUERY_LIMIT = 20
UPLOAD_RECHECK_DELAY = 4
UPLOAD_RECHECKS = 3
UPLOAD_COMPLETE = {"处理完成", "部分成功", "处理失败"}
PORT_NOT_FOUND_NOTE = "请确认子端口号是否正确或上传是否成功。"


def _count(task: dict[str, str], field: str) -> int | None:
    value = task.get(field, "").replace(",", "").replace("，", "")
    return int(value) if value.isdecimal() else None


def _parse_time(value: str) -> datetime | None:
    candidate = value.strip().replace("/", "-")
    try:
        stamp = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    return stamp.astimezone(portal.CHINA_TIME) if stamp.tzinfo else stamp.replace(tzinfo=portal.CHINA_TIME)


def _index_originals(originals: list[ReportRow]) -> dict[str, list[ReportRow]]:
    indexed = defaultdict(list)
    for row in originals:
        indexed[row.port].append(row)
    return indexed


def _match_failures(originals: list[ReportRow], evidence: list[ReportRow]) -> dict[int, str]:
    by_port = _index_originals(originals)
    matches = {}
    for failed in evidence:
        options = []
        for original in by_port.get(failed.port, []):
            score = identity_score(original, failed.values, audit=False)
            if score is not None and original.number not in matches:
                options.append((score, original.number))
        if not options:
            continue
        best_score = max(score for score, _ in options)
        best = [number for score, number in options if score == best_score]
        if len(best) == 1:
            matches[best[0]] = failed.values[FAILURE]
    return matches


def _audit_results(
    originals: list[ReportRow], evidence: list[dict[str, str]], submitted: datetime,
) -> dict[int, dict[str, str]]:
    by_port = defaultdict(list)
    for row in evidence:
        value = row.get("报备时间", "")
        filed = _parse_time(value)
        if filed is not None:
            # 导出有时只包含日期，保留同日记录供签名等字段继续核对。
            if filed.date() < submitted.date() or (len(value.strip()) > 10 and filed < submitted):
                continue
        if row.get(PORT):
            by_port[row[PORT]].append(row)

    results = {}
    for original in originals:
        choices = []
        for row in by_port.get(original.port, []):
            score = identity_score(original, row, audit=True)
            if score is not None and row.get(AUDIT):
                choices.append((score, row))
        if not choices:
            continue
        _, chosen = max(choices, key=lambda item: (item[0], portal.audit_sort_time(item[1])))
        results[original.number] = chosen
    return results


def _audit_fields(record: dict[str, str]) -> dict:
    return {
        "audit_status": record.get(AUDIT) or None,
        "audit_reason": record.get(portal.REJECTION_COLUMN, ""),
        "report_link": record.get("报备链接", ""),
        "example_link": record.get("示例链接", ""),
        "audit_time": record.get("报备时间", ""),
        "message_type": record.get("消息类型", ""),
        "reporter": record.get("报备人", ""),
    }


async def query_audit_ports(ports: list[str]) -> dict:
    page = await portal.session.require_login()
    with log_step("按子端口查找审核状态", ports=len(ports)) as step:
        evidence = await portal.search_audits(page, set(ports), latest_only=True)
        step["found"] = len(evidence)
    await portal.add_rejection_reasons(page, evidence)
    by_port = {record[PORT]: record for record in evidence}
    rows = []
    for port in ports:
        record = by_port.get(port, {})
        rows.append({
            "port": port, "signature": record.get("签名", ""), "upload_status": "上传成功",
            **_audit_fields(record),
            "note": "" if record else PORT_NOT_FOUND_NOTE,
        })
    return {"mode": "port", "stage": "finished", "audit_checked": True, "messages": [], "rows": rows, "port_count": len(ports)}


def _upload_summary(task: dict[str, str]) -> dict:
    return {
        "time": task.get("操作时间", ""), "status": task.get("状态", ""),
        "total": _count(task, "总数据量"), "success": _count(task, "上传成功量"),
        "failed": _count(task, "上传失败量"),
    }


def _select_upload_task(
    tasks: list[dict[str, str]], *, not_before: datetime | None = None,
    before: datetime | None = None, closest: bool = False,
) -> tuple[datetime, dict[str, str]] | None:
    by_time = defaultdict(list)
    for task in tasks:
        stamp = _parse_time(task.get("操作时间", ""))
        if stamp is not None and (not_before is None or stamp >= not_before) and (before is None or stamp < before):
            by_time[stamp].append(task)
    if not by_time:
        if tasks and not_before is None:
            raise portal.PortalError("无法读取上传中心的操作时间。")
        return None

    matched_time = min(by_time) if closest else max(by_time)
    matched_tasks = by_time[matched_time]
    if len(matched_tasks) != 1:
        raise portal.PortalError("匹配到多个操作时间相同的同名任务，请在上传中心核对。")
    return matched_time, matched_tasks[0]


def _older_audit_start(tasks: list[dict[str, str]], current: datetime, row_count: int) -> datetime | None:
    dated = [
        (stamp, _count(task, "总数据量"))
        for task in tasks
        if (stamp := _parse_time(task.get("操作时间", ""))) is not None and stamp < current
    ]
    matching_size = [stamp for stamp, count in dated if count == row_count]
    return max(matching_size or [stamp for stamp, _ in dated], default=None)


async def _export_audit_evidence(
    page, ports: set[str], start: datetime, end: datetime, save_dir: Path,
) -> list[dict[str, str]]:
    with log_step("按批次时间导出并核对审核记录", ports=len(ports)) as step:
        path = await portal.export_audits(page, start, end, save_dir)
        matched = await asyncio.to_thread(read_rows, path, AUDIT, ports=ports) if path else []
        step["matched"] = len(matched)
    return [row.values for row in matched]


async def query_reports(
    filename: str, originals: list[ReportRow], save_dir: Path,
    *, submitted_at: str | None = None, next_submission_at: str | None = None,
) -> dict:
    page = await portal.session.require_login()
    with log_step("查询上传中心任务", original_rows=len(originals)) as step:
        panel, tasks = await portal.upload_tasks(page, filename)
        step["matching_tasks"] = len(tasks)
    # 本机时间在点击提交前记录。同名归档只匹配本次提交之后、下一次提交之前的门户任务。
    lower_bound = _parse_time(submitted_at) if submitted_at else None
    upper_bound = _parse_time(next_submission_at) if next_submission_at else None
    from_history = lower_bound is not None
    result = {"filename": filename, "rows": [], "messages": []}
    matched = _select_upload_task(tasks, not_before=lower_bound, before=upper_bound, closest=from_history)
    if matched is None:
        log_event("匹配上传批次", outcome="warning", reason="upload_task_not_found")
        return {**result, "stage": "not_found"}
    operated_at, task = matched
    for _ in range(UPLOAD_RECHECKS):
        if task.get("状态") != "处理中":
            break
        await asyncio.sleep(UPLOAD_RECHECK_DELAY)
        panel, current = await portal.upload_tasks(page, filename)
        tasks = current or tasks
        matched = _select_upload_task(
            current, not_before=lower_bound if from_history else operated_at, before=upper_bound, closest=from_history,
        )
        if matched is not None:
            operated_at, task = matched
    summary = _upload_summary(task)
    result["task"] = summary
    state = summary["status"]
    if state not in UPLOAD_COMPLETE:
        mark_operation_partial()
        log_event("核对上传批次状态", outcome="warning",
                  reason="upload_processing" if state == "处理中" else "upload_state_unknown")
        return {**result, "stage": "processing" if state == "处理中" else "unknown"}

    messages = result["messages"]
    counts_match = summary["total"] in {None, 0, len(originals)}
    result["task_count_matches"] = counts_match
    if not counts_match:
        log_event("核对文件条数", outcome="warning", reason="upload_row_count_mismatch",
                  original_rows=len(originals), portal_rows=summary["total"])
        messages.append(f"上传中心本批共 {summary['total']} 条，原表共 {len(originals)} 条。审核仍按原表子端口核对。")

    failures = {}
    failure_evidence = []
    no_failure_file = False
    if state in {"部分成功", "处理失败"}:
        try:
            with log_step("下载并匹配上传失败明细") as step:
                path = await portal.download_failures(panel, task, save_dir)
                if path is None:
                    no_failure_file = True
                else:
                    failure_evidence = await asyncio.to_thread(read_rows, path, FAILURE)
                    failures = _match_failures(originals, failure_evidence)
                    step.update(failure_rows=len(failure_evidence), matched_failures=len(failures))
        except (portal.PortalError, BrowserError, ValueError):
            mark_operation_partial()
            messages.append("上传失败明细暂时无法读取。其余记录继续核对审核状态。")

    all_failures_matched = (
        state == "部分成功" and counts_match and bool(failure_evidence)
        and len(failure_evidence) == len(failures) == summary["failed"]
        and summary["success"] in {None, len(originals) - len(failures)}
    )
    all_failed = state == "处理失败" and counts_match and no_failure_file and (from_history or len(tasks) == 1)
    candidates = [] if all_failed else [row for row in originals if row.number not in failures]
    upload_confirmed = (state == "处理完成" and counts_match) or all_failures_matched
    if candidates and state in {"部分成功", "处理失败"} and not all_failures_matched:
        messages.append("失败明细未完全对应原表。未匹配的行继续查审核，上传状态显示为待确认。")

    audits = {}
    method = None
    audit_checked = False
    if candidates:
        method = "port" if len(originals) <= DIRECT_QUERY_LIMIT else "export"
        older = _older_audit_start(tasks, operated_at, len(originals)) if not from_history else None
        ports = {row.port for row in candidates if row.port}
        # 条数不一致时直接覆盖相关历史区间，避免再单独发起一次大批量导出。
        start = older if older is not None and not counts_match else operated_at
        checked_at = datetime.now(portal.CHINA_TIME).replace(microsecond=0)
        try:
            if method == "port":
                with log_step("按原表子端口查询审核状态", ports=len(ports)):
                    evidence = await portal.search_audits(page, ports)
            else:
                evidence = await _export_audit_evidence(page, ports, start, checked_at, save_dir)
                result["audit_range"] = {
                    "start": start.strftime("%Y-%m-%d %H:%M:%S"),
                    "end": checked_at.strftime("%Y-%m-%d %H:%M:%S"),
                }
            audits = _audit_results(candidates, evidence, operated_at)
            audit_checked = True

            missing = [row for row in candidates if row.port and row.number not in audits]
            if missing and older is not None:
                if method == "export" and start == operated_at:
                    missing_ports = {row.port for row in missing}
                    if len(missing_ports) <= DIRECT_QUERY_LIMIT:
                        evidence = await portal.search_audits(page, missing_ports)
                    else:
                        evidence = await _export_audit_evidence(page, missing_ports, older, operated_at, save_dir)
                    result["audit_range"]["start"] = older.strftime("%Y-%m-%d %H:%M:%S")
                audits.update(_audit_results(missing, evidence, older))
        except portal.PortalError as exc:
            mark_operation_partial()
            log_event("读取文件审核结果", outcome="failed", error=exc)
            messages.append(str(exc))
        except (BrowserError, ValueError) as exc:
            mark_operation_partial()
            log_event("读取文件审核结果", outcome="failed", error=exc)
            messages.append("部分审核结果暂时无法读取，可稍后刷新查询。")

    evidence_for_details = {id(record): record for record in audits.values()}
    await portal.add_rejection_reasons(page, list(evidence_for_details.values()))
    for row in originals:
        failed = row.number in failures or all_failed
        upload_status = "上传失败" if failed else "上传成功" if upload_confirmed else "待确认"
        record = audits.get(row.number, {})
        result["rows"].append({
            "row": row.number, "port": row.port, "signature": row.values.get("签名", ""),
            "upload_status": upload_status, "upload_failure": failures.get(row.number, ""),
            **_audit_fields(record),
            "note": PORT_NOT_FOUND_NOTE if not failed and audit_checked and not record else "",
        })
    log_event("汇总文件审核结果", source_rows=len(originals), matched_audits=len(audits),
              upload_failures=sum(row["upload_status"] == "上传失败" for row in result["rows"]))
    return {**result, "stage": "finished", "audit_method": method, "audit_checked": audit_checked}
