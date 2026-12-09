"""引流上传链路 dry-run：逐步走一遍导入流程，**每一步停下截图，不点「导入」提交**。

要确认的是导入弹层的结构 —— 目前的常量是按集团实名推的：
  · layer 弹层弹在最外层窗口（top），不在 iframe 里
  · 文件框是 .layui-layer input[type=file]#file
  · 确认按钮是 .layui-layer-btn a.layui-layer-btn0

任一不符，这里会如实报出来（不静默失败）。

⚠️ 全程只读 + 只点「导入」按钮打开弹层，**不上传文件、不提交**，
   弹层看完就关掉，不改动站点任何数据。

用法：<py312> tools_probe/gxd_dryrun_import.py
"""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CDP = "http://127.0.0.1:9224"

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

    from app.operators.guangxi_drainage import config as cfg
    from app.operators.guangxi_drainage import page_ops as po

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(CDP)
        context = browser.contexts[0]
        page = next((p for p in context.pages if "gxxcnet.cn" in (p.url or "")), None)
        if page is None:
            print("没有已打开的广西电信页面。")
            return

        print("\n=== 1. 切到引流报备页 ===")
        # 上一次跑可能留下遮罩（引流 iframe 里 window.layer.closeAll() 无效）
        cleared = await po.force_clear_layers(page)
        if cleared:
            print(f"   开场清了 {cleared} 个残留弹层/遮罩")
        frame = await po.goto_drainage(page)
        check("可见 frame 是引流页", cfg.DRAINAGE_PATH in frame.url, frame.url)
        print(f"   frame URL: {frame.url}")

        print("\n=== 2. 点「导入」按钮 ===")
        await po.click_import_button(frame)
        await asyncio.sleep(2)

        print("\n=== 3. 弹层结构核对 ===")
        # ⚠️ 实测：引流页弹层在 **iframe** 里（集团实名是 top）—— 这是按实名推的假设
        #    第一次真跑时发现并已修掉。这里复核修后的定位能不能拿到。
        scope = await po._wait_layer(page, timeout=10_000)
        in_frame = scope is not page
        print(f"   _wait_layer 返回的是 {'iframe' if in_frame else '最外层窗口'}")
        check("弹层定位成功", scope is not None)

        # 拿弹层内的元素 —— 必须用 scope，不能用 page
        info = await scope.evaluate(
            """() => {
                const layer = document.querySelector('.layui-layer');
                if (!layer) return null;
                return {
                    title: (layer.querySelector('.layui-layer-title')||{}).textContent || '',
                    fileInputs: [...layer.querySelectorAll('input[type="file"]')]
                        .map(el => ({id: el.id || '', name: el.name || ''})),
                    buttons: [...layer.querySelectorAll('.layui-layer-btn a')]
                        .map(el => ({cls: el.className || '', text: (el.innerText||'').trim()})),
                    enctype: (layer.querySelector('form')||{}).enctype || '',
                };
            }"""
        )
        if info:
            print(f"   弹层标题: {info['title']!r}")
            print(f"   file input: {info['fileInputs']}")
            print(f"   按钮: {info['buttons']}")
            check("弹层标题是「导入引流报备数据」", "引流报备" in info["title"], info["title"])
            check("scope 里能拿到文件框", len(info["fileInputs"]) > 0)
            check("文件框 id=file", any(f["id"] == "file" for f in info["fileInputs"]),
                  str(info["fileInputs"]))
            check("scope 里能拿到确认按钮", len(info["buttons"]) > 0)
            check("有 layui-layer-btn0",
                  any("layui-layer-btn0" in b["cls"] for b in info["buttons"]),
                  str(info["buttons"]))
            check("表单是 multipart", "multipart" in info["enctype"], info["enctype"])

        # 关键：用 scope 定位的 locator 真能操作（attached / visible）
        file_locator = scope.locator(po.LAYER_FILE_INPUT).first
        check("文件框 locator 能取到（attached）",
              await file_locator.count() > 0, "count=0 —— scope 选错了层")
        btn_locator = scope.locator(po.LAYER_CONFIRM_BUTTON).first
        check("确认按钮 locator 能取到且可见",
              await btn_locator.count() > 0 and await btn_locator.is_visible(),
              "取不到或不可见 —— scope 选错了层")

        # 反向验证：top 上确实找不到（证明修的必要性）
        top_count = await page.locator(po.LAYER_FILE_INPUT).count()
        print(f"   对照：top 层找文件框 count={top_count}（预期 0，证明必须用 scope）")
        check("top 层确实找不到文件框（必须用 scope）", top_count == 0, str(top_count))

        print("\n=== 4. 导入/列表接口地址（实测确认）===")
        # 实测结论：页面 table 配置是 `prefix + "/import"` / `prefix + "/list"`，
        # prefix = /linghang/drainage → 真实地址带站点域名。
        # 列表接口已由「点搜索」时的真实请求印证：
        #   POST https://sms.gxxcnet.cn/linghang/drainage/list?<token>
        # 注意请求带一次性 token 参数，所以 expect_response 用「子串匹配」而不是全等。
        src = await frame.evaluate(
            """() => [...document.querySelectorAll('script')]
                .map(s => s.textContent || '').join('\\n')"""
        )
        check("页面配置是 prefix + /import",
              'importUrl: prefix + "/import"' in src)
        check("页面配置是 prefix + /list",
              'prefix + "/list"' in src or 'url: prefix + "/list"' in src)
        check("配置的 IMPORT_URL 与实测一致",
              cfg.IMPORT_URL == "/linghang/drainage/import", cfg.IMPORT_URL)
        check("配置的 LIST_URL 与实测一致",
              cfg.LIST_URL == "/linghang/drainage/list", cfg.LIST_URL)
        print(f"   IMPORT_URL = {cfg.IMPORT_URL}")
        print(f"   LIST_URL   = {cfg.LIST_URL}")
        print("   （列表接口已由真实请求 POST /linghang/drainage/list?<token> 印证）")

        print("\n=== 5. 试着调大 pageSize（关键：决定读全表成本）===")
        # 关掉弹层再测，别让遮罩挡住
        await po.force_clear_layers(page)
        await asyncio.sleep(1)
        await po.reset_search_form(frame)
        await po.click_search(frame)
        await po.wait_table_ready(frame)
        before = await po.read_table_rows(frame, po.DRAINAGE_COLUMNS)
        total_before = await po.read_total_count(frame)
        print(f"   调前：当前页 {len(before)} 行，总数 {total_before}")

        effective = await po.try_raise_page_size(frame, 50)
        after = await po.read_table_rows(frame, po.DRAINAGE_COLUMNS)
        total_after = await po.read_total_count(frame)
        print(f"   调后：当前页 {len(after)} 行，总数 {total_after}，生效 pageSize={effective}")
        check("pageSize 调大后总条数不变", total_before == total_after,
              f"{total_before} → {total_after}")
        if total_after > 10:
            check("调大后单页能读到超过 10 行", len(after) > 10,
                  f"只读到 {len(after)} 行 —— 说明调大没生效，将按 10 硬翻")
        else:
            print(f"   （总共只有 {total_after} 条，测不出调大效果，逻辑已由自检覆盖）")
        # 调回去，别留副作用
        await po._set_page_size(frame, 10)
        print("   已把 pageSize 调回 10（不留副作用）")

        print("\n=== 6. 收尾：关掉弹层 ===")
        await po.dismiss_result_dialog(page, timeout=3)
        closed = await po.force_clear_layers(page)
        print(f"   硬清 {closed} 个残留弹层/遮罩")
        layers_left = 0
        for f in [page.main_frame] + [x for x in page.frames if x != page.main_frame]:
            try:
                layers_left += await f.locator(po.LAYER_SELECTOR).count()
            except Exception:
                pass
        check("弹层已清空", layers_left == 0, str(layers_left))

    finally:
        await pw.stop()

    print(f"\n{'=' * 50}")
    print(f"通过 {PASSED} 项，失败 {FAILED} 项")
    sys.exit(1 if FAILED else 0)


asyncio.run(main())
