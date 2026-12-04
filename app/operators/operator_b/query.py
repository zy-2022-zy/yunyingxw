"""上海移动：查询技能。

与上传技能的关系
----------------
上传技能（flow.submit_batch_import）负责把文件导入系统并核对「有没有传上去」；
本模块负责**之后**按需复查——只针对台账里还没到终态的记录，
逐条按真实发送端口号去页面上查最新的审批与同步情况。

为什么需要单独复查
------------------
同步是异步的：刚上传时只会看到「待审批」，过一段时间才出现同步结果；
而且同步有先后（集团先到、网关后到），中途会读到「一栏有值、另一栏为空」。
所以上传完不能凭一次查询就下结论，必须隔一段时间再查。

端口复用
--------
子端口号是阶段性复用的，页面上按端口号查会命中历史记录。
只有「页面上传时间」与「本次导入时间」相差不超过 7 天才认定为本次上报，
否则视为历史记录，不采纳。

字段读取
--------
页面表格是 Element UI 虚拟滚动，DOM 里没有 <tr>，
真实数据从 ElTable 组件实例的 tableData 读，列名走 vm.columns 映射。

同步判定读的是**同步时间**两列（AYNC_GROUP_DATE / AYNC_GATEWAY_DATE）：
    普通短信 → 同步网关时间 与 同步集团时间 都要有值
    5G 消息 → 只需同步集团时间（不经过网关，同步网关时间恒空）
回执信息（GROUP_RESP_DESC / GATEWAY_RESP_DESC）不参与达标判定，
只用来解释「为什么没达标」——错误码（如 D111、D116）即该侧失败。

查询的筛选口径
--------------
页面上的筛选维度有五个（查询类型 / 操作类型 / 接入地市 / 审批状态 /
同步集团状态 / 同步网关状态）。本技能只设两个：

    接入地市 = 渠道管理部（页面必选，不选不执行查询）
    审批状态 = 完成同步 → 搜不到再试 待审批

其余三个维度一律留空（页面留空 = 不限）。审批状态虽然有六档，
本技能只查「完成同步」和「待审批」两档：查询对象是台账里还没到终态的记录，
它们的归宿要么是完成同步，要么是仍停在待审批。
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Page

from app.operators.operator_b.config import (
    GATEWAY_RECEIPT_LABEL,
    GROUP_RECEIPT_LABEL,
    GATEWAY_SYNC_TIME_LABEL,
    GROUP_SYNC_TIME_LABEL,
)
from app.operators.operator_b.flow import (
    WAIT_AFTER_SELECT,
    click_button,
    digits_only,
    fill_text,
    read_table_rows,
    select_option,
    translate_row,
)

#: 一次查询后等待页面刷新的秒数（同步状态有延迟，多给些时间）。
WAIT_AFTER_QUERY = 8

#: 接入地市为空时，页面上该下拉必须选一个值才会执行查询。
DEFAULT_CITY = "渠道管理部"

#: 查询按三档审批状态走，顺序固定（从高阶段往低阶段）：
#:   1) 完成同步 —— 已审完并同步完的记录在这一档（同步状态复查）
#:   2) 待审批   —— 还在审批中的记录在这一档（导入结果确认）
#:   3) 导入失败 —— 文件层面就没导入成功的记录在这一档（导入结果确认）
#:
#: 为什么是三档
#: ------------
#: 上传技能现在只做「文件导入」就返回，不再逐条核对。
#: 原来上传时查的「待审批 / 导入失败」两档挪到这里：
#:   · 查到待审批   → 记录导入成功，还在等运营商审批
#:   · 查到导入失败 → 记录压根没进审批，是文件/数据问题
#:
#: 顺序按阶段从高到低：能到「完成同步」的记录不可能还在待审批或导入失败，
#: 所以命中即止。其余维度（查询类型/操作类型/同步状态）仍全部留空 = 不限。
QUERY_STATUS_ORDER = ("完成同步", "待审批", "导入失败")

#: 查不到时的重试轮数——服务端数据可能延迟入库，多跑一轮保险。
QUERY_RETRY = 2

#: 重试之间的间隔秒数。
RETRY_INTERVAL = 5


def _match_label(label: str, keyword: str) -> bool:
    """表头是否包含关键词。"""
    return keyword in str(label or "")


def extract_sync_values(row: dict) -> tuple[str, str]:
    """从一行表格数据里取出集团回执、网关回执两栏的取值。

    取不到时返回空字符串——空值代表「尚未同步到」，
    与「同步失败」（回执里有错误码）是两回事，调用方必须分开呈现。
    """
    group = ""
    gateway = ""
    for label, value in row.items():
        if label.startswith("_"):
            continue
        if not group and _match_label(label, GROUP_RECEIPT_LABEL):
            group = str(value or "").strip()
        elif not gateway and _match_label(label, GATEWAY_RECEIPT_LABEL):
            gateway = str(value or "").strip()
    return group, gateway


def extract_sync_times(row: dict) -> tuple[str, str]:
    """取出同步集团时间、同步网关时间（5G 端口网关时间恒为空）。"""
    group = ""
    gateway = ""
    for label, value in row.items():
        if label.startswith("_"):
            continue
        if not group and _match_label(label, GROUP_SYNC_TIME_LABEL):
            group = str(value or "").strip()
        elif not gateway and _match_label(label, GATEWAY_SYNC_TIME_LABEL):
            gateway = str(value or "").strip()
    return group, gateway


def extract_failure_reason(row: dict) -> str:
    """取出记录的失败原因。

    实测页面（导入失败 STATE=06）的原因写在「备注」(REMARKS)，
    「驳回原因」(REJECT_REASON) 恒为空；
    人工审核驳回（STATE=04）的原因才在「驳回原因」里。
    两个都取，备注优先。
    """
    remarks = str(row.get("备注") or "").strip()
    reject = str(row.get("驳回原因") or "").strip()
    return remarks or reject


def pick_current_report(rows: list[dict], port: str, imported_at: str) -> dict | None:
    """从查询结果里挑出属于本次上报的那一条。

    端口号对得上，且上传时间落在 7 天复用窗口内，才算本次上报的记录；
    超窗或上传时间为空的，直接忽略。

    上传时间为空表示这条记录没有可比的落库时间，不满足时间窗口规则，
    一律不采纳——不能因为「时间读不出来」就放宽成端口号匹配，
    否则会把同端口号下的无关记录当成这次上报。

    超窗的候选不会被丢掉，而是通过 pick_out_of_window 单独返回，
    供台账写明「页面只返回了历史记录，本次上报记录尚未查到」。
    """
    from app.operators.operator_b.ledger import within_reuse_window

    candidates = [
        r for r in rows if digits_only(r.get("子主端口") or r.get("子端口号")) == port
    ]
    if not candidates:
        return None

    dated = [
        r for r in candidates
        if within_reuse_window(str(r.get("上传时间") or ""), imported_at)
    ]
    if not dated:
        return None

    # 同窗口内可能有多条，取上传时间最新的那条。
    dated.sort(key=lambda r: str(r.get("上传时间") or ""))
    return dated[-1]


def pick_out_of_window(rows: list[dict], port: str, imported_at: str) -> list[dict]:
    """挑出端口号对得上、但不符合时间窗口规则的记录。

    包含两种情况：
      · 上传时间超窗——该子端口号以前用过的历史记录
      · 上传时间为空——记录没有可比的落库时间

    这些记录**不予采纳**，但要作为「本次上报记录尚未查到」的依据留在台账里。
    """
    from app.operators.operator_b.ledger import within_reuse_window

    out = []
    for r in rows:
        if digits_only(r.get("子主端口") or r.get("子端口号")) != port:
            continue
        upload_time = str(r.get("上传时间") or "").strip()
        if upload_time and within_reuse_window(upload_time, imported_at):
            continue
        out.append({
            "上传时间": upload_time,
            "审批状态": str(r.get("审批状态") or "").strip(),
        })
    return out


async def read_status_options(page: Page) -> list[str]:
    """读取「审批状态」下拉的全部选项。

    只用于排查页面下拉是否被改动，正常查询流程不读它——
    查询固定走「完成同步」「待审批」两档。
    """
    return await _read_dropdown_options(page, "审批状态")


async def _read_dropdown_options(page: Page, placeholder: str, index: int = 0) -> list[str]:
    """读取第 index 个指定 placeholder 的下拉框的全部选项。

    页面表格用 Element UI，下拉选项浮层在 body 下，
    需点开输入框后再从 :visible 的浮层里取。
    """
    boxes = page.locator(f'input.el-input__inner[placeholder="{placeholder}"]')
    count = await boxes.count()
    if count <= index:
        return []
    box = boxes.nth(index)
    await box.click(timeout=15000)
    await asyncio.sleep(1.5)

    dropdown = page.locator(".el-select-dropdown:visible").last
    options = await dropdown.locator(".el-select-dropdown__item").all_inner_texts()
    await page.keyboard.press("Escape")
    await asyncio.sleep(0.4)
    return [o.strip() for o in options if o.strip()]


async def select_dropdown_option(page: Page, placeholder: str, option: str, index: int = 0) -> None:
    """选中第 index 个指定 placeholder 的下拉框的某一项。

    页面里有两个 placeholder 同为「请选择」的同步状态下拉，
    placeholder 区分不了「同步集团状态」和「同步网关状态」，
    要区分只能靠 index。
    """
    boxes = page.locator(f'input.el-input__inner[placeholder="{placeholder}"]')
    count = await boxes.count()
    if count <= index:
        raise RuntimeError(
            f"下拉 {placeholder}（第 {index + 1} 个）不存在，实际 {count} 个。"
        )
    await boxes.nth(index).click(timeout=15000)
    await asyncio.sleep(1.5)

    dropdown = page.locator(".el-select-dropdown:visible").last
    item = dropdown.locator(".el-select-dropdown__item").filter(
        has_text=re.compile(f"^{re.escape(option)}$")
    )
    if await item.count() != 1:
        options = await dropdown.locator(".el-select-dropdown__item").all_inner_texts()
        raise RuntimeError(
            f"下拉 {placeholder}（第 {index + 1} 个）选项「{option}」未唯一定位；"
            f"现有选项：{options}"
        )
    await item.click(timeout=15000)
    await asyncio.sleep(WAIT_AFTER_SELECT)


def _found_in_window(rows: list[dict], port: str, imported_at: str) -> bool:
    """这一档里有没有「本次上报」的那条记录。

    判断依据跟最终采纳用的是同一套规则（见 pick_current_report）：
      · 端口号要对得上
      · 上传时间要落在 7 天复用窗口内（上传时间为空一律不采纳）

    区别只在于：调用方没给 imported_at 时（拿不到时间基准），
    退化成「端口号对上且上传时间非空」。

    为什么要按窗口判断而不是只看端口号：
    子端口号是阶段性复用的，「完成同步」档里常能查到该端口号以前用过的
    历史记录。若只看端口号就短路，本次的记录还停在「待审批」档反而查不到。
    """
    if imported_at:
        return pick_current_report(rows, port, imported_at) is not None
    target = digits_only(port)
    return any(
        digits_only(r.get("子主端口") or r.get("子端口号")) == target
        and str(r.get("上传时间") or "").strip()
        for r in rows
    )


async def query_ports(
    page: Page,
    main_port: str = "",
    sub_port: str = "",
    city: str = DEFAULT_CITY,
    status: str = "",
    trace: list[str] | None = None,
) -> list[dict]:
    """按端口号查询一档审批状态。

    业务页上「主端口号」和「子端口号」是两个独立输入框，可以同时填：

        主端口号:  请输入主端口号   ← 局数据端口
        子端口号:  请输入子端口号   ← 真实发送端口号

    所以这里不切「查询类型」，两个框各填各的，页面自己组合过滤。
    两个都填就是「该主端口下的该子端口」，只填一个就是该端口下全部。

    只设两个筛选条件：
      · 接入地市 = 渠道管理部（页面必选，不选不执行查询）
      · 审批状态 = status（页面必选，留空则沿用页面当前值）

    两个端口框每次都写一遍（空串即清空），避免上一次查询的端口号残留
    把结果过滤成空。查询类型、操作类型、同步集团/网关状态一律留空
    （留空 = 不限）。

    trace 传入一个列表时，会把每次查询的档位与返回行数记进去，
    用来核对「一条记录到底查了几次、查了哪几档」。
    """
    await select_option(page, "请选择接入地市", city or DEFAULT_CITY)
    if status:
        await select_option(page, "审批状态", status)
    await fill_text(page, "请输入主端口号", digits_only(main_port))
    await fill_text(page, "请输入子端口号", digits_only(sub_port))
    await click_button(page, "查询")
    await asyncio.sleep(WAIT_AFTER_QUERY)
    raw_rows = await read_table_rows(page)
    # 必须翻译成中文行：页面返回的是编码，审批状态藏在 STATE 字段里，
    # 而表格列定义里没有「审批状态」这一列——不翻译就取不到，
    # 后面读审批状态会恒为空。
    rows = [translate_row(r) for r in raw_rows]
    if trace is not None:
        trace.append(f"{status or '未指定档位'}:{len(rows)}行")
    return rows


async def query_by_port(
    page: Page,
    port: str,
    city: str = DEFAULT_CITY,
    status: str = "",
    trace: list[str] | None = None,
) -> list[dict]:
    """按真实发送端口号（子端口）查询一档状态，用于台账复查。

    主端口号框写空——台账里查的是某一条子端口，不能被上一次临时查询
    留在主端口框里的值顺带过滤掉。
    """
    return await query_ports(
        page, main_port="", sub_port=port, city=city, status=status, trace=trace
    )


async def query_by_port_all_statuses(
    page: Page,
    port: str,
    city: str = DEFAULT_CITY,
    statuses: list[str] | None = None,
    imported_at: str = "",
    skip_statuses: list[str] | None = None,
    trace: list[str] | None = None,
) -> list[dict]:
    """按真实发送端口号查询，只走「完成同步」与「待审批」两档。

    页面上的筛选维度（见 agentIndustrySMSPort.html 的查询表单）：

        审批状态     portOptions   待审批 / 省管理员待审批 / 审批通过待同步 /
                                   完成同步 / 审批驳回 / 导入失败
        查询类型     queryTypes    真实发送端口 / 局数据端口
        操作类型     operTypes     新增 / 删除 / 变更
        同步集团状态 groupSyncS    成功 / 失败
        同步网关状态 groupSyncS    成功 / 失败

    **审批状态是必选维度**，页面不允许留空（默认就是「待审批」）。

    只查两档，顺序固定：
        1) 完成同步 —— 已审完并同步完成的记录在这一档
        2) 待审批   —— 还在审批中的记录在这一档

    完成同步档搜不到本次上报的记录，再落到待审批档看看是否还在待审批状态。
    其余四档（省管理员待审批 / 审批通过待同步 / 审批驳回 / 导入失败）
    本技能不查——查询对象是台账里待审核、空值、同步中的记录，
    它们的最终归宿要么是完成同步，要么是仍停在待审批。

    查询类型、操作类型、同步集团/网关状态一律留空（页面留空 = 不限），
    不做维度笛卡尔积。

    skip_statuses 是重试时跳过的档位——上一轮已经确认这些档位里
    没有本次上报的记录，重试没必要再查一遍。
    """
    merged: list[dict] = []
    seen: set[tuple] = set()

    async def _collect(status: str) -> list[dict]:
        rows = await query_by_port(page, port, city, status, trace=trace)
        fresh: list[dict] = []
        for row in rows:
            key = (str(row.get("子主端口") or row.get("子端口号") or ""),
                   str(row.get("上传时间") or ""),
                   str(row.get("审批状态") or ""))
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)
            fresh.append(row)
        return fresh

    # 只查这两档。调用方显式给了 statuses 就按给定的来（测试用）。
    if statuses is None:
        status_list = list(QUERY_STATUS_ORDER)
    else:
        status_list = [s for s in statuses if s]
    if not status_list:
        raise RuntimeError("审批状态是必选筛选项，没有可查的状态档。")

    skip = {s for s in (skip_statuses or []) if s}
    for status in status_list:
        if status in skip:
            continue
        rows = await _collect(status)
        # 这一档已经查到本次上报的记录，就不用再查下一档了。
        # 没查到才继续落到下一档——「完成同步」搜不到再去看「待审批」。
        if _found_in_window(rows, port, imported_at):
            break
    return merged


async def query_all_for_port(
    page: Page,
    main_port: str = "",
    sub_port: str = "",
    city: str = DEFAULT_CITY,
    trace: list[str] | None = None,
) -> list[dict]:
    """临时查询：按端口查页面当前状态，返回**所有命中行**。

    与台账查询（query_record）的区别：

      · 不判断 7 天复用窗口 —— 临时查询就是要看这个端口名下的全部记录，
        包括以前用过的历史记录
      · 不挑「本次上报」那一条 —— 命中多少返回多少
      · 不早停 —— 台账查询查到就停，这里三档全部查完再合并

    审批状态档位与台账查询同口径（QUERY_STATUS_ORDER）：
    完成同步 → 待审批 → 导入失败。

    端口二选一：业务页上有「主端口号」「子端口号」两个输入框，
    这里只填用户选中的那一个，另一个写空——
      · 给 main_port → 查该局数据端口下的全部数据
      · 给 sub_port  → 查该真实发送端口下的全部数据
    两个都给属于调用方出错，直接报错，不猜用户想查哪个。
    """
    main_port = digits_only(main_port)
    sub_port = digits_only(sub_port)
    if main_port and sub_port:
        raise ValueError("主端口号与子端口号只能填一个，请切换查询方式。")
    if not main_port and not sub_port:
        raise ValueError("请至少填写主端口号或子端口号。")

    merged: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for status in QUERY_STATUS_ORDER:
        rows = await query_ports(
            page, main_port=main_port, sub_port=sub_port,
            city=city, status=status, trace=trace,
        )
        for row in rows:
            key = (
                str(row.get("子主端口") or row.get("子端口号") or ""),
                str(row.get("上传时间") or ""),
                str(row.get("审批状态") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)

    return merged


async def query_record(
    page: Page,
    port: str,
    imported_at: str,
    city: str = DEFAULT_CITY,
    statuses: list[str] | None = None,
    trace: list[str] | None = None,
) -> dict:
    """查询单条记录，返回归一化后的结果。

    结果结构：
        {"命中": bool, "行": dict|None, "集团回执": str, "网关回执": str,
         "同步集团时间": str, "同步网关时间": str,
         "审批状态": str, "上传时间": str, "尝试次数": int,
         "失败原因": str, "超窗历史": list, "查询轨迹": list}

    statuses 留空则走默认的两档（完成同步 → 待审批）。

    trace 传入一个列表时，会把本次查询的档位序列与每档返回行数记进去，
    例如 ["完成同步:12行", "待审批:1行"]。用来核对查询次数。

    重试策略
    --------
    重试是为了等「服务端数据延迟入库 / 审批推进」。一轮查两档后仍没命中，
    说明本次记录当时不在这两档里。重试时只补查**完成同步**档：

      · 完成同步档是唯一会「随时间新增」的档位——记录被审批通过、
        同步完成后就会出现在这里；
      · 待审批档查到了就是「还在审批中」，状态已明确，重查同样结果；
      · 待审批档查不到，重试它也不会有——本次记录不在待审批档，
        那它只可能在完成同步档。

    所以重试轮只查 1 档，而不是把两档再跑一遍。
    """
    attempt = 0
    # 累计所有轮次查到的行——重试轮会跳过部分档位，
    # 但超窗历史要保留完整，否则末轮看不到第一轮的记录。
    all_rows: list[dict] = []
    seen: set[tuple] = set()
    # 重试时跳过哪些档位：待审批档查过一次就够了。
    skip: list[str] = []
    while attempt < QUERY_RETRY:
        attempt += 1
        rows = await query_by_port_all_statuses(
            page, port, city, statuses, imported_at,
            skip_statuses=skip, trace=trace,
        )
        for row in rows:
            key = (str(row.get("子主端口") or row.get("子端口号") or ""),
                   str(row.get("上传时间") or ""),
                   str(row.get("审批状态") or ""))
            if key in seen:
                continue
            seen.add(key)
            all_rows.append(row)
        hit = pick_current_report(all_rows, port, imported_at)
        if hit is not None:
            group, gateway = extract_sync_values(hit)
            group_time, gateway_time = extract_sync_times(hit)
            return {
                "命中": True,
                "行": hit,
                "集团回执": group,
                "网关回执": gateway,
                "同步集团时间": group_time,
                "同步网关时间": gateway_time,
                "审批状态": str(hit.get("审批状态") or "").strip(),
                "上传时间": str(hit.get("上传时间") or "").strip(),
                "尝试次数": attempt,
                "失败原因": extract_failure_reason(hit),
                "超窗历史": [],
                "查询轨迹": list(trace) if trace is not None else [],
            }
        if attempt < QUERY_RETRY:
            # 重试只补查「完成同步」——记录被审批通过、同步完成后
            # 才会新出现在这一档，它是唯一会随时间推进而新增的档位。
            # 待审批/导入失败查不到就是不在里面，重查同样结果。
            skip = [
                s for s in (statuses or QUERY_STATUS_ORDER)
                if s != "完成同步"
            ]
            await asyncio.sleep(RETRY_INTERVAL)

    # 未命中：把超窗的历史记录带出来，说明「本次上报记录尚未查到」。
    out_of_window = pick_out_of_window(all_rows, port, imported_at)
    return {
        "命中": False,
        "行": None,
        "集团回执": "",
        "网关回执": "",
        "同步集团时间": "",
        "同步网关时间": "",
        "审批状态": "",
        "上传时间": "",
        "尝试次数": attempt,
        "查到行数": len(all_rows),
        "失败原因": "",
        "超窗历史": out_of_window,
        "查询轨迹": list(trace) if trace is not None else [],
    }


def summarize_sync(sync_results: list[dict]) -> dict:
    """统计本次复查的命中情况。

    口径与状态判定一致：按**同步时间列**统计，不按回执。
    实测 5G 记录「网关回执信息=SUCCESS」但「同步网关时间」为空，
    按回执统计会把 5G 的网关栏算成已同步，是错的。
    """
    total = len(sync_results)
    hit = sum(1 for r in sync_results if r.get("命中"))
    group_ok = sum(
        1 for r in sync_results if str(r.get("同步集团时间") or "").strip()
    )
    gateway_ok = sum(
        1 for r in sync_results if str(r.get("同步网关时间") or "").strip()
    )
    return {
        "total": total,
        "hit": hit,
        "miss": total - hit,
        "group_synced": group_ok,
        "gateway_synced": gateway_ok,
    }
