"""广西电信：集团实名页面的操作。

页面结构（只读探查得出，细节见 tools_probe/gx_勘察结果.py）
------------------------------------------------------------
外层 `/index` 只有一个 iframe，内容全在 iframe 里：

    iframe  src=/system/main          首页仪表盘
    iframe  src=/linghang/minorport   集团实名（点菜单后 iframe 跳转）

**所有元素操作都必须进 iframe**，在外层 document 上查是零结果。
左侧菜单在**外层**页面，class=`menuItem`。

表格是 Bootstrap Table，和上海移动资产系统同款三段结构
------------------------------------------------------
    table[0]  parent=fixed-table-header   **空的**（th=0）—— 不要在这里找表头
    table[1]  parent=fixed-table-body     13 个 th + 数据行  ← 读这个
    table[2]  parent=fixed-table-footer   页脚

表头实测（13 列，第 0 列是 checkbox 不取）：
    [0] bs-checkbox  [1] 所属主端口  [2] 用途  [3] 子端口号
    [4] 授权书开始时间  [5] 授权书结束时间  [6] 企业名称  [7] 子端口签名
    [8] 入网时间  [9] 校验状态  [10] 入库时间  [11] 失败原因  [12] 上传文件名

批次怎么认（实测纠正）
----------------------
**「上传文件名」这一列不是我们传上去的文件名**。实测取值：

    minorport_S892321819104772096.xlsx   120 条   ← 站点自己生成（minorport_ + 雪花 ID）
    -                                    3 条    ← 我们刚导入的这批，站点还没回填

所以「台账靠上传文件名和页面对齐」这个假设是错的（早期勘察时误判）。
真正能对齐批次的是**入库时间**：同一批导入的记录入库时间完全相同
（实测 3 条全是 `2026-12-08 17:44:26`），而且表格按入库时间**倒序**排列。

因此批次识别用「入库时间窗口」：
1. 导入前读表格第一行的入库时间（最新的那条）记为水位线
2. 导入后读全部记录，筛 `入库时间 > 水位线` 的就是本批新增
3. 交叉校验：新增条数应当等于（导入后总数 - 导入前总数），对不上要报警

注意不能按子端口号做差集 —— 端口会复用，同一子端口重复报备时差集会漏。

按钮定位（实测结论）
-------------------
`a.btn-success` 在这个页面上命中 **3 个**（导入 / 导出 / 添加），
`a.btn-primary` 只有搜索一个但不同页面可能有别的。
所以按钮一律按 `onclick` 精确定位，不靠 class：

    导入  a[onclick="importExcel()"]
    搜索  a[onclick="$.table.search()"]

导入流程（读页面 importExcel 源码得出）
--------------------------------------
1. 点 iframe 里的「导入」按钮（onclick=importExcel()）
2. `top.layer.open` 弹层 —— **坑：弹在最外层窗口（top），不在 iframe 里**
   layer 版本 3.1.1，DOM class 前缀 `layui-layer`
   内容是 `$('#importTpl').html()`：`<form enctype="multipart/form-data">`
   + `<input type="file" id="file" name="file"/>`
   按钮 `btn: ['导入', '取消']` → `.layui-layer-btn a.layui-layer-btn0`
3. 校验后缀必须 .xls / .xlsx
4. ajax POST `/linghang/minorport/import`，FormData
5. 返回 `{code, msg, dwn}`：
   - code == SUCCESS → `$.modal.alertSuccess(msg)` + `$.table.refresh()`
   - `dwn` 非空 → 站点**自动下载失败明细**（`common/download?fileName=...&delete=true`）
     **必须接住这个下载**，否则不知道哪些行失败
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

from playwright.async_api import Download, Frame, Page
from playwright.async_api import Error as PlaywrightError

from app.operators.guangxi_telecom import config as cfg
from app.operators.guangxi_telecom.ledger import TABLE_COLUMNS

logger = logging.getLogger("gx_telecom.page")

#: 集团实名页面的 iframe 地址片段。
MINORPORT_PATH = "/linghang/minorport"

#: 站点根地址，用于拼 iframe 的绝对地址。
SITE_ORIGIN = "https://sms.gxxcnet.cn"

#: 页面表格的 DOM 定位。表头和数据都在 fixed-table-body 那个 table 里。
TABLE_SELECTOR = ".fixed-table-body table"
TABLE_ROW_SELECTOR = ".fixed-table-body table tbody tr"

#: 按钮按 onclick 精确定位（class 在这个页面会撞车，见模块文档）。
IMPORT_BUTTON_SELECTOR = 'a[onclick="importExcel()"]'
SEARCH_BUTTON_SELECTOR = 'a[onclick="$.table.search()"]'
RESET_BUTTON_SELECTOR = 'a[onclick="$.form.reset()"]'

#: 入库时间筛选的两个输入框（表单字段实测，见 fill_time_range）。
START_TIME_SELECTOR = "#startTime"
END_TIME_SELECTOR = "#endTime"

#: layer 3.x 弹层的定位（弹在最外层窗口）。
LAYER_SELECTOR = ".layui-layer"
LAYER_FILE_INPUT = '.layui-layer input[type="file"]#file'
LAYER_CONFIRM_BUTTON = ".layui-layer-btn a.layui-layer-btn0"

#: 等表格刷新出来的最长时间（秒）。导入后站点要处理文件。
TABLE_WAIT_SECONDS = 60

#: 等导入 ajax 返回的最长时间（秒）。文件大时站点要算一会儿。
IMPORT_RESPONSE_TIMEOUT = 180

#: 单页行数上限（站点写死 500）。
PAGE_SIZE = 500

#: 失败明细下载的落地目录。
DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "gx_telecom_downloads"


async def find_content_frame(page: Page) -> Frame:
    """找到内容 iframe（站点内容都在里面）。

    iframe 的 src 会随菜单点击变化（/system/main → /linghang/minorport），
    所以这里只按「有 src 且不是 about:blank」找，不写死地址。
    """
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        url = frame.url or ""
        if url and url != "about:blank" and "gxxcnet.cn" in url:
            return frame
    raise RuntimeError(
        "没找到内容 iframe。请确认已登录，并且页面已经加载完成。"
    )


async def goto_minorport(page: Page) -> None:
    """确保 iframe 停在集团实名页面。

    不去点左侧菜单 —— 菜单在外层页面，点它要处理展开动画和同名项，
    直接让 iframe 导航更稳（效果等价于点菜单）。
    """
    frame = await find_content_frame(page)
    if MINORPORT_PATH in (frame.url or ""):
        return
    logger.info("iframe 不在集团实名页，导航过去：%s", MINORPORT_PATH)
    await frame.goto(f"{SITE_ORIGIN}{MINORPORT_PATH}", wait_until="domcontentloaded")
    await asyncio.sleep(2)


async def read_table_rows(frame: Frame) -> list[dict[str, str]]:
    """读表格当前页的所有数据行，按页面列名映射成字典。

    表头实测 13 列，第 0 列是 checkbox 所在的 td，跳过它之后
    正好对上 TABLE_COLUMNS 的 12 列。
    """
    rows = await frame.evaluate(
        """(columns) => {
            const trs = [...document.querySelectorAll('.fixed-table-body table tbody tr')];
            const out = [];
            for (const tr of trs) {
                // 「没有找到匹配的记录」这类占位行直接跳过
                const tds = [...tr.querySelectorAll('td')];
                if (tds.length < 3) continue;
                const cells = tds.map(td => (td.innerText || td.textContent || '').trim());
                // 第一列是 checkbox 所在的 td，跳过它
                const values = cells.slice(1);
                if (values.length < columns.length) continue;
                const row = {};
                columns.forEach((name, i) => { row[name] = values[i] || ''; });
                out.push(row);
            }
            return out;
        }""",
        list(TABLE_COLUMNS),
    )
    return rows or []


async def read_total_count(frame: Frame) -> int:
    """读分页条上的总记录数。用来判断要不要翻页。"""
    try:
        info = await frame.evaluate(
            """() => {
                const el = document.querySelector('.fixed-table-pagination .pagination-detail .pagination-info');
                return el ? el.innerText : '';
            }"""
        )
    except PlaywrightError:
        return 0
    if not info:
        return 0
    # 形如「第 1 到 500 条，共 5733 条记录」
    import re

    m = re.search(r"共\s*(\d+)\s*条", info)
    return int(m.group(1)) if m else 0


async def wait_table_ready(frame: Frame, timeout: int = TABLE_WAIT_SECONDS) -> int:
    """等表格加载完成，返回行数。

    Bootstrap Table 加载时会显示「正在努力加载数据中」，加载完才出数据行。
    连续两次读到的行数一样才算稳定（避免读到加载一半的数据）。
    """
    deadline = asyncio.get_event_loop().time() + timeout
    last_count = -1
    stable = 0
    while asyncio.get_event_loop().time() < deadline:
        try:
            rows = await read_table_rows(frame)
        except PlaywrightError:
            await asyncio.sleep(1)
            continue
        count = len(rows)
        if count == last_count:
            stable += 1
            if stable >= 2:
                return count
        else:
            stable = 0
            last_count = count
        await asyncio.sleep(1)
    return max(last_count, 0)


async def click_search(frame: Frame) -> None:
    """点页面上的「搜索」按钮（按 onclick 定位，不靠 class）。"""
    button = frame.locator(SEARCH_BUTTON_SELECTOR).first
    await button.wait_for(state="visible", timeout=15_000)
    await button.click()
    logger.info("已点击搜索")
    await asyncio.sleep(1)


async def reset_search_form(frame: Frame) -> None:
    """点「重置」清空搜索条件。

    每次筛选前都要先重置 —— 否则上一轮的条件会残留在表单里，
    和本轮条件叠加后筛出来的就不是想要的那批了。
    """
    button = frame.locator(RESET_BUTTON_SELECTOR).first
    await button.wait_for(state="visible", timeout=15_000)
    await button.click()
    await asyncio.sleep(0.8)
    logger.info("已重置搜索表单")


async def fill_time_range(frame: Frame, begin: str, end: str) -> None:
    """填入库时间范围（begin / end 都是 `YYYY-MM-DD`）。

    表单字段实测：
        #startTime  name=params[begintime]   「入库时间」开始
        #endTime    name=params[endtime]     「入库时间」结束

    两个 input 都**不是 readonly**，可以直接 fill。
    站点用的 laydate 控件（`lay-key` 属性）实测没加载出来，
    但填值 + 点搜索照样生效 —— 不用去点日历面板。

    格式实测：`2026-12-08` / `2026-12-08 00:00:00` / `2026/12/08` 三种都能筛出数据，
    且纯日期和「00:00:00~23:59:59」结果完全一致，说明站点把结束日期当整天处理。
    所以统一用纯日期 —— 不依赖站点怎么解析时分秒。
    """
    start = frame.locator(START_TIME_SELECTOR)
    end_input = frame.locator(END_TIME_SELECTOR)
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


async def query_by_date(
    page: Page,
    begin: str,
    end: str,
    read_all: bool = True,
) -> list[dict[str, str]]:
    """按入库时间范围查一整天的记录。

    流程：重置表单 → 填时间 → 点搜索 → 读全表。
    读回来的行里可能混着**别的批次**（同一天别的导入），
    调用方必须再用「入库时间 + 子端口号」双键筛出自己那批。
    """
    await goto_minorport(page)
    frame = await find_content_frame(page)

    await reset_search_form(frame)
    await fill_time_range(frame, begin, end)
    await click_search(frame)
    count = await wait_table_ready(frame)
    total = await read_total_count(frame)
    logger.info("按 %s~%s 查到 %s 行（总数 %s）", begin, end, count, total)

    return await read_all_rows(frame) if read_all else await read_table_rows(frame)


async def click_import_button(frame: Frame) -> None:
    """点 iframe 里的「导入」按钮，弹出 layer 弹层。"""
    button = frame.locator(IMPORT_BUTTON_SELECTOR).first
    await button.wait_for(state="visible", timeout=15_000)
    await button.click()
    logger.info("已点击导入按钮，等待弹层")


async def _wait_layer(page: Page, timeout: int = 20_000) -> None:
    """等 layer 弹层出现。

    弹层是 `top.layer.open` 开的，在**最外层窗口**（page 本身），不在 iframe 里。
    """
    layer = page.locator(LAYER_SELECTOR).first
    await layer.wait_for(state="visible", timeout=timeout)


async def upload_and_submit(
    page: Page,
    file_path: Path,
) -> tuple[dict | None, list[Download]]:
    """在弹层里选文件并提交导入。

    同时接住两样东西：
    1. 导入 ajax 的响应（拿 code / msg / dwn）
    2. 站点自动下载的失败明细（`result.dwn` 触发，**不接就丢了失败信息**）

    返回 (响应 JSON 或 None, 下载对象列表)。
    """
    if not file_path.is_file():
        raise FileNotFoundError(f"待导入文件不存在：{file_path}")
    suffix = file_path.suffix.lower()
    if suffix not in (".xls", ".xlsx"):
        raise ValueError(f"站点只接受 .xls / .xlsx，当前文件是 {suffix}")

    logger.info("准备导入文件：%s（%.1f KB）", file_path.name, file_path.stat().st_size / 1024)

    await _wait_layer(page)

    downloads: list[Download] = []

    def _on_download(download: Download) -> None:
        logger.info("站点触发下载：%s", download.suggested_filename)
        downloads.append(download)

    page.on("download", _on_download)

    # 导入 ajax 的地址（页面 table.options.importUrl，实测 /linghang/minorport/import）
    import_url = f"{MINORPORT_PATH}/import"

    try:
        async with page.expect_response(
            lambda r: import_url in r.url and r.request.method == "POST",
            timeout=IMPORT_RESPONSE_TIMEOUT * 1000,
        ) as resp_info:
            file_input = page.locator(LAYER_FILE_INPUT).first
            await file_input.wait_for(state="attached", timeout=10_000)
            await file_input.set_input_files(str(file_path))
            logger.info("已选择文件")

            confirm = page.locator(LAYER_CONFIRM_BUTTON).first
            await confirm.wait_for(state="visible", timeout=10_000)
            await confirm.click()
            logger.info("已提交导入，等待站点响应…")

        response = await resp_info.value
        try:
            payload = await response.json()
        except PlaywrightError:
            payload = {"code": None, "msg": (await response.text())[:500]}
        logger.info("导入响应：code=%s msg=%s dwn=%s",
                    payload.get("code"), payload.get("msg"), payload.get("dwn"))
        return payload, downloads
    finally:
        page.remove_listener("download", _on_download)


async def save_downloads(downloads: list[Download], tag: str = "") -> list[Path]:
    """把站点自动下载的失败明细落到本地，返回落地路径。"""
    if not downloads:
        return []
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    for dl in downloads:
        name = dl.suggested_filename or "下载文件.xlsx"
        target = DOWNLOAD_DIR / (f"{tag}_{name}" if tag else name)
        try:
            await dl.save_as(str(target))
            saved.append(target)
            logger.info("失败明细已保存：%s", target)
        except PlaywrightError as exc:
            logger.warning("保存下载文件失败：%s", exc)
    return saved


async def dismiss_result_dialog(page: Page, timeout: float = 10.0) -> int:
    """关掉导入成功后的提示弹框，返回关掉了几个。

    **实测坑**：弹层不在 top，在 **iframe 里**。
    `$.modal.alertSuccess` 是在 iframe 的脚本里调的，layer 就落在 iframe document 上，
    遮罩（`layui-layer-shade`）同样在 iframe 里 —— 它会挡住 iframe 内的「搜索」按钮，
    而且 top 上一个 layer 元素都没有，只在 top 找会完全找不到。

    所以这里 top 和 iframe 两个 document 都要扫。
    """
    frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
    closed = 0
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        clicked_any = False
        for frame in frames:
            try:
                # 有确认按钮就点
                btn = frame.locator(LAYER_CONFIRM_BUTTON).first
                if await btn.count() and await btn.is_visible():
                    await btn.click()
                    closed += 1
                    clicked_any = True
                    logger.info("已关闭提示弹框（frame=%s）", frame.url[:60] or "top")
                    await asyncio.sleep(0.6)
                    continue
                # 没有按钮但还挂着遮罩：直接关掉
                shade = frame.locator(".layui-layer-shade").first
                if await shade.count() and await shade.is_visible():
                    await frame.evaluate(
                        "() => { if (window.layer) window.layer.closeAll(); }"
                    )
                    clicked_any = True
                    logger.info("已关闭遮罩（frame=%s）", frame.url[:60] or "top")
                    await asyncio.sleep(0.6)
            except PlaywrightError:
                continue
        if not clicked_any:
            # 两个 document 都干净了才算真的关完
            total_layers = 0
            for frame in frames:
                try:
                    total_layers += await frame.locator(LAYER_SELECTOR).count()
                except PlaywrightError:
                    pass
            if total_layers == 0:
                return closed
        await asyncio.sleep(0.5)

    # 兜底：两个 document 都 closeAll
    for frame in frames:
        try:
            await frame.evaluate(
                "() => { if (window.layer && window.layer.closeAll) window.layer.closeAll(); }"
            )
        except PlaywrightError:
            pass
    logger.info("已用 layer.closeAll() 兜底关闭弹层")
    return closed


async def read_watermark(frame: Frame) -> str:
    """读表格第一行的入库时间，作为「导入前水位线」。

    表格按入库时间倒序，第一行就是最新那条。空表返回空串。
    """
    rows = await read_table_rows(frame)
    if not rows:
        return ""
    return str(rows[0].get("入库时间") or "").strip()


def filter_new_rows(
    rows: list[dict[str, str]],
    watermark: str,
) -> list[dict[str, str]]:
    """按入库时间筛出本批新增的行（纯计算，同步）。

    水位线为空（导入前表格是空的）时，全部行都算新增。
    入库时间是 `YYYY-MM-DD HH:MM:SS` 格式，字典序比较等价于时间比较。
    """
    if not watermark:
        return list(rows)
    return [
        r for r in rows
        if str(r.get("入库时间") or "").strip() > watermark
    ]


async def read_all_rows(frame: Frame, max_pages: int = 200) -> list[dict[str, str]]:
    """读表格所有页的数据（站点 pageSize=500，超过要翻页）。

    逐页累加，最后按整行去重（和上海移动一样：不能按子端口去重，端口会复用）。
    """
    all_rows: list[dict[str, str]] = []
    seen: set[tuple] = set()

    for page_no in range(1, max_pages + 1):
        rows = await read_table_rows(frame)
        new_count = 0
        for row in rows:
            key = tuple(row.get(c, "") for c in TABLE_COLUMNS)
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

        # 点「下一页」。最后一页或没有下一页时按钮是 disabled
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


async def import_and_collect(
    page: Page,
    file_path: Path,
    read_all: bool = True,
) -> tuple[list[dict[str, str]], dict]:
    """完整流程：记水位线 → 导入 → 关提示 → 搜索 → 读表格 → 筛本批新增。

    返回 (本批新增行, 导入结果)。导入结果里带：
        code / msg / dwn / 失败明细文件 / 读取行数 / 新增行数 / 校验结论
    """
    await goto_minorport(page)
    frame = await find_content_frame(page)

    # 导入前记水位线（表格最新一条的入库时间）和总数
    await click_search(frame)
    await wait_table_ready(frame)
    watermark = await read_watermark(frame)
    total_before = await read_total_count(frame)
    logger.info("导入前：总数 %s，水位线 %r", total_before, watermark)

    await click_import_button(frame)
    payload, downloads = await upload_and_submit(page, file_path)

    # 站点会弹 alertSuccess/alertWarning/alertError，先关掉（top + iframe 都扫）
    await dismiss_result_dialog(page)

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
    frame = await find_content_frame(page)
    await click_search(frame)
    count = await wait_table_ready(frame)
    logger.info("搜索完成，当前页表格 %s 行", count)

    rows = await read_all_rows(frame) if read_all else await read_table_rows(frame)
    total_after = await read_total_count(frame)
    new_rows = filter_new_rows(rows, watermark)

    result["导入后总数"] = total_after
    result["读取行数"] = len(rows)
    result["新增行数"] = len(new_rows)
    result["期望新增"] = max(total_after - total_before, 0)

    # 交叉校验：实际新增条数应当等于总数增量。对不上说明筛选漏了或读全了没读够
    expected = result["期望新增"]
    if expected and len(new_rows) != expected:
        result["校验结论"] = (
            f"警告：新增 {len(new_rows)} 行，但总数只涨了 {expected}。"
            "可能有同秒导入的记录被水位线漏掉，请人工核对。"
        )
        logger.warning(result["校验结论"])
    elif expected == 0:
        result["校验结论"] = "警告：导入后总数没变，导入可能没生效"
        logger.warning(result["校验结论"])
    else:
        result["校验结论"] = f"正常：新增 {len(new_rows)} 行"
        logger.info(result["校验结论"])

    return new_rows, result


async def collect_only(page: Page, read_all: bool = True) -> list[dict[str, str]]:
    """只搜索并读表格（不导入），用于后续查状态。"""
    await goto_minorport(page)
    frame = await find_content_frame(page)
    await click_search(frame)
    await wait_table_ready(frame)
    return await read_all_rows(frame) if read_all else await read_table_rows(frame)
