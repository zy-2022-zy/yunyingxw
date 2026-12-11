"""广东移动 查询业务流程。

此处保留现有查询算法和结果结构；API 层仅负责注册 HTTP 路由。
"""

from contextlib import suppress

from playwright.async_api import Error as PlaywrightError

from app.operators.operator_a.automation import *  # noqa: F401,F403
from app.core.vpn import ensure_customer_site_reachable
from app.core.operation_log import log_event, log_step, mark_operation_partial, trace_async_step
from app.operators.operator_a.automation import (
    _excel_value_to_text,
    _parse_batch_result_excel,
    _to_nonnegative_int,
    _verify_port_status,
)


@trace_async_step("查询产品订购申请")
async def query_product_order_applications_by_date(
    start_date: str = Query(..., description="申请开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="申请结束日期，格式 YYYY-MM-DD。"),
    target_ports: list[str] | None = None,
):
    """按申请时间查询产品订购申请；整合流程传入 target_ports 时只逐端口补查。"""
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    requested_ports = list(dict.fromkeys(
        str(port or "").strip() for port in (target_ports or []) if str(port or "").strip()
    )) if target_ports is not None else None

    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        frame = await find_product_application_frame(page_obj, timeout_ms=2_000)
        if frame is None:
            try:
                opened, message = await open_product_order_application(page_obj, settings.browser_timeout_ms)
            except PlaywrightError as exc:
                raise HTTPException(status_code=504, detail="进入产品订购申请页面失败：" + str(exc)[:300]) from exc
            if not opened:
                raise HTTPException(status_code=404, detail=message)
            frame = await find_product_application_frame(page_obj, timeout_ms=settings.browser_timeout_ms)
        if frame is None:
            raise HTTPException(status_code=404, detail="进入“我的产品-产品订购申请”后，未找到目标申请列表。")

        pages, rows, columns = [], [], []
        application_results = []
        draft_results = []
        if requested_ports is None:
            # 独立调用接口时保持原有行为：按日期读取全部分页。
            query_form = await fill_application_date_filter(frame, start_value, end_value)
            buttons = query_form.locator("button.ant-btn-primary:visible").filter(has_text=re.compile(r"查\s*询"))
            if await buttons.count() != 1:
                raise HTTPException(status_code=422, detail="申请列表查询按钮无法唯一定位。")
            await wait_between_actions()
            await buttons.click(timeout=settings.browser_timeout_ms)
            await wait_for_application_list_settled(frame, page_obj)
            pages, rows, columns = await read_all_product_application_pages(frame, page_obj)
        else:
            # 整合流程只检查第二步未匹配成功的端口，逐个查询，不再扫描整张申请列表。
            for access_port in requested_ports:
                query_form = await fill_application_date_filter(frame, start_value, end_value)
                port_input = await find_application_port_input(query_form)
                if port_input is None:
                    raise HTTPException(status_code=422, detail="申请列表筛选表单中未能唯一定位“端口号”输入框。")
                query_buttons = query_form.locator("button.ant-btn-primary:visible").filter(
                    has_text=re.compile(r"查\s*询")
                )
                if await query_buttons.count() != 1:
                    raise HTTPException(status_code=422, detail="按端口号查询时无法唯一定位申请列表的“查询”按钮。")
                await port_input.fill(access_port, timeout=settings.browser_timeout_ms)
                await wait_between_actions()
                await query_buttons.click(timeout=settings.browser_timeout_ms)
                await wait_for_application_list_settled(frame, page_obj, access_port)
                port_pages, port_rows, port_columns = await read_all_product_application_pages(frame, page_obj)
                if not columns:
                    columns = port_columns
                elif port_columns != columns:
                    raise HTTPException(status_code=502, detail="逐端口查询时申请列表表头发生变化，已停止读取。")
                matching_port_rows = [
                    row for page_info in port_pages for row in (page_info.get("rows") or [])
                    if str(row.get("接入端口号") or "").strip() == access_port
                ]
                for page_info in port_pages:
                    page_number = len(pages) + 1
                    normalized_rows = [
                        row for row in (page_info.get("rows") or [])
                        if str(row.get("接入端口号") or "").strip() == access_port
                    ]
                    pages.append({
                        "page": page_number,
                        "row_count": len(normalized_rows),
                        "rows": normalized_rows,
                        "查询端口号": access_port,
                    })
                    rows.extend(normalized_rows)

                # 当前端口查完立即判断；若为草稿则马上进详情读取，返回并等待稳定后才查下一个端口。
                for row in matching_port_rows:
                    application_type = str(row.get("申请类型") or "").strip()
                    application_status = str(row.get("申请状态") or "").strip()
                    result = {
                        "接入端口号": access_port,
                        "申请类型": application_type,
                        "申请状态": application_status,
                        "申请页码": len(pages),
                        "阶段结果": "待识别",
                        "报备标志": "",
                        "报备时间": "",
                        "错误码": "",
                        "失败原因": "",
                    }
                    if application_type == "新增" and application_status == "审核通过":
                        result["阶段结果"] = "成功"
                    elif application_type in ("新增", "注销") and application_status == "草稿":
                        result["阶段结果"] = "失败"
                        if len(matching_port_rows) != 1:
                            result["失败原因"] = f"端口号对应 {len(matching_port_rows)} 条申请记录，无法唯一定位草稿详情。"
                            result["详情读取状态"] = "失败"
                        else:
                            try:
                                detail = await open_read_and_return_product_application_detail(
                                    page_obj, frame, access_port
                                )
                                parsed = parse_error_code_text(detail.get("错误码", ""))
                                result["报备标志"] = detail.get("报备标志", "")
                                result["报备时间"] = detail.get("报备时间", "")
                                result["错误码"] = parsed["错误码"]
                                result["失败原因"] = parsed["失败原因"]
                                result["详情读取状态"] = "成功"
                            except Exception as exc:
                                log_event("读取产品订购申请详情", outcome="failed", reason="application_detail_failed", error=exc)
                                detail_error = (
                                    exc.detail if isinstance(exc, HTTPException)
                                    else f"{type(exc).__name__}: {str(exc)[:300]}"
                                )
                                try:
                                    await wait_for_application_list_settled(frame, page_obj)
                                except Exception as list_exc:
                                    list_error = (
                                        list_exc.detail if isinstance(list_exc, HTTPException)
                                        else f"{type(list_exc).__name__}: {str(list_exc)[:300]}"
                                    )
                                    raise HTTPException(
                                        status_code=502,
                                        detail=(
                                            f"端口号 {access_port} 的详情处理发生异常，且未能恢复申请列表，"
                                            f"已停止后续端口查询。详情错误：{detail_error}；列表状态：{list_error}"
                                        ),
                                    ) from list_exc
                                result["失败原因"] = f"详情读取失败：{detail_error}"
                                result["详情读取状态"] = "失败"
                    elif application_type == "注销" and application_status == "不需要审核":
                        result["阶段结果"] = "成功"
                    else:
                        result["失败原因"] = (
                            f"暂不支持的申请类型与状态组合：{application_type or '空'} + "
                            f"{application_status or '空'}"
                        )
                    application_results.append(result)

        if requested_ports is None:
            for page_info in pages:
                page_number = page_info.get("page") or 1
                for row in page_info.get("rows") or []:
                    access_port = str(row.get("接入端口号") or "").strip()
                    application_type = str(row.get("申请类型") or "").strip()
                    application_status = str(row.get("申请状态") or "").strip()
                    result = {
                        "接入端口号": access_port,
                        "申请类型": application_type,
                        "申请状态": application_status,
                        "申请页码": page_number,
                        "阶段结果": "待识别",
                        "报备标志": "",
                        "报备时间": "",
                        "错误码": "",
                        "失败原因": "",
                    }
                    if application_type == "新增" and application_status == "审核通过":
                        result["阶段结果"] = "成功"
                    elif application_type in ("新增", "注销") and application_status == "草稿":
                        result["阶段结果"] = "失败"
                        result["详情读取状态"] = "待处理"
                        draft_results.append(result)
                    elif application_type == "注销" and application_status == "不需要审核":
                        result["阶段结果"] = "成功"
                    else:
                        result["失败原因"] = (
                            f"暂不支持的申请类型与状态组合：{application_type or '空'} + "
                            f"{application_status or '空'}"
                        )
                    application_results.append(result)

        # 独立调用接口保留原有草稿详情处理；整合流程已在逐端口循环内完成详情读取。
        if requested_ports is None and draft_results:
            for draft in draft_results:
                access_port = draft["接入端口号"]
                if not access_port:
                    draft["失败原因"] = "草稿记录缺少接入端口号，无法查询详情。"
                    draft["详情读取状态"] = "失败"
                    continue
                try:
                    query_form = await fill_application_date_filter(frame, start_value, end_value)
                    port_input = await find_application_port_input(query_form)
                    if port_input is None:
                        raise HTTPException(status_code=422, detail="申请列表筛选表单中未能唯一定位“端口号”输入框。")
                    query_buttons = query_form.locator("button.ant-btn-primary:visible").filter(
                        has_text=re.compile(r"查\s*询")
                    )
                    if await query_buttons.count() != 1:
                        raise HTTPException(status_code=422, detail="按端口号查询时无法唯一定位申请列表的“查询”按钮。")
                    await port_input.fill(access_port, timeout=settings.browser_timeout_ms)
                    await wait_between_actions()
                    await query_buttons.click(timeout=settings.browser_timeout_ms)
                    await wait_for_application_list_settled(frame, page_obj, access_port)
                    table_result = await read_product_application_table(frame)
                    matching_rows = [
                        row for row in table_result["rows"]
                        if str(row.get("接入端口号") or "").strip() == access_port
                    ]
                    if len(matching_rows) != 1:
                        raise HTTPException(
                            status_code=422,
                            detail=f"端口号筛选后应只返回一条目标记录，实际匹配 {len(matching_rows)} 条。",
                        )
                    detail = await open_read_and_return_product_application_detail(page_obj, frame, access_port)
                    parsed = parse_error_code_text(detail.get("错误码", ""))
                    draft["报备标志"] = detail.get("报备标志", "")
                    draft["报备时间"] = detail.get("报备时间", "")
                    draft["错误码"] = parsed["错误码"]
                    draft["失败原因"] = parsed["失败原因"]
                    draft["详情读取状态"] = "成功"
                except Exception as exc:
                    log_event("读取产品订购申请详情", outcome="failed", reason="application_detail_failed", error=exc)
                    detail_error = (
                        exc.detail if isinstance(exc, HTTPException)
                        else f"{type(exc).__name__}: {str(exc)[:300]}"
                    )
                    try:
                        await wait_for_application_list_settled(frame, page_obj)
                    except Exception as list_exc:
                        list_error = (
                            list_exc.detail if isinstance(list_exc, HTTPException)
                            else f"{type(list_exc).__name__}: {str(list_exc)[:300]}"
                        )
                        raise HTTPException(
                            status_code=502,
                            detail=(
                                f"端口号 {access_port} 的详情处理发生异常，且未能恢复申请列表，"
                                f"已停止后续记录处理。详情错误：{detail_error}；列表状态：{list_error}"
                            ),
                        ) from list_exc
                    draft["失败原因"] = f"详情读取失败：{detail_error}"
                    draft["详情读取状态"] = "失败"

    # 对接口实际拿到的数据做结构和关键字段校验，不依赖 PowerShell 的中文显示效果。
    required_columns = ["接入端口号", "申请时间", "申请状态"]
    missing_columns = [name for name in required_columns if name not in columns]
    issues = []
    invalid_rows = []
    page_checks = []

    for page_info in pages:
        page_number = page_info.get("page")
        page_rows = page_info.get("rows") or []
        declared_count = page_info.get("row_count")
        page_ok = declared_count == len(page_rows)
        page_checks.append({
            "page": page_number,
            "declared_row_count": declared_count,
            "actual_row_count": len(page_rows),
            "passed": page_ok,
        })
        if not page_ok:
            issues.append({
                "type": "page_row_count_mismatch",
                "page": page_number,
                "message": "分页声明的记录数与实际返回的记录数不一致。",
            })

    if missing_columns:
        issues.append({
            "type": "missing_required_columns",
            "columns": missing_columns,
            "message": "申请列表缺少必要字段列。",
        })

    for index, row in enumerate(rows, start=1):
        missing_fields = [
            field for field in required_columns
            if not str(row.get(field) or "").strip()
        ]
        if missing_fields:
            invalid_rows.append({
                "row_index": index,
                "missing_fields": missing_fields,
            })

    if invalid_rows:
        issues.append({
            "type": "empty_required_values",
            "count": len(invalid_rows),
            "details": invalid_rows[:100],
            "message": "部分记录的接入端口号、申请时间或申请状态为空。",
        })

    actual_page_row_count = sum(len(item.get("rows") or []) for item in pages)
    row_count_consistent = actual_page_row_count == len(rows)
    if not row_count_consistent:
        issues.append({
            "type": "aggregate_row_count_mismatch",
            "page_rows_count": actual_page_row_count,
            "returned_row_count": len(rows),
            "message": "分页记录汇总数量与接口总记录数不一致。",
        })

    validation_passed = not issues
    validation = {
        "status": "passed" if validation_passed else "failed",
        "passed": validation_passed,
        "checked_rows": len(rows),
        "valid_rows": len(rows) - len(invalid_rows),
        "invalid_row_count": len(invalid_rows),
        "required_columns": required_columns,
        "missing_columns": missing_columns,
        "row_count_consistent": row_count_consistent,
        "page_checks": page_checks,
        "issues": issues,
        "message": "数据结构及关键字段校验通过。" if validation_passed else "数据校验发现问题，请查看 issues。",
    }

    return {
        "filters":{"start_date":start_value.isoformat(),"end_date":end_value.isoformat(),"time_field":"申请时间"},
        "columns":columns,"pages":pages,"page_count":len(pages),"rows":rows,"row_count":len(rows),
        "pagination":{"total_pages":len(pages),"read_pages":len(pages)},
        "validation": validation,
        "application_results": application_results,
        "application_result_count": len(application_results),
        "success_count": sum(1 for item in application_results if item.get("阶段结果") == "成功"),
        "failure_count": sum(1 for item in application_results if item.get("阶段结果") == "失败"),
        "unrecognized_count": sum(1 for item in application_results if item.get("阶段结果") == "待识别"),
        "queried_ports": requested_ports if requested_ports is not None else [],
        "message": (
            f"已按申请时间逐个补查 {len(requested_ports)} 个待核验端口，并读取草稿详情错误码。"
            if requested_ports is not None
            else "已按申请时间筛选产品订购申请列表，读取全部分页，并按申请类型和申请状态完成阶段判断；新增或注销的草稿记录已逐条读取详情错误码。"
        )
    }

@trace_async_step("查询订购关系")
async def query_order_relations_by_date(
    start_date: str = Query(..., description="订购开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="订购结束日期，格式 YYYY-MM-DD。"),
):
    """进入“我的产品-订购关系管理”，按订购时间筛选并读取全部分页的端口号与报备标志。

    报备标志为“报备成功”即代表该订单最终成功。
    """
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    required_columns = ["接入端口号", "订购时间", "报备标志"]
    not_found_detail = "未找到包含接入端口号、订购时间和报备标志的可见订购关系列表。"

    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        try:
            opened, message = await open_my_products_entry(
                page_obj, settings.browser_timeout_ms, "订购关系管理"
            )
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail="进入订购关系管理页面失败：" + str(exc)[:300]) from exc
        if not opened:
            raise HTTPException(status_code=404, detail=message)

        frame = await find_adcesop_frame_with_columns(
            page_obj, tuple(required_columns), timeout_ms=settings.browser_timeout_ms
        )
        if frame is None:
            raise HTTPException(status_code=404, detail="进入“我的产品-订购关系管理”后，未找到目标订购关系列表。")

        # 订购时间范围控件：查询表单中唯一的 span.ant-calendar-picker（开始/结束两个输入框）。
        query_form = frame.locator("form.ant-form.ant-form-vertical")
        picker = query_form.locator("span.ant-calendar-picker")
        if await picker.count() != 1:
            raise HTTPException(
                status_code=422,
                detail=f"订购时间控件应唯一，实际找到 {await picker.count()} 个 span.ant-calendar-picker。",
            )
        await fill_range_date_filter(frame, picker, start_value, end_value, "订购时间")

        buttons = query_form.locator("button.ant-btn-primary:visible").filter(
            has_text=re.compile(r"查\s*询")
        )
        if await buttons.count() != 1:
            raise HTTPException(
                status_code=422,
                detail=f"订购关系列表查询按钮无法唯一定位，当前按钮：{await query_form.locator('button').all_inner_texts()!r}",
            )
        try:
            await wait_between_actions()
            await buttons.click(timeout=settings.browser_timeout_ms)
            await wait_between_actions()
            await frame.wait_for_function(
                """(required)=>{
                    const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                    for(const w of document.querySelectorAll('.ant-table-wrapper')){
                        const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return required.every(x=>h.includes(x))});
                        if(t&&!w.querySelector('.ant-spin-spinning'))return true;
                    } return false;
                }""",
                arg=required_columns,
                timeout=settings.browser_timeout_ms,
            )
            # 等列表数据稳定后再读取，避免查询请求尚未完成时读到旧数据。
            previous = None
            stable = 0
            for _ in range(10):
                fingerprint = await frame.evaluate(
                    """(required)=>{
                        const clean=s=>(s||'').replace(/\\s+/g,' ').trim();
                        for(const w of document.querySelectorAll('.ant-table-wrapper')){
                            if(w.querySelector('.ant-spin-spinning'))continue;
                            const t=[...w.querySelectorAll('table')].find(x=>{const h=clean(x.querySelector('thead tr:last-child')?.innerText);return required.every(x=>h.includes(x))});
                            if(t)return clean(t.innerText)+'|'+clean(w.querySelector('.ant-pagination-total-text')?.innerText);
                        } return null;
                    }""",
                    arg=required_columns,
                )
                if fingerprint and fingerprint == previous:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                previous = fingerprint
                await page_obj.wait_for_timeout(500)
            else:
                raise HTTPException(status_code=504, detail="订购时间查询后列表数据未能稳定，已停止读取。")
        except HTTPException:
            raise
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail="执行订购时间查询失败：" + str(exc)[:300]) from exc

        pages, rows, columns = await read_all_visible_table_pages(
            frame, page_obj, required_columns, not_found_detail
        )

    # 关键信息：端口号 + 报备标志；报备标志为“报备成功”即订单最终成功。
    records = []
    for index, row in enumerate(rows, start=1):
        port = str(row.get("接入端口号") or "").strip()
        flag = str(row.get("报备标志") or "").strip()
        records.append({
            "序号": index,
            "接入端口号": port,
            "报备标志": flag,
            "订购时间": str(row.get("订购时间") or "").strip(),
            "订购状态": str(row.get("订购状态") or "").strip(),
            "最终成功": flag == "报备成功",
        })

    # 同一端口号可能有多条订购记录：任一条报备成功即视为该端口最终成功。
    port_summary = {}
    for record in records:
        port = record["接入端口号"]
        info = port_summary.setdefault(
            port, {"接入端口号": port, "记录数": 0, "报备成功数": 0, "最终成功": False, "报备标志": []}
        )
        info["记录数"] += 1
        info["报备标志"].append(record["报备标志"])
        if record["最终成功"]:
            info["报备成功数"] += 1
            info["最终成功"] = True
    port_list = list(port_summary.values())
    for info in port_list:
        info["报备标志"] = sorted(set(x for x in info["报备标志"] if x))
    success_ports = [info["接入端口号"] for info in port_list if info["最终成功"]]
    failed_ports = [info for info in port_list if not info["最终成功"]]

    missing_columns = [name for name in required_columns if name not in columns]

    return {
        "filters": {"start_date": start_value.isoformat(), "end_date": end_value.isoformat(), "time_field": "订购时间"},
        "columns": columns,
        "pages": pages,
        "page_count": len(pages),
        "rows": rows,
        "row_count": len(rows),
        "records": records,
        "record_count": len(records),
        "port_summary": {
            "total_ports": len(port_list),
            "success_port_count": len(success_ports),
            "success_ports": success_ports,
            "failed_ports": failed_ports,
        },
        "missing_columns": missing_columns,
        "message": (
            "已按订购时间筛选订购关系管理列表并读取全部分页；"
            "报备标志为“报备成功”的记录代表订单最终成功，"
            f"本次共 {len(records)} 条记录、{len(port_list)} 个端口，其中 {len(success_ports)} 个端口已报备成功。"
        ) if not missing_columns else f"订购关系列表缺少必要字段列：{'、'.join(missing_columns)}。",
    }

async def _pipeline_report_status_impl(start_date: str, end_date: str):
    """整合链路：批量处理结果 → 订购关系管理核验 → 产品订购申请补查。

    1. 批量处理结果查询按状态时间筛选，以待处理文件原文件名为父项，
       下载并解析结果 Excel 得到成功/失败子项；
    2. 成功子项端口先到“我的产品-订购关系管理”按订购时间核验报备标志，
       报备成功即订单完成，不再查产品订购申请；
    3. 仅对第二步未匹配到“报备成功”的导入成功端口逐个补查产品订购申请：
       审核通过但订购关系未同步时标记运营商同步中；草稿则读取详情错误原因。
    """
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    # 第一步：批量处理结果查询 + 逐父项下载解析 Excel（成功/失败子项）。
    try:
        with log_step("核验一：下载并解析批量结果") as logged:
            step1 = await query_page_table_failures_by_date(start_date=start_date, end_date=end_date)
            logged["files"] = len(step1.get("results") or [])
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"第一步（批量处理结果下载解析）失败：{exc.detail}") from exc
    files = step1.get("results") or []

    # 第二步：订购关系管理按订购时间核验报备标志。
    try:
        with log_step("核验二：读取订购关系") as logged:
            step2 = await query_order_relations_by_date(start_date=start_date, end_date=end_date)
            logged["rows"] = step2.get("row_count", 0)
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"第二步（订购关系管理核验）失败：{exc.detail}") from exc
    relation_by_port = {}
    for record in step2.get("records") or []:
        relation_by_port.setdefault(record["接入端口号"], []).append(record)

    # 第三步：仅补查第二步没有“报备成功”记录的导入成功端口。
    imported_success_ports = {
        str(item.get("接入端口号") or "").strip()
        for parent in files
        for item in (parent.get("成功明细") or [])
        if str(item.get("接入端口号") or "").strip()
    }
    relation_success_ports = {
        str(record.get("接入端口号") or "").strip()
        for record in (step2.get("records") or [])
        if record.get("最终成功") and str(record.get("接入端口号") or "").strip()
    }
    unresolved_ports = sorted(imported_success_ports - relation_success_ports)

    if unresolved_ports:
        try:
            with log_step("核验三：补查产品订购申请", targets=len(unresolved_ports)) as logged:
                step3 = await query_product_order_applications_by_date(
                    start_date=start_date,
                    end_date=end_date,
                    target_ports=unresolved_ports,
                )
                logged["rows"] = step3.get("row_count", 0)
        except HTTPException as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"第三步（产品订购申请补查）失败：{exc.detail}") from exc
    else:
        # 第二步已全部匹配成功时，完全跳过第三步，不进入产品订购申请页面。
        log_event("核验三：补查产品订购申请", outcome="skipped", reason="all_relations_verified")
        step3 = {
            "application_results": [],
            "row_count": 0,
            "failure_count": 0,
            "unrecognized_count": 0,
            "message": "第二步所有导入成功端口均已报备成功，已跳过第三步。",
        }
    application_by_port = {}
    for row in step3.get("application_results") or []:
        application_by_port.setdefault(str(row.get("接入端口号") or "").strip(), []).append(row)

    # 汇总：把核验结果写回每个父项的成功明细；失败明细保持导入侧错单原因不变。
    status_counts = {"最终成功": 0, "运营商同步中": 0, "运营商审核中": 0, "申请失败": 0, "导入失败": 0}
    total_success_children = 0
    total_failure_children = 0
    for parent in files:
        for item in parent.get("失败明细") or []:
            item["核验状态"] = "导入失败"
            status_counts["导入失败"] += 1
        total_failure_children += len(parent.get("失败明细") or [])

        for item in parent.get("成功明细") or []:
            port = str(item.get("接入端口号") or "").strip()
            if not port:
                item.update({
                    "核验状态": "运营商审核中",
                    "订购关系报备标志": "未找到记录",
                    "申请状态": "",
                    "错误码": "",
                    "错误原因": "",
                    "核验说明": "导入成功但缺少接入端口号，无法核验，请人工确认。",
                })
            else:
                item.update(await _verify_port_status(port, relation_by_port, application_by_port))
            status_counts[item["核验状态"]] += 1
        total_success_children += len(parent.get("成功明细") or [])

    log_event("汇总广东移动核验结果", files=len(files), import_success=total_success_children,
              import_failed=total_failure_children, verified=status_counts["最终成功"],
              application_failed=status_counts["申请失败"],
              pending=status_counts["运营商同步中"] + status_counts["运营商审核中"])
    return {
        "filters": {
            "start_date": start_value.isoformat(),
            "end_date": end_value.isoformat(),
            "说明": "同一日期范围用于三个环节：批量处理结果（状态时间）、订购关系管理（订购时间）、产品订购申请（申请时间）。",
        },
        "files": files,
        "file_count": len(files),
        "summary": {
            "total_success_children": total_success_children,
            "total_failure_children": total_failure_children,
            "status_counts": status_counts,
            "order_relation_row_count": step2.get("row_count", 0),
            "application_row_count": step3.get("row_count", 0),
            "application_draft_count": step3.get("failure_count", 0),
            "application_unrecognized_count": step3.get("unrecognized_count", 0),
        },
        "message": (
            "整合链路完成：已按原文件名分组批量处理结果并下载解析 Excel；"
            "成功子项先经订购关系管理核验（报备成功即完成），"
            "未报备成功的再到产品订购申请补查（无草稿=运营商审核中，有草稿=提取错误原因）。"
        ),
    }

async def pipeline_report_status(
    url: str = Form(..., min_length=1, description="运营商系统登录地址。"),
    username: str = Form(..., min_length=1, max_length=100, description="运营商系统登录账号。"),
    password: str = Form(..., min_length=1, description="运营商系统登录密码。"),
    start_date: str = Form(..., description="开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Form(..., description="结束日期，格式 YYYY-MM-DD。"),
):
    """每次查询使用独立登录会话；整条三阶段核验完成或失败后都关闭 Chrome。"""
    log_event("等待浏览器执行权")
    async with browser_manager.task_lock:
        log_event("取得浏览器执行权")
        # 预检失败时尚未启动浏览器，因此直接返回提示，不触发任务结束清理逻辑。
        with log_step("检测内网连通性"):
            await ensure_customer_site_reachable(url)
        try:
            async with browser_manager.operation_lock:
                with log_step("打开专用 Chrome"):
                    page = await browser_manager.get_page(settings.browser_timeout_ms)
                with log_step("登录运营商系统"):
                    await login_to_operator_system(page, url, username, password)

            return await _pipeline_report_status_impl(
                start_date=start_date,
                end_date=end_date,
            )
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502,
                detail="查询任务登录或浏览器执行失败：" + str(exc)[:400],
            ) from exc
        finally:
            # 无论登录、任一查询阶段或最终汇总是否成功，都关闭本次任务的浏览器。
            async with browser_manager.operation_lock:
                with log_step("释放浏览器"):
                    await browser_manager.close_browser()

@trace_async_step("查询批量结果并读取分页")
async def query_page_table_by_date(
    start_date: str = Query(..., description="开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="结束日期，格式 YYYY-MM-DD。"),
):
    """按用户指定的状态时间范围查询，并自动读取查询结果的全部分页。"""
    try:
        start_value = date.fromisoformat(start_date)
        end_value = date.fromisoformat(end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式无效，请使用 YYYY-MM-DD。") from exc
    if end_value < start_value:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期。")

    # 先在当前激活的查询页面设置时间范围并执行查询；标签页未打开时自动点击菜单打开。
    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        frame = await ensure_batch_result_frame(page_obj, settings.browser_timeout_ms)

        date_inputs = frame.locator("#batchImportQuery_stateDate input")
        input_count = await date_inputs.count()
        if input_count != 2:
            raise HTTPException(
                status_code=422,
                detail=f"状态时间范围控件预期有 2 个日期输入框，实际找到 {input_count} 个；未执行查询。",
            )

        try:
            # Ant Design RangePicker 的输入框为 readonly，必须通过日历面板选择日期。
            picker = frame.locator("#batchImportQuery_stateDate")
            await picker.click(timeout=settings.browser_timeout_ms)
            await frame.locator(".ant-calendar-picker-container").wait_for(
                state="visible", timeout=settings.browser_timeout_ms
            )

            async def choose_calendar_date(target_date: date, panel_index: int):
                popup = frame.locator(".ant-calendar-picker-container:visible")
                panels = popup.locator(".ant-calendar-range-part")
                panel_count = await panels.count()
                if panel_count != 2:
                    raise HTTPException(
                        status_code=422,
                        detail=f"日期弹窗左右面板数量异常：实际找到 {panel_count} 个。",
                    )

                # 左侧只操作开始时间，右侧只操作结束时间。
                panel = panels.nth(panel_index)
                panel_name = "开始" if panel_index == 0 else "结束"
                year_text_pattern = re.compile(r"\d{4}")
                month_labels = [
                    "一月", "二月", "三月", "四月", "五月", "六月",
                    "七月", "八月", "九月", "十月", "十一月", "十二月",
                ]

                # 第一步：选择年份。月份面板展开时，年份入口位于
                # .ant-calendar-month-panel-year-select；普通日期面板则位于
                # .ant-calendar-year-select。
                month_panel = panel.locator(".ant-calendar-month-panel:visible")
                month_year_node = month_panel.locator(".ant-calendar-month-panel-year-select")
                year_node = panel.locator(".ant-calendar-year-select")
                if await month_year_node.count() == 1:
                    current_year_text = await month_year_node.inner_text()
                    year_node_for_click = month_year_node
                elif await year_node.count() == 1:
                    current_year_text = await year_node.inner_text()
                    year_node_for_click = year_node
                else:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间面板中未找到年份选择入口。",
                    )

                current_year_match = year_text_pattern.search(current_year_text)
                if not current_year_match or int(current_year_match.group()) != target_date.year:
                    await year_node_for_click.click(timeout=settings.browser_timeout_ms)
                    year_panel = panel.locator(".ant-calendar-year-panel:visible")
                    await year_panel.wait_for(state="visible", timeout=settings.browser_timeout_ms)
                    year_option = year_panel.locator(".ant-calendar-year-panel-year").filter(
                        has_text=str(target_date.year)
                    )
                    if await year_option.count() != 1:
                        raise HTTPException(
                            status_code=422,
                            detail=f"{panel_name}状态时间年份面板中未找到 {target_date.year} 年。",
                        )
                    await year_option.click(timeout=settings.browser_timeout_ms)
                    await wait_between_actions()

                # 第二步：确保月份面板打开。若刚才从普通日期面板选择年份，
                # 需要点击年月标题中的月份入口；若本来就在月份面板则直接选择。
                month_panel = panel.locator(".ant-calendar-month-panel:visible")
                if await month_panel.count() == 0:
                    month_node = panel.locator(".ant-calendar-month-select")
                    if await month_node.count() != 1:
                        raise HTTPException(
                            status_code=422,
                            detail=f"{panel_name}状态时间面板中未找到月份选择入口。",
                        )
                    await month_node.click(timeout=settings.browser_timeout_ms)
                    month_panel = panel.locator(".ant-calendar-month-panel:visible")
                    await month_panel.wait_for(state="visible", timeout=settings.browser_timeout_ms)

                month_option = month_panel.locator(
                    f'.ant-calendar-month-panel-cell[title="{month_labels[target_date.month - 1]}"]'
                )
                if await month_option.count() != 1:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间月份面板中未找到 {target_date.month} 月。",
                    )
                if "ant-calendar-month-panel-cell-disabled" in ((await month_option.get_attribute("class")) or ""):
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间的 {target_date.month} 月不可选择。",
                    )
                await month_option.locator(".ant-calendar-month-panel-month").click(
                    timeout=settings.browser_timeout_ms
                )
                await wait_between_actions()

                # 第三步：按 DOM 中真实的中文 title 定位完整日期，避免点到相邻月份。
                date_title = f"{target_date.year}年{target_date.month}月{target_date.day}日"
                date_cell = panel.locator(f'td[title="{date_title}"]')
                if await date_cell.count() != 1:
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间已选定年月，但日期面板中未找到 {date_title}。",
                    )
                if "ant-calendar-disabled-cell" in ((await date_cell.get_attribute("class")) or ""):
                    raise HTTPException(
                        status_code=422,
                        detail=f"{panel_name}状态时间的日期 {date_title} 不可选择。",
                    )
                await date_cell.locator(".ant-calendar-date").click(timeout=settings.browser_timeout_ms)
                await wait_between_actions()

            await choose_calendar_date(start_value, 0)

            # 选择开始日期后，范围日历仍可能保持打开；若关闭则再次点击结束输入框。
            popup = frame.locator(".ant-calendar-picker-container:visible")
            if await popup.count() == 0:
                await date_inputs.nth(1).click(timeout=settings.browser_timeout_ms)
                await frame.locator(".ant-calendar-picker-container").wait_for(
                    state="visible", timeout=settings.browser_timeout_ms
                )
            await choose_calendar_date(end_value, 1)

            # 确认控件内部值已由日历交互更新，绝不直接改写 readonly 输入框。
            start_display = await date_inputs.nth(0).input_value()
            end_display = await date_inputs.nth(1).input_value()
            # Ant Design 控件实际显示格式为 YYYY/MM/DD；统一转换后再与请求日期比较。
            try:
                selected_start = date.fromisoformat(start_display.strip().replace("/", "-"))
                selected_end = date.fromisoformat(end_display.strip().replace("/", "-"))
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"日期选择后控件返回了无法识别的日期格式：开始值={start_display!r}，结束值={end_display!r}。",
                ) from exc
            if selected_start != start_value or selected_end != end_value:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"日期选择后控件值与请求不一致："
                        f"请求开始={start_value.isoformat()}，实际开始={start_display!r}；"
                        f"请求结束={end_value.isoformat()}，实际结束={end_display!r}。"
                    ),
                )
            await wait_between_actions()

            # 页面实际按钮文案为“查 询”（中间有空格），而不是严格的“查询”。
            # 限定在查询表单内，并兼容按钮文案中的空白字符。
            query_form = frame.locator("form.ant-form.ant-form-vertical")
            query_buttons = query_form.locator("button.ant-btn-primary").filter(
                has_text=re.compile(r"查\s*询")
            )
            query_button_count = await query_buttons.count()
            if query_button_count != 1:
                visible_button_texts = await query_form.locator("button").all_inner_texts()
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"查询表单中的查询按钮匹配数量不是 1（实际 {query_button_count}）；"
                        f"表单按钮文案={visible_button_texts!r}。"
                    ),
                )

            await query_buttons.click(timeout=settings.browser_timeout_ms)
            await wait_between_actions()

            # 查询可能异步刷新表格。等待加载动画结束、分页回到第 1 页，
            # 并连续两次读取到相同的表格指纹，避免读取刷新过程中的旧数据。
            await frame.wait_for_function(
                """() => {
                    const wrapper = document.querySelector('.ant-table-wrapper');
                    if (!wrapper || wrapper.querySelector('.ant-spin-spinning')) return false;
                    const active = document.querySelector('.ant-pagination-item-active');
                    return !active || active.textContent.trim() === '1';
                }""",
                timeout=settings.browser_timeout_ms,
            )
            await page_obj.wait_for_timeout(1_000)
            previous_fingerprint = None
            stable_count = 0
            for _ in range(10):
                fingerprint = await frame.evaluate(
                    """() => {
                        const wrapper = document.querySelector('.ant-table-wrapper');
                        if (!wrapper || wrapper.querySelector('.ant-spin-spinning')) return null;
                        const table = wrapper.querySelector('table');
                        if (!table) return null;
                        return (table.innerText || '').replace(/\\s+/g, ' ').trim() +
                            '|' + (document.querySelector('.ant-pagination-total-text')?.innerText || '');
                    }"""
                )
                if fingerprint and fingerprint == previous_fingerprint:
                    stable_count += 1
                    if stable_count >= 2:
                        break
                else:
                    stable_count = 0
                previous_fingerprint = fingerprint
                await page_obj.wait_for_timeout(500)
            else:
                raise HTTPException(status_code=504, detail="时间范围查询后，表格数据未能稳定；为避免读取旧数据，已停止。")

        except HTTPException:
            raise
        except PlaywrightError as exc:
            raise HTTPException(status_code=504, detail="设置时间范围或执行查询失败：" + str(exc)[:300]) from exc

    # 由查询后的真实分页元数据决定读取页数，不写死页数或记录条数。
    with log_step("读取批量结果页", page=1) as logged:
        first_result = await read_batch_result_page(page=1)
        logged["rows"] = first_result.get("row_count", 0)
    first_pagination = first_result.get("pagination") or {}
    total_pages = first_pagination.get("total_pages")
    if not isinstance(total_pages, int) or total_pages < 1:
        total_pages = 1
    if total_pages > 500:
        raise HTTPException(status_code=400, detail=f"查询结果共 {total_pages} 页，超过单次安全上限 500 页；未继续批量读取。")

    pages = [{
        "page": 1,
        "row_count": first_result.get("row_count", 0),
        "rows": first_result.get("rows", []),
    }]
    all_rows = list(first_result.get("rows", []))
    expected_columns = first_result.get("columns", [])

    for page_number in range(2, total_pages + 1):
        with log_step("读取批量结果页", page=page_number) as logged:
            result = await read_batch_result_page(page=page_number)
            logged["rows"] = result.get("row_count", 0)
        pagination = result.get("pagination") or {}
        if pagination.get("current_page") != page_number:
            raise HTTPException(
                status_code=502,
                detail=f"请求读取第 {page_number} 页，但实际页码为 {pagination.get('current_page')}；已停止，避免混入旧页数据。",
            )
        if result.get("columns", []) != expected_columns:
            raise HTTPException(status_code=502, detail=f"第 {page_number} 页表头发生变化，已停止汇总。")
        page_rows = result.get("rows", [])
        pages.append({"page": page_number, "row_count": len(page_rows), "rows": page_rows})
        all_rows.extend(page_rows)

    return {
        "filters": {
            "start_date": start_value.isoformat(),
            "end_date": end_value.isoformat(),
            "time_field": "状态时间",
        },
        "columns": expected_columns,
        "pages": pages,
        "page_count": len(pages),
        "rows": all_rows,
        "row_count": len(all_rows),
        "pagination": {
            "total_pages": total_pages,
            "read_pages": len(pages),
        },
        "message": "已按指定状态时间范围执行查询，并根据实际分页总数顺序读取全部数据。",
    }

@trace_async_step("解析批量结果文件")
async def query_page_table_failures_by_date(
    start_date: str = Query(..., description="开始日期，格式 YYYY-MM-DD。"),
    end_date: str = Query(..., description="结束日期，格式 YYYY-MM-DD。"),
):
    """按状态时间查询全部分页，并下载失败记录的 Excel，返回按原文件名分组的成功/失败明细。"""
    # 复用现有状态时间查询、表格刷新等待和动态分页逻辑，不重复实现日期控件操作。
    query_result = await query_page_table_by_date(start_date=start_date, end_date=end_date)
    pages = query_result.get("pages") or []
    download_root = Path(tempfile.gettempdir()) / "yunyingxw_downloads"
    download_root.mkdir(parents=True, exist_ok=True)

    processed_parents = []
    skipped_without_failures = 0

    for page_info in pages:
        page_number = page_info.get("page")
        # 先切换并确认当前页数据已更新，再在该页逐行触发下载。
        await read_batch_result_page(page=page_number)

        async with browser_manager.operation_lock:
            page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
            frame = await find_batch_result_frame(page_obj)
            if frame is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"读取第 {page_number} 页下载按钮时，未找到批量处理结果查询 Frame。",
                )

            table = frame.locator(".ant-table-wrapper table:visible, table:visible").first
            header_cells = table.locator("thead tr:last-child th")
            header_names = [
                re.sub(r"\s+", " ", (await header_cells.nth(i).inner_text()).strip())
                for i in range(await header_cells.count())
            ]
            # 最后一列是操作列，当前页面该列的表头实际为空，但单元格内有“下载”按钮。
            # 因此只校验业务数据列名称，不依赖操作列标题。
            required_columns = ["待处理文件原文件名", "失败记录数", "结果文件标识"]
            missing = [name for name in required_columns if name not in header_names]
            if missing:
                raise HTTPException(
                    status_code=422,
                    detail=f"第 {page_number} 页表格缺少必要列：{missing}；实际表头：{header_names}",
                )
            if len(header_names) < 4:
                raise HTTPException(
                    status_code=422,
                    detail=f"第 {page_number} 页表格列数异常，无法定位下载操作列；实际表头：{header_names}",
                )

            filename_index = header_names.index("待处理文件原文件名")
            failed_index = header_names.index("失败记录数")
            result_id_index = header_names.index("结果文件标识")
            action_index = len(header_names) - 1
            rows = page_info.get("rows") or []

            for row_data in rows:
                # 不再按失败记录数筛选：成功、失败记录都需要下载 Excel，
                # 后续还要将成功明细交给审核页面匹配流程。
                filename = str(row_data.get("待处理文件原文件名") or "").strip()
                result_id = str(row_data.get("结果文件标识") or "").strip()
                parent = {
                    **row_data,
                    "成功数量": 0,
                    "失败数量": 0,
                    "成功明细": [],
                    "失败明细": [],
                }

                if not result_id:
                    log_event("定位结果文件", outcome="failed", reason="result_id_missing", page=page_number,
                              file_index=len(processed_parents) + 1)
                    mark_operation_partial()
                    parent["下载解析状态"] = "下载失败"
                    parent["处理错误"] = "该记录缺少结果文件标识，无法定位下载文件。"
                    processed_parents.append(parent)
                    continue

                # Ant Design 固定列会把普通数据列与右侧操作列渲染到不同 table，
                # 两边的 tr 通常通过相同的 data-row-key 关联，不能只在数据行内部找下载按钮。
                visible_rows = frame.locator("tr.ant-table-row:visible")
                matching_rows = []
                for row_index in range(await visible_rows.count()):
                    candidate = visible_rows.nth(row_index)
                    cells = candidate.locator(":scope > td")
                    cell_texts = [
                        re.sub(r"\\s+", " ", (await cells.nth(cell_index).inner_text()).strip())
                        for cell_index in range(await cells.count())
                    ]
                    if filename in cell_texts and result_id in cell_texts:
                        matching_rows.append(candidate)

                visible_download_buttons = []
                matched_row_keys = []
                for candidate in matching_rows:
                    row_key = await candidate.get_attribute("data-row-key")
                    if row_key:
                        matched_row_keys.append(row_key)
                        linked_rows = frame.locator("tr.ant-table-row:visible").filter(
                            has=frame.locator(f'tr.ant-table-row[data-row-key="{row_key}"]')
                        )
                        # 直接扫描所有可见行并按 data-row-key 关联，兼容固定列独立 table。
                        linked_rows = []
                        all_visible_rows = frame.locator("tr.ant-table-row:visible")
                        for linked_index in range(await all_visible_rows.count()):
                            linked_row = all_visible_rows.nth(linked_index)
                            if await linked_row.get_attribute("data-row-key") == row_key:
                                linked_rows.append(linked_row)
                        for linked_row in linked_rows:
                            row_downloads = linked_row.get_by_text("下载", exact=True)
                            for download_index in range(await row_downloads.count()):
                                button = row_downloads.nth(download_index)
                                if await button.is_visible():
                                    visible_download_buttons.append(button)

                # 去重：同一个按钮可能通过重复固定列 DOM 被扫描到多次。
                unique_download_buttons = []
                seen_button_handles = set()
                for button in visible_download_buttons:
                    handle = await button.element_handle()
                    if handle is not None:
                        identity = await handle.evaluate("(element) => element")
                        if identity not in seen_button_handles:
                            seen_button_handles.add(identity)
                            unique_download_buttons.append(button)

                if len(unique_download_buttons) != 1:
                    log_event("定位结果文件", outcome="failed", reason="download_target_not_unique",
                              page=page_number, file_index=len(processed_parents) + 1, matches=len(unique_download_buttons))
                    mark_operation_partial()
                    parent["下载解析状态"] = "下载失败"
                    parent["处理错误"] = (
                        f"按文件名和结果文件标识匹配到 {len(matching_rows)} 行，"
                        f"对应 data-row-key：{matched_row_keys}；"
                        f"关联固定列后找到 {len(unique_download_buttons)} 个可见“下载”入口；"
                        "无法安全确定唯一下载目标。"
                    )
                    processed_parents.append(parent)
                    continue

                download_button = unique_download_buttons[0]

                saved_path = download_root / f"{uuid.uuid4().hex}.xlsx"
                download = None
                try:
                    with log_step("下载批量结果文件", page=page_number, file_index=len(processed_parents) + 1):
                        await wait_between_actions()
                        async with page_obj.expect_download(timeout=30_000) as download_event:
                            await download_button.click(timeout=settings.browser_timeout_ms)
                        download = await download_event.value
                        await download.save_as(str(saved_path))

                    with log_step("解析结果 Excel", file_index=len(processed_parents) + 1) as logged:
                        parsed_details = _parse_batch_result_excel(saved_path)
                        logged.update(success_rows=parsed_details.get("成功数量"), failed_rows=parsed_details.get("失败数量"))
                    parent.update(parsed_details)
                    parent["下载解析状态"] = "成功"
                    parent["下载文件名"] = download.suggested_filename or filename
                    # 与列表页失败记录数交叉核对，防止结果文件格式变化导致分类漂移。
                    expected_failures = _to_nonnegative_int(row_data.get("失败记录数"))
                    if expected_failures != parsed_details["失败数量"]:
                        log_event("核对批量结果失败条数", outcome="warning", reason="failed_count_mismatch",
                                  page=page_number, expected=expected_failures, actual=parsed_details["失败数量"])
                        parent["解析核对提示"] = (
                            f"列表页失败记录数为 {expected_failures}，Excel 解析失败数量为 "
                            f"{parsed_details['失败数量']}，请人工复核该文件。"
                        )
                except Exception as exc:
                    mark_operation_partial()
                    log_event("读取批量处理结果", outcome="failed", error=exc)
                    parent["下载解析状态"] = "解析失败" if saved_path.exists() else "下载失败"
                    parent["处理错误"] = str(exc)[:500]
                finally:
                    with suppress(OSError):
                        saved_path.unlink(missing_ok=True)
                    if download is not None:
                        with suppress(PlaywrightError):
                            await download.delete()

                processed_parents.append(parent)

    return {
        "filters": query_result.get("filters"),
        "page_count": query_result.get("page_count", 0),
        "query_row_count": query_result.get("row_count", 0),
        "processed_file_count": len(processed_parents),
        "skipped_without_failures": skipped_without_failures,
        "results": processed_parents,
        "message": "已按状态时间查询全部分页；对所有具有结果文件标识的记录下载并解析 Excel；错单原因为空或含“处理成功”/“导入成功”归入成功明细，其余（如“导入失败: 原因”）归入失败明细并记录错单原因；解析结果与列表页失败记录数交叉核对，不一致时会标注解析核对提示。",
    }

# Serve the browser-based management UI after registering all API routes.
