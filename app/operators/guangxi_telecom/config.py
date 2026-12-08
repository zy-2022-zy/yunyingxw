"""广西电信：静态配置。

站点地址、登录判据、业务字段这类会随系统改版变动的东西集中放这里，
改版时只改配置不改逻辑。

TODO（等你把站点摸清后补上）
--------------------------
1. LOGIN_URL / HOME_URL：登录页和登录后的首页地址
2. LOGIN_SUCCESS_*：登录成功的判据。**不要用 URL 判断**——上海移动登录
   成功后地址栏还停在 method=login，URL 完全不可靠。优先找一个只在登录后
   才出现的元素（菜单文本最稳，比如「XX 管理」这种入口）
3. 业务字段的编码映射（页面上返回的是 1/2/3 还是中文）
"""

import os
from pathlib import Path

# ── 浏览器接管 ──────────────────────────────────────────────────
# 服务不负责启动浏览器，只通过 CDP 接管用户手动登录好的 Chrome。
#
# 端口和 profile 必须和其他运营商分开：
#   · 端口撞了 → 两个运营商会抢同一个 Chrome，互相把对方的页面关掉/导航走
#   · profile 撞了 → 登录态串号，A 家的 cookie 出现在 B 家
# 上海移动用的是 9223 / ChromeSHMobile，这里避开。
CDP_URL = os.environ.get("GX_TELECOM_CDP_URL", "http://127.0.0.1:9224")
CDP_PROFILE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", str(Path.home())), "ChromeGXTelecom"
)

# ── 站点地址 ────────────────────────────────────────────────────
# 站点：公信云短信上云平台。未登录访问 /index 会跳到 /login。
LOGIN_URL = os.environ.get(
    "GX_TELECOM_LOGIN_URL", "https://sms.gxxcnet.cn/index"
)
#: 登录后打开的首页。留空则复用 LOGIN_URL（未登录会自动跳登录页）。
HOME_URL = os.environ.get("GX_TELECOM_HOME_URL", "https://sms.gxxcnet.cn/index")

# 用来判断页面归属的 URL 片段（找已打开的业务页时用）。
# 集团实名页面地址 https://sms.gxxcnet.cn/linghang/minorport，
# 这个片段只在登录后点进「领航接口 → 集团实名」才会出现。
BUSINESS_URL_KEYWORD = os.environ.get(
    "GX_TELECOM_URL_KEYWORD", "/linghang/minorport"
)

# ── 登录判据 ────────────────────────────────────────────────────
# 登录后才出现的外层菜单文本。
# 实测：外层页面的菜单有「领航接口」「个人中心」「主端口」「子端口」等，
# 其中「领航接口」是集团实名/引流报备的父级入口，只在登录后渲染。
# 注意**不要用「集团实名」** —— 它是折叠子菜单，未展开时 innerText 取不到。
LOGIN_SUCCESS_TEXT = os.environ.get("GX_TELECOM_LOGIN_TEXT", "领航接口")

#: 登录后页面上显示的企业名，可作为登录成功的第二重判据。
LOGIN_COMPANY_TEXT = "广州市玄武无线科技股份有限公司"

#: 人工登录等待上限（秒）。短信验证码可能收不到、要重发，给足。
LOGIN_WAIT_SECONDS = int(os.environ.get("GX_TELECOM_LOGIN_WAIT", "900"))

# ── 数据目录 ────────────────────────────────────────────────────
# 各运营商的落盘数据一律按 id 隔离，避免和上海移动/北京移动混在一起。
DATA_DIR = Path(
    os.environ.get(
        "GX_TELECOM_DATA_DIR",
        os.path.join(
            os.environ.get("LOCALAPPDATA", str(Path.home())), "yunyingxw", "guangxi_telecom"
        ),
    )
)
