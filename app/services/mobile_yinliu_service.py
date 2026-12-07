"""核对原始报备表的上传任务及逐条审核状态。"""

import asyncio
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from playwright.async_api import Error as BrowserError

from app.operators import mobile_yinliu as portal
from app.operators.mobile_yinliu_workbook import AUDIT, FAILURE, PORT, ReportRow, identity_score, read_rows

DIRECT_QUERY_LIMIT = 20
UPLOAD_RECHECK_DELAY = 4
UPLOAD_RECHECKS = 3
UPLOAD_COMPLETE = {"处理完成", "部分成功", "处理失败"}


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


def _audit_results(originals: list[ReportRow], evidence: list[dict[str, str]], submitted: datetime) -> dict[int, str]:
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
                choices.append((score, row[AUDIT]))
        if not choices:
            continue
        best_score = max(score for score, _ in choices)
        labels = {label for score, label in choices if score == best_score}
        results[original.number] = "、".join(sorted(labels))
    return results


async def query_audit_ports(ports: list[str]) -> dict:
    page = await portal.session.require_login()
    evidence = await portal.search_audits(page, set(ports))
    by_port = defaultdict(list)
    for record in evidence:
        by_port[record[PORT]].append(record)

    rows = []
    for port in ports:
        records = by_port[port]
        for record in records or [{}]:
            rows.append({
                "port": port, "signature": record.get("签名", ""), "upload_status": "上传成功",
                "audit_status": record.get(AUDIT) or None,
                "audit_time": record.get("报备时间", ""),
                "note": "" if records else "请确认子端口号是否正确或上传是否成功。",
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


async def query_reports(
    filename: str, originals: list[ReportRow], save_dir: Path,
    *, submitted_at: str | None = None, next_submission_at: str | None = None,
) -> dict:
    page = await portal.session.require_login()
    panel, tasks = await portal.upload_tasks(page, filename)
    # 本机时间在点击提交前记录。同名归档只匹配本次提交之后、下一次提交之前的门户任务。
    lower_bound = _parse_time(submitted_at) if submitted_at else None
    upper_bound = _parse_time(next_submission_at) if next_submission_at else None
    from_history = lower_bound is not None
    result = {"filename": filename, "rows": [], "messages": []}
    matched = _select_upload_task(tasks, not_before=lower_bound, before=upper_bound, closest=from_history)
    if matched is None:
        return {**result, "stage": "not_found"}
    operated_at, task = matched
    for _ in range(UPLOAD_RECHECKS):
        if task.get("状态") != "处理中":
            break
        await asyncio.sleep(UPLOAD_RECHECK_DELAY)
        panel, current = await portal.upload_tasks(page, filename)
        matched = _select_upload_task(
            current, not_before=lower_bound if from_history else operated_at, before=upper_bound, closest=from_history,
        )
        if matched is not None:
            operated_at, task = matched
    summary = _upload_summary(task)
    result["task"] = summary
    state = summary["status"]
    if state not in UPLOAD_COMPLETE:
        return {**result, "stage": "processing" if state == "处理中" else "unknown"}

    messages = result["messages"]
    if summary["total"] not in {None, 0, len(originals)}:
        messages.append("匹配到的上传任务与原始报备表总条数不一致，请核对对应批次的 Excel。")
        return {**result, "stage": "mismatch"}

    failures = {}
    failure_evidence = []
    if state in {"部分成功", "处理失败"}:
        try:
            path = await portal.download_failures(panel, task, save_dir)
            if path is not None:
                failure_evidence = await asyncio.to_thread(read_rows, path, FAILURE)
                failures = _match_failures(originals, failure_evidence)
        except (portal.PortalError, BrowserError, ValueError):
            messages.append("上传失败明细暂时无法读取，可稍后刷新查询。")
        if not failures:
            messages.append("本次任务暂未匹配到原始表中的失败明细。")

    all_failures_matched = (
        state == "部分成功" and bool(failure_evidence)
        and len(failure_evidence) == len(failures) == summary["failed"]
        and summary["success"] in {None, len(originals) - len(failures)}
    )
    if state == "部分成功" and not all_failures_matched:
        messages.append("失败明细与上传中心的数量或原始行未完全对应，其余行的上传结果待确认。")
    successful = [
        row for row in originals
        if state == "处理完成" or (all_failures_matched and row.number not in failures)
    ]
    audits = {}
    method = None
    audit_checked = False
    if successful:
        submitted = _parse_time(summary["time"])
        if submitted is None:
            messages.append("上传任务的操作时间无法识别，暂未核对审核状态。")
        else:
            method = "port" if len(originals) <= DIRECT_QUERY_LIMIT else "export"
            ports = {row.port for row in successful if row.port}
            try:
                if method == "port":
                    evidence = await portal.search_audits(page, ports)
                else:
                    checked_at = datetime.now(portal.CHINA_TIME).replace(microsecond=0)
                    path = await portal.export_audits(page, submitted, checked_at, save_dir)
                    matched = await asyncio.to_thread(read_rows, path, AUDIT, ports=ports) if path else []
                    evidence = [row.values for row in matched]
                    result["audit_range"] = {
                        "start": submitted.strftime("%Y-%m-%d %H:%M:%S"),
                        "end": checked_at.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                audits = _audit_results(successful, evidence, submitted)
                audit_checked = True
            except portal.PortalError as exc:
                messages.append(str(exc))
            except (BrowserError, ValueError):
                messages.append("审核状态暂时无法读取，可稍后刷新查询。")

    successful_numbers = {row.number for row in successful}
    for row in originals:
        upload_status = "待确认"
        if row.number in failures or state == "处理失败":
            upload_status = "上传失败"
        elif row.number in successful_numbers:
            upload_status = "上传成功"
        result["rows"].append({
            "row": row.number, "port": row.port, "signature": row.values.get("签名", ""),
            "upload_status": upload_status, "upload_failure": failures.get(row.number, ""),
            "audit_status": audits.get(row.number),
        })
    return {**result, "stage": "finished", "audit_method": method, "audit_checked": audit_checked}
