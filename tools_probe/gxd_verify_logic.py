"""核对引流上传/查询链路与用户口述是否一致（只读探查，不点任何按钮）。

要确认三件事：
1. 菜单路径是不是「领航接口 → 引流报备」，href 是不是 /linghang/drainage
2. 导入按钮的 onclick 是不是 $.table.importExcel()
3. 页面现有数据里，同一子端口是否真的有多条记录（决定三级键是否必要）

⚠️ 铁律：任务跑着不要连 CDP。这里只在服务空闲时用。

用法：<py312> tools_probe/gxd_verify_logic.py
"""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CDP = "http://127.0.0.1:9224"


async def main() -> None:
    from playwright.async_api import async_playwright

    from app.operators.guangxi_drainage import config as cfg
    from app.operators.guangxi_drainage import page_ops as po

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(CDP)
        context = browser.contexts[0]
        page = next((p for p in context.pages if "gxxcnet.cn" in (p.url or "")), None)
        if page is None:
            print("没有已打开的广西电信页面，先在助手里点「打开广西电信 Chrome」。")
            return

        print("\n=== 1. 菜单结构：领航接口 → 引流报备？ ===")
        menus = await page.evaluate(
            """() => [...document.querySelectorAll('a.menuItem')].map(el => ({
                href: el.getAttribute('href') || '',
                text: (el.innerText || '').trim(),
                parent: (el.parentElement && el.parentElement.className) || '',
            }))"""
        )
        for m in menus:
            mark = "  ← 引流报备" if m["href"] == cfg.DRAINAGE_PATH else ""
            print(f"   {m['href']:<26} {m['text']!r}{mark}")

        target = next((m for m in menus if m["href"] == cfg.DRAINAGE_PATH), None)
        print(f"\n   结论：菜单里有 href={cfg.DRAINAGE_PATH} 的入口 → {bool(target)}")
        if target:
            print(f"   文案：{target['text']!r}")

        print("\n=== 2. 切到引流页，看导入按钮 ===")
        frame = await po.goto_drainage(page)
        print(f"   可见 frame URL: {frame.url}")

        buttons = await frame.evaluate(
            """() => [...document.querySelectorAll('a.btn-success, a[onclick]')].map(el => ({
                onclick: el.getAttribute('onclick') || '',
                text: (el.innerText || '').trim(),
                cls: el.className || '',
            })).filter(b => b.onclick)"""
        )
        for b in buttons:
            mark = "  ← 导入" if b["onclick"] == cfg.IMPORT_FN else ""
            print(f"   {b['onclick']:<32} {b['text']!r} [{b['cls']}]{mark}")

        print("\n=== 3. 时间筛选字段 ===")
        time_fields = await frame.evaluate(
            """() => [...document.querySelectorAll('input[name*="Time"], input[name*="time"]')]
                .map(el => ({name: el.name || '', id: el.id || '',
                             type: el.type || '', value: el.value || ''}))"""
        )
        for f in time_fields:
            print(f"   name={f['name']!r} id={f['id']!r} type={f['type']!r}")
        names = {f["name"] for f in time_fields}
        print(f"\n   期望 params[beginTime]（大写 T）→ {'params[beginTime]' in names}")
        print(f"   期望 params[endTime]（大写 T）  → {'params[endTime]' in names}")

        print("\n=== 4. 现有数据的子端口分布（决定匹配键要不要三级）===")
        await po.reset_search_form(frame)
        await po.click_search(frame)
        await po.wait_table_ready(frame)
        rows = await po.read_all_rows(frame)
        print(f"   共读到 {len(rows)} 行")

        from collections import Counter

        ports = Counter(str(r.get("子端口号") or "").strip() for r in rows)
        dup = {p: c for p, c in ports.items() if c > 1 and p}
        print(f"   不同子端口 {len(ports)} 个")
        if dup:
            print(f"   ⚠️ 有子端口出现多次：{dup}")
            for port in dup:
                same = [r for r in rows if str(r.get("子端口号") or "").strip() == port]
                print(f"\n   子端口 {port} 的 {len(same)} 条记录：")
                for r in same:
                    print(f"     模板名称={r.get('模板名称')!r} "
                          f"入库={r.get('入库时间')!r} 状态={r.get('状态')!r}")
        else:
            print("   现有数据里没有重复子端口 —— 但这不代表以后没有")

        print("\n=== 5. 模板名称列的实际取值 ===")
        for r in rows[:8]:
            print(f"   端口={r.get('子端口号')!r:<14} "
                  f"模板={r.get('模板名称')!r:<24} 状态={r.get('状态')!r}")

        print("\n=== 6. 状态 / 处理状态取值域 ===")
        from collections import Counter as C2

        print("   状态：", dict(C2(str(r.get("状态") or "") for r in rows)))
        print("   处理状态：", dict(C2(str(r.get("处理状态") or "") for r in rows)))

    finally:
        await pw.stop()


asyncio.run(main())
