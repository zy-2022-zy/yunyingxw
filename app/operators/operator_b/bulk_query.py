"""上海移动：按审批状态批量导出结果，在本地匹配台账记录。

为什么不再逐条查页面
--------------------
业务页是 Element UI 虚拟滚动表格，按端口逐条查要走「分页 + 翻页 + 读 DOM」，
一条记录一次查询，几十条就要几十次。改成：按审批状态把整档结果导出成 xls，
再拿台账里的子端口号在本地匹配，一个档位一次查询。

导出链路（实测）
----------------
1. 选「接入地市」+「审批状态」，点「查询」，等表格加载完；
2. 点工具栏「导出」，弹出「导出」对话框，显示「条数 1 ~ N」；
3. 在对话框里再点「导出」，浏览器下载 `行业端口信息列表.xls`；
4. xls 是真 OLE2 格式，表头在第 2 行，`'同步集团时间` 带前导单引号。

注意：**必须先查询再导出**。没查询直接点导出，弹框条数为 0，
导出的文件只有表头没有数据。
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import xlrd
from playwright.async_api import Page

from app.operators.operator_b.flow import click_button, select_option
from app.operators.operator_b.ledger import REUSE_WINDOW_DAYS, _parse_time
from app.operators.operator_b.query import DEFAULT_CITY

#: 点「查询」后最多等多久（秒）。待审批档可能几千条，给宽一点。
QUERY_TIMEOUT = 300
#: 导出下载超时。导入失败档页面自己就慢，用户特别提示过。
EXPORT_TIMEOUT = 900
#: 按主端口分批导出时单批的超时。实测 2909 条 18 秒就下来了，
#: 给 5 分钟足够；再长说明这一批同样导不出来，早点降级比干等有用。
BATCH_TIMEOUT = 300
#: 单次导出的安全条数。实测 2909 条能导、5685 条导不出来，
#: 取 2500 留余量：这以内整档一次导完，超了才按主端口分批。
SAFE_EXPORT_ROWS = 2500
#: 轮询间隔。
POLL_INTERVAL = 1.5
#: 点「查询」后等「这一轮查询真的生效」的上限（秒）。
START_TIMEOUT = 30
#: 导出失败后的重试次数（不含首次）。站点偶发「下载失败」，
#: 重试一次多半就好；再多就是数据量本身的问题了，重试没意义。
EXPORT_RETRIES = 2
#: 页面提示里出现这些词，说明这次导出已经失败，不用再等文件。
FAILURE_HINTS = ("下载失败", "导出失败", "下载出错", "导出出错")


class ExportFailed(RuntimeError):
    """这次导出被站点判失败了（通常页面会弹「下载失败」）。"""

#: 导出表里用来定位表头的列名（表头在第 2 行，第 1 行为空）。
HEADER_PORT = "子主端口"
HEADER_UPLOAD_TIME = "上传时间"
HEADER_REJECT_REASON = "驳回原因"
HEADER_GROUP_TIME = "同步集团时间"
HEADER_GATEWAY_TIME = "同步网关时间"


def _text(value: Any) -> str:
    """单元格值转文本：整数形式的浮点去掉 .0，其余原样。"""
    if value is None:
        return ""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value).strip()


def _clean_header(value: Any) -> str:
    """清洗表头：去掉首尾空白和前导单引号（`'同步集团时间`）。"""
    return _text(value).lstrip("'").strip()


def locate_header(
    raw_rows: list[list[str]], scan_limit: int = 10
) -> tuple[int, list[str]]:
    """在前几行里找表头，返回（行号, 清洗后的列名）。

    表头不在第 1 行（实测第 1 行为空），所以以「子主端口」这一列为锚点定位。
    """
    for row_index, values in enumerate(raw_rows[:scan_limit]):
        cleaned = [_clean_header(v) for v in values]
        if HEADER_PORT in cleaned:
            return row_index, cleaned
    raise RuntimeError(f"导出结果里找不到表头（列名含「{HEADER_PORT}」）。")


def rows_to_dicts(
    raw_rows: list[list[str]], header_index: int, headers: list[str]
) -> list[dict[str, str]]:
    """表头之后的数据行，按列名映射成字典；整行为空的行丢掉。"""
    rows: list[dict[str, str]] = []
    for values in raw_rows[header_index + 1:]:
        item: dict[str, str] = {}
        for column, name in enumerate(headers):
            if not name or column >= len(values):
                continue
            item[name] = _text(values[column])
        if any(item.values()):
            rows.append(item)
    return rows


def parse_export_xls(path: str | Path) -> list[dict[str, str]]:
    """解析导出的 xls，返回按表头命名的行列表。"""
    book = xlrd.open_workbook(str(path))
    sheet = book.sheet_by_index(0)

    def cell_text(row_index: int, column: int) -> Any:
        """日期型单元格按文本还原，避免 _text 把它变成一串浮点。"""
        cell = sheet.cell(row_index, column)
        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                moment = xlrd.xldate.xldate_as_datetime(cell.value, book.datemode)
                return moment.strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, OverflowError):
                return cell.value
        return cell.value

    raw_rows = [
        [cell_text(row_index, column) for column in range(sheet.ncols)]
        for row_index in range(sheet.nrows)
    ]
    try:
        header_index, headers = locate_header(raw_rows)
    except RuntimeError as exc:
        raise RuntimeError(f"导出文件 {Path(path).name}：{exc}") from exc
    return rows_to_dicts(raw_rows, header_index, headers)


def index_by_port(rows: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    """按子端口号建索引，同一端口可能有多条历史记录。"""
    index: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        port = str(row.get(HEADER_PORT) or "").strip()
        if port:
            index.setdefault(port, []).append(row)
    return index


def pick_current_row(
    candidates: list[dict[str, str]],
    imported_at: str,
    window_days: int = REUSE_WINDOW_DAYS,
) -> dict[str, str] | None:
    """在同一端口的多条记录里挑「本次上报」那条。

    子端口号是阶段性复用的，导出里会带出历史记录。判定与台账原有口径一致：
    上传时间与本次上报时间相差不超过 window_days 天，取最接近的一条。
    上传时间为空的记录一律不采纳。
    """
    base = _parse_time(imported_at)
    if base is None:
        return None
    window = timedelta(days=window_days)
    best: dict[str, str] | None = None
    best_delta: timedelta | None = None
    for row in candidates:
        upload = _parse_time(row.get(HEADER_UPLOAD_TIME, ""))
        if upload is None:
            continue
        delta = abs(upload - base)
        if delta > window:
            continue
        if best_delta is None or delta < best_delta:
            best, best_delta = row, delta
    return best


def out_of_window_rows(
    candidates: list[dict[str, str]],
    imported_at: str,
    window_days: int = REUSE_WINDOW_DAYS,
) -> list[dict[str, str]]:
    """同一端口里落在时间窗外的历史记录，用来解释「为什么没命中」。"""
    base = _parse_time(imported_at)
    if base is None:
        return []
    window = timedelta(days=window_days)
    result = []
    for row in candidates:
        upload = _parse_time(row.get(HEADER_UPLOAD_TIME, ""))
        if upload is None or abs(upload - base) > window:
            result.append(row)
    return result


async def _pick_option(page: Page, placeholder: str, option: str) -> None:
    """按 placeholder 定位下拉并选中指定项（精确匹配文本）。"""
    box = page.locator(f'input.el-input__inner[placeholder="{placeholder}"]')
    if await box.count() < 1:
        raise RuntimeError(f"下拉 {placeholder} 未找到。")
    await box.first.click(timeout=15000)
    await asyncio.sleep(1.2)
    dropdown = page.locator(".el-select-dropdown:visible").last
    items = dropdown.locator(".el-select-dropdown__item")
    texts = [t.strip() for t in await items.all_inner_texts()]
    matched = [i for i, t in enumerate(texts) if t == option]
    if not matched:
        raise RuntimeError(
            f"下拉 {placeholder} 里没有选项「{option}」；现有：{texts[:10]}"
        )
    await items.nth(matched[0]).click(timeout=15000)
    await asyncio.sleep(1.0)


async def _page_state(page: Page) -> dict:
    """读分页总条数与加载遮罩状态。"""
    try:
        state = await page.evaluate(
            """() => {
                const el = document.querySelector('.el-pagination__total');
                const text = el ? el.innerText : '';
                const m = text.match(/共\\s*(\\d+)\\s*条/);
                const loading = [...document.querySelectorAll('.el-loading-mask')]
                    .some(mask => !!(mask.offsetWidth || mask.offsetHeight));
                return {total: m ? Number(m[1]) : -1, loading};
            }"""
        )
    except Exception:
        return {"total": -1, "loading": False}
    if not isinstance(state, dict):
        return {"total": -1, "loading": False}
    return state


async def _wait_rows_loaded(page: Page, timeout: int = QUERY_TIMEOUT,
                            previous: int | None = None) -> int:
    """等查询结果加载完，返回总条数。

    判定依据是分页文案「共 N 条」且加载遮罩消失——只看表格行数不可靠，
    虚拟滚动下 DOM 里可能一行都没有。

    previous 是点「查询」之前的总条数。**必须先等这一轮查询真的生效**：
    刚点完查询时，分页文案还是上一次的结果（常见是「共 0 条」），
    早先连续两次读到同一个数就当成结果，于是把「还没开始查」误判成
    「这一档没有数据」，整档直接跳过、连导出都没点。
    生效的迹象是加载遮罩出现过，或总条数相对 previous 变了。
    """
    deadline = asyncio.get_event_loop().time() + timeout

    started_at = asyncio.get_event_loop().time()
    started = False
    while asyncio.get_event_loop().time() - started_at < START_TIMEOUT:
        await asyncio.sleep(0.5)
        state = await _page_state(page)
        if state.get("loading"):
            started = True
            break
        total = int(state.get("total", -1))
        if previous is not None and total >= 0 and total != previous:
            started = True
            break
    if not started:
        # 没抓到加载遮罩也没看到条数变化：可能查询很快、或确实没有结果。
        # 给一个最短静默期，避免拿上一次的文案当结论。
        await asyncio.sleep(2)

    last_total = -1
    stable = 0
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(POLL_INTERVAL)
        state = await _page_state(page)
        total = int(state.get("total", -1))
        if total < 0 or state.get("loading"):
            stable = 0
            continue
        if total == last_total:
            stable += 1
        else:
            stable = 0
            last_total = total
        # 连续两次读到同一个总数，认为加载稳定。
        if stable >= 1:
            return total
    raise RuntimeError("等待查询结果超时。")


async def _wait_dialog_ready(page: Page, timeout: int = 60):
    """等「导出」对话框出现并且内容渲染出来（含「条数」）。"""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(1)
        info = await page.evaluate(
            """() => {
                const vis = el => !!(el.offsetWidth || el.offsetHeight
                                     || el.getClientRects().length);
                const dlg = [...document.querySelectorAll('.el-dialog')].find(
                    d => vis(d) && (d.querySelector('.el-dialog__title') || {})
                        .innerText === '导出');
                if (!dlg) return null;
                const body = dlg.querySelector('.el-dialog__body');
                return {text: (body ? body.innerText : '').trim()};
            }"""
        )
        if info and "条数" in info.get("text", ""):
            return info["text"].replace("\n", " ")
    raise RuntimeError("导出对话框没有出现（或内容为空）。")


async def _wait_new_file(page: Page, directory: Path, before: set[str],
                         timeout: int = EXPORT_TIMEOUT) -> Path | None:
    """等下载目录里出现新文件，并等它大小稳定。

    等待期间同步盯着页面提示：站点导出失败时不会留下任何文件，
    只在页面上弹一条「下载失败」就结束了。只等文件的话，
    这种失败要白等到超时才暴露——用户早就看见提示了，代码却看不见。
    """
    deadline = asyncio.get_event_loop().time() + timeout
    target: Path | None = None
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(POLL_INTERVAL)
        files = [p for p in directory.iterdir()
                 if p.name not in before and not p.name.endswith(".crdownload")]
        if files:
            target = files[0]
            break
        failure = await _page_failure(page)
        if failure:
            raise ExportFailed(failure)
    if target is None:
        return None
    previous = -1
    for _ in range(60):
        size = target.stat().st_size
        if size == previous and size > 0:
            break
        previous = size
        await asyncio.sleep(1)
    return target


async def _page_failure(page: Page) -> str:
    """页面上是否弹了「下载失败」一类的提示，有就返回原文。

    提示是站点自己的 toast（el-message / el-notification），
    几秒后自动消失，所以必须在等待循环里持续盯着，
    不能等下载超时了再去回头找。
    """
    try:
        texts = await page.evaluate(
            """() => {
                const visible = e => {
                    const s = getComputedStyle(e);
                    const r = e.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden'
                        && Number(s.opacity) > 0 && r.width > 0 && r.height > 0;
                };
                const nodes = [...document.querySelectorAll(
                    '.el-message, .el-notification, .el-message-box__message')];
                return nodes.filter(visible).map(e => (e.innerText || '').trim());
            }"""
        )
    except Exception:
        return ""
    for text in texts or []:
        if any(hint in text for hint in FAILURE_HINTS):
            return text
    return ""


async def _dialog_count(page: Page) -> str:
    """读导出弹框里的「条数 1 ~ N」，返回最后那个 N。"""
    try:
        text = await page.locator(".el-dialog:visible").filter(
            has_text="条数").first.inner_text(timeout=2000)
    except Exception:
        return ""
    # 「条数 1 ~ 1389」要取 1389，不是前面的 1。
    numbers = re.findall(r"[\d,]+", text)
    return numbers[-1].replace(",", "") if numbers else ""


async def _close_export_dialog(page: Page) -> None:
    """关掉导出弹框，别把页面留在遮罩层下面。"""
    try:
        await page.locator(
            ".el-dialog:visible .el-dialog__headerbtn"
        ).first.click(timeout=5000)
    except Exception:
        pass


async def _trigger_export(
    page: Page, download_dir: Path, trace: list[str] | None = None,
    timeout: int = EXPORT_TIMEOUT,
) -> Path | None:
    """点「导出」→ 弹框里再点「导出」→ 等文件落地。"""
    before = {p.name for p in download_dir.iterdir()}
    await page.get_by_role("button", name="导出", exact=True).click()
    await _wait_dialog_ready(page)
    if trace is not None:
        count = await _dialog_count(page)
        if count:
            trace.append(f"弹框条数={count}")
    dialog = page.locator(".el-dialog:visible").filter(has_text="条数").first
    await dialog.locator("button.btn_exp").click()
    return await _wait_new_file(page, download_dir, before, timeout=timeout)


async def _fill_ports(page: Page, main_port: str = "", sub_port: str = "") -> None:
    """填（或清空）主端口号、子端口号两个输入框。"""
    for placeholder, value in (("请输入主端口号", main_port),
                               ("请输入子端口号", sub_port)):
        box = page.locator(f'input.el-input__inner[placeholder="{placeholder}"]')
        if await box.count() < 1:
            raise RuntimeError(f"输入框 {placeholder} 未找到。")
        await box.first.fill(value)
    await asyncio.sleep(0.3)


async def query_total(
    page: Page,
    status: str,
    city: str = DEFAULT_CITY,
    main_port: str = "",
    sub_port: str = "",
    trace: list[str] | None = None,
) -> int:
    """选条件 → 点查询 → 返回这一档/这一批的总条数（不导出）。"""
    await _pick_option(page, "请选择接入地市", city)
    await _pick_option(page, "审批状态", status)
    await _fill_ports(page, main_port, sub_port)

    # 点查询前先记下当前条数：点完查询后分页文案还是上一次的结果，
    # 不记这一笔就没法区分「新结果就是 0 条」和「新结果还没回来」。
    pre_state = await _page_state(page)
    pre_total = int(pre_state.get("total", -1))

    await click_button(page, "查询")
    return await _wait_rows_loaded(
        page, previous=pre_total if pre_total >= 0 else None
    )


async def export_current(
    page: Page,
    download_dir: Path,
    trace: list[str] | None = None,
    timeout: int = EXPORT_TIMEOUT,
) -> list[dict[str, str]]:
    """把当前查询结果导出并解析（不重新查询）。"""
    download_dir.mkdir(parents=True, exist_ok=True)

    # 下载目录必须显式指定：CDP 接管的浏览器默认把文件丢到系统下载目录，
    # 混着用户自己的下载就没法判断哪个是这次的。
    cdp = await page.context.new_cdp_session(page)
    await cdp.send("Browser.setDownloadBehavior",
                   {"behavior": "allow", "downloadPath": str(download_dir)})

    path: Path | None = None
    last_error = ""
    for attempt in range(1, EXPORT_RETRIES + 2):
        try:
            path = await _trigger_export(page, download_dir, trace, timeout=timeout)
            if path is not None:
                break
            # 没等到文件也没看到失败提示：可能是这次导出悄无声息地没生成。
            last_error = "导出后没有拿到文件（等待超时）"
        except ExportFailed as exc:
            last_error = str(exc)
        except Exception as exc:  # 弹框没出来之类，重试一次比直接放弃划算
            last_error = f"{type(exc).__name__}: {exc}"
        if trace is not None:
            trace.append(f"第{attempt}次导出失败：{last_error[:60]}")
        await _close_export_dialog(page)
        if attempt <= EXPORT_RETRIES:
            await asyncio.sleep(2)

    # 无论成功与否都关掉弹框，别把页面留在遮罩层下面。
    await _close_export_dialog(page)

    if path is None:
        raise RuntimeError(
            f"导出失败（已重试 {EXPORT_RETRIES} 次）：{last_error or '未拿到文件'}"
        )

    rows = parse_export_xls(path)
    # 用过的文件删掉，避免下次 before 集合判断失误。
    try:
        os.remove(path)
    except OSError:
        pass
    return rows


async def export_once(
    page: Page,
    status: str,
    download_dir: Path,
    city: str = DEFAULT_CITY,
    trace: list[str] | None = None,
    main_port: str = "",
    sub_port: str = "",
    timeout: int = EXPORT_TIMEOUT,
) -> list[dict[str, str]]:
    """查一次并导出（query_total + export_current 的组合）。"""
    total = await query_total(
        page, status, city=city, main_port=main_port, sub_port=sub_port,
        trace=trace,
    )
    if total == 0:
        return []
    if trace is not None:
        scope = "全档" if not (main_port or sub_port) else (
            f"主端口{main_port}" if main_port else f"子端口{sub_port}")
        trace.append(f"{scope}查询条数={total}")
    return await export_current(page, download_dir, trace=trace, timeout=timeout)


async def export_bucket(
    page: Page,
    status: str,
    download_dir: Path,
    city: str = DEFAULT_CITY,
    trace: list[str] | None = None,
    main_ports: list[str] | None = None,
    ports_by_main: dict[str, list[str]] | None = None,
) -> list[dict[str, str]]:
    """按审批状态导出结果，返回解析后的行。

    先整档查一次拿条数，再决定怎么导
    ----------------------------------
    站点单次导出有量上限，实测同一档：

      · 待审批    1 条    → 直接导，秒回
      · 完成同步  5685 条 → 站点既不生成文件也不报错，卡到超时
      · 完成同步  2909 条 → 18 秒成功

    所以不按档位写死，按**实际条数**决定：条数在安全线内整档一次导完；
    超了才按主端口分批（每批再查再导）。这样「待审批」这种 1 条的档
    不会为了分批多查几次页面。

    某一批导不出来时，退到该主端口下的子端口逐个导。
    """
    download_dir.mkdir(parents=True, exist_ok=True)

    # 第一步：整档查一次，拿到本档总量。
    total = await query_total(page, status, city=city)
    if trace is not None:
        trace.append("整档查询条数=" + str(total))
    if total == 0:
        return []

    if total <= SAFE_EXPORT_ROWS or not main_ports:
        try:
            rows = await export_current(page, download_dir, trace=trace)
            if trace is not None:
                trace.append(f"{status}/整档:{len(rows)}行")
            return rows
        except Exception as exc:
            if not main_ports:
                raise
            if trace is not None:
                trace.append(f"{status}/整档导出失败，转分批：{str(exc)[:60]}")

    # 第二步：量大（或整档导不出来）→ 按主端口分批。
    rows: list[dict[str, str]] = []
    for main_port in main_ports:
        try:
            batch_total = await query_total(
                page, status, city=city, main_port=main_port
            )
            if trace is not None:
                trace.append(f"主端口{main_port}查询条数={batch_total}")
            if batch_total == 0:
                continue
            batch = await export_current(
                page, download_dir, trace=trace, timeout=BATCH_TIMEOUT
            )
            if trace is not None:
                trace.append(f"{status}/主端口{main_port}:{len(batch)}行")
            rows.extend(batch)
            continue
        except Exception as exc:
            if trace is not None:
                trace.append(f"{status}/主端口{main_port}导出失败：{str(exc)[:60]}")

        # 这一批还是导不出来：退到子端口逐个导，宁可多几次也别丢数据。
        candidates = [
            p for p in (ports_by_main or {}).get(main_port, []) if p
        ]
        if trace is not None:
            trace.append(f"{status}/主端口{main_port}降级子端口{len(candidates)}个")
        for sub_port in candidates:
            try:
                sub_total = await query_total(
                    page, status, city=city, main_port=main_port, sub_port=sub_port
                )
                if sub_total == 0:
                    continue
                one = await export_current(
                    page, download_dir, trace=trace, timeout=BATCH_TIMEOUT
                )
            except Exception:
                continue  # 单个子端口导不出来不影响其它端口
            rows.extend(one)

    return rows
