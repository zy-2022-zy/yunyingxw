"""上海移动报备 CLI 入口（只做文件导入，独立运行）。

用法：
    python -m app.operators.operator_b.cli --dir "D:\上海移动报备文件\待报备文件"
    python -m app.operators.operator_b.cli --dir "..." --skip-import

上传只负责把文件推进运营商系统：导入成功后把当次记录登记进台账
（状态统一「待审核」，页面详情留空），然后结束。逐条核对已挪到查询技能，
CLI 不再跑核对，需要看状态请用 Web 端「状态查询」或 query_cli。

前置步骤（接管浏览器 → 两段人工登录 → 跳业务页 → 关「重要提示」弹窗）
与查询技能共用 session.reach_business_page，两个技能到业务页为止完全一致。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from playwright.async_api import Error as PlaywrightError

from app.operators.operator_b.browser import browser_session
from app.operators.operator_b.flow import (
    find_zip_attachment,
    read_excel_records,
    submit_batch_import,
)
from app.operators.operator_b.ledger import (
    LEDGER_FILE,
    DuplicateFileError,
    ensure_upload_name_free,
    now_text,
    register_upload,
)
from app.operators.operator_b.login import LoginTimeout
from app.operators.operator_b.session import reach_business_page


async def run(excel_dir: str, skip_import: bool) -> int:
    records = read_excel_records(excel_dir)
    if not records:
        print("Excel 中没有可导入的数据行。")
        return 1

    # submit_batch_import 一次只提交一个 Excel，所以台账也只登记这个文件的记录。
    excel_path = records[0]["path"]
    excel_name = os.path.basename(excel_path)
    batch = [r for r in records if r["path"] == excel_path]
    others = {r["file"] for r in records if r["path"] != excel_path}

    print("=== Excel 待导入记录 ===")
    for r in batch:
        print(f"  行{r['row']} 序号={r['序号']} 局数据端口={r['局数据端口']} "
              f"真实发送端口号={r['真实发送端口号_原始']!r} -> {r['真实发送端口号']!r}")
        print(f"       端口类型={r['端口类型']} 操作类型={r['操作类型']} "
              f"码号使用范围={r['码号使用范围']}")
    print(f"  合计 {len(batch)} 条")
    if others:
        print(f"  注意：目录内另有 Excel 未处理（{('、'.join(sorted(others)))}），"
              f"本次只导入 {excel_name}")
    print()
    # 同名文件在接管浏览器之前就拦掉：省掉一次人工登录，
    # 也避免台账里出现两份同源数据。
    try:
        ensure_upload_name_free(excel_name, batch)
    except DuplicateFileError as exc:
        print(f"[拒绝上传] {exc}", file=sys.stderr)
        return 5

    print("=== 前置：接管浏览器 → 登录 → 跳业务页 ===")
    try:
        # 复用已打开的业务页；没有则走两段人工登录再点入口。
        # 「重要提示」弹窗在这个函数里一并关掉——它初始就盖在
        # 「批量导入」按钮上，不关掉后面点不动。
        page = await reach_business_page()
        print(f"业务页就绪：{page.url}\n")
    except LoginTimeout as exc:
        print(f"[登录未完成] {exc}", file=sys.stderr)
        return 4
    except (PlaywrightError, RuntimeError) as exc:
        print(f"[打开业务页失败] {exc}", file=sys.stderr)
        return 2

    try:
        if skip_import:
            print("已跳过导入（--skip-import）：只验证前置与业务页，不提交文件。")
            return 0

        print("=== 导入阶段 ===")
        zip_path = find_zip_attachment(excel_dir)
        if not zip_path:
            print("待报备目录内没有 ZIP 授权书文件。")
            return 3

        # 导入时间在提交前取：它是台账里的「上报时间」，
        # 也是之后查询时判断 7 天复用窗口的基准。
        imported_at = now_text()
        result = await submit_batch_import(page, excel_path, zip_path)
        for item in result["upload_status"]:
            print(f"  上传 {item['name']} -> {'成功' if item['ok'] else '失败'}")
        for msg in result["messages"]:
            print(f"  提交提示: {msg['text']}")

        # 登记台账：留下本次报了哪些端口的明细，查询据此逐条查、逐条更新状态。
        entry = register_upload(
            excel_name, os.path.basename(zip_path), imported_at, batch
        )

        print()
        print("=" * 64)
        print(f"导入完成：本次提交 {len(batch)} 条，已登记进台账。")
        print(f"台账：{LEDGER_FILE}")
        print(f"      文件「{excel_name}」累计明细 {len(entry.get('明细', []))} 条，"
              f"状态统一「待审核」。")
        print("上传阶段到此结束——状态核对请在 Web 端点「状态查询」。")
        print("=" * 64)
        return 0
    finally:
        # 只断开 CDP 连接，不关闭浏览器——上海移动登录态需要保留。
        # stop() 会释放 Playwright 的子进程，否则解释器退出时它被 GC
        # 会刷一串「Event loop is closed」的噪音。
        await browser_session.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="上海移动报备批量导入（只导入不核对）")
    parser.add_argument(
        "--dir",
        dest="excel_dir",
        default=r"D:\上海移动报备文件\待报备文件",
        help="待报备文件目录",
    )
    parser.add_argument(
        "--skip-import",
        action="store_true",
        help="跳过导入，只验证前置与业务页",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.excel_dir, args.skip_import))


if __name__ == "__main__":
    sys.exit(main())
