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
from app.operators.operator_b.flow import (
    digits_only,
    read_excel_file,
    submit_batch_import,
)
from app.operators.operator_b.ledger import (
    apply_query_result,
    collect_query_targets,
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
    query_record,
    summarize_sync,
)
from app.operators.operator_b.session import reach_business_page
from app.operators.operator_b.status import (
    derive_status,
)

# 串行执行上海移动任务，保护其专用浏览器会话和台账。
_task_manager = TaskManager()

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

    那部分核对已经并入查询技能：查询会依次查
    「完成同步 → 待审批 → 导入失败」，既是原来的同步状态复查，
    也顺带把导入结果（待审批 / 导入失败）确认掉。

    所以本接口返回的是「文件已导入」这个事实，明细状态统一是「待审核」，
    真实状态请点「状态查询」。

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

        # 导入时间要在提交之前取：它是服务端记录的上报时间，
        # 也是之后查询时判断「是否在 7 天复用窗口内」的基准。
        imported_at = now_text()

        async with _task_manager.task_lock:
            try:
                page = await _resolve_business_page()

                import_result = None
                if not skip_import:
                    # 只做文件导入。逐条核对已挪到查询技能——
                    # 核对要按端口号一条条查页面，几十条就是几分钟，
                    # 上传结果迟迟出不来。
                    with log_step("提交门户批量导入", rows=len(records)):
                        import_result = await submit_batch_import(
                            page, str(excel_path), str(attachment_path)
                        )
            except LoginTimeout as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            except HTTPException:
                raise
            except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(
                    status_code=502, detail="上海移动报备任务执行失败：" + str(exc)[:400]
                ) from exc
            finally:
                # 无论成功还是异常，阶段提示都要复位——
                # 不复位的话前端会一直显示上一次的「请完成登录」。
                browser_session.mark_idle()

    # 写台账是上传的收尾动作：留下「这次报了哪些端口」的明细，
    # 查询就是拿这份明细去页面上查、再更新状态。
    # 状态统一记「待审核」，页面详情等查询时再补。
    excel_name = _safe_name(excel_file.filename, "待报备数据" + excel_suffix)
    attachment_name = _safe_name(attachment_file.filename, "授权书" + attachment_suffix)
    with log_step("登记上海移动台账", rows=len(records), skipped_import=skip_import):
        register_upload(excel_name, attachment_name, imported_at, records)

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
            f"状态统一为「待审核」。"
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


#: 查询档位的两种顺序。
#: 刚上传、还没在页面查到过的记录最可能在「待审批」，
#: 先查它一次就命中，省掉两次页面查询；
#: 已经查到过的记录则按阶段从高到低查（同步状态复查优先）。
QUERY_ORDER_FRESH = ("待审批", "导入失败", "完成同步")
QUERY_ORDER_KNOWN = ("完成同步", "待审批", "导入失败")


def _query_order_for(target: dict) -> tuple[str, ...]:
    """按台账记录的已知情况决定查询档位顺序。

    「页面上传时间」为空 = 这条记录还没在页面上查到过（刚上传的新记录），
    它此刻最可能在「待审批」档，先查这一档。
    """
    if not str(target.get("页面上传时间") or "").strip():
        return QUERY_ORDER_FRESH
    return QUERY_ORDER_KNOWN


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
    sync_results = []
    for target in targets:
        port = str(target.get("子端口号") or "").strip()
        if not port:
            continue
        # 轨迹记录本次查了哪几档、每档返回几行——用来核对查询次数。
        trace: list[str] = []
        browser_session.set_stage(f"查询端口 {port}")
        result = await query_record(
            page, port, target.get("导入时间", ""),
            statuses=list(_query_order_for(target)),
            trace=trace,
        )
        sync_results.append({"target": target, "result": result})
        if on_progress:
            on_progress(len(sync_results), len(targets), target, result)

    # 回写台账：状态变化才更新，状态历史追加一条。
    rows = []
    for pair in sync_results:
        target = pair["target"]
        result = pair["result"]
        entry = find_file_entry(ledger, target.get("文件名", ""))
        if entry is None:
            continue
        # 明细身份用「子端口号 + 上报时间」——两者都是服务端自己记的，
        # 上传时就写好了，不依赖页面返回，比用「页面上传时间」稳定：
        # 上传阶段压根拿不到页面上传时间。
        key_fields = ("子端口号", "上报时间")
        match_result = dict(result)
        match_result["上报时间"] = target.get("上报时间", "")
        new_status = apply_query_result(
            entry, target.get("子端口号", ""), match_result, key_fields=key_fields
        )
        updated = next(
            (
                i for i in entry.get("明细", [])
                if str(i.get("子端口号") or "") == str(target.get("子端口号") or "")
                and str(i.get("上报时间") or "") == str(target.get("上报时间") or "")
            ),
            next(
                (
                    i for i in entry.get("明细", [])
                    if str(i.get("子端口号") or "") == str(target.get("子端口号") or "")
                ),
                {},
            ),
        )
        rows.append({
            "excel_row": updated.get("Excel行号", ""),
            "文件名": target.get("文件名", ""),
            "序号": target.get("序号", ""),
            "真实发送端口号": target.get("子端口号", ""),
            "原状态": target.get("状态", ""),
            "状态": new_status or target.get("状态", ""),
            "命中": result.get("命中", False),
            "端口类型": updated.get("端口类型", ""),
            "企业名称": updated.get("企业名称", ""),
            "操作类型": updated.get("操作类型", ""),
            "码号使用范围": updated.get("码号使用范围", ""),
            "审批状态": result.get("审批状态", "") or updated.get("审批状态", ""),
            "集团回执": result.get("集团回执", ""),
            "网关回执": result.get("网关回执", ""),
            "同步集团时间": result.get("同步集团时间", ""),
            "同步网关时间": result.get("同步网关时间", ""),
            # 上报时间以服务端记录的导入时间为准，不用查询结果的时间覆盖。
            "上报时间": updated.get("上报时间", ""),
            "页面上传时间": updated.get("页面上传时间", ""),
            "查询备注": updated.get("查询备注", ""),
            "失败原因": updated.get("失败原因", ""),
            "状态历史": updated.get("状态历史", []),
            "详情": None,
            # 查询轨迹：本次查了哪几档、每档返回几行。
            "查询轨迹": result.get("查询轨迹", []),
        })

    save_ledger(ledger)
    browser_session.set_stage("查询完成")
    query_stats = summarize_sync([p["result"] for p in sync_results])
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

    每条记录按真实发送端口号查页面，查询只设两个筛选条件：
      · 接入地市 = 渠道管理部（页面必选，不选不执行查询）
      · 审批状态 = 完成同步 → 搜不到再试 待审批
    其余维度（查询类型 / 操作类型 / 同步集团状态 / 同步网关状态）一律留空。

    命中后：
      · 同步集团时间、同步网关时间两栏分别取值（空值如实保留，与失败区分）
      · 普通短信要「同步网关时间」与「同步集团时间」都有值才算同步成功
      · 5G 消息只需「同步集团时间」
      · 回执两栏只用于说明失败原因，不参与达标判定
    状态有变化就回写台账并留痕。

    这是查询技能的**独立入口**：前置的接管浏览器、两段人工登录、
    跳业务页、关「重要提示」弹窗都在这里做，跟上传技能同一套流程。
    """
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
