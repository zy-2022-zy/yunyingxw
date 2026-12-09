"""广西电信报备业务编排。

与上海移动的服务层完全独立：不复用 operator_b 的任何业务符号，
只共用 app/core 的锁。

登录方式
--------
广西电信走短信验证码登录，由人工在浏览器中完成。
本服务不接收账号密码，也不主动关闭浏览器（关闭会丢登录态）。

任务模型
--------
和上海移动一样串行：同一时刻只跑一个任务。
有任务在跑时新请求**直接报 409 不排队** —— 实测上海移动因为排队，
用户连点 5 次查询，最长等了 20 分钟且界面一直挂着登录提示。
排队对用户毫无价值，他要的是「现在有任务在跑，别重复点」这句明确的话。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import File, HTTPException, UploadFile
from playwright.async_api import Error as PlaywrightError

from app.core.task_manager import TaskManager
from app.operators.guangxi_telecom import ledger as lg
from app.operators.guangxi_telecom import page_ops as po
from app.operators.guangxi_telecom import query as qy
from app.operators.guangxi_telecom.browser import session as gx_session

#: 串行执行广西电信任务，保护其专用浏览器会话和台账。
_task_manager = TaskManager()

BUSY_MESSAGE = "广西电信已有任务在运行，请等当前任务结束后再试。"

ALLOWED_EXCEL = {".xlsx", ".xls"}
MAX_FILE_SIZE = 50 * 1024 * 1024


def _reject_if_busy() -> None:
    """有任务在跑就直接报 409，不排队。

    在 ``async with task_lock`` **之前**调用。检查与抢锁之间没有 await，
    事件循环不会切走，因此不存在「检查通过了但锁已被别人拿走」的竞态。
    """
    if _task_manager.task_lock.locked():
        raise HTTPException(status_code=409, detail=BUSY_MESSAGE)


def _safe_name(raw: str | None, fallback: str) -> str:
    """保留原始文件名，仅剥离路径分隔符。"""
    name = Path(raw or "").name.strip()
    return name or fallback


async def _save_upload(upload: UploadFile, destination: Path) -> int:
    """把上传的文件流写到磁盘，返回字节数。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with destination.open("wb") as handle:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise HTTPException(status_code=400, detail="上传文件超过 50 MB 上限。")
            handle.write(chunk)
    return size


async def _resolve_page():
    """拿到已登录的站点页面。

    广西电信的业务页在 iframe 里，外层永远停在 /index，
    所以只要找到带 gxxcnet.cn 的页面即可，具体内容页由 page_ops 自己导航。
    """
    context = await gx_session.connect()
    page = next((p for p in context.pages if "gxxcnet.cn" in (p.url or "")), None)
    if page is None:
        raise HTTPException(
            status_code=401,
            detail="没有已打开的广西电信页面。请先点「打开广西电信 Chrome」并完成登录。",
        )
    return page


def _rows_from_entry(entry: dict | None) -> list[dict]:
    """把台账文件条目摊平成前端表格要的行。"""
    if not entry:
        return []
    rows: list[dict] = []
    for index, detail in enumerate(entry.get("明细", []), 1):
        row = dict(detail)
        row.setdefault("序号", str(index))
        row["文件名"] = entry.get("文件名", "")
        row["批次入库时间"] = entry.get("批次入库时间", "")
        rows.append(row)
    return rows


def _overview() -> dict:
    """统计卡片数据（台账口径）。

    除了校验状态，再加上审核维度 —— 两阶段查询后审核状态也会落台账，
    用户需要一眼看出「还有多少条卡在审核中」。
    """
    stats = lg.stats()
    ledger = lg.load_ledger()
    audit_done = audit_pending = synced = 0
    for entry in ledger.get("files", []):
        for record in entry.get("明细", []):
            audit = str(record.get("审核状态") or "").strip()
            if audit in qy.AUDIT_FINAL:
                audit_done += 1
            else:
                audit_pending += 1
            if str(record.get("同步状态") or "").strip() == "已同步":
                synced += 1
    return {
        "文件数": stats["文件数"],
        "明细总数": stats["明细总数"],
        "校验通过": stats["校验通过"],
        "校验不通过": stats["校验不通过"],
        "待校验": stats["待校验"],
        "审核完成": audit_done,
        "审核中": audit_pending,
        "已同步": synced,
    }


async def gx_batch_import(
    excel_file: UploadFile = File(..., description="集团实名导入模板（.xlsx/.xls）。"),
):
    """接口用途：上传集团实名报备文件，导入站点并登记台账。

    只做「导入 + 登记」，**不逐条核对校验状态** ——
    核对已并入「状态查询」，用入库时间整档筛一次就够，不必逐条查页面。
    """
    suffix = Path(excel_file.filename or "").suffix.lower()
    if suffix not in ALLOWED_EXCEL:
        raise HTTPException(status_code=400, detail="数据文件仅支持 .xlsx 或 .xls 格式。")

    task_root = Path(tempfile.gettempdir()) / "gx_telecom_tasks"
    task_root.mkdir(parents=True, exist_ok=True)
    task_dir = Path(tempfile.mkdtemp(dir=task_root))
    excel_path = task_dir / _safe_name(excel_file.filename, "待报备数据" + suffix)
    await _save_upload(excel_file, excel_path)

    filename = excel_path.name

    # 忙就立刻报 409，别让请求在这把锁上默默排队。
    _reject_if_busy()
    async with _task_manager.task_lock:
        try:
            # 在同一把锁内验重和登记，避免同名请求同时导入。
            lg.ensure_import_name_free(filename, [])
            page = await _resolve_page()
            rows, result = await po.import_and_collect(page, excel_path)
        except lg.DuplicateFileError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="广西电信报备任务执行失败：" + str(exc)[:400]
            ) from exc

    if not rows:
        return {
            "operator": "gx_telecom",
            "operator_name": "广西电信",
            "files": {"excel": {"filename": excel_file.filename}},
            "import": result,
            "rows": [],
            "summary": _overview(),
            "ledger": {"文件名": filename, "明细数": 0},
            "message": (
                "导入已提交，但没在页面上筛出本批新增行，台账未登记。"
                "请人工到站点核对这批数据是否真的导进去了。"
            ),
        }

    batch_time = str(rows[0].get("入库时间") or "")
    entry = lg.register_import(filename, rows, batch_time=batch_time)

    return {
        "operator": "gx_telecom",
        "operator_name": "广西电信",
        "files": {"excel": {"filename": excel_file.filename}},
        "import": result,
        "rows": _rows_from_entry(entry),
        "summary": _overview(),
        "ledger": {
            "文件名": filename,
            "导入时间": entry.get("导入时间"),
            "批次入库时间": entry.get("批次入库时间"),
            "明细数": len(entry.get("明细", [])),
        },
        "message": (
            f"已完成文件导入，共 {len(rows)} 条已写入台账，"
            "请点「状态查询」获取每条记录的最新校验状态。"
        ),
    }


async def gx_sync_status(filename: str = ""):
    """接口用途：查询技能——两阶段查状态并回填台账。

    两个页面给的是不同视角的状态，数据在两者之间流转有延迟：

        阶段一  子端口   `/port/subPort`        审核状态 / 审核意见 / 同步状态 / 终审时间
        阶段二  集团实名 `/linghang/minorport`  校验状态 / 失败原因

    先查子端口；**只有有未匹配时才**进集团实名补查（数据还没流转过去）。
    两个页面都用「入库时间 + 子端口号」双键精确匹配 ——
    按日期筛会带出同一天的其它批次，只用子端口号不行（端口会复用）。

    filename 留空则查台账里所有还有未终态明细的文件。
    """
    _reject_if_busy()
    async with _task_manager.task_lock:
        try:
            page = await _resolve_page()
            if filename:
                try:
                    results = [await qy.query_file_status(page, filename)]
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
            else:
                results = await qy.query_all_pending(page)
        except HTTPException:
            raise
        except (PlaywrightError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="广西电信状态查询失败：" + str(exc)[:400]
            ) from exc

    rows: list[dict] = []
    for res in results:
        # 明细从台账取完整字段，查询结果只用来判断状态有没有变 / 哪个阶段匹配上的。
        # 只带查询结果的精简字段会让前端表格大片空白（企业名称、主端口等都没有）。
        entry = lg.find_file_entry(lg.load_ledger(), res.get("文件名", ""))
        by_port = {
            str(d.get("子端口号") or ""): d
            for d in res.get("明细", [])
        }
        for detail in (entry or {}).get("明细", []):
            row = dict(detail)
            port = str(detail.get("子端口号") or "")
            hit = by_port.get(port, {})
            row["文件名"] = res.get("文件名", "")
            row["查询日期"] = res.get("查询日期", "")
            row["状态变化"] = bool(hit.get("状态变化"))
            row["匹配阶段"] = hit.get("匹配阶段", "")
            rows.append(row)

    summary = _overview()
    summary.update(qy.summary(results))

    if not results:
        message = "台账里所有记录都已是终态，无需查询。"
    else:
        changed = sum(r.get("状态变化数", 0) for r in results)
        matched = sum(r.get("匹配数", 0) for r in results)
        # 阶段分布：让用户看出数据流转到哪一步了
        stage_note = ""
        dist = summary.get("匹配阶段分布") or {}
        if dist:
            parts = [f"{k} {v} 条" for k, v in dist.items()]
            stage_note = "（" + "、".join(parts) + "）"
        message = (
            f"查询完成：{len(results)} 个文件、匹配 {matched} 条{stage_note}，"
            f"其中 {changed} 条状态有更新。"
        )

    return {
        "operator": "gx_telecom",
        "operator_name": "广西电信",
        "results": results,
        "rows": rows,
        "summary": summary,
        "message": message,
    }


async def gx_get_ledger():
    """接口用途：读取广西电信报备台账。"""
    ledger = lg.load_ledger()
    files = []
    for entry in ledger.get("files", []):
        files.append({
            "文件名": entry.get("文件名", ""),
            "导入时间": entry.get("导入时间", ""),
            "首次导入时间": entry.get("首次导入时间", ""),
            "更新时间": entry.get("更新时间", ""),
            "批次入库时间": entry.get("批次入库时间", ""),
            "最近查询时间": entry.get("最近查询时间", ""),
            "明细数": len(entry.get("明细", [])),
            "明细": entry.get("明细", []),
        })
    return {
        "operator": "gx_telecom",
        "operator_name": "广西电信",
        "files": files,
        "summary": _overview(),
    }


async def gx_delete_ledger_file(filename: str):
    """接口用途：删除台账里的一个文件条目。

    同名导入被拦之后需要一个出口处理「传错了」的文件，
    否则那份错数据会永远留在台账里，既不能再传同名文件，也去不掉。
    """
    if not filename:
        raise HTTPException(status_code=400, detail="filename 不能为空。")
    removed = lg.delete_file_entry(filename)
    if not removed:
        raise HTTPException(status_code=404, detail=f"台账里没有文件「{filename}」。")
    return {
        "ok": True,
        "filename": filename,
        "summary": _overview(),
        "message": f"已从台账删除「{filename}」。",
    }
