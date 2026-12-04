"""上海移动报备 —— 查询技能独立入口。

与上传技能一样，查询技能也是一个**独立可运行**的功能。
从零开始的完整步骤：

    1. 接管调试浏览器（CDP 9223，需已启动 tools/launch_chrome_host.py）
    2. 业务页已开着 → 直接复用
    3. 没开着 → 走两段人工登录（政企网厅 → 合作伙伴自维护系统）
    4. 点「代理商行业端口实名登记」入口跳到业务页
    5. 关掉「重要提示」弹窗
    6. 按台账里的子端口号逐条查询，回写台账

1~5 步与上传技能完全一致（共用 session.reach_business_page），
分岔点在业务页上：上传做导入，查询做状态复查。

用法：
    python -m app.operators.operator_b.query_cli
    python -m app.operators.operator_b.query_cli --file "1120-流程单-上海移动5G.xlsx"
    python -m app.operators.operator_b.query_cli --list
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from playwright.async_api import Error as PlaywrightError

from app.operators.operator_b.browser import browser_session
from app.operators.operator_b.ledger import (
    collect_query_targets,
    ledger_overview,
    load_ledger,
)
from app.operators.operator_b.login import LoginTimeout
from app.operators.operator_b.session import reach_business_page
from app.services.operator_b_service import run_query_and_update_ledger


def print_targets() -> int:
    """只列出待查询的记录，不碰浏览器。"""
    ledger = load_ledger()
    targets = collect_query_targets(ledger)
    overview = ledger_overview(ledger)
    print(f"台账共 {overview['file_count']} 个文件、{overview['total']} 条明细，"
          f"待复查 {overview['query_target_count']} 条。")
    if not targets:
        print("没有需要查询的记录。")
        return 0
    for t in targets:
        print(f"  [{t.get('状态', '')}] {t.get('文件名', '')} "
              f"序号{t.get('序号', '')} 端口={t.get('子端口号', '')}")
    return 0


async def run(filename: str = "") -> int:
    print("=== 查询前置：接管浏览器 → 登录 → 跳业务页 ===")
    try:
        # 这一步内部会：复用已开的业务页，或走两段人工登录后点入口，
        # 最后关掉「重要提示」弹窗。
        page = await reach_business_page()
        print(f"业务页就绪：{page.url}")
        print()

        print("=== 查询阶段 ===")

        def on_progress(done: int, total: int, target: dict, result: dict) -> None:
            port = target.get("子端口号", "")
            trace = result.get("查询轨迹") or []
            trace_txt = f" | 轨迹={'>'.join(trace)}" if trace else ""
            if result.get("命中"):
                state = result.get("审批状态") or "已命中"
                group_t = result.get("同步集团时间") or "空"
                gateway_t = result.get("同步网关时间") or "空"
                print(f"  [{done}/{total}] 端口={port} -> {state}"
                      f" | 同步集团时间={group_t} | 同步网关时间={gateway_t}"
                      f"{trace_txt}")
            else:
                note = (result.get("超窗历史") or [])
                extra = ""
                if note:
                    extra = "（页面只返回了超窗的历史记录）"
                print(f"  [{done}/{total}] 端口={port} -> 未命中{extra}{trace_txt}")

        result = await run_query_and_update_ledger(
            filename, on_progress=on_progress, page=page
        )
    finally:
        # 只断开 CDP 连接，不关闭浏览器——上海移动登录态需要保留。
        # stop() 会释放 Playwright 的子进程，否则解释器退出时它被 GC
        # 会刷一串「Event loop is closed」的噪音。
        await browser_session.stop()

    print()
    print("=" * 64)
    print("=== 查询结果 ===")
    print("=" * 64)
    for row in result["rows"]:
        print(f"  {row.get('文件名', '')} 序号{row.get('序号', '')} "
              f"端口={row.get('真实发送端口号', '')}")
        print(f"      状态: {row.get('原状态', '')} -> {row.get('状态', '')}"
              f" | 审批状态={row.get('审批状态', '') or '—'}")
        print(f"      同步集团时间={row.get('同步集团时间', '') or '空'}"
              f" | 同步网关时间={row.get('同步网关时间', '') or '空'}")
        if row.get("失败原因"):
            print(f"      失败原因: {row['失败原因']}")
        if row.get("查询备注"):
            print(f"      查询备注: {row['查询备注']}")
        if row.get("查询轨迹"):
            print(f"      查询轨迹: {' > '.join(row['查询轨迹'])}")

    print()
    print(result["message"])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="上海移动报备 —— 查询技能（独立运行）"
    )
    parser.add_argument(
        "--file",
        dest="filename",
        default="",
        help="只查指定文件的记录；留空则查台账中全部未达终态的记录",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="只列出待查询的记录，不接管浏览器",
    )
    args = parser.parse_args()

    if args.list:
        return print_targets()

    try:
        return asyncio.run(run(args.filename))
    except LoginTimeout as exc:
        print(f"[登录未完成] {exc}", file=sys.stderr)
        return 4
    except (PlaywrightError, RuntimeError, ValueError) as exc:
        print(f"[查询失败] {exc}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    sys.exit(main())
