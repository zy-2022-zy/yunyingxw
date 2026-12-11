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

单次导出量：有个说不清但确实存在的上限
--------------------------------------
实测（渠道管理部，2026-12-07）：

  · 4751 条（1.2MB）→ 28 秒成功，反复成功
  · 5685 条（1.9MB）→ 成功
  · 6372 条          → 弹框条数显示正确，但连等两次各 300 秒都不出文件、无提示

也就是说阈值在 5685 与 6372 之间，站点没有告诉我们任何原因（页面连提示都没有）。
另外早期认为「2909 条以上就不行」是**误判**，真因是：

**只要导出期间另有一个 Playwright 客户端接入同一个 Chrome（哪怕只读一眼页面
再 browser.close()），`Browser.setDownloadBehavior` 就会被重置**，文件落到
Chrome 默认下载目录（`%USERPROFILE%\\Downloads`），而我们的轮询还盯着自己
那个临时目录 → 判「等了 N 秒没有文件」→ 误以为数据量大导不出来。
现在改成两处目录都扫（见 download_search_dirs），这个坑填上了。

优先调用门户导出方法按行分片，每一片落盘后校验条数。分片不通时，
沿用导出弹框，并根据条数与台账可用的端口条件选择整档、主端口或子端口导出。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import xlrd
from playwright.async_api import Page

from app.operators.operator_b.flow import click_button
from app.operators.operator_b.ledger import REUSE_WINDOW_DAYS, _parse_time
from app.operators.operator_b.query import DEFAULT_CITY

logger = logging.getLogger("sh_mobile.export")

#: 点「查询」后最多等多久（秒）。待审批档可能几千条，给宽一点。
QUERY_TIMEOUT = 300
#: 兜底导出超时：这一层**没有下探余地**时（比如台账缺主端口、或已经是最细的子端口）
#: 才用这个值，多等一会总比直接判死好。
EXPORT_TIMEOUT = 600
#: 分层导出时**每一次尝试**的超时（还有下一级可下探时用这个）。
#: 实测 4754 条整批导出 28 秒就下来，给 150 秒已有 5 倍余量。
SCOPE_TIMEOUT = 150
#: 单次导出的安全条数（老的三级下探判据，保留给兜底路径用）。
#: 实测（渠道管理部，2026-12-07）：
#:   · 4751 条（1.2MB）→ 28 秒成功，反复成功
#:   · 5685 条（1.9MB）→ 成功（磁盘上那份 1885696 字节的文件解析出 5685 行）
#:   · 6372 条          → 连续两次各等 300 秒，不出文件
#: 站点确实在 5685~6372 之间卡壳，但每次卡多少没有规律，靠猜阈值不靠谱，
#: 所以主路径改成按行分片（见 EXPORT_SLICE_ROWS），这里只作兜底。
SAFE_EXPORT_ROWS = 6000
#: 分片导出：每次只让站点导出这么多行。
#:
#: 站点自己的导出弹框就是分块的（agentIndustrySMSPort.html 第 1748~1759 行）：
#:     <el-row v-for="index of indexCount">
#:       条数 {{(index-1)*10000+1}} ~ {{index===indexCount ? total : index*10000}}
#:       <button @click="exportAgentExcelData(index, index===indexCount?remainder:10000)">
#: 即它把结果按 10000 行一块、每块一个「导出」按钮。也就是说 page/pageSize
#: 就是分页参数（page 从 1 开始），我们完全可以直接按自己的节奏切。
#:
#: 取 3000 而不是 10000：单批越小，站点生成文件越快、越不容易触发那个
#: 说不清的卡死；3000 也远低于 5685 这个已验证成功的尺寸。
EXPORT_SLICE_ROWS = 3000
#: 单片等待超时（秒）。站点对 isOpen=1 的账号会先加盲水印、每 3 秒轮询一次
#: 最多 20 次（60 秒）才给下载，所以不能给太紧。
SLICE_TIMEOUT = 240
#: 单片失败后的重试次数（不含首次）。
SLICE_RETRIES = 2
#: 轮询间隔。
POLL_INTERVAL = 1.5
#: 点「查询」后的起点轮询间隔（秒）。查询走缓存时加载遮罩只闪几百毫秒，
#: 间隔太大会完全错过，就只能靠别的迹象判「查询已生效」。
START_POLL = 0.15
#: 点「查询」后等「这一轮查询真的生效」的上限（秒）。
START_TIMEOUT = 30
#: 导出失败后的重试次数（不含首次）。只对「站点明确报下载失败」这种偶发失败重试；
#: 静默超时最多再试 SILENT_RETRIES 次（多半是环境抖动，比如同时有别的
#: 自动化工具接入浏览器），还不行就降级。
EXPORT_RETRIES = 2
#: 静默超时（没文件也没提示）的重试次数。
SILENT_RETRIES = 1
#: 子端口逐个导的总时间预算（秒）。25 个端口若个个卡满超时会把任务拖到小时级，
#: 超预算就停手，没导到的记录保持原状态，下次查询再补。
SUBPORT_BUDGET = 900
#: 连续这么多个子端口都导不出来，判定站点整体不可用，停止下探。
SUBPORT_FAIL_LIMIT = 3
#: 页面提示里出现这些词，说明这次导出已经失败，不用再等文件。
FAILURE_HINTS = ("下载失败", "导出失败", "下载出错", "导出出错")


class ExportFailed(RuntimeError):
    """这次导出被站点判失败了（通常页面会弹「下载失败」）。"""


class ExportTimeout(RuntimeError):
    """等不到文件，页面也没有任何提示——多半是这一批数据量超过站点上限。"""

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
    # 已经是这个值就不再点一遍。降到子端口逐个导时要查几十次，
    # 每查一次都点两轮下拉（各等 1 秒多）纯属浪费；条件本来就没变。
    current = ""
    try:
        current = (await box.first.input_value() or "").strip()
    except Exception:  # 读不到就当没选，走正常流程
        current = ""
    if current and current == option:
        return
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
    """读分页总条数、加载遮罩状态、首行指纹。"""
    try:
        state = await page.evaluate(
            """() => {
                const el = document.querySelector('.el-pagination__total');
                const text = el ? el.innerText : '';
                const m = text.match(/共\\s*(\\d+)\\s*条/);
                const loading = [...document.querySelectorAll('.el-loading-mask')]
                    .some(mask => !!(mask.offsetWidth || mask.offsetHeight));
                // 首行指纹：条数不变时靠它判断结果真的换了一批。
                // 逐个查子端口时每个端口常常都只有 1 条，光看条数看不出变化，
                // 会白等到 START_TIMEOUT 才往下走——一个端口多花 30 秒。
                const body = document.querySelector('.el-table__body-wrapper');
                let sig = '';
                if (body) {
                    const row = body.querySelector('tbody tr');
                    if (row) sig = (row.innerText || '').replace(/\\s+/g, '').slice(0, 80);
                }
                return {total: m ? Number(m[1]) : -1, loading, sig};
            }"""
        )
    except Exception:
        return {"total": -1, "loading": False, "sig": ""}
    if not isinstance(state, dict):
        return {"total": -1, "loading": False, "sig": ""}
    return state


async def _wait_rows_loaded(page: Page, timeout: int = QUERY_TIMEOUT,
                            previous: int | None = None,
                            previous_sig: str | None = None) -> int:
    """等查询结果加载完，返回总条数。

    判定依据是分页文案「共 N 条」且加载遮罩消失——只看表格行数不可靠，
    虚拟滚动下 DOM 里可能一行都没有。

    previous / previous_sig 是点「查询」之前的总条数与首行指纹。
    **必须先等这一轮查询真的生效**：刚点完查询时，分页文案还是上一次的结果
    （常见是「共 0 条」），早先连续两次读到同一个数就当成结果，于是把
    「还没开始查」误判成「这一档没有数据」，整档直接跳过、连导出都没点。
    生效的迹象有三个，命中任意一个即可：加载遮罩出现过、总条数变了、
    首行内容变了。
    """
    deadline = asyncio.get_event_loop().time() + timeout

    started_at = asyncio.get_event_loop().time()
    started = False
    # 起点轮询要密：查询命中缓存时遮罩只闪几百毫秒，0.5 秒一次会错过。
    while asyncio.get_event_loop().time() - started_at < START_TIMEOUT:
        await asyncio.sleep(START_POLL)
        state = await _page_state(page)
        if state.get("loading"):
            started = True
            break
        total = int(state.get("total", -1))
        if previous is not None and total >= 0 and total != previous:
            started = True
            break
        sig = str(state.get("sig") or "")
        if previous_sig and sig and sig != previous_sig:
            started = True
            break
    if not started:
        # 没抓到加载遮罩也没看到条数/内容变化：可能查询很快、或确实没有结果。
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


def download_search_dirs(primary: Path) -> list[Path]:
    """找导出文件时要扫的目录：先我们指定的，再兜底浏览器默认下载目录。

    为什么必须多看一个目录
    ----------------------
    `Browser.setDownloadBehavior` 是**浏览器级**的设置。只要有第二个 Playwright
    客户端接入过同一个 Chrome（哪怕只是打开页面读一眼，然后 browser.close()），
    它就会把这个设置重置掉，之后导出成功的文件会落到 Chrome 默认下载目录
    （`%USERPROFILE%\\Downloads`）里，而我们的轮询还盯着自己那个临时目录。

    结果就是：导出其实成功了，代码却判「等了 N 秒没有文件」，然后降级重试、
    白等十几分钟——早期「站点单次导出超过 2909 条就导不出来」的错误结论，
    就是这么来的（实测 4754 条 28 秒、5685 条也能正常导出）。

    所以两边都扫：正常情况下文件在自己目录里；有别的客户端插过手时在默认目录里。
    """
    dirs = [primary]
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    for name in ("Downloads", "下载"):
        candidate = home / name
        try:
            if candidate.is_dir() and candidate.resolve() != primary.resolve():
                dirs.append(candidate)
        except OSError:
            continue
    return dirs


def snapshot_dirs(dirs: list[Path]) -> dict[Path, set[str]]:
    """记下各目录里已有哪些文件，用来分辨「这次新出现的」。"""
    out: dict[Path, set[str]] = {}
    for directory in dirs:
        try:
            out[directory] = {p.name for p in directory.iterdir()}
        except OSError:
            out[directory] = set()
    return out


def new_files(dirs: list[Path], before: dict[Path, set[str]]) -> list[Path]:
    """各目录里新出现的、已经下载完的文件（跳过 .crdownload 半成品）。"""
    found: list[Path] = []
    for index, directory in enumerate(dirs):
        try:
            names = {p.name for p in directory.iterdir()}
        except OSError:
            continue
        for name in sorted(names - before.get(directory, set())):
            if not name.lower().endswith(".xls"):
                continue
            if index and not re.fullmatch(r"行业端口信息列表(?:\s*\(\d+\))?\.xls", name, re.I):
                continue
            path = directory / name
            try:
                if path.is_file():
                    found.append(path)
            except OSError:
                continue
    return found


async def _wait_new_file(page: Page, directories: list[Path],
                         before: dict[Path, set[str]],
                         timeout: int = EXPORT_TIMEOUT) -> Path | None:
    """等导出文件出现，并等它大小稳定。

    directories 里每个目录都会扫（见 download_search_dirs 的说明）。

    等待期间同步盯着页面提示：站点导出失败时不会留下任何文件，
    只在页面上弹一条「下载失败」就结束了。只等文件的话，
    这种失败要白等到超时才暴露——用户早就看见提示了，代码却看不见。
    """
    started_at = asyncio.get_event_loop().time()
    deadline = started_at + timeout
    target: Path | None = None
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(POLL_INTERVAL)
        files = new_files(directories, before)
        if files:
            target = max(files, key=lambda p: p.stat().st_mtime)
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
    dirs = download_search_dirs(download_dir)
    before = snapshot_dirs(dirs)
    await page.get_by_role("button", name="导出", exact=True).click()
    await _wait_dialog_ready(page)
    if trace is not None:
        count = await _dialog_count(page)
        if count:
            trace.append(f"弹框条数={count}")
    dialog = page.locator(".el-dialog:visible").filter(has_text="条数").first
    await dialog.locator("button.btn_exp").click()
    return await _wait_new_file(page, dirs, before, timeout=timeout)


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

    # 点查询前先记下当前条数与首行指纹：点完查询后分页文案还是上一次的结果，
    # 不记这一笔就没法区分「新结果就是 0 条」和「新结果还没回来」。
    pre_state = await _page_state(page)
    pre_total = int(pre_state.get("total", -1))
    pre_sig = str(pre_state.get("sig") or "")

    await click_button(page, "查询")
    return await _wait_rows_loaded(
        page,
        previous=pre_total if pre_total >= 0 else None,
        previous_sig=pre_sig or None,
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
    timed_out = False
    silent_tries = 0
    for attempt in range(1, EXPORT_RETRIES + 2):
        timed_out = False
        try:
            path = await _trigger_export(page, download_dir, trace, timeout=timeout)
            if path is not None:
                break
            # 没等到文件，页面也没弹任何提示。多半不是「数据量大到导不出来」，
            # 而是环境抖了一下（比如同时有别的自动化工具接入浏览器，把下载
            # 目录重置了）。先按 SILENT_RETRIES 再试一次，别急着降级。
            last_error = f"等了 {timeout} 秒没有文件，页面也没有失败提示"
            timed_out = True
            silent_tries += 1
        except ExportFailed as exc:
            # 站点明确报「下载失败」：偶发抖动，重试有机会成功。
            last_error = str(exc)
        except Exception as exc:  # 弹框没出来之类，重试一次比直接放弃划算
            last_error = f"{type(exc).__name__}: {exc}"
        if trace is not None:
            trace.append(f"第{attempt}次导出失败：{last_error[:60]}")
        await _close_export_dialog(page)
        if timed_out and silent_tries > SILENT_RETRIES:
            break
        if attempt <= EXPORT_RETRIES:
            await asyncio.sleep(2)

    # 无论成功与否都关掉弹框，别把页面留在遮罩层下面。
    await _close_export_dialog(page)

    if path is None:
        if timed_out:
            raise ExportTimeout(f"导出无响应：{last_error}")
        raise RuntimeError(
            f"导出失败（已重试 {EXPORT_RETRIES} 次）：{last_error or '未拿到文件'}"
        )

    rows = parse_export_xls(path)
    # 只清理本任务专用目录内的文件。默认下载目录可能由其他浏览器共用。
    if path.parent == download_dir:
        try:
            path.unlink()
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


def _secs(start: float) -> str:
    """从 start 到现在的耗时，写进轨迹里看每步花了多久。"""
    return f"{asyncio.get_event_loop().time() - start:.1f}s"


async def _call_export_method(page: Page, page_index: int, page_size: int) -> None:
    """直接调站点自己的导出方法，只把 page/pageSize 换成我们的切片参数。

    为什么不用「点弹框里那个导出按钮」：
    按钮的点击参数写死在模板里——`exportAgentExcelData(index, 这块行数)`，
    一块就是 10000 行，我们没法让它只导 3000 行。但方法本身接受任意
    page/pageSize，直接调等价于点按钮，还顺带复用了站点自己的分支逻辑
    （isOpen=1 时先加水印再下载、isOpen=0 时直接下载 iframe）。
    """
    await page.evaluate(
        """([index, size]) => {
            const root = document.querySelector('#app');
            const vm = root && root.__vue__;
            if (!vm || typeof vm.exportAgentExcelData !== 'function') {
                throw new Error('页面上找不到导出方法 exportAgentExcelData');
            }
            vm.exportAgentExcelData(index, size);
        }""",
        [page_index, page_size],
    )


async def export_sliced(
    page: Page,
    download_dir: Path,
    total: int,
    trace: list[str] | None = None,
    slice_rows: int | None = None,
) -> list[dict[str, str]]:
    """按行把整个结果集切成若干片，一片一个文件，最后合并。

    站点单批导出会莫名其妙卡死（5685 能导、6372 导不出，且没有提示），
    与其猜阈值，不如自己切：`page` 是页号（1 基），`pageSize` 是每页行数，
    实测 page=1&pageSize=100 拿回正好 100 行、page=2&pageSize=100 接着往下，
    说明它就是普通分页，可以按任意粒度取。

    关键细节
    --------
    · **每片都用同一个 pageSize**。分页偏移是按 pageSize 算的
      （offset = (page-1) * pageSize），最后一片如果传「剩余行数」，
      偏移就会算错、抓回错行。传固定值，让服务端自己截断即可。
    · 每片下载到的文件**先落到 chunk_dir 留着**，再解析合并。
      这样某一片失败重试时，前面已经拿下来的片不用重导。
    · 合并时按整行去重（子端口号会复用，同一端口多条历史是正常的，
      所以不能按端口去重，只能去完全相同的行）。
    """
    if total <= 0:
        return []
    if slice_rows is None:
        slice_rows = int(os.environ.get("SH_MOBILE_EXPORT_SLICE", str(EXPORT_SLICE_ROWS)))
    if slice_rows < 1:
        raise ValueError("分片导出的每片行数必须大于零。")

    download_dir.mkdir(parents=True, exist_ok=True)
    chunk_dir = Path(tempfile.mkdtemp(prefix="chunks-", dir=download_dir))
    dirs = download_search_dirs(download_dir)

    # 下载目录必须显式指定：CDP 接管的浏览器默认把文件丢到系统下载目录。
    cdp = await page.context.new_cdp_session(page)
    await cdp.send("Browser.setDownloadBehavior",
                   {"behavior": "allow", "downloadPath": str(download_dir)})

    pages = -(-total // slice_rows)  # 向上取整
    merged: list[dict[str, str]] = []
    seen: set[tuple] = set()
    logger.info("分片导出开始：整档 %s 行，每片 %s 行，共 %s 片",
                total, slice_rows, pages)

    for index in range(1, pages + 1):
        started = asyncio.get_event_loop().time()
        expected_rows = min(slice_rows, total - (index - 1) * slice_rows)
        last_error = ""
        chunk_rows = None

        for attempt in range(1, SLICE_RETRIES + 2):
            try:
                before = snapshot_dirs(dirs)
                await _call_export_method(page, index, slice_rows)
                path = await _wait_new_file(page, dirs, before, timeout=SLICE_TIMEOUT)
                if path is None:
                    raise ExportTimeout(f"等了 {SLICE_TIMEOUT} 秒没有文件")
                saved = chunk_dir / f"切片{index:02d}-尝试{attempt}.xls"
                if path.parent == download_dir:
                    path.replace(saved)
                else:
                    # 系统下载目录可能由其他浏览器共用，保留其中的原文件。
                    shutil.copy2(path, saved)
                rows = parse_export_xls(saved)
                if len(rows) != expected_rows:
                    raise ExportFailed(f"预计 {expected_rows} 行，实际导出 {len(rows)} 行")
                chunk_rows = rows
                break
            except ExportFailed as exc:
                last_error = str(exc)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("第 %s/%s 片第 %s 次失败：%s", index, pages, attempt, last_error)
            if trace is not None:
                trace.append(f"第{index}片第{attempt}次失败：{last_error[:50]}")
            await asyncio.sleep(2)

        if chunk_rows is None:
            raise ExportTimeout(
                f"第 {index}/{pages} 片（每片{slice_rows}行）导不出来：{last_error}"
            )

        added = 0
        for row in chunk_rows:
            key = tuple(sorted(row.items()))
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)
            added += 1

        logger.info("第 %s/%s 片完成：%s 行（去重后新增 %s），累计 %s 行，耗时 %s",
                    index, pages, len(chunk_rows), added, len(merged), _secs(started))
        if trace is not None:
            trace.append(
                f"第{index}/{pages}片:{len(chunk_rows)}行（新增{added}）{_secs(started)}"
            )

    logger.info("分片导出结束：整档 %s 行，合并后 %s 行，切片文件在 %s",
                total, len(merged), chunk_dir)

    if trace is not None:
        trace.append(f"分片合并后{len(merged)}行（整档{total}行，{pages}片）")
    return merged


async def _export_by_sub_ports(
    page: Page,
    status: str,
    city: str,
    main_port: str,
    sub_ports: list[str],
    download_dir: Path,
    trace: list[str] | None = None,
    on_stage=None,
) -> list[dict[str, str]]:
    """逐个（主端口, 子端口）查询并导出。

    这一层是最细粒度，结果集只有几条到几十条，导出几秒就回。
    但它要查几十次，所以必须自带刹车：

      · 总耗时超过 SUBPORT_BUDGET 就停手；
      · 连续 SUBPORT_FAIL_LIMIT 个子端口都失败，说明站点整体不可用，也停手。

    停下来没导到的记录不会丢——状态保持原样，下次查询再补。
    让一次查询卡成小时级才是真丢人。
    """
    total_subs = len(sub_ports)
    if total_subs == 0:
        return []

    deadline = asyncio.get_event_loop().time() + SUBPORT_BUDGET
    rows: list[dict[str, str]] = []
    consecutive_fails = 0
    for index, sub_port in enumerate(sub_ports, start=1):
        if asyncio.get_event_loop().time() >= deadline:
            if trace is not None:
                trace.append(
                    f"子端口导出超预算{SUBPORT_BUDGET}秒，剩{total_subs - index + 1}个未导"
                )
            break
        if on_stage:
            on_stage(f"逐个导出「{status}」子端口（{index}/{total_subs}）")
        started = asyncio.get_event_loop().time()
        try:
            sub_total = await query_total(
                page, status, city=city, main_port=main_port, sub_port=sub_port
            )
            if sub_total == 0:
                consecutive_fails = 0
                if trace is not None:
                    trace.append(f"子端口{sub_port}:0条 {_secs(started)}")
                continue
            # 最细一层没有下探余地，多给点耐心。
            one = await export_current(
                page, download_dir, trace=trace, timeout=EXPORT_TIMEOUT
            )
        except Exception as exc:
            consecutive_fails += 1
            if trace is not None:
                trace.append(
                    f"子端口{sub_port}导出失败：{str(exc)[:40]} {_secs(started)}"
                )
            if consecutive_fails >= SUBPORT_FAIL_LIMIT:
                if trace is not None:
                    trace.append(
                        f"连续{SUBPORT_FAIL_LIMIT}个子端口导出失败，停止下探"
                    )
                break
            continue
        consecutive_fails = 0
        rows.extend(one)
        if trace is not None:
            trace.append(f"子端口{sub_port}:{len(one)}行 {_secs(started)}")
    return rows


async def export_bucket(
    page: Page,
    status: str,
    download_dir: Path,
    city: str = DEFAULT_CITY,
    trace: list[str] | None = None,
    main_ports: list[str] | None = None,
    ports_by_main: dict[str, list[str]] | None = None,
    on_stage=None,
) -> list[dict[str, str]]:
    """按审批状态导出结果，返回解析后的行。

    主路径：按行分片导出（整档 → 每片 EXPORT_SLICE_ROWS 行 → 合并）
    ---------------------------------------------------------------
    站点单批导出的成败很飘：实测 4751 条 28 秒成功、5685 条成功、
    6372 条连等两次各 300 秒都没文件，页面连提示都没有。既有「数据量大」
    的影子，也不完全由条数决定，猜阈值猜不准。

    后来翻了业务页源码才确认：**站点自己就是按块导出的**，弹框里
    `条数 1 ~ 10000` / `10001 ~ 20000` 每块一个按钮，接口参数就是
    page/pageSize。所以正确的做法不是去猜它能导多少，而是我们主动切小：
    每次只让它导 EXPORT_SLICE_ROWS（默认 3000）行，一片一个文件落盘，
    全部拿到再合并。任何一片失败只重试那一片，前面的成果不丢。

    兜底：主端口 → 子端口
    --------------------
    万一分片这条路整个不通（比如站点改版把方法名换了），仍退回原来的
    三级下探：按主端口分批，还不行就退到子端口逐个导。
    子端口层用 SUBPORT_BUDGET / SUBPORT_FAIL_LIMIT 兜住最坏情况。
    """
    download_dir.mkdir(parents=True, exist_ok=True)
    main_ports = [p for p in (main_ports or []) if p]
    ports_by_main = ports_by_main or {}

    # 第一步：整档查一次，拿到本档总量。
    total = await query_total(page, status, city=city)
    logger.info("%s 档整档查询条数=%s", status, total)
    if trace is not None:
        trace.append("整档查询条数=" + str(total))
    if total == 0:
        return []

    # 第二步（主路径）：按行分片导出。
    #
    # 早先是「条数在 SAFE_EXPORT_ROWS 以内就整档导一次」，问题是站点卡不卡
    # 并不完全看总条数，5685 能导、6372 就静悄悄不给文件，而且同一个尺寸
    # 今天行明天不行。与其猜，不如自己切——反正站点接口本身就支持分页。
    # 3000 行一片，一片一个文件落在 chunks/ 里，导完再合并。
    try:
        sliced = await export_sliced(page, download_dir, total, trace=trace)
        if trace is not None:
            trace.append(f"{status}/分片导出完成:{len(sliced)}行")
        return sliced
    except Exception as exc:
        if trace is not None:
            trace.append(f"{status}/分片导出失败，回退门户导出：{str(exc)[:60]}")

    if total <= SAFE_EXPORT_ROWS or not main_ports:
        try:
            whole = await export_current(
                page, download_dir, trace=trace,
                timeout=SCOPE_TIMEOUT if main_ports else EXPORT_TIMEOUT,
            )
            if trace is not None:
                trace.append(f"{status}/整档:{len(whole)}行")
            return whole
        except Exception as exc:
            if not main_ports:
                raise
            if trace is not None:
                trace.append(f"{status}/整档导出失败，转主端口：{str(exc)[:60]}")

    # 第三步（兜底）：按主端口分批，还不行就退到子端口逐个导。
    rows: list[dict[str, str]] = []
    for main_port in main_ports:
        sub_ports = [p for p in ports_by_main.get(main_port, []) if p]
        try:
            batch_total = await query_total(
                page, status, city=city, main_port=main_port
            )
            if trace is not None:
                trace.append(f"主端口{main_port}查询条数={batch_total}")
            if batch_total == 0:
                continue
            batch = await export_current(
                page, download_dir, trace=trace,
                timeout=SCOPE_TIMEOUT if sub_ports else EXPORT_TIMEOUT,
            )
            if trace is not None:
                trace.append(f"{status}/主端口{main_port}:{len(batch)}行")
            rows.extend(batch)
            continue
        except Exception as exc:
            if trace is not None:
                trace.append(f"{status}/主端口{main_port}导出失败：{str(exc)[:60]}")

        # 这一批还是导不出来：退到子端口逐个导，宁可多几次也别丢数据。
        if trace is not None:
            trace.append(f"{status}/主端口{main_port}降级子端口{len(sub_ports)}个")
        rows.extend(await _export_by_sub_ports(
            page, status, city, main_port, sub_ports, download_dir,
            trace=trace, on_stage=on_stage,
        ))

    return rows
