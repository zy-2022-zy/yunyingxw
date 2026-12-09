"""广西电信引流报备页面的操作。

和集团实名页（``guangxi_telecom.page_ops``）是**同一个站点、同一个 Chrome**，
iframe 定位铁律、Bootstrap Table 三段结构、layer 弹层位置全都一样 ——
所以那套**通用工具直接复用**，本模块只写引流页特有的东西：

差异（实测，见 tools_probe/gx_probe_drainage.py）
------------------------------------------------
    维度        集团实名                        引流报备
    iframe      /linghang/minorport             /linghang/drainage
    导入按钮    importExcel()                   $.table.importExcel()
    搜索/重置   $.table.search() / $.form.reset()   相同
    时间字段    #startTime / #endTime           无 id，只能按 name
                name=params[begintime]          name=params[beginTime]  ← 大写 T
    pageSize    500                             10  ← 读全表的主要成本
    列数        13（去 checkbox 12）            20（去 checkbox 19）
    状态        校验状态 / 失败原因              状态 + 处理状态 + 审核意见
    跨页流转    有（校验 → 子端口审核）          无（状态都在这一页）

⚠️ 导入弹层的结构是**按集团实名推的**，引流页第一次真跑时要确认
（layer 弹层是否同样弹在 top、file input 是否同样 id=file）。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from playwright.async_api import Download, Frame, Page
from playwright.async_api import Error as PlaywrightError

from app.operators.guangxi_drainage import config as cfg
from app.operators.guangxi_drainage.ledger import TABLE_COLUMNS
from app.operators.guangxi_telecom.page_ops import (
    dismiss_result_dialog,
    find_content_frame,
    read_table_rows,
    read_total_count,
    save_downloads,
    switch_page,
)
from app.operators.guangxi_telecom.page_ops import wait_table_ready as _wait_table_ready

logger = logging.getLogger("gx_drainage.page")

#: 引流页面的 iframe 地址片段。
DRAINAGE_PATH = cfg.DRAINAGE_PATH

#: 引流页表格列（19 列，实测页面 20 列去掉 checkbox）。
DRAINAGE_COLUMNS: tuple[str, ...] = TABLE_COLUMNS

#: layer 3.x 弹层的定位。
#: ⚠️ 实测引流页的导入弹层在 **iframe 里**（集团实名是弹在最外层窗口 top），
#: 所以定位弹层内元素必须用 ``_wait_layer`` 返回的那个 scope，不能固定用 page。
LAYER_SELECTOR = ".layui-layer"
LAYER_FILE_INPUT = '.layui-layer input[type="file"]#file'
LAYER_CONFIRM_BUTTON = ".layui-layer-btn a.layui-layer-btn0"

#: 等表格刷新出来的最长时间（秒）。
TABLE_WAIT_SECONDS = cfg.TABLE_WAIT_SECONDS

#: 等导入 ajax 返回的最长时间（秒）。
IMPORT_RESPONSE_TIMEOUT = cfg.IMPORT_RESPONSE_TIMEOUT

#: 站点默认每页 10 行（实测 pageList 10/25/50）。
SITE_PAGE_SIZE = cfg.PAGE_SIZE

#: 我们希望调到的每页行数。站点 pageList 里最大是 50，先按 50 试
#: —— 再大后端可能不接受，反而拿不到数据。可用 env 覆盖。
TARGET_PAGE_SIZE = int(os.environ.get("GX_DRAINAGE_PAGE_SIZE", "50"))

#: 单次读全表最多翻多少页。pageSize=10 时 200 页只有 2000 条，
#: 调大 pageSize 失败后要靠这个兜底，所以给得宽一点。
MAX_PAGES = int(os.environ.get("GX_DRAINAGE_MAX_PAGES", "400"))


async def goto_drainage(page: Page) -> Frame:
    """确保可见 iframe 停在引流报备页面，返回该 frame。"""
    try:
        return await find_content_frame(page, DRAINAGE_PATH)
    except RuntimeError:
        return await switch_page(page, DRAINAGE_PATH)


async def wait_table_ready(frame: Frame, timeout: int = TABLE_WAIT_SECONDS) -> int:
    """等引流页表格加载完成，返回行数。"""
    return await _wait_table_ready(frame, timeout=timeout, columns=DRAINAGE_COLUMNS)


async def click_search(frame: Frame) -> None:
    """点「搜索」按钮（按 onclick 定位）。

    `a.btn-success` 在引流页命中 2 个（导入 / 添加），靠 class 必点错。

    点之前先清残留遮罩 —— 上一步如果弹过 layer 又没关干净，
    遮罩会挡住这个按钮，日志里只报 "intercepts pointer events"，
    看起来像定位错了，实际是遮罩没清。
    """
    button = frame.locator(cfg.SEARCH_BUTTON_SELECTOR).first
    await button.wait_for(state="visible", timeout=15_000)
    try:
        await button.click(timeout=8_000)
    except PlaywrightError as exc:
        if "intercepts pointer events" not in str(exc):
            raise
        logger.warning("搜索按钮被遮罩挡住，先清残留弹层再点：%s", str(exc)[:120])
        await force_clear_layers(frame.page)
        await asyncio.sleep(0.6)
        await button.click(timeout=15_000)
    logger.info("已点击搜索（引流报备）")
    await asyncio.sleep(1)


async def reset_search_form(frame: Frame) -> None:
    """调页面自己的 `$.form.reset()` 清空搜索条件。

    走函数调用比点按钮稳 —— 搜索区折叠时按钮可能不可见，函数调用不受影响。
    """
    await frame.evaluate(
        """(fn) => {
            try { (0, eval)(fn); return true; } catch (e) { return false; }
        }""",
        cfg.RESET_FN,
    )
    await asyncio.sleep(0.8)
    logger.info("已重置搜索表单（引流报备）")


async def fill_time_range(frame: Frame, begin: str, end: str) -> None:
    """填入库时间范围（begin / end 都是 `YYYY-MM-DD`）。

    ⚠️ 引流页的时间输入框**没有 id**（集团实名是 #startTime / #endTime），
    只能按 name 定位，而且 name 是 `params[beginTime]`（大写 T），
    和集团实名的 `params[begintime]`（小写 t）不一样 —— 写错大小写直接找不到元素。

    统一用纯日期：实测集团实名页上纯日期和「00:00:00~23:59:59」筛出来的结果
    完全一致，说明站点把结束日期当整天处理。引流页按同一套假设，
    第一次真跑时要复核。
    """
    start = frame.locator(cfg.START_TIME_SELECTOR).first
    end_input = frame.locator(cfg.END_TIME_SELECTOR).first
    await start.wait_for(state="visible", timeout=15_000)
    await end_input.wait_for(state="visible", timeout=15_000)
    await start.fill(begin)
    await end_input.fill(end)
    await asyncio.sleep(0.4)
    got_begin = await start.input_value()
    got_end = await end_input.input_value()
    if got_begin != begin or got_end != end:
        raise RuntimeError(
            f"时间填值没生效：期望 {begin!r}~{end!r}，实际 {got_begin!r}~{got_end!r}"
        )
    logger.info("已填入库时间范围：%s ~ %s", begin, end)


async def try_raise_page_size(frame: Frame, target: int = TARGET_PAGE_SIZE) -> int:
    """把 Bootstrap Table 的 pageSize 调大，减少翻页次数。

    引流页站点写死 pageSize=10，19 列宽表每页 10 条 —— 读 1000 条要翻 100 页，
    每页等 1.5s 就是两分半。所以先试着把 pageSize 调到 50（站点 pageList 的上限）。

    调大后必须**校验**：当前页行数不能超过 target，总条数不能变。
    后端不接受大 pageSize 时可能返回空表或报错 —— 那就回退到站点的 10，
    宁可慢也不能读错数据。

    返回实际生效的每页行数。
    """
    if target <= SITE_PAGE_SIZE:
        return SITE_PAGE_SIZE

    total_before = await read_total_count(frame)
    try:
        ok = await frame.evaluate(
            """(size) => {
                if (!window.jQuery) return false;
                const $t = jQuery('.fixed-table-body').closest('.bootstrap-table').find('table').first();
                if (!$t.length || typeof $t.bootstrapTable !== 'function') return false;
                try {
                    $t.bootstrapTable('refreshOptions', { pageSize: size, pageNumber: 1 });
                    return true;
                } catch (e) { return false; }
            }""",
            target,
        )
    except PlaywrightError:
        return SITE_PAGE_SIZE

    if not ok:
        logger.info("调大 pageSize 失败（找不到 bootstrapTable 实例），保持站点默认 %s", SITE_PAGE_SIZE)
        return SITE_PAGE_SIZE

    await asyncio.sleep(1.5)
    await wait_table_ready(frame)

    rows = await read_table_rows(frame, DRAINAGE_COLUMNS)
    total_after = await read_total_count(frame)

    # 总条数变了 = 后端把大 pageSize 当成了别的东西，回退
    if total_before and total_after and total_before != total_after:
        logger.warning(
            "调大 pageSize 后总条数从 %s 变成 %s，回退到 %s",
            total_before, total_after, SITE_PAGE_SIZE,
        )
        await _set_page_size(frame, SITE_PAGE_SIZE)
        return SITE_PAGE_SIZE

    if len(rows) > target:
        logger.warning("调大 pageSize 后当前页 %s 行超过 %s，回退", len(rows), target)
        await _set_page_size(frame, SITE_PAGE_SIZE)
        return SITE_PAGE_SIZE

    logger.info("pageSize 已调到 %s（当前页 %s 行，总数 %s）", target, len(rows), total_after)
    return target


async def _set_page_size(frame: Frame, size: int) -> None:
    """把 pageSize 设回指定值（回退用）。"""
    try:
        await frame.evaluate(
            """(size) => {
                const $t = jQuery('.fixed-table-body').closest('.bootstrap-table').find('table').first();
                if ($t.length && typeof $t.bootstrapTable === 'function') {
                    $t.bootstrapTable('refreshOptions', { pageSize: size, pageNumber: 1 });
                }
            }""",
            size,
        )
        await asyncio.sleep(1.5)
        await wait_table_ready(frame)
    except PlaywrightError as exc:
        logger.warning("回退 pageSize 失败：%s", exc)


async def read_all_rows(frame: Frame, max_pages: int = MAX_PAGES) -> list[dict[str, str]]:
    """读表格所有页的数据。

    先试着把 pageSize 调到 50（引流页站点默认只有 10），失败就按 10 硬翻。
    逐页累加，最后**按整行去重**（和上海移动一样：不能按子端口去重，端口会复用，
    而且引流业务同一个子端口还可能有多个模板）。
    """
    await try_raise_page_size(frame)

    all_rows: list[dict[str, str]] = []
    seen: set[tuple] = set()

    for page_no in range(1, max_pages + 1):
        rows = await read_table_rows(frame, DRAINAGE_COLUMNS)
        new_count = 0
        for row in rows:
            key = tuple(row.get(c, "") for c in DRAINAGE_COLUMNS)
            if key in seen:
                continue
            seen.add(key)
            all_rows.append(row)
            new_count += 1
        logger.info("第 %s 页读到 %s 行（新增 %s）", page_no, len(rows), new_count)

        total = await read_total_count(frame)
        if total and len(all_rows) >= total:
            logger.info("已读满 %s 条，停止翻页", total)
            break
        if not rows:
            break
        # 读到全是重复行说明翻页没生效（末页 / 按钮失效），别死循环
        if new_count == 0:
            logger.info("第 %s 页没有新行，停止翻页", page_no)
            break

        try:
            nxt = frame.locator(".fixed-table-pagination li.page-next:not(.disabled) a").first
            if not await nxt.count():
                logger.info("没有下一页，停止翻页")
                break
            await nxt.click()
        except PlaywrightError:
            break
        await asyncio.sleep(1.5)
        await wait_table_ready(frame)

    return all_rows


async def query_by_date(
    page: Page,
    begin: str,
    end: str,
    read_all: bool = True,
) -> list[dict[str, str]]:
    """按入库时间范围查一整天的记录。

    流程：切页面 → 重置表单 → 填时间 → 点搜索 → 读全表。

    读回来的行里可能混着**别的批次**（同一天别的导入），
    调用方必须再用「入库时间 + 子端口号（+ 模板名称）」筛出自己那批。
    """
    frame = await goto_drainage(page)

    await reset_search_form(frame)
    await fill_time_range(frame, begin, end)
    await click_search(frame)
    count = await wait_table_ready(frame)
    total = await read_total_count(frame)
    logger.info("引流报备：按 %s~%s 查到 %s 行（总数 %s）", begin, end, count, total)

    if read_all:
        return await read_all_rows(frame)
    return await read_table_rows(frame, DRAINAGE_COLUMNS)


async def collect_only(page: Page, read_all: bool = True) -> list[dict[str, str]]:
    """只搜索并读表格（不导入、不带时间条件），用于后续查状态。"""
    frame = await goto_drainage(page)
    await reset_search_form(frame)
    await click_search(frame)
    await wait_table_ready(frame)
    if read_all:
        return await read_all_rows(frame)
    return await read_table_rows(frame, DRAINAGE_COLUMNS)


async def click_import_button(frame: Frame) -> None:
    """点 iframe 里的「导入」按钮，弹出 layer 弹层。

    ⚠️ 引流页的 onclick 是 `$.table.importExcel()`，**不是**集团实名的 `importExcel()`。
    """
    button = frame.locator(cfg.IMPORT_BUTTON_SELECTOR).first
    await button.wait_for(state="visible", timeout=15_000)
    await button.click()
    logger.info("已点击导入按钮，等待弹层")


async def force_clear_layers(page: Page) -> int:
    """硬删 top + 所有 iframe 里残留的 layer 弹层和遮罩，返回删掉几个。

    为什么需要这个（实测踩坑）
    --------------------------
    集团实名那套 ``dismiss_result_dialog`` 靠 ``window.layer.closeAll()`` 收尾，
    但**引流页的 iframe 里 ``window.layer`` 不存在**（layer 是 top 窗口的全局对象，
    iframe 拿不到）→ ``closeAll()`` 静默无效，``layui-layer-shade`` 一直挂在
    iframe 上，挡住后面的「搜索」按钮。

    症状：点搜索超时，日志里是
    ``<div id="layui-layer-shade2" class="layui-layer-shade"> intercepts pointer events``
    —— 看起来像定位错了，其实是遮罩没清。

    所以引流走自己的收尾：先试 ``closeAll()``，不管有没有效，
    最后都把残留的 DOM 硬删掉。硬删只动 layer 自己的节点，不影响业务数据。
    """
    removed = 0
    frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
    for frame in frames:
        try:
            removed += await frame.evaluate(
                """() => {
                    let n = 0;
                    try { if (window.layer && window.layer.closeAll) window.layer.closeAll(); }
                    catch (e) { /* iframe 里可能没有 layer，忽略 */ }
                    for (const el of [...document.querySelectorAll(
                        '.layui-layer, .layui-layer-shade')]) {
                        el.remove();
                        n++;
                    }
                    return n;
                }"""
            )
        except PlaywrightError:
            continue
    if removed:
        logger.info("已硬清 %s 个残留弹层/遮罩", removed)
    return removed


async def _find_layer_scope(page: Page) -> Page | Frame:
    """定位导入弹层所在的那一层（iframe 或最外层窗口）。

    实测结论（和集团实名**相反**）
    ------------------------------
    集团实名的导入弹层是 ``top.layer.open`` 开的，在**最外层窗口**。
    引流报备的弹层实测在 **iframe 里**（``layui-layer4``，标题「导入引流报备数据」），
    用 ``page.locator('.layui-layer')`` 在 top 上找会**一个都找不到**。

    弹层内部的元素两页完全一样（实测）：``input#file`` / ``a.layui-layer-btn0``，
    所以只是「在哪一层找」的差别。

    这里先在可见的引流 iframe 里找，找不到再回 top 兜 —— 两边都兼容，
    站点以后改版把弹层挪到 top 也不用改代码。
    """
    try:
        frame = await find_content_frame(page, DRAINAGE_PATH)
    except RuntimeError:
        frame = None

    if frame is not None:
        try:
            if await frame.locator(LAYER_SELECTOR).count():
                return frame
        except PlaywrightError:
            pass

    if await page.locator(LAYER_SELECTOR).count():
        return page

    # 两边都没有：默认返回 frame，让后续 wait_for 给出明确超时
    return frame if frame is not None else page


async def _wait_layer(page: Page, timeout: int = 20_000) -> Page | Frame:
    """等导入弹层出现，返回它所在的那一层。"""
    deadline = asyncio.get_event_loop().time() + timeout / 1000
    last_scope: Page | Frame = page
    while asyncio.get_event_loop().time() < deadline:
        scope = await _find_layer_scope(page)
        last_scope = scope
        try:
            layer = scope.locator(LAYER_SELECTOR).first
            if await layer.count() and await layer.is_visible():
                logger.info(
                    "导入弹层已出现（在 %s）",
                    "iframe" if scope is not page else "最外层窗口",
                )
                return scope
        except PlaywrightError:
            pass
        await asyncio.sleep(0.4)
    raise RuntimeError(
        f"等了 {timeout / 1000:.0f} 秒没等到导入弹层（最后在 "
        f"{'iframe' if last_scope is not page else '最外层窗口'} 找过）。"
        "请确认页面已登录、没有被别的弹层挡住。"
    )


async def upload_and_submit(
    page: Page,
    file_path: Path,
) -> tuple[dict | None, list[Download]]:
    """在弹层里选文件并提交导入。

    同时接住两样东西：
    1. 导入 ajax 的响应（拿 code / msg / dwn）
    2. 站点自动下载的失败明细（`result.dwn` 触发，**不接就丢了失败信息**）

    返回 (响应 JSON 或 None, 下载对象列表)。

    ⚠️ 弹层在 **iframe 里**（和集团实名相反），所以文件框和确认按钮
    都必须在 ``_wait_layer`` 返回的那一层里定位 —— 在 top 上找会找不到。
    """
    if not file_path.is_file():
        raise FileNotFoundError(f"待导入文件不存在：{file_path}")
    suffix = file_path.suffix.lower()
    if suffix not in (".xls", ".xlsx"):
        raise ValueError(f"站点只接受 .xls / .xlsx，当前文件是 {suffix}")

    logger.info("准备导入文件：%s（%.1f KB）", file_path.name, file_path.stat().st_size / 1024)

    scope = await _wait_layer(page)

    downloads: list[Download] = []

    def _on_download(download: Download) -> None:
        logger.info("站点触发下载：%s", download.suggested_filename)
        downloads.append(download)

    page.on("download", _on_download)

    try:
        async with page.expect_response(
            lambda r: cfg.IMPORT_URL in r.url and r.request.method == "POST",
            timeout=IMPORT_RESPONSE_TIMEOUT * 1000,
        ) as resp_info:
            file_input = scope.locator(LAYER_FILE_INPUT).first
            await file_input.wait_for(state="attached", timeout=10_000)
            await file_input.set_input_files(str(file_path))
            logger.info("已选择文件")

            confirm = scope.locator(LAYER_CONFIRM_BUTTON).first
            await confirm.wait_for(state="visible", timeout=10_000)
            await confirm.click()
            logger.info("已提交导入，等待站点响应…")

        response = await resp_info.value
        try:
            payload = await response.json()
        except PlaywrightError:
            payload = {"code": None, "msg": (await response.text())[:500]}
        logger.info(
            "导入响应：code=%s msg=%s dwn=%s",
            payload.get("code"), payload.get("msg"), payload.get("dwn"),
        )
        return payload, downloads
    finally:
        page.remove_listener("download", _on_download)


def max_create_time(rows: list[dict[str, str]]) -> str:
    """取一批行里**最大**的入库时间（纯计算，同步）。

    抽出来是为了能脱离浏览器单测 —— 水位线算法错一次就会把
    站点的历史数据全塞进台账，必须有回归测试盯着。

    取最大值而不是第一行：引流页表格按入库时间**正序**，
    集团实名页是倒序，取最大值两边都对。
    """
    times = [
        str(r.get("入库时间") or "").strip()
        for r in rows
        if str(r.get("入库时间") or "").strip()
    ]
    if not times:
        return ""
    # `YYYY-MM-DD HH:MM:SS` 格式，字典序比较等价于时间比较
    return max(times)


async def read_watermark(frame: Frame, read_all: bool = True) -> str:
    """读表格里的**最大**入库时间，作为「导入前水位线」。

    ⚠️ 实测：引流页表格按入库时间**正序**排列（第一行是最旧的 2026-07-31），
    和集团实名页（倒序，第一行是最新）**相反**。

    所以这里取所有行里**最大**的入库时间，而不是第一行 ——
    靠「第一行是最新」这个假设取水位线，会拿到最旧那条，
    导致「入库时间 > 水位线」把站点上全部历史数据都当成本批新增
    （实测：上传 1 行，台账多了 3 条 7/8/9 月的历史记录）。

    ``read_all=True`` 时翻全表取最大值 —— 历史数据超过一页（pageSize=10）
    时，最新那条可能在最后一页，只看当前页会取到偏旧的值。
    """
    if read_all:
        rows = await read_all_rows(frame)
    else:
        rows = await read_table_rows(frame, DRAINAGE_COLUMNS)
    return max_create_time(rows)


def filter_new_rows(rows: list[dict[str, str]], watermark: str) -> list[dict[str, str]]:
    """按入库时间筛出本批新增的行（纯计算，同步）。

    水位线为空（导入前表格是空的）时，全部行都算新增。
    入库时间是 `YYYY-MM-DD HH:MM:SS` 格式，字典序比较等价于时间比较。

    ⚠️ 只能筛掉「比水位线旧」的记录，**挡不住同秒或更早导入的其它批次** ——
    所以 ``import_and_collect`` 里还有一道「新增条数 == 总数增量」的交叉校验。
    """
    if not watermark:
        return list(rows)
    return [r for r in rows if str(r.get("入库时间") or "").strip() > watermark]


async def import_and_collect(
    page: Page,
    file_path: Path,
    read_all: bool = True,
) -> tuple[list[dict[str, str]], dict]:
    """完整流程：记水位线 → 导入 → 关提示 → 搜索 → 读表格 → 筛本批新增。

    返回 (本批新增行, 导入结果)。导入结果里带：
        code / msg / dwn / 失败明细文件 / 读取行数 / 新增行数 / 校验结论
    """
    frame = await goto_drainage(page)

    # 上一轮操作可能留下没关干净的弹层，先清掉再读表格
    await force_clear_layers(page)

    # 导入前记水位线（表格最新一条的入库时间）和总数
    await reset_search_form(frame)
    await click_search(frame)
    await wait_table_ready(frame)
    watermark = await read_watermark(frame)
    total_before = await read_total_count(frame)
    logger.info("导入前：总数 %s，水位线 %r", total_before, watermark)

    await click_import_button(frame)
    payload, downloads = await upload_and_submit(page, file_path)

    # 站点会弹 alertSuccess/alertWarning/alertError，先关掉。
    # 先走实名那套（点确认按钮），再用硬清兜底 —— 引流 iframe 里没有 window.layer，
    # closeAll() 无效，遮罩会一直挂着挡住后面的「搜索」。
    await dismiss_result_dialog(page)
    await force_clear_layers(page)
    await asyncio.sleep(0.5)

    saved = await save_downloads(downloads, tag=file_path.stem)

    result = {
        "code": (payload or {}).get("code"),
        "msg": (payload or {}).get("msg", ""),
        "dwn": (payload or {}).get("dwn", ""),
        "失败明细文件": [str(p) for p in saved],
        "导入前总数": total_before,
        "水位线": watermark,
    }

    # 重新拿 frame：导入后站点会 refresh 表格，iframe 可能重新加载过
    frame = await find_content_frame(page, DRAINAGE_PATH)
    await force_clear_layers(page)
    await reset_search_form(frame)
    await click_search(frame)
    count = await wait_table_ready(frame)
    logger.info("搜索完成，当前页表格 %s 行", count)

    rows = await read_all_rows(frame) if read_all else await read_table_rows(frame, DRAINAGE_COLUMNS)
    total_after = await read_total_count(frame)
    new_rows = filter_new_rows(rows, watermark)

    result["导入后总数"] = total_after
    result["读取行数"] = len(rows)
    result["新增行数"] = len(new_rows)
    result["期望新增"] = max(total_after - total_before, 0)

    # 交叉校验：实际新增条数必须**严格等于**总数增量。
    # 对不上就说明水位线筛错了（漏了本批，或者把历史数据当成了本批）——
    # 这时**不能把数据写进台账**，否则台账里会混进站点的历史记录
    # （实测踩过：上传 1 行，台账多了 3 条 7/8/9 月的历史数据）。
    expected = result["期望新增"]
    if expected == 0:
        result["校验结论"] = (
            "导入后总数没变：站点可能没导进去，或这批数据全是重复记录被站点拒收。"
            "台账不登记，请人工到站点核对。"
        )
        result["可登记"] = False
        logger.warning(result["校验结论"])
    elif len(new_rows) != expected:
        result["校验结论"] = (
            f"校验不通过：按水位线筛出 {len(new_rows)} 行，但站点总数只涨了 {expected} 行。"
            "两者不一致，说明筛出来的不是本批数据（可能混入了历史记录，"
            "或同秒导入的记录被水位线漏掉）。台账不登记，请人工到站点核对。"
        )
        result["可登记"] = False
        result["筛出的入库时间"] = sorted(
            {str(r.get("入库时间") or "") for r in new_rows}
        )
        logger.warning(result["校验结论"])
    else:
        result["校验结论"] = f"正常：新增 {len(new_rows)} 行"
        result["可登记"] = True
        logger.info(result["校验结论"])

    return new_rows, result
