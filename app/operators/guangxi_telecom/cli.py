"""广西电信自动化 CLI 入口（独立运行，不依赖 Web 服务）。

用法：
    python -m app.operators.guangxi_telecom.cli --open      # 唤起常驻浏览器并打开首页
    python -m app.operators.guangxi_telecom.cli --check     # 检查浏览器连接与页面
    python -m app.operators.guangxi_telecom.cli --login     # 等人工登录后进业务页
    python -m app.operators.guangxi_telecom.cli --run --file "G:\\广西电信报备\\xxx.xlsx"
    python -m app.operators.guangxi_telecom.cli --query --name "xxx.xlsx"   # 查单个文件
    python -m app.operators.guangxi_telecom.cli --query --all               # 查所有待校验的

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


async def cmd_open() -> int:
    """把浏览器唤起来（或接管已有的），把窗口摆到眼前，打开广西电信首页。

    这是「常驻浏览器」的正式入口：Chrome 用 DETACHED_PROCESS 启动，
    本命令退出后它照样活着，登录态也在。
    """
    print(f"CDP 地址 : {cfg.CDP_URL}")
    print(f"profile  : {cfg.CDP_PROFILE_DIR}")
    try:
        context = await session.connect()
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"\n[失败] {exc}")
        return 1

    print("\n[OK] 浏览器已就绪（进程已脱离本命令，会一直常驻）")

    # 确保有一个页面停在站点上。已有页面就不动它（可能已经登录好了）。
    pages = list(context.pages)
    target = None
    for page in pages:
        if "gxxcnet.cn" in (page.url or ""):
            target = page
            break
    if target is None:
        target = pages[0] if pages else await context.new_page()
        await target.goto(cfg.HOME_URL or cfg.LOGIN_URL, wait_until="domcontentloaded")
        print(f"已打开首页: {cfg.HOME_URL or cfg.LOGIN_URL}")
    else:
        print(f"已有站点页面，保持不动: {target.url[:80]}")

    await target.bring_to_front()
    print("\n请在这个窗口里完成登录：")
    print("  1. 填用户名 + 密码")
    print("  2. 填图形验证码（算术题，如 3+5=?）")
    print("  3. 点「发送」拿短信验证码，填入")
    print("  4. 点「登录」，然后进「实名报备」页面")
    print("\n登录完跟我说一声，我只读抓页面结构（不读密码和验证码）。")
    return 0


async def cmd_check() -> int:
    """只检查连接：不登录、不点任何东西。"""
    print(f"CDP 地址: {cfg.CDP_URL}")
    try:
        context = await session.connect()
    except (RuntimeError, FileNotFoundError) as exc:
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
    """业务主流程：导入指定文件 → 搜索 → 建台账。

    用法：
        python -m app.operators.guangxi_telecom.cli --run --file "G:\\广西电信报备\\xxx.xlsx"

    流程（全部在页面 iframe 里操作）：
        1. 校验台账里没有同名文件（有就拒绝，不重复报备）
        2. 记水位线（当前表格最新一条的入库时间）
        3. 点「导入」→ layer 弹层选文件 → 提交，等站点 ajax 返回
        4. 关掉「导入完成」提示（top + iframe 两个 document 都要扫）
        5. 点「搜索」→ 读全表 → 按水位线筛出本批新增
        6. 交叉校验新增条数 == 总数增量
        7. 登记台账（文件一条 + 明细按子端口号展开）
    """
    from pathlib import Path

    from app.operators.guangxi_telecom import ledger as lg
    from app.operators.guangxi_telecom import page_ops as po

    if not args.file:
        print("[失败] --run 需要用 --file 指定待导入的 xlsx 文件。")
        return 2
    file_path = Path(args.file)
    if not file_path.is_file():
        print(f"[失败] 文件不存在：{file_path}")
        return 2

    print(f"待导入文件 : {file_path.name}（{file_path.stat().st_size / 1024:.1f} KB）")

    # 导入前先拦同名文件 —— 重传会让批次边界糊掉，上海移动踩过这个坑
    try:
        lg.ensure_import_name_free(file_path.name, [])
    except lg.DuplicateFileError as exc:
        print(f"\n[拦截] {exc}")
        print("      要重新导入请先把文件改名（加批次号），或先删掉台账里那份。")
        return 3

    try:
        context = await session.connect()
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"[失败] {exc}")
        return 1

    page = next((p for p in context.pages if "gxxcnet.cn" in (p.url or "")), None)
    if page is None:
        print("[失败] 没有打开的广西电信页面。先跑 --open 并登录。")
        return 1

    print("\n开始导入…")
    rows, result = await po.import_and_collect(page, file_path)

    print("\n=== 导入结果 ===")
    for key in ("code", "msg", "dwn", "导入前总数", "水位线",
                "导入后总数", "读取行数", "新增行数", "期望新增", "校验结论"):
        print(f"  {key}: {result.get(key)}")
    for p in result.get("失败明细文件") or []:
        print(f"  失败明细: {p}")

    if not rows:
        print("\n[警告] 没筛出本批新增行，台账不登记。")
        print("      请人工到页面上核对这批数据是否真的导进去了。")
        return 4

    batch_time = str(rows[0].get("入库时间") or "")
    entry = lg.register_import(file_path.name, rows, batch_time=batch_time)

    print(f"\n=== 台账已登记 ===")
    print(f"  文件名    : {entry['文件名']}")
    print(f"  导入时间  : {entry['导入时间']}")
    print(f"  批次入库  : {entry.get('批次入库时间')}")
    print(f"  明细      : {len(entry['明细'])} 条")
    print(f"  台账文件  : {lg.LEDGER_FILE}")

    print("\n=== 明细 ===")
    for d in entry["明细"]:
        print(f"  序号{d.get('序号')} 子端口={d.get('子端口号')} "
              f"状态={d.get('校验状态')} 入库={d.get('入库时间')}")

    stats = lg.stats()
    print("\n=== 台账统计 ===")
    print(f"  文件数 {stats['文件数']}  明细 {stats['明细总数']}  "
          f"通过 {stats['校验通过']}  不通过 {stats['校验不通过']}  "
          f"待校验 {stats['待校验']}")
    return 0


async def cmd_query(args) -> int:
    """两阶段查状态并回填台账。

    用法：
        python -m app.operators.guangxi_telecom.cli --query --name "xxx.xlsx"   # 查单个文件
        python -m app.operators.guangxi_telecom.cli --query --all               # 查所有未终态的

    两个页面给的是不同视角的状态，数据在两者之间流转有延迟：
        阶段一  子端口   /port/subPort        审核状态 / 审核意见 / 同步状态 / 终审时间
        阶段二  集团实名 /linghang/minorport  校验状态 / 失败原因

    先查子端口，只有有未匹配时才进集团实名补查。
    两页都按「入库时间」筛文件上传那一整天，回填用「入库时间 + 子端口号」
    双键精确匹配（只用子端口号不行，端口会复用）。
    """
    from app.operators.guangxi_telecom import query as qy

    if not args.name and not args.all:
        print("[失败] --query 需要 --name <文件名> 或 --all。")
        return 2

    try:
        context = await session.connect()
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"[失败] {exc}")
        return 1

    page = next((p for p in context.pages if "gxxcnet.cn" in (p.url or "")), None)
    if page is None:
        print("[失败] 没有打开的广西电信页面。先跑 --open 并登录。")
        return 1

    if args.all:
        print("查询台账里所有还有未终态明细的文件…")
        results = await qy.query_all_pending(page)
    else:
        try:
            results = [await qy.query_file_status(page, args.name)]
        except LookupError as exc:
            print(f"[失败] {exc}")
            return 3

    if not results:
        print("\n没有需要查询的文件（台账里所有记录都已是终态）。")
        return 0

    for res in results:
        print(f"\n=== {res.get('文件名')} ===")
        if res.get("错误"):
            print(f"  [跳过] {res['错误']}")
            continue
        print(f"  查询日期      : {res.get('查询日期')}（一整天）")
        print(f"  台账明细      : {res.get('台账明细数')} 条")

        print("  --- 阶段 ---")
        for s in res.get("阶段", []):
            print(f"    [{s['阶段']}] 页面 {s['页面查到行数']} 行 | 目标 {s['本阶段目标数']} | "
                  f"匹配 {s['匹配数']} | 状态变化 {s['状态变化数']} | "
                  f"同日其他批次 {s['未匹配页面行']} 行")

        print(f"  合计匹配      : {res.get('匹配数')} 条")
        print(f"  合计状态变化  : {res.get('状态变化数')} 条")
        if res.get("未匹配台账明细"):
            print(f"  [警告] 两个页面都查不到 {res['未匹配台账明细']} 条：")
            for d in res.get("未匹配台账清单", []):
                print(f"           {d.get('子端口号')} 入库={d.get('入库时间')}")

        print("  --- 明细 ---")
        for d in res.get("明细", []):
            mark = "  ← 状态变了" if d.get("状态变化") else ""
            audit = d.get("审核状态") or "-"
            sync = d.get("同步状态") or "-"
            stage = d.get("匹配阶段") or "未匹配"
            print(f"    {d.get('子端口号'):<20} 校验={d.get('校验状态') or '-':<8} "
                  f"审核={audit:<8} 同步={sync:<8} [{stage}]{mark}")

    summ = qy.summary(results)
    print("\n=== 汇总 ===")
    print(f"  查询文件数 {summ['查询文件数']}  匹配明细 {summ['匹配明细数']}  "
          f"状态变化 {summ['状态变化数']}  台账查不到 {summ['台账查不到数']}")
    if summ.get("状态分布"):
        print("  校验状态分布：")
        for status, cnt in sorted(summ["状态分布"].items(), key=lambda x: -x[1]):
            print(f"    {status}: {cnt}")
    if summ.get("匹配阶段分布"):
        print("  匹配阶段分布：")
        for stage, cnt in sorted(summ["匹配阶段分布"].items(), key=lambda x: -x[1]):
            print(f"    {stage}: {cnt}")

    return 0


async def _main(args) -> int:
    if args.open:
        return await cmd_open()
    if args.check:
        return await cmd_check()
    if args.login:
        return await cmd_login()
    if args.query:
        return await cmd_query(args)
    if args.run:
        return await cmd_run(args)
    print("没有指定动作，用 --open / --check / --login / --run / --query。加 -h 看帮助。")
    return 2


async def _run(args) -> int:
    """跑完一定要断连接，否则退出时 asyncio 会刷一屏
    `Exception ignored in BaseSubprocessTransport.__del__`。"""
    try:
        return await _main(args)
    finally:
        await session.close()


def main() -> int:
    _fix_stdout()
    parser = argparse.ArgumentParser(
        prog="guangxi_telecom.cli",
        description="广西电信自动化脚本（独立运行）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--open", action="store_true",
                       help="唤起常驻浏览器并打开广西电信首页（推荐先用这个）")
    group.add_argument("--check", action="store_true", help="检查浏览器连接，列出已打开页面")
    group.add_argument("--login", action="store_true", help="等人工登录完成后进业务页")
    group.add_argument("--run", action="store_true",
                       help="导入文件并建台账（需配合 --file）")
    group.add_argument("--query", action="store_true",
                       help="按入库时间查校验状态并回填台账（配合 --name 或 --all）")
    parser.add_argument("--file", default="", help="--run 时待导入的 xlsx 文件路径")
    parser.add_argument("--name", default="", help="--query 时要查的文件名（台账里的名字）")
    parser.add_argument("--all", action="store_true",
                        help="--query 时查台账里所有待校验的文件")
    parser.add_argument("--dir", default="", help="待处理文件目录（预留）")
    args = parser.parse_args()

    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
