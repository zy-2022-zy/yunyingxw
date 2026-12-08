"""广东移动 上传业务流程；保留原有任务暂存、VPN 检测和网页提交步骤。"""

from app.operators.operator_a.automation import *  # noqa: F401,F403
from app.core.operation_log import bind_log_task, log_event, log_step
from app.core.vpn import ensure_customer_site_reachable


async def receive_batch_import_task(
    url: str = Form(..., min_length=1, description="运营商系统登录页或入口 URL。"),
    username: str = Form(..., min_length=1, max_length=100, description="运营商系统登录账号，仅用于本次任务。"),
    password: str = Form(..., min_length=1, description="运营商系统登录密码，仅用于本次任务，不保存。"),
    excel_file: UploadFile = File(..., description="批量导入 Excel 文件。"),
    attachment_file: UploadFile = File(..., description="业务附件文件。"),
):
    """接口用途：接收上游 Agent 传入的目标 URL、登录凭据和两个业务文件，暂存文件并打开目标登录页；
    登录后进入产品订购申请页面，点击“批量导入订购申请”，在弹窗中上传 Excel 与附件并点击确认。
    """
    parsed_url = urlsplit(url.strip())
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        log_event("校验运营商入口", outcome="failed", reason="invalid_operator_url")
        raise HTTPException(status_code=400, detail="url 必须是有效的 http 或 https 地址。")

    # 上游暂不需要传 task_id，由服务端生成独立任务编号。
    task_id = uuid.uuid4().hex
    bind_log_task(task_id)

    allowed_excel = {".xlsx", ".xls"}
    allowed_attachment = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar", ".jpg", ".jpeg", ".png"}
    excel_suffix = Path(excel_file.filename or "").suffix.lower()
    attachment_suffix = Path(attachment_file.filename or "").suffix.lower()
    if excel_suffix not in allowed_excel:
        log_event("校验上传文件", outcome="failed", reason="unsupported_excel")
        raise HTTPException(status_code=400, detail="批量导入文件仅支持 .xlsx 或 .xls 格式。")
    if attachment_suffix not in allowed_attachment:
        log_event("校验上传文件", outcome="failed", reason="unsupported_attachment")
        raise HTTPException(status_code=400, detail="附件格式暂不支持，请使用 PDF、Office、压缩包或常见图片格式。")

    task_dir = Path(tempfile.gettempdir()) / "yunyingxw_tasks" / task_id
    with log_step("准备上传暂存目录"):
        task_dir.mkdir(parents=True, exist_ok=False)

    async def save_upload(upload: UploadFile, destination: Path) -> int:
        """分块保存上游文件并限制单个文件大小，避免一次性读入内存。"""
        max_file_size = 50 * 1024 * 1024
        total = 0
        try:
            with destination.open("wb") as output:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_file_size:
                        raise HTTPException(status_code=413, detail="单个上传文件不能超过 50 MB。")
                    output.write(chunk)
        finally:
            await upload.close()
        if total == 0:
            raise HTTPException(status_code=400, detail="不允许上传空文件。")
        return total

    try:
        # 保留原始文件名：弹窗与业务列表会按文件名展示“批量导入文件名”，改名会影响业务展示。
        excel_path = task_dir / safe_original_name(excel_file.filename, "批量导入" + excel_suffix)
        attachment_path = task_dir / safe_original_name(attachment_file.filename, "业务附件" + attachment_suffix)
        with log_step("暂存 Excel") as step:
            excel_size = await save_upload(excel_file, excel_path)
            step["bytes"] = excel_size
        with log_step("暂存业务附件") as step:
            attachment_size = await save_upload(attachment_file, attachment_path)
            step["bytes"] = attachment_size

        # 保存不含账号密码和敏感 URL 参数的任务元数据，供后续网页上传阶段读取。
        task_metadata = {
            "task_id": task_id,
            "target_origin": parsed_url.scheme + "://" + parsed_url.netloc,
            "excel_filename": excel_file.filename,
            "attachment_filename": attachment_file.filename,
            "excel_size_bytes": excel_size,
            "attachment_size_bytes": attachment_size,
            "status": "files_received",
        }
        with log_step("保存上传任务记录"):
            (task_dir / "task.json").write_text(
                json.dumps(task_metadata, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        # 完整任务独占 task_lock，避免上传与查询并发使用同一个 Chrome 会话。
        log_event("等待浏览器执行权")
        async with browser_manager.task_lock:
            log_event("取得浏览器执行权")
            # 先探测客户内网端口；VPN 未连通时不启动 Chrome，也不进入登录流程。
            with log_step("检测内网连通性"):
                await ensure_customer_site_reachable(url)
            async with browser_manager.operation_lock:
                try:
                    with log_step("打开专用 Chrome"):
                        page = await browser_manager.get_page(settings.browser_timeout_ms)
        
                    with log_step("登录运营商系统"):
                        await login_to_operator_system(page, url, username, password)
        
                    with log_step("进入产品订购申请"):
                        opened, message = await open_product_order_application(
                            page, settings.browser_timeout_ms
                        )
                        if not opened:
                            raise HTTPException(status_code=502, detail=message)
        
                    with log_step("批量上传确认"):
                        submitted, upload_message = await submit_batch_import_popup(
                            page, excel_path, attachment_path, settings.browser_timeout_ms
                        )
                        if not submitted:
                            raise HTTPException(status_code=502, detail=upload_message)
                finally:
                    with log_step("释放浏览器"):
                        await browser_manager.close_browser()

        # 更新任务元数据状态，不保存账号密码；文件保留在本机暂存目录以便排查。
        task_metadata["status"] = "submitted"
        with log_step("保存已提交状态"):
            (task_dir / "task.json").write_text(
                json.dumps(task_metadata, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        # 不返回本机绝对路径，也不保存账号密码。
        return {
            "task_id": task_id,
            "status": "submitted",
            "message": upload_message,
            "files": {
                "excel": {"filename": excel_file.filename, "size_bytes": excel_size},
                "attachment": {"filename": attachment_file.filename, "size_bytes": attachment_size},
            },
        }
    except HTTPException:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(status_code=502, detail="任务接收或页面准备失败：" + str(exc)[:400]) from exc
    except Exception:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
