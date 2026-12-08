"""上海移动：两段人工登录与入口跳转。

登录特点
--------
上海移动需要连续完成两段互相独立的登录，缺一不可：

1. 政企网厅首页（STEP1_PORTAL_URL）—— 人工完成短信验证码登录；
2. 合作伙伴自维护系统（STEP2_PARTNER_URL）—— 再人工完成一次登录。

两段都完成后，才停在承载「代理商行业端口实名登记」入口的页面。

一次性入口
----------
「代理商行业端口实名登记」由 jumpToJKWT(1) 换取一次性 JKToken 后
window.open 新标签页。该令牌一次性有效：业务页一旦关闭，
必须重新走完两段登录才能再次打开。因此本模块不会主动关闭业务页。
"""

from __future__ import annotations

import asyncio
import logging

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from app.operators.operator_b.browser import (
    browser_session,
    find_business_page,
    unpin_chrome_window,
)
from app.operators.operator_b.config import (
    ENTRY_MENU_TEXT,
    LOGIN_WAIT_SECONDS,
    STEP1_LOGIN_LINK_CLASS,
    STEP1_LOGIN_LINK_TEXT,
    STEP1_PORTAL_URL,
    STEP2_PARTNER_URL,
)
from app.operators.operator_b.navigation import open_business_page

#: 登录等待过程的日志。用户反馈「登录了但不往下走」时，
#: 光看界面停在「等待第一段登录」分不清是没登录、还是判定卡住，
#: 这里把每轮判定的结果打出来。
logger = logging.getLogger("sh_mobile.login")


class LoginTimeout(RuntimeError):
    """人工登录未在预期时间内完成。"""


async def _wait_first_segment(context, timeout_seconds: int) -> None:
    """等待第一段（政企网厅）登录完成。

    判定依据：未登录时顶部有一个 class=login_a 的「登录」链接，
    登录后该链接消失或文案改变（实测变成「135****6148，下午好！」）。

    为什么每轮都重新找页面
    ----------------------
    死守一个 ``page`` 对象会踩坑：用户登录过程中页面可能整页跳转、
    被替换，旧 page 句柄就失效了——``locator`` 调用抛
    ``PlaywrightError``，被这里吞掉后**每 2 秒重试一次、永远不返回**。
    表现是服务一直卡在「等待第一段登录」，可用户明明已经登录完了。

    所以每轮都从 context 里按 URL 重新取最新的页面。
    """
    deadline = asyncio.get_event_loop().time() + timeout_seconds
    last_note = ""
    while asyncio.get_event_loop().time() < deadline:
        # 业务页已经在了就立刻收工：用户可能自己点入口把业务页开出来了，
        # 此时再要求登录毫无意义。实测有人登录完顺手把业务页点开，
        # 服务却仍死等入口菜单，一直挂到 900 秒超时（第一条请求正好 906 秒）。
        business = await _business_page_ready(context)
        if business is not None:
            logger.info("第一段登录：业务页已打开，跳过登录等待")
            return
        # 每轮重新找页面：页面可能被替换，旧句柄会失效。
        page = _find_page(context, "/powerNew/service/index.html")
        if page is None:
            if last_note != "找不到登录页":
                logger.info("第一段登录：暂时找不到政企网厅页面，继续等")
                last_note = "找不到登录页"
            await asyncio.sleep(2)
            continue
        try:
            if page.is_closed():
                await asyncio.sleep(2)
                continue
            link = page.locator(f"a.{STEP1_LOGIN_LINK_CLASS}").first
            count = await link.count()
            if count == 0:
                logger.info("第一段登录完成：页面已无登录链接")
                return
            text = (await link.inner_text()).strip()
            if text != STEP1_LOGIN_LINK_TEXT:
                logger.info("第一段登录完成：顶部文案变为 %r", text[:30])
                return
            if last_note != text:
                logger.info("第一段登录：仍在登录页，顶部文案 %r", text[:20])
                last_note = text
        except PlaywrightError as exc:
            # 页面正在跳转 / 句柄失效——不是失败，下一轮重新取页面再判。
            if last_note != "页面不可用":
                logger.info("第一段登录：页面暂不可用（%s），稍后重试", exc)
                last_note = "页面不可用"
        await asyncio.sleep(2)

    raise LoginTimeout(
        f"第一段登录（政企网厅）未在 {timeout_seconds} 秒内完成，"
        "请在浏览器中手动完成短信验证码登录。"
    )


async def _wait_second_segment(context, timeout_seconds: int) -> None:
    """等待第二段（合作伙伴自维护系统）登录完成。

    判定依据：登录成功后页面会出现「代理商行业端口实名登记」入口菜单。
    这个标志比页面文案可靠——它正是后续要点的那个节点。

    注意不能用 URL 判定：实测登录成功后地址栏仍停在 method=login，
    会把已登录误判成未登录。

    与第一段同理，每轮重新找页面——死守旧句柄会在页面跳转后失效。
    """
    deadline = asyncio.get_event_loop().time() + timeout_seconds
    last_note = ""
    while asyncio.get_event_loop().time() < deadline:
        business = await _business_page_ready(context)
        if business is not None:
            logger.info("第二段登录：业务页已打开，跳过登录等待")
            return
        page = _find_page(context, "/partner/")
        if page is None:
            if last_note != "找不到合作伙伴页":
                logger.info("第二段登录：暂时找不到合作伙伴页面，继续等")
                last_note = "找不到合作伙伴页"
            await asyncio.sleep(2)
            continue
        try:
            if page.is_closed():
                await asyncio.sleep(2)
                continue
            if await page.locator(f"text={ENTRY_MENU_TEXT}").count() > 0:
                logger.info("第二段登录完成：已出现入口菜单")
                return
            if last_note != "等待入口菜单":
                logger.info("第二段登录：页面已开，等待「%s」入口出现", ENTRY_MENU_TEXT)
                last_note = "等待入口菜单"
        except PlaywrightError as exc:
            if last_note != "页面不可用":
                logger.info("第二段登录：页面暂不可用（%s），稍后重试", exc)
                last_note = "页面不可用"
        await asyncio.sleep(2)

    raise LoginTimeout(
        f"第二段登录（合作伙伴自维护系统）未在 {timeout_seconds} 秒内完成，"
        "请在浏览器中手动完成短信验证码登录。"
    )


def _find_page(context, marker: str):
    """按 URL 片段找已打开的标签页。"""
    for p in context.pages:
        if marker in (p.url or ""):
            return p
    return None


async def _business_page_ready(context):
    """业务页是否已经打开；开着就返回它，否则 None。

    登录等待的每一轮都要先问一句：业务页在不在？
    在就没必要继续等登录——用户已经把入口点开了，
    或者上一次会话留下的页签还带着有效令牌。

    只读 ``page.url``，不碰 DOM，因此每 2 秒调一次也没有额外开销。
    """
    try:
        return await find_business_page(context)
    except PlaywrightError:
        # 上下文正在切换（页面被替换/关闭）时可能抛错，
        # 这不是失败，当作"暂时还没有"处理，下一轮再看。
        return None


async def _find_logged_in_partner_page(context):
    """找已登录的合作伙伴系统页签。

    登录态绑定在特定 session 上，**新开页签拿到的是未登录的登录表单**，
    所以必须复用已带入口菜单的那个页签，不能新开再导航。
    """
    for p in context.pages:
        if "partner" not in (p.url or ""):
            continue
        try:
            if await p.locator(f"text={ENTRY_MENU_TEXT}").count() > 0:
                return p
        except PlaywrightError:
            continue
    return None


async def run_two_stage_login(
    context,
    timeout_seconds: int = LOGIN_WAIT_SECONDS,
) -> Page:
    """完成两段登录，返回入口菜单或用户已打开的业务页。

    两段严格串行：第一段登录确认成功后，才打开第二段页面。
    第二段依赖第一段建立的会话，提前打开只会拿到未登录的登录页。

    第一段复用已打开的政企网厅页签（没有就新开一个），
    第二段同理。
    """
    stage1 = _find_page(context, "/powerNew/service/index.html")
    if stage1 is None:
        stage1 = await context.new_page()
        await stage1.goto(
            STEP1_PORTAL_URL, wait_until="domcontentloaded", timeout=60000
        )
    browser_session.set_stage("等待第一段登录（政企网厅）")
    # 传 context 而不是 page：等待期间页面可能被替换，
    # 每轮都要重新取最新页面（详见 _wait_first_segment 的说明）。
    await _wait_first_segment(context, timeout_seconds)
    business = await _business_page_ready(context)
    if business is not None:
        _finish_login()
        return business

    # 第一段已登录，此时再开第二段。
    # 已有已登录的合作伙伴页签就直接复用——新开页签会拿到未登录的登录表单。
    stage2 = await _find_logged_in_partner_page(context)
    if stage2 is None:
        stage2 = _find_page(context, "/partner/login.do")
        if stage2 is None:
            stage2 = await context.new_page()
        await stage2.goto(
            STEP2_PARTNER_URL, wait_until="domcontentloaded", timeout=60000
        )
    browser_session.set_stage("等待第二段登录（合作伙伴自维护系统）")
    # 同样传 context：第二段页面也可能在登录过程中被替换。
    await _wait_second_segment(context, timeout_seconds)
    _finish_login()
    # 等待期间页签可能变化，优先复用用户已经打开的业务页。
    return await _business_page_ready(context) or await _find_logged_in_partner_page(context) or stage2


def _finish_login() -> None:
    browser_session.set_stage("两段登录完成")
    # 登录完成了，撤掉置顶——不然这个窗口会一直压着用户自己的浏览器。
    # 置顶是为了让用户在登录时能顺利切过去。
    try:
        unpin_chrome_window()
    except Exception:
        pass


async def open_agent_port_page(
    context,
    timeout_ms: int = 30_000,
) -> Page:
    """两段登录后点击入口，返回业务页面。

    若业务页已存在（本次会话内打开过且未关闭），直接复用，
    不重复点击一次性入口。
    """
    existing = [
        p for p in context.pages if "agentIndustrySMSPort" in (p.url or "")
    ]
    if existing:
        return existing[0]

    stage2 = await run_two_stage_login(context)

    # 登录等待期间用户可能自己把业务页点开了（``_wait_*_segment`` 识别到
    # 业务页就会提前返回）。这时再去点入口会多开一个标签页，
    # 而且入口用的 JKToken 是一次性的，多点一次又多一次被拒的机会。
    # 所以点入口前再确认一遍。
    existing = await _business_page_ready(context)
    if existing is not None:
        logger.info("登录结束后业务页已存在，直接复用")
        return existing

    return await open_business_page(stage2, timeout_ms)
