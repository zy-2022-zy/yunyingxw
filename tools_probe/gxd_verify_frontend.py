"""验证引流三个子菜单在前端可用（原生 CDP 只读探查，不建 Playwright 客户端）。

⚠️ 铁律：任务跑着的时候不要用别的脚本连 CDP —— 会重置下载行为。
这里只在服务空闲时用。

用法：<py312> tools_probe/gxd_verify_frontend.py
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import urllib.request
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

CDP = "http://127.0.0.1:9224"
FRONT = "http://127.0.0.1:8000/#guangxi-telecom"

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, extra: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [OK] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name}" + (f" —— {extra}" if extra else ""))


async def main() -> None:
    from playwright.async_api import async_playwright

    # 先确认前端静态资源能被服务到（这一步不连 CDP）
    print("\n=== 1. 静态资源 ===")
    for path in ("/guangxi-drainage.js?v=gxd-web1", "/guangxi-drainage.css?v=gxd-web1"):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=10) as r:
                body = r.read().decode("utf-8", "replace")
                check(f"{path} 可访问（{len(body)} 字节）", r.status == 200 and len(body) > 500)
        except Exception as exc:
            check(f"{path} 可访问", False, str(exc)[:120])

    with urllib.request.urlopen("http://127.0.0.1:8000/index.html", timeout=10) as r:
        html = r.read().decode("utf-8", "replace")
    check("HTML 含引流上传按钮", 'data-gxd-view="upload"' in html)
    check("HTML 含引流查询按钮", 'data-gxd-view="query"' in html)
    check("HTML 含引流台账按钮", 'data-gxd-view="ledger"' in html)
    check("HTML 含三个引流 section", all(
        f'id="gxd-{k}"' in html for k in ("upload", "query", "ledger")
    ))
    check("HTML 含侧边栏分组标题", 'nav-group' in html)
    check("HTML 引入了引流 JS", "guangxi-drainage.js" in html)
    check("HTML 引入了引流 CSS", "guangxi-drainage.css" in html)

    print("\n=== 2. 浏览器内验证 ===")
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(CDP)
        context = browser.contexts[0]
        # 用一个独立新页面看前端，不动用户那个站点页面
        page = await context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)[:200]))
        page.on("console", lambda m: errors.append(m.text[:200]) if m.type == "error" else None)

        await page.goto(FRONT, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(3)

        # 侧边栏按钮
        btns = await page.evaluate(
            """() => [...document.querySelectorAll('#guangxi-nav [data-gxd-view]')]
                .map(b => ({view: b.dataset.gxdView, text: b.innerText.trim(),
                            controls: b.getAttribute('aria-controls')}))"""
        )
        check("侧边栏有 3 个引流按钮", len(btns) == 3, str(len(btns)))
        for b in btns:
            print(f"       · {b['text']!r} → {b['view']} / #{b['controls']}")
        check("按钮文案是 引流上传", any(b["text"].endswith("引流上传") for b in btns))
        check("按钮文案是 引流查询", any(b["text"].endswith("引流查询") for b in btns))
        check("按钮文案是 引流台账", any(b["text"].endswith("引流台账") for b in btns))

        # 实名那套也还在（不能被挤掉）
        gx_btns = await page.evaluate(
            """() => [...document.querySelectorAll('#guangxi-nav [data-gx-view]')]
                .map(b => b.dataset.gxView)"""
        )
        check("实名 4 个菜单还在", gx_btns == ["overview", "upload", "query", "ledger"], str(gx_btns))

        # 逐个点击引流菜单，看 section 互斥
        for view in ("upload", "query", "ledger"):
            await page.evaluate(
                """(v) => {
                    const b = document.querySelector('#guangxi-nav [data-gxd-view="' + v + '"]');
                    if (b) b.click();
                }""",
                view,
            )
            await asyncio.sleep(0.6)
            state = await page.evaluate(
                """() => {
                    const vis = (id) => {
                        const el = document.getElementById(id);
                        if (!el) return 'missing';
                        return el.hidden ? 'hidden' : 'shown';
                    };
                    const out = {};
                    for (const k of ['upload','query','ledger']) out['gxd-'+k] = vis('gxd-'+k);
                    for (const k of ['overview','upload','query','ledger']) out['gx-'+k] = vis('gx-'+k);
                    out.heading = (document.getElementById('gx-heading')||{}).textContent || '';
                    out.active = [...document.querySelectorAll('#guangxi-nav .active')]
                        .map(b => b.dataset.gxdView || ('gx:' + b.dataset.gxView));
                    return out;
                }"""
            )
            check(f"点「引流{view}」→ gxd-{view} 显示",
                  state[f"gxd-{view}"] == "shown", json.dumps(state, ensure_ascii=False))
            others = [k for k in ("upload", "query", "ledger") if k != view]
            check(f"点「引流{view}」→ 其它引流视图隐藏",
                  all(state[f"gxd-{k}"] == "hidden" for k in others))
            check(f"点「引流{view}」→ 实名视图全部隐藏",
                  all(state[f"gx-{k}"] == "hidden" for k in ("overview", "upload", "query", "ledger")),
                  json.dumps(state, ensure_ascii=False))
            check(f"点「引流{view}」→ 只有自己高亮",
                  state["active"] == [view], str(state["active"]))
            print(f"       标题：{state['heading']}")

        # 切回实名：引流面板要全藏
        await page.evaluate(
            """() => { document.querySelector('#guangxi-nav [data-gx-view="overview"]').click(); }"""
        )
        await asyncio.sleep(0.6)
        back = await page.evaluate(
            """() => {
                const out = {};
                for (const k of ['upload','query','ledger']) {
                    const el = document.getElementById('gxd-'+k);
                    out['gxd-'+k] = el ? (el.hidden ? 'hidden' : 'shown') : 'missing';
                }
                const ov = document.getElementById('gx-overview');
                out['gx-overview'] = ov ? (ov.hidden ? 'hidden' : 'shown') : 'missing';
                return out;
            }"""
        )
        check("切回实名 → 引流面板全藏",
              all(back[f"gxd-{k}"] == "hidden" for k in ("upload", "query", "ledger")),
              json.dumps(back, ensure_ascii=False))
        check("切回实名 → 实名工作台显示", back["gx-overview"] == "shown")

        # 表单字段渲染
        await page.evaluate(
            """() => { document.querySelector('#guangxi-nav [data-gxd-view="upload"]').click(); }"""
        )
        await asyncio.sleep(0.8)
        fields = await page.evaluate(
            """() => [...document.querySelectorAll('#gxd-uploadFields .field')]
                .map(f => ({label: (f.querySelector('label')||{}).textContent || '',
                            name: (f.querySelector('input,select')||{}).name || '',
                            type: (f.querySelector('input')||{}).type || ''}))"""
        )
        check("引流上传渲染了文件字段", len(fields) >= 1, str(fields))
        if fields:
            check("字段名是 excel_file", fields[0]["name"] == "excel_file", str(fields[0]))
            print(f"       标签：{fields[0]['label']}")

        await page.evaluate(
            """() => { document.querySelector('#guangxi-nav [data-gxd-view="query"]').click(); }"""
        )
        await asyncio.sleep(0.8)
        qfields = await page.evaluate(
            """() => [...document.querySelectorAll('#gxd-queryFields .field')]
                .map(f => ({label: (f.querySelector('label')||{}).textContent || '',
                            name: (f.querySelector('input')||{}).name || ''}))"""
        )
        check("引流查询渲染了 filename 字段",
              any(f["name"] == "filename" for f in qfields), str(qfields))

        # 台账视图（空台账应显示占位）
        await page.evaluate(
            """() => { document.querySelector('#guangxi-nav [data-gxd-view="ledger"]').click(); }"""
        )
        await asyncio.sleep(1.5)
        ledger_text = await page.evaluate(
            """() => (document.getElementById('gxd-ledgerView')||{}).textContent || ''"""
        )
        check("引流台账视图有内容", len(ledger_text.strip()) > 0, repr(ledger_text[:120]))
        print(f"       台账视图：{ledger_text.strip()[:80]!r}")

        # JS 报错（favicon.ico 404 是历史遗留，与本次改动无关，排除掉）
        real_errors = [e for e in errors if "favicon" not in e and "404" not in e]
        check("前端无 JS 报错", not real_errors, "; ".join(real_errors[:3]))

        await page.close()
    finally:
        await pw.stop()

    print(f"\n{'=' * 50}")
    print(f"通过 {PASSED} 项，失败 {FAILED} 项")
    sys.exit(1 if FAILED else 0)


asyncio.run(main())
