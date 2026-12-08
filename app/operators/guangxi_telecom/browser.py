"""广西电信：浏览器会话（CDP 接管用户手动登录的 Chrome）。

为什么是「接管」而不是自己启动
------------------------------
站点登录要短信验证码，程序做不了。所以走「人工登录 + 程序接管」：
用户先用专用 profile 手动把 Chrome 开起来并登录，程序通过 CDP 连上
同一个浏览器，直接复用它的登录态。服务全程不关闭浏览器，下次接着用。

怎么把这个 Chrome 开起来
-----------------------
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" ^
        --remote-debugging-port=9224 ^
        --user-data-dir="%LOCALAPPDATA%\\ChromeGXTelecom"

端口和 user-data-dir 必须和上海移动（9223 / ChromeSHMobile）分开，
否则两个运营商会抢同一个浏览器实例。

TODO
----
登录判据还没定，`wait_login` 目前只是个能跑的空壳：它只负责等
`LOGIN_SUCCESS_TEXT` 出现。等你把站点摸清，在 config.py 里填上
`LOGIN_SUCCESS_TEXT`（登录后才出现的菜单文本），这个函数就生效了。
"""

from __future__ import annotations

import asyncio

from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    async_playwright,
)

from app.operators.guangxi_telecom import config as cfg


class LoginTimeout(RuntimeError):
    """等人工登录等超时了。"""


class Session:
    """一个 CDP 连接的生命周期。全局用下面那个 `session` 单例。"""

    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    async def connect(self) -> BrowserContext:
        """连上已在运行的 Chrome。连不上就抛错，不要偷偷自己启一个。

        自己启动的浏览器没有登录态，等于白跑一遍还得等人来登录，
        所以宁可报错让用户先把浏览器开起来。
        """
        if self._context is not None:
            return self._context

        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(cfg.CDP_URL)
        except PlaywrightError as exc:
            await self._stop_playwright()
            raise RuntimeError(
                f"连不上浏览器（{cfg.CDP_URL}）。请先用专用 profile 启动 Chrome：\n"
                f'  chrome.exe --remote-debugging-port=9224 '
                f'--user-data-dir="%LOCALAPPDATA%\\ChromeGXTelecom"\n'
                f"原始错误：{type(exc).__name__}: {exc}"
            ) from exc

        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else await self._browser.new_context()
        return self._context

    async def pages(self) -> list[Page]:
        context = await self.connect()
        return list(context.pages)

    async def close(self) -> None:
        """断开连接。**不关浏览器**——登录态要留着给下次用。"""
        self._context = None
        self._browser = None
        await self._stop_playwright()

    async def _stop_playwright(self) -> None:
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


#: 全局单例：整个进程共用一个 CDP 连接。
session = Session()


async def find_business_page(context: BrowserContext) -> Page | None:
    """在已打开的页面里找业务页。

    判定依据是 URL 里的关键词（config.BUSINESS_URL_KEYWORD），
    **不要用页面标题**——标题会随「未读消息数」这类东西变化。
    """
    keyword = cfg.BUSINESS_URL_KEYWORD
    if not keyword:
        return None
    for page in context.pages:
        if keyword in (page.url or ""):
            return page
    return None


async def find_login_page(context: BrowserContext) -> Page | None:
    """找登录页（还没登录时用）。"""
    if not cfg.LOGIN_URL:
        return None
    origin = cfg.LOGIN_URL.split("/")[2] if "//" in cfg.LOGIN_URL else ""
    for page in context.pages:
        if origin and origin in (page.url or ""):
            return page
    return None


async def wait_login(context: BrowserContext, timeout: int | None = None) -> Page:
    """等人工登录完成，返回业务页。

    每轮都先看「业务页是不是已经开着」——用户可能早就登录好、页面也开着了，
    这时候再傻等 900 秒就是纯浪费（上海移动踩过这个坑，一次请求卡了 906 秒）。
    """
    deadline = asyncio.get_event_loop().time() + (timeout or cfg.LOGIN_WAIT_SECONDS)
    hint = cfg.LOGIN_SUCCESS_TEXT

    while asyncio.get_event_loop().time() < deadline:
        business = await find_business_page(context)
        if business is not None:
            return business

        if hint:
            for page in context.pages:
                try:
                    if await page.locator(f"text={hint}").count():
                        return page
                except PlaywrightError:
                    continue
        await asyncio.sleep(2)

    raise LoginTimeout(
        "等待人工登录超时。请在浏览器里完成登录，并打开业务页面后重试。"
    )
