"""上海移动：从合作伙伴自维护系统首页进入业务页面。

入口菜单节点没有 id / class / href，唯一入口是文本本身，
点击后由 jumpToJKWT(1) 换取 JKToken 并 window.open 新标签页。
"""

from __future__ import annotations

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from app.core.action_pacing import wait_between_actions
from app.operators.operator_b.config import (
    ENTRY_MENU_ONCLICK,
    ENTRY_MENU_TEXT,
    PAGE_PATH_AGENT_PORT,
)


async def find_entry_menu(page: Page) -> "object":
    """定位入口菜单节点并确认唯一性。"""
    locator = page.get_by_text(ENTRY_MENU_TEXT, exact=True)
    count = await locator.count()
    if count != 1:
        raise RuntimeError(
            f"入口菜单「{ENTRY_MENU_TEXT}」匹配到 {count} 个，无法唯一定位。"
        )
    return locator


async def read_agent_identity(page: Page) -> dict:
    """从当前页面读取代理商身份信息。

    agentId / agentName 会随登录会话变化，必须动态读取，不能硬编码。
    """
    identity = await page.evaluate(
        """() => {
            const pick = (key) => {
                const el = document.querySelector(`input[name="${key}"]`)
                    || document.getElementById(key);
                return el ? (el.value || '').trim() : '';
            };
            // 退路：从页面脚本里抓 jumpToJKWT 源码中拼接的 agentId/agentName
            let agentId = pick('agentId');
            let agentName = pick('agentName');
            if (!agentId || !agentName) {
                try {
                    const src = jumpToJKWT.toString();
                    const idM = src.match(/agentId=([A-Za-z0-9]+)/);
                    const nameM = src.match(/agentName=([A-Za-z0-9]+)/);
                    if (idM) agentId = agentId || idM[1];
                    if (nameM) agentName = agentName || nameM[1];
                } catch (e) { /* 忽略，走下面的空值判断 */ }
            }
            return { agentId, agentName };
        }"""
    )
    return {"agent_id": identity.get("agentId", ""), "agent_name": identity.get("agentName", "")}


async def _capture_alert(page: Page) -> None:
    """挂上原生 alert 监听。

    换取 JKToken 失败时页面会弹原生 alert「系统繁忙，请稍后重试！」。
    不监听的话这个 alert 会挂住页面的 JS 事件循环，
    后续 expect_page 会一直等到超时，最后报出来的是「找不到入口」
    这种跟真实原因八竿子打不着的错。
    """
    async def on_dialog(dialog) -> None:
        try:
            dialog.message  # 触发一次读取，确保拿到内容
            await dialog.dismiss()
        except PlaywrightError:
            pass

    page.on("dialog", on_dialog)


async def _entry_onclick(menu) -> str:
    """取入口节点自身或其祖先上的 onclick。

    get_by_text(exact=True) 命中的往往是最内层的文本节点，
    onclick 挂在更外层的 li/a 上，所以要往上找。
    找不到就返回空串——不能因为这个判据缺失就拦住整条流程。
    """
    try:
        onclick = await menu.evaluate(
            """el => {
                for (let n = el, i = 0; n && i < 6; n = n.parentElement, i++) {
                    const oc = n.getAttribute && n.getAttribute('onclick');
                    if (oc) return oc;
                }
                return '';
            }"""
        )
    except PlaywrightError:
        return ""
    return str(onclick or "")


async def open_business_page(page: Page, timeout_ms: int = 30_000) -> Page:
    """点击入口菜单，返回新打开的业务页面。

    jumpToJKWT 会先向后台换取一次性 JKToken 再 window.open，
    服务端对令牌有一次性/时效校验，失败时页面弹出
    「系统繁忙，请稍后重试！」的原生 alert。因此必须：
      1. 提前挂上原生弹窗监听，避免 alert 阻塞后续操作；
      2. 点击后立刻监听 context 的 page 事件抢占新标签页。

    点击前软校验入口的 onclick：同页面上「代理商行业端口实名登记」与
    「行业短信端口实名登记」文本相近，点错会跳到不相干的业务页。
    找到 onclick 却不是 jumpToJKWT(1) 就直接报错；
    找不到 onclick 不阻断（判据缺失不是错误），改由落点 URL 兜底。

    新页签打开后校验 URL 确实是端口实名登记页：
    令牌被拒时页面可能停在合作伙伴首页而不是业务页，
    直接返回它的话，后面所有查询都作用在错的页面上，报错还很难懂。
    """
    await _capture_alert(page)
    menu = await find_entry_menu(page)

    onclick = await _entry_onclick(menu)
    if onclick and ENTRY_MENU_ONCLICK not in onclick.replace(" ", ""):
        raise RuntimeError(
            f"入口菜单「{ENTRY_MENU_TEXT}」的 onclick 是 {onclick!r}，"
            f"不是预期的 {ENTRY_MENU_ONCLICK!r}，可能点到了同名的其它入口。"
        )

    async with page.context.expect_page(timeout=timeout_ms) as new_page_info:
        await menu.click(timeout=timeout_ms)
        await wait_between_actions()

    new_page = await new_page_info.value
    # 等新页面的业务内容真正开始渲染，避免读到空白骨架。
    try:
        await new_page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightError:
        pass

    # 校验落点：必须是端口实名登记业务页。
    # 令牌无效或过期时服务端可能不放行，页面停在合作伙伴首页。
    url = new_page.url or ""
    if PAGE_PATH_AGENT_PORT not in url:
        raise RuntimeError(
            f"点击入口后打开的不是端口实名登记业务页：{url}。"
            f"期望 URL 含 {PAGE_PATH_AGENT_PORT}。"
            "可能是 JKToken 换取失败或已过期（令牌一次性），"
            "请关闭该页签后重新登录再试。"
        )

    return new_page
