"""上海移动：到达业务页的共用前置流程。

上传技能与查询技能是两个**独立可运行**的功能，各自从零开始，
但到达业务页之前的步骤完全一样：

    1. 接管已启动的调试浏览器（CDP 9223）
    2. 业务页已开着 → 直接复用
    3. 没开着 → 走两段人工登录（政企网厅 → 合作伙伴自维护系统）
    4. 点「代理商行业端口实名登记」入口跳到业务页
    5. 关掉「重要提示」弹窗（它初始就盖在「批量导入」按钮上）

到第 5 步为止，上传和查询做的事情完全一样；
**分岔点在业务页上**：

    上传 → 打开「批量导入」弹窗、上传文件、提交、逐条核对
    查询 → 按台账里的子端口号逐条查审批与同步状态

所以这段流程抽到这里，两个技能各自调用，避免两处各写一份
（写两份必然出现「上传能到业务页、查询到不了」这种不对称）。
"""

from __future__ import annotations

from playwright.async_api import Page

from app.operators.operator_b.browser import browser_session, find_business_page
from app.operators.operator_b.flow import dismiss_notice_dialog
from app.operators.operator_b.login import LoginTimeout, open_agent_port_page


async def reach_business_page() -> Page:
    """接管浏览器并走到业务页，返回可用的业务页面。

    步骤见模块文档字符串。已打开的业务页会直接复用——
    入口的 JKToken 是一次性的，业务页还开着时不必重新走登录。
    """
    context = await browser_session.connect()
    page = await find_business_page(context)
    if page is None:
        browser_session.set_stage("等待两段人工登录")
        page = await open_agent_port_page(context)
    # 「重要提示」弹窗在业务页一加载就出现（源码里 showDialog 初值就是 true），
    # 不关掉的话查询区的下拉框点不动、上传的「批量导入」按钮也点不到。
    await dismiss_notice_dialog(page)
    browser_session.set_stage("业务页就绪")
    return page


__all__ = ["reach_business_page", "LoginTimeout"]
