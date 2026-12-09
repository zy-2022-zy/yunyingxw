"""上海移动报备业务编排。

与 operator_a 的服务层完全独立：这里不复用 operator_a 的任何业务符号，
只共用 app/core 的锁与 app/operators/registry 的注册表。

登录方式
--------
上海移动走两段短信验证码登录，由人工在浏览器中完成。
本服务因此不接收账号密码，也不主动关闭浏览器（关闭会丢失登录态，
而业务入口的 JKToken 是一次性的，关掉必须重新登录）。
"""

from __future__ import annotations

import tempfile
from io import BytesIO
from pathlib import Path

from fastapi import File, Form, HTTPException, UploadFile
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from playwright.async_api import Error as PlaywrightError

from app.core.operation_log import log_event, log_step, trace_async_step
from app.core.task_manager import TaskManager
from app.operators.operator_b.browser import browser_session
from app.operators.operator_b.bulk_query import (
    HEADER_GATEWAY_TIME,
    HEADER_GROUP_TIME,
    HEADER_REJECT_REASON,
    HEADER_UPLOAD_TIME,
    export_bucket,
    index_by_port,
    out_of_window_rows,
    pick_current_row,
)
from app.operators.operator_b.flow import (
    digits_only,
    read_excel_file,
    submit_batch_import,
)
from app.operators.operator_b.ledger import (
    DuplicateFileError,
    apply_query_result,
    collect_query_targets,
    delete_file_entry,
    ensure_upload_name_free,
    find_file_entry,
    ledger_overview,
    ledger_view,
    load_ledger,
    now_text,
    register_upload,
    save_ledger,
)
from app.operators.operator_b.login import LoginTimeout
from app.operators.operator_b.query import (
    extract_failure_reason,
    extract_sync_times,
    extract_sync_values,
    query_all_for_port,
    summarize_sync,
)
from app.operators.operator_b.session import reach_business_page
from app.operators.operator_b.status import (
    STATUS_EMPTY,
    derive_status,
)

# 串行执行上海移动任务，保护其专用浏览器会话和台账。
_task_manager = TaskManager()

#: 有任务在跑时，新请求直接拒绝而不是排队。
#: 实测用户因为「登录后界面没反应」连点 5 次查询，五条请求全部静默排队
#: 在同一把 ``asyncio.Lock`` 上，最长等了 20 分钟才轮到自己，
#: 期间界面一直挂着登录提示。排队对用户毫无价值——
#: 他真正需要的是「现在有任务在跑，别重复点」这句明确的话。
BUSY_MESSAGE = "上海移动已有任务在运行，请等当前任务结束后再试。"


def _reject_if_busy() -> None:
    """有任务在跑就直接报 409，不排队。

    在 ``async with task_lock`` **之前** 调用。检查与抢锁之间没有 await，
    事件循环不会切走，因此不存在「检查通过了但锁已被别人拿走」的竞态。
    """
    if _task_manager.task_lock.locked():
        raise HTTPException(status_code=409, detail=BUSY_MESSAGE)

ALLOWED_EXCEL = {".xlsx", ".xls"}
ALLOWED_ATTACHMENT = {".zip", ".rar", ".pdf", ".jpg", ".jpeg", ".png", ".doc", ".docx"}
MAX_FILE_SIZE = 50 * 1024 * 1024


def _safe_name(raw: str | None, fallback: str) -> str:
    """保留原始文件名，仅剥离路径分隔符。"""
    name = Path(raw or "").name.strip()
    return name or fallback


async def _save_upload(upload: UploadFile, destination: Path) -> int:
    """分块保存上传文件并限制大小。"""
    total = 0
    try:
        with destination.open("wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_SIZE:
                    raise HTTPException(status_code=413, detail="单个上传文件不能超过 50 MB。")
                out.write(chunk)
    finally:
        await upload.close()
    if total == 0:
        raise HTTPException(status_code=400, detail="不允许上传空文件。")
    return total


@trace_async_step("登录并定位上海移动业务页面")
async def _resolve_business_page():
    """拿到业务页面：优先复用已打开的，没有则走两段登录再点入口。

    前置步骤与查询技能完全一致，抽在 session.reach_business_page 里共用。

    拿到页面后立刻处理「重要提示」弹窗——它在业务页 data 里 showDialog
    初始就是 true，页面一加载就盖在「批量导入」按钮上，不关掉后面点不动。
    """
    return await reach_business_page()


def _rows_from_ledger_entry(entry: dict) -> list[dict]:
    """把台账里的一个文件条目转成前端表格的行。

    上传接口与查询接口都走这里，保证两个接口的行结构一致。
    """
    rows = []
    for item in entry.get("明细", []):
        rows.append({
            "excel_row": item.get("Excel行号", ""),
            "序号": item.get("序号", ""),
            "真实发送端口号": item.get("子端口号", ""),
            "状态": item.get("状态", ""),
            "端口类型": item.get("端口类型", ""),
            "企业名称": item.get("企业名称", ""),
            "操作类型": item.get("操作类型", ""),
            "码号使用范围": item.get("码号使用范围", ""),
            "审批状态": item.get("审批状态", ""),
            "集团回执": item.get("集团回执", ""),
            "网关回执": item.get("网关回执", ""),
            "同步集团时间": item.get("同步集团时间", ""),
            "同步网关时间": item.get("同步网关时间", ""),
            "上报时间": item.get("上报时间", ""),
            "页面上传时间": item.get("页面上传时间", ""),
            "查询备注": item.get("查询备注", ""),
            "失败原因": item.get("失败原因", ""),
            "详情": None,
        })
    return rows


async def sh_mobile_batch_import_and_verify(
    excel_file: UploadFile = File(..., description="真实发送端口报送 Excel（.xlsx/.xls）。"),
    attachment_file: UploadFile = File(..., description="授权书 ZIP 压缩包。"),
    skip_import: bool = Form(default=False, description="只登记台账，不重新导入文件。"),
):
    """接口用途：上传待报备 Excel 与授权书 ZIP，完成上海移动批量导入。

    **只做到「文件导入成功」为止，不再逐条核对页面状态。**

    为什么这样拆
    ------------
    逐条核对要按每个端口号去页面查「待审批」和「导入失败」两档，
    几十条记录就要跑几分钟，上传结果迟迟出不来。

    核对已并入「状态查询」。上传只登记明细，审批和同步状态等查询后回填。

    登录由人工在浏览器中完成；本接口等待人工登录完成后再继续。
    """
    excel_suffix = Path(excel_file.filename or "").suffix.lower()
    attachment_suffix = Path(attachment_file.filename or "").suffix.lower()
    if excel_suffix not in ALLOWED_EXCEL:
        raise HTTPException(status_code=400, detail="数据文件仅支持 .xlsx 或 .xls 格式。")
    if attachment_suffix not in ALLOWED_ATTACHMENT:
        raise HTTPException(
            status_code=400,
            detail="授权书文件格式暂不支持，请使用 ZIP 压缩包或常见图片格式。",
        )

    task_root = Path(tempfile.gettempdir()) / "sh_mobile_tasks"
    task_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=task_root) as folder:
        task_dir = Path(folder)
        excel_path = task_dir / "data" / _safe_name(excel_file.filename, "待报备数据" + excel_suffix)
        attachment_path = task_dir / "attachment" / _safe_name(attachment_file.filename, "授权书" + attachment_suffix)
        excel_path.parent.mkdir()
        attachment_path.parent.mkdir()

        with log_step("暂存报备 Excel 与授权书") as step:
            step["excel_bytes"] = await _save_upload(excel_file, excel_path)
            step["attachment_bytes"] = await _save_upload(attachment_file, attachment_path)

        try:
            with log_step("读取上海移动报备 Excel") as step:
                records = read_excel_file(str(excel_path))
                step["rows"] = len(records)
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"读取 Excel 失败：{str(exc)[:300]}"
            ) from exc
        if not records:
            raise HTTPException(
                status_code=400,
                detail="Excel 中没有可导入的数据行（数据应从第 7 行开始，序号列为数字）。",
            )

        excel_name = excel_path.name
        attachment_name = attachment_path.name
        # 忙就立刻报 409，别让请求在这把锁上默默排队。
        _reject_if_busy()
        async with _task_manager.task_lock:
            try:
                # 在同一把锁内验重和登记，避免同名请求同时导入。
                ensure_upload_name_free(excel_name, records)
                page = await _resolve_business_page()
                imported_at = now_text()
                import_result = None
                if not skip_import:
                    # 只做文件导入，逐条核对由状态查询完成。
                    with log_step("提交门户批量导入", rows=len(records)):
                        import_result = await submit_batch_import(
                            page, str(excel_path), str(attachment_path)
                        )
                with log_step("登记上海移动台账", rows=len(records), skipped_import=skip_import):
                    register_upload(excel_name, attachment_name, imported_at, records)
            except DuplicateFileError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except LoginTimeout as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            except HTTPException:
                raise
            except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(
                    status_code=502, detail="上海移动报备任务执行失败：" + str(exc)[:400]
                ) from exc
            finally:
                browser_session.mark_idle()

    # 明细行统一从台账取，保证上传与查询两个接口返回同一形状，
    # 前端一套渲染即可。
    ledger = load_ledger()
    entry = find_file_entry(ledger, excel_name)
    rows = _rows_from_ledger_entry(entry) if entry else []
    # summary 用台账口径（待审核 / 上传失败 / 空值 / 同步中 / 同步成功），
    # 与查询接口保持一致。
    summary = ledger_overview(ledger)
    summary["本文件"] = len(rows)

    return {
        "operator": "sh_mobile",
        "operator_name": "上海移动",
        "files": {
            "excel": {"filename": excel_file.filename},
            "attachment": {"filename": attachment_file.filename},
        },
        "import": import_result,
        "rows": rows,
        "summary": summary,
        "ledger": {
            "文件名": excel_name,
            "导入时间": imported_at,
            "明细数": len(rows),
        },
        "message": (
            ("本次仅登记台账，" if skip_import else "已完成文件导入，")
            + f"共 {len(records)} 条已写入台账，"
            f"请点「状态查询」获取每条记录的最新审批与同步状态。"
        ),
    }


def _empty_query_result(ledger: dict) -> dict:
    """没有查询对象时的返回结构。"""
    overview = ledger_overview(ledger)
    return {
        "operator": "sh_mobile",
        "operator_name": "上海移动",
        "rows": [],
        "summary": {
            "total": 0,
            "hit": 0,
            "miss": 0,
            "group_synced": 0,
            "gateway_synced": 0,
            "changed": 0,
            "ledger_total": overview["total"],
            "ledger_file_count": overview["file_count"],
            "status_counts": overview["status_counts"],
            "query_target_count": overview["query_target_count"],
        },
        "ledger": ledger_view(ledger),
        "message": "没有需要查询的记录（待审核、空值、同步中的记录才会纳入查询）。",
    }


def _pick_query_targets(ledger: dict, filename: str = "") -> list[dict]:
    """挑出查询对象：台账里未达终态的明细，可按文件名收窄。"""
    targets = collect_query_targets(ledger)
    if filename:
        targets = [t for t in targets if t.get("文件名") == filename]
    return targets


def _target_key(target: dict) -> tuple[str, str, str]:
    """台账里一条明细的身份：文件名 + 子端口号 + 上报时间。"""
    return (
        str(target.get("文件名") or ""),
        str(target.get("子端口号") or ""),
        str(target.get("上报时间") or ""),
    )


def _find_ledger_item(entry: dict, target: dict) -> dict | None:
    """在文件条目里找到对应的明细；身份用「子端口号 + 上报时间」。"""
    port = str(target.get("子端口号") or "")
    reported = str(target.get("上报时间") or "")
    for item in entry.get("明细", []):
        if (str(item.get("子端口号") or "") == port
                and str(item.get("上报时间") or "") == reported):
            return item
    return None


def _ports_for_batch(records: list[dict]) -> tuple[list[str], dict[str, list[str]]]:
    """整理本次要查的记录涉及的主端口与子端口，供分批导出用。

    整档一次导出在数据量大时导不出来（实测全量 5685 条，站点既不生成
    文件也不报错），加主端口筛成 2909 条就 18 秒下来了。
    所以有主端口线索时按主端口分批。

    只要有一条记录缺主端口就不分批——那说明这批数据不全，
    按主端口筛会漏掉它，宁可退整档导出。
    """
    main_ports: list[str] = []
    ports_by_main: dict[str, list[str]] = {}
    for record in records:
        main_port = str(record.get("主端口") or "").strip()
        if not main_port:
            return [], {}
        sub_port = str(record.get("子端口号") or "").strip()
        if main_port not in ports_by_main:
            main_ports.append(main_port)
            ports_by_main[main_port] = []
        if sub_port and sub_port not in ports_by_main[main_port]:
            ports_by_main[main_port].append(sub_port)
    return main_ports, ports_by_main


def _result_from_export_row(status: str, row: dict) -> dict:
    """把导出表的一行包装成与 query_record 相同形状的结果。

    导出表里没有「审批状态」「回执」两列——审批状态就是导出时选的档位，
    回执留空；同步时间照搬。

    失败原因复用 extract_failure_reason：实测「驳回原因」列恒为空，
    真正的原因文字写在「备注」列（如「局数据端口应为数字」），
    两列都取、备注优先。
    """
    return {
        "命中": True,
        "行": {
            "主端口": row.get("主端口", ""),
            "接入地市": row.get("接入地市", ""),
            "企业名称": row.get("企业名称", ""),
            "信息报送单位": row.get("信息报送单位", ""),
            "企业签名": row.get("企业签名", ""),
            "操作类型": row.get("操作类型", ""),
        },
        "上传时间": row.get(HEADER_UPLOAD_TIME, ""),
        "审批状态": status,
        "集团回执": "",
        "网关回执": "",
        "同步集团时间": row.get(HEADER_GROUP_TIME, ""),
        "同步网关时间": row.get(HEADER_GATEWAY_TIME, ""),
        "备注": row.get("备注", ""),
        "驳回原因": row.get(HEADER_REJECT_REASON, ""),
        "失败原因": extract_failure_reason(row),
    }


def _row_from_target(
    target: dict,
    entry: dict,
    status: str,
    result: dict | None,
    item: dict | None = None,
    trace: list[str] | None = None,
) -> dict:
    """组装返回给前端的一行（结构沿用逐条查询时期，前端不用改）。"""
    item = item if item is not None else (_find_ledger_item(entry, target) or {})
    result = result or {}
    return {
        "excel_row": item.get("Excel行号", ""),
        "文件名": target.get("文件名", ""),
        "序号": target.get("序号", ""),
        "真实发送端口号": target.get("子端口号", ""),
        "原状态": target.get("状态", ""),
        "状态": status,
        "命中": bool(result.get("命中")),
        "端口类型": item.get("端口类型", ""),
        "企业名称": item.get("企业名称", ""),
        "操作类型": item.get("操作类型", ""),
        "码号使用范围": item.get("码号使用范围", ""),
        "审批状态": result.get("审批状态", "") or item.get("审批状态", ""),
        "集团回执": item.get("集团回执", ""),
        "网关回执": item.get("网关回执", ""),
        "同步集团时间": item.get("同步集团时间", ""),
        "同步网关时间": item.get("同步网关时间", ""),
        # 上报时间以服务端记录的导入时间为准，不用页面时间覆盖。
        "上报时间": item.get("上报时间", target.get("上报时间", "")),
        "页面上传时间": item.get("页面上传时间", ""),
        "查询备注": item.get("查询备注", ""),
        "失败原因": item.get("失败原因", ""),
        "状态历史": item.get("状态历史", []),
        "详情": None,
        # 查询轨迹：本次导出了哪几档、每档多少行。
        "查询轨迹": list(trace or []),
    }


@trace_async_step("查询门户状态并更新上海移动台账")
async def run_query_and_update_ledger(
    filename: str = "",
    on_progress=None,
    page=None,
) -> dict:
    """查询技能的核心：查页面 → 回写台账 → 返回结果。

    这段逻辑与「怎么进到业务页」无关，因此放在这里，
    由 HTTP 接口与独立 CLI 共同调用，避免两处各写一份。

    on_progress 是一个回调，每查完一条调用一次（progress, total, target, result），
    CLI 用它打印进度。

    page 传入已就绪的业务页就复用它；不传则内部自己走到业务页。
    前置步骤（接管浏览器 → 两段登录 → 跳业务页 → 关弹窗）由调用方负责，
    因为它们跟具体入口方式有关。
    """
    ledger = load_ledger()
    targets = _pick_query_targets(ledger, filename)
    log_event("读取台账待查询记录", targets=len(targets))
    if not targets:
        return _empty_query_result(ledger)

    if page is None:
        page = await _resolve_business_page()

    # 按现状分流：
    #   · 状态为空 /「空值」→ 走阶梯：待审批 → 导入失败 → 完成同步
    #   · 状态待审核 / 同步中 → 只在「完成同步」档里找，未命中保持原状态
    #   · 上传失败 / 同步成功 → 终态，_pick_query_targets 已经排除
    blanks = [t for t in targets if str(t.get("状态") or "") in ("", STATUS_EMPTY)]
    actives = [t for t in targets if t not in blanks]

    download_dir = Path(tempfile.mkdtemp(prefix="sh_export_"))
    matched: dict[tuple, tuple[str, dict]] = {}
    out_window: dict[tuple, list] = {}
    trace: list[str] = []

    async def _bucket(status: str, records: list[dict]) -> list[dict]:
        """导出一档并匹配，返回仍未命中的记录。"""
        if not records:
            return []
        browser_session.set_stage(f"导出「{status}」档结果")
        main_ports, ports_by_main = _ports_for_batch(records)
        rows = await export_bucket(
            page, status, download_dir, trace=trace,
            main_ports=main_ports, ports_by_main=ports_by_main,
            # 降到子端口逐个导时要几十次往返，把进度报出去，
            # 否则页面上只看到「导出导入失败档结果」一动不动，像是卡死了。
            on_stage=browser_session.set_stage,
        )
        trace.append(f"{status}:{len(rows)}行")
        index = index_by_port(rows)
        rest: list[dict] = []
        for target in records:
            port = str(target.get("子端口号") or "").strip()
            imported_at = str(
                target.get("导入时间") or target.get("上报时间") or ""
            )
            candidates = index.get(port) or []
            row = pick_current_row(candidates, imported_at) if candidates else None
            if row is None:
                if candidates:
                    out_window[_target_key(target)] = out_of_window_rows(
                        candidates, imported_at
                    )
                rest.append(target)
                continue
            matched[_target_key(target)] = (status, row)
        return rest

    pending = list(blanks)
    if pending:
        pending = await _bucket("待审批", pending)
        if pending:
            pending = await _bucket("导入失败", pending)
    # 「完成同步」既是空值阶梯的最后一档，也是待审核/同步中记录唯一要查的档。
    await _bucket("完成同步", pending + actives)

    # 回写台账：状态变化才更新，状态历史追加一条。
    rows = []
    stats_results: list[dict] = []
    for index, target in enumerate(targets, start=1):
        entry = find_file_entry(ledger, target.get("文件名", ""))
        if entry is None:
            continue
        key = _target_key(target)
        hit = matched.get(key)
        key_fields = ("子端口号", "上报时间")

        if hit is not None:
            status, row = hit
            result = _result_from_export_row(status, row)
        elif target in actives:
            # 待审核 / 同步中：完成同步档没匹配到，说明还没走到同步阶段，
            # 保持原状态，只更新最近查询时间与备注。
            result = {
                "命中": False, "行": None,
                "集团回执": "", "网关回执": "",
                "同步集团时间": "", "同步网关时间": "",
                "审批状态": "", "上传时间": "", "超窗历史": [],
            }
            item = _find_ledger_item(entry, target)
            if item is not None:
                item["最近查询时间"] = now_text()
                item["查询备注"] = "「完成同步」档未命中，保持原状态"
            stats_results.append(result)
            rows.append(_row_from_target(
                target, entry, target.get("状态", ""), result, item, trace
            ))
            if on_progress:
                on_progress(index, len(targets), target, result)
            continue
        else:
            # 空值记录三级阶梯都没命中 → 记空值（沿用原有口径）。
            result = {
                "命中": False, "行": None,
                "集团回执": "", "网关回执": "",
                "同步集团时间": "", "同步网关时间": "",
                "审批状态": "", "上传时间": "",
                "超窗历史": out_window.get(key) or [],
            }

        match_result = dict(result)
        match_result["上报时间"] = target.get("上报时间", "")
        new_status = apply_query_result(
            entry, target.get("子端口号", ""), match_result, key_fields=key_fields
        )
        updated = _find_ledger_item(entry, target)
        stats_results.append(result)
        rows.append(_row_from_target(
            target, entry, new_status or target.get("状态", ""),
            result, updated, trace
        ))
        if on_progress:
            on_progress(index, len(targets), target, result)

    save_ledger(ledger)
    browser_session.set_stage("查询完成")
    query_stats = summarize_sync(stats_results)
    overview = ledger_overview(ledger)
    changed = sum(1 for r in rows if r["状态"] != r["原状态"])
    log_event("汇总台账查询结果", rows=len(rows), changed=changed, hits=query_stats["hit"])

    # summary 里 total 用本次查询的条数，台账全局统计另放在 ledger_total，
    # 避免两个含义不同的 total 互相覆盖。
    summary = {
        **query_stats,
        "changed": changed,
        "ledger_total": overview["total"],
        "ledger_file_count": overview["file_count"],
        "status_counts": overview["status_counts"],
        "query_target_count": overview["query_target_count"],
    }

    return {
        "operator": "sh_mobile",
        "operator_name": "上海移动",
        "rows": rows,
        "summary": summary,
        "ledger": ledger_view(ledger),
        "message": (
            f"本次查询 {query_stats['total']} 条，命中 {query_stats['hit']} 条，"
            f"状态变更 {changed} 条；已同步到集团 {query_stats['group_synced']} 条，"
            f"已同步到网关 {query_stats['gateway_synced']} 条。"
        ),
    }


async def sh_mobile_sync_status(
    filename: str = "",
):
    """接口用途：查询技能——复查台账里尚未达终态的记录，同步最新状态。

    查询对象 = 台账中状态为「待审核」「空值」「同步中」的明细。
    「上传失败」未进入同步阶段、「同步成功」已达标，都不再纳入。

    查页面的方式改成「按审批状态整档导出、本地按端口匹配」：

      · 状态为空 /「空值」→ 待审批 → 导入失败 → 完成同步，逐级下探，
        三级都未命中记「空值」
      · 状态待审核 / 同步中 → 只在「完成同步」档里找，没命中保持原状态

    每档都是「选接入地市=渠道管理部 + 审批状态 → 查询 → 导出 → 解析」，
    同一档一次导出，不再逐条查页面。

    命中后：
      · 同步集团时间、同步网关时间两栏分别取值（空值如实保留，与失败区分）
      · 普通短信要「同步网关时间」与「同步集团时间」都有值才算同步成功
      · 5G 消息只需「同步集团时间」
      · 回执两栏只用于说明失败原因，不参与达标判定
    状态有变化就回写台账并留痕。

    这是查询技能的**独立入口**：前置的接管浏览器、两段人工登录、
    跳业务页、关「重要提示」弹窗都在这里做，跟上传技能同一套流程。
    """
    _reject_if_busy()
    async with _task_manager.task_lock:
        try:
            return await run_query_and_update_ledger(filename)
        except LoginTimeout as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="上海移动状态查询失败：" + str(exc)[:400]
            ) from exc
        finally:
            # 与上传入口对称：任务结束（含异常）后复位阶段提示。
            browser_session.mark_idle()


@trace_async_step("按端口查询上海移动门户")
async def run_ad_hoc_query(
    main_port: str = "",
    sub_port: str = "",
) -> dict:
    """临时查询：按端口查页面当前状态，**不写台账**。

    与台账查询的区别：
      · 不依赖台账里的记录，用户填什么端口就查什么端口
      · 主端口号与子端口号二选一，业务页上只填对应的那个框
      · 审批状态与台账查询同口径（完成同步 / 待审批 / 导入失败），
        但三档全部查完再合并，不查到就停
      · 不判断 7 天复用窗口，命中多少返回多少
      · 结果只用于页面展示，不落台账
    """
    if not digits_only(main_port) and not digits_only(sub_port):
        raise ValueError("请至少填写主端口号或子端口号。")
    # 二选一：两个都填是调用方问题，别去开浏览器了。
    if digits_only(main_port) and digits_only(sub_port):
        raise ValueError("主端口号与子端口号只能填一个，请切换查询方式。")

    page = await _resolve_business_page()
    trace: list[str] = []
    raw_rows = await query_all_for_port(
        page, main_port=main_port, sub_port=sub_port, trace=trace
    )

    rows = []
    for row in raw_rows:
        port_type = str(row.get("端口类型") or "").strip()
        approval = str(row.get("审批状态") or "").strip()
        group, gateway = extract_sync_values(row)
        group_time, gateway_time = extract_sync_times(row)
        rows.append({
            "主端口": str(row.get("主端口") or "").strip(),
            "子端口号": str(row.get("子主端口") or row.get("子端口号") or "").strip(),
            "端口类型": port_type,
            "企业名称": str(row.get("企业名称") or "").strip(),
            "操作类型": str(row.get("操作类型") or "").strip(),
            "审批状态": approval,
            # 用与台账同一套口径推导状态，页面上的「审批状态」和
            # 台账里的「状态」不是一回事，这里两个都给。
            "状态": derive_status(
                port_type=port_type,
                approval_state=approval,
                group_receipt=group,
                gateway_receipt=gateway,
                group_time=group_time,
                gateway_time=gateway_time,
            ),
            "同步集团时间": group_time,
            "同步网关时间": gateway_time,
            "集团回执": group,
            "网关回执": gateway,
            "上传时间": str(row.get("上传时间") or "").strip(),
            "失败原因": extract_failure_reason(row),
        })

    rows.sort(key=lambda r: (r["子端口号"], r["上传时间"]), reverse=False)
    log_event("汇总上海移动临时查询", rows=len(rows))
    browser_session.set_stage("临时查询完成")

    target = "主端口 " + digits_only(main_port) if not digits_only(sub_port) \
        else "子端口 " + digits_only(sub_port)
    if rows:
        message = (f"{target}：页面共查到 {len(rows)} 条记录"
                   f"（完成同步 / 待审批 / 导入失败三档合并）。")
    else:
        message = f"{target}：页面没有查到任何记录，请确认端口号或稍后重试。"
    return {
        "operator": "sh_mobile",
        "operator_name": "上海移动",
        "rows": rows,
        "summary": {
            "total": len(rows),
            "status_counts": _count_by(rows, "状态"),
            "approval_counts": _count_by(rows, "审批状态"),
        },
        "query_trace": trace,
        "message": message,
    }


def _count_by(rows: list[dict], field: str) -> dict[str, int]:
    """按某个字段统计条数（临时查询的汇总用）。"""
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get(field) or "")
        counts[key] = counts.get(key, 0) + 1
    return counts


async def sh_mobile_ad_hoc_query(
    main_port: str = "",
    sub_port: str = "",
):
    """接口用途：临时查询——按主端口/子端口查页面当前状态，不写台账。

    与「状态查询」共用同一套浏览器前置（接管 → 两段登录 → 业务页 → 关弹窗），
    区别只在查完之后：这里只返回结果，不回写台账。
    """
    _reject_if_busy()
    async with _task_manager.task_lock:
        try:
            return await run_ad_hoc_query(main_port, sub_port)
        except LoginTimeout as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except HTTPException:
            raise
        except ValueError as exc:
            # 端口号没填 / 匹配不到选项一类的入参问题，不该报成服务端故障。
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (PlaywrightError, FileNotFoundError, RuntimeError) as exc:
            raise HTTPException(
                status_code=502, detail="上海移动临时查询失败：" + str(exc)[:400]
            ) from exc
        finally:
            browser_session.mark_idle()


#: 导出 xlsx 时的单元格上限（Excel 单表 1048576 行，这里留足余量）。
MAX_EXPORT_ROWS = 100000


def _cell_text(value: object) -> str:
    """把单元格值统一成文本。

    端口号动辄 15 位，若按数字写会被 Excel 转成科学计数法、末位还会丢精度，
    所以整表统一按文本落格（配合 number_format="@"）。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "；".join(_cell_text(v) for v in value)
    if isinstance(value, dict):
        return "；".join(f"{k}: {_cell_text(v)}" for k, v in value.items())
    return str(value)


def export_rows_to_xlsx(
    headers: list[str],
    rows: list[dict],
    sheet_title: str = "报备明细",
) -> bytes:
    """把「表头 + 行」渲染成 xlsx 字节流。

    前端不再自己拼 CSV，改由后端用 openpyxl 生成：
      · 中文表头、长端口号按文本保存，不会被 Excel 改成科学计数法
      · 首行加粗、冻结、开筛选，列宽按内容估个合适的值
    """
    if not headers:
        raise ValueError("导出内容缺少表头。")
    if not rows:
        raise ValueError("没有可导出的数据。")
    if len(rows) > MAX_EXPORT_ROWS:
        raise ValueError(f"单次最多导出 {MAX_EXPORT_ROWS} 行。")

    workbook = Workbook()
    sheet = workbook.active
    # Excel 的工作表名上限 31 个字符，超了 openpyxl 会报错。
    sheet.title = (sheet_title or "报备明细")[:31]

    sheet.append(list(headers))
    head_fill = PatternFill("solid", fgColor="F1F5FA")
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = head_fill
        cell.alignment = Alignment(vertical="center")

    for row in rows:
        sheet.append([_cell_text(row.get(h, "")) for h in headers])

    # 整表按文本格式，端口号不会被当数字处理。
    for column in sheet.iter_cols(min_row=2):
        for cell in column:
            cell.number_format = "@"

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for index, name in enumerate(headers, start=1):
        sample = [len(str(name))]
        sample.extend(len(_cell_text(r.get(name, ""))) for r in rows[:200])
        sheet.column_dimensions[get_column_letter(index)].width = min(
            max(sample) * 1.6 + 2, 46
        )

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def sh_mobile_get_ledger():
    """接口用途：读取上海移动报备台账（不触发页面查询）。"""
    ledger = load_ledger()
    overview = ledger_overview(ledger)
    return {
        "operator": "sh_mobile",
        "operator_name": "上海移动",
        "files": ledger_view(ledger),
        "summary": overview,
        "message": f"共 {overview['file_count']} 个文件、{overview['total']} 条明细，"
                   f"待复查 {overview['query_target_count']} 条。",
    }


async def sh_mobile_delete_ledger_file(filename: str) -> dict:
    """接口用途：从台账里删除一个文件（传错文件时的唯一出口）。

    同名上传已被拦住，如果连删除都不给，一份错文件就永远卡在台账里，
    既不能再传同名文件，也统计不掉。
    """
    name = (filename or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请指定要删除的文件名。")
    lock = _task_manager.task_lock
    if lock.locked():
        raise HTTPException(status_code=409, detail="上海移动有任务正在执行，请等待任务结束后再删除台账。")
    async with lock:
        if not delete_file_entry(name):
            raise HTTPException(status_code=404, detail=f"台账里没有文件「{name}」。")
        ledger = load_ledger()
    overview = ledger_overview(ledger)
    return {
        "operator": "sh_mobile",
        "deleted": name,
        "files": ledger_view(ledger),
        "summary": overview,
        "message": f"已删除「{name}」，台账现有 {overview['file_count']} 个文件、"
                   f"{overview['total']} 条明细。",
    }
