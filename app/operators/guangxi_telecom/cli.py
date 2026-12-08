"""广西电信自动化 CLI 入口（独立运行，不依赖 Web 服务）。

用法：
    python -m app.operators.guangxi_telecom.cli --check     # 检查浏览器连接与页面
    python -m app.operators.guangxi_telecom.cli --login     # 等人工登录后进业务页
    python -m app.operators.guangxi_telecom.cli --run       # 跑业务（待实现）

为什么先做 CLI 而不是直接接前端
------------------------------
业务逻辑先在命令行跑通，前端只是外壳。上游前端改版不会影响脚本验证
——上海移动就被上游把运营商下拉框改成了标签页，旧的前端测试直接全废。
业务稳了再接 Web，接的时候公共文件只改一次，冲突面最小。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys

from app.operators.guangxi_telecom import config as cfg
from app.operators.guangxi_telecom.browser import (
    LoginTimeout,
    find_business_page,
    session,
)


def _fix_stdout() -> None:
    """Windows 控制台默认 GBK，打印中文/emoji 会炸。"""
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


async def cmd_check() -> int:
    """只检查连接：不登录、不点任何东西。"""
    print(f"CDP 地址: {cfg.CDP_URL}")
    try:
        context = await session.connect()
    except RuntimeError as exc:
        print(f"\n[失败] {exc}")
        return 1

    pages = list(context.pages)
    print(f"连接成功，当前 {len(pages)} 个页面：")
    for page in pages:
        title = ""
        try:
            title = await page.title()
        except Exception:
            title = "(读不到标题)"
        print(f"  - {title[:40]} | {page.url[:100]}")

    business = await find_business_page(context)
    if business is not None:
        print(f"\n[OK] 已找到业务页: {business.url[:100]}")
    else:
        print(
            f"\n[提示] 没找到业务页（关键词 '{cfg.BUSINESS_URL_KEYWORD}'）。"
            "先在 config.py 里把 BUSINESS_URL_KEYWORD 填上。"
        )
    return 0


async def cmd_login() -> int:
    """连上浏览器并等人工登录，返回业务页。"""
    try:
        context = await session.connect()
    except RuntimeError as exc:
        print(f"[失败] {exc}")
        return 1

    existing = await find_business_page(context)
    if existing is not None:
        print(f"[OK] 业务页已打开，跳过登录等待: {existing.url[:100]}")
        return 0

    print(f"请在弹出的 Chrome 里完成登录，最多等 {cfg.LOGIN_WAIT_SECONDS} 秒…")
    try:
        page = await wait_login_page(context)
    except LoginTimeout as exc:
        print(f"[失败] {exc}")
        return 1
    print(f"[OK] 登录完成，业务页: {page.url[:100]}")
    return 0


async def wait_login_page(context):
    from app.operators.guangxi_telecom.browser import wait_login

    return await wait_login(context)


async def cmd_run(args) -> int:
    """业务主流程。等你把站点步骤摸清后在这里实现。"""
    print("业务主流程还没实现。")
    print("需要先确认三件事，填进 config.py：")
    print("  1. LOGIN_URL / HOME_URL       —— 登录页和首页地址")
    print("  2. BUSINESS_URL_KEYWORD       —— 业务页 URL 里的特征片段")
    print("  3. LOGIN_SUCCESS_TEXT         —— 登录后才出现的菜单文本")
    print("\n然后按站点实际操作顺序，在 cmd_run 里一步步写，每步先 --login 跑通再往下加。")
    return 1


async def _main(args) -> int:
    if args.check:
        return await cmd_check()
    if args.login:
        return await cmd_login()
    if args.run:
        return await cmd_run(args)
    print("没有指定动作，用 --check / --login / --run。加 -h 看帮助。")
    return 2


def main() -> int:
    _fix_stdout()
    parser = argparse.ArgumentParser(
        prog="guangxi_telecom.cli",
        description="广西电信自动化脚本（独立运行）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="检查浏览器连接，列出已打开页面")
    group.add_argument("--login", action="store_true", help="等人工登录完成后进业务页")
    group.add_argument("--run", action="store_true", help="跑业务主流程（待实现）")
    parser.add_argument("--dir", default="", help="待处理文件目录（--run 时用）")
    args = parser.parse_args()

    try:
        return asyncio.run(_main(args))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
