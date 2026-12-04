"""上海移动报备：静态配置。

所有与具体业务相关的常量集中在此，便于系统改版时只改配置不改逻辑。

重要说明
----------
代理商身份（agent_id / agent_name）随登录会话变化，禁止硬编码到脚本里；
运行时必须从当前页面动态读取。下方常量仅作为结构说明占位。
"""

import os
from pathlib import Path

# ── 入口定位（合作伙伴自维护系统首页）────────────────────────────
# 菜单文本即唯一定位依据：该节点无 id、无 class、无 href，
# 仅靠 onclick="jumpToJKWT(1)" 触发，CSS 选择器无法稳定定位。
ENTRY_MENU_TEXT = "代理商行业端口实名登记"
ENTRY_MENU_ONCLICK = "jumpToJKWT(1)"

# 同页面的兄弟功能入口，按需使用（参数不同）。
ENTRY_QUERY_ORDER_TEXT = "码店订单管理"      # jumpToJKWT(2)
ENTRY_SMS_PORT_TEXT = "行业短信端口实名登记"  # 另一类端口实名登记

# ── 页面地址 ────────────────────────────────────────────────────
# 业务页面由入口跳转后 window.open 新开标签页。
PAGE_PATH_AGENT_PORT = "/powerNew/agent/agentIndustrySMSPort.html"
PAGE_PATH_QUERY_ORDER = "/powerNew/agent/queryOrderInfo.html"
PAGE_ORIGIN = "https://www.sh.10086.cn"

# 换取跳转令牌（JKToken）的后台接口。
TOKEN_API_PATH = "/partner/madianConfirm.do?method=getTokenCode"

# ── 登录入口 ────────────────────────────────────────────────────
# 上海移动需要连续完成两段登录，两段互相独立，缺一不可。
#
# 第一段：政企网厅首页。人工在此完成登录（含短信验证码）。
STEP1_PORTAL_URL = "https://www.sh.10086.cn/powerNew/service/index.html"
# 第一段未登录时，顶部导航有一个 class="login_a" 的「登录」链接；
# 登录后该链接不再是「登录」，可用它判定登录完成。
STEP1_LOGIN_LINK_CLASS = "login_a"
STEP1_LOGIN_LINK_TEXT = "登录"

# 第二段：集团业务合作伙伴自维护系统。登录后停在 method=index，
# 该页面承载「代理商行业端口实名登记」等入口菜单。
STEP2_PARTNER_URL = "https://www.sh.10086.cn/partner/login.do?method=index"
# 第二段登录页（未登录时会被重定向到这里）。
STEP2_LOGIN_URL = "https://www.sh.10086.cn/partner/login.do?method=login"
# 第二段登录成功的标志文本。
LOGIN_SUCCESS_TEXT_HINT = "集团业务合作伙伴自维护系统"

# 调试浏览器（CDP 端口与专用 profile）。
# 与 app/config.py 的全局设置分开：上海移动复用用户手动登录的浏览器实例，
# 服务端不负责关闭它，避免丢失登录态。
CDP_URL = os.environ.get("SH_MOBILE_CDP_URL", "http://127.0.0.1:9223")
CDP_PROFILE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", str(Path.home())), "ChromeSHMobile"
)

# 人工登录等待时间（秒）。短信验证码需要人工操作，
# 默认给足 15 分钟——验证码可能收不到、可能需要重新取，超时太短会误杀。
LOGIN_WAIT_SECONDS = int(os.environ.get("SH_MOBILE_LOGIN_WAIT", "900"))

# ── 枚举编码 → 中文 ────────────────────────────────────────────
# 来源：Excel 模板「真实发送端口报送模板」的字段说明行（第 3/5 行）
# 页面返回的是编码，中文映射在读取结果时套用。

# 端口类型（第 9 列）：1=普通短信端口，2=5G消息端口
PORT_TYPE_MAP = {
    "1": "普通短信端口",
    "2": "5G消息端口",
}

# 操作类型（第 3 列）：新增 / 删除 / 变更
OPER_TYPE_MAP = {
    "0": "新增",
    "1": "删除",
    "2": "变更",
}

# 码号使用范围（第 5 列）：0=全国，1=省内
USAGE_RANGE_MAP = {
    "0": "全国",
    "1": "省内",
}

# 审批状态（页面 STATE 字段）：实测审批状态下拉的 6 个选项。
#
# 取值来自业务页静态源码 agentIndustrySMSPort.html 的 portOptions：
#     portOptions: [{value: '01', label: '待审批'}, {value: '07', label: '省管理员待审批'},
#                   {value: '08', label: '审批通过待同步'}, {value: '03', label: '完成同步'},
#                   {value: '04', label: '审批驳回'}, {value: '06', label: '导入失败'}]
#
# 注意编码不是连号的：03 是「完成同步」而不是「审批通过待同步」，
# 08 是「审批通过待同步」而不是「省管理员待审批」，05 未被使用。
# 错配的后果很严重：把「审批驳回」(04) 当成「完成同步」，
# 驳回记录会因为回执为空被判成「空值」而不是「上传失败」，
# 凭空多出一批需要复查的记录。
STATE_MAP = {
    "01": "待审批",
    "07": "省管理员待审批",
    "08": "审批通过待同步",
    "03": "完成同步",
    "04": "审批驳回",
    "06": "导入失败",
}

# ── 同步相关列 ────────────────────────────────────────────────
# 实测「上海移动-端口信息查询列表」的 ElTable 列定义。
# 注意 AYNC 是页面的拼写（不是 ASYNC），照抄页面原样。
#
# 同步成功与否的判定依据是**同步时间列**：
#   普通短信 → 同步网关时间 与 同步集团时间 都要有值
#   5G 消息 → 只需同步集团时间（不经过网关，同步网关时间恒空）
# 回执信息列不参与达标判定，只用来解释失败原因。
GROUP_RECEIPT_PROP = "GROUP_RESP_DESC"       # 集团回执信息
GATEWAY_RECEIPT_PROP = "GATEWAY_RESP_DESC"   # 网关回执信息
GROUP_SYNC_TIME_PROP = "AYNC_GROUP_DATE"     # 同步集团时间
GATEWAY_SYNC_TIME_PROP = "AYNC_GATEWAY_DATE"  # 同步网关时间

#: 对应的表头文字（用于在列定义里反查 property）。
GROUP_RECEIPT_LABEL = "集团回执信息"
GATEWAY_RECEIPT_LABEL = "网关回执信息"
GROUP_SYNC_TIME_LABEL = "同步集团时间"
GATEWAY_SYNC_TIME_LABEL = "同步网关时间"

#: 回执信息中代表成功的那段文字。
RECEIPT_SUCCESS = "SUCCESS"

# ── Excel 侧枚举 ───────────────────────────────────────────────
# Excel 第 9 列「端口类型」填的是 1/2，第 3 列「操作类型」与第 5 列
# 「码号使用范围」填的则是中文，与页面返回的编码不同，需分别翻译。
EXCEL_PORT_TYPE_MAP = {
    "1": "普通短信端口",
    "2": "5G消息端口",
}
EXCEL_OPER_TYPE_TEXT = ("新增", "删除", "变更")
EXCEL_USAGE_RANGE_TEXT = ("全国", "省内")

# ── Excel 模板结构 ─────────────────────────────────────────────
# 工作表名与列位置（1-based）。模板前 6 行为说明，实际数据从第 7 行开始。
EXCEL_SHEET_INDEX = 0
EXCEL_HEADER_ROW = 2        # 列名所在行
EXCEL_FIRST_DATA_ROW = 7    # 数据起始行（第 3-6 行为说明/样例）
EXCEL_COL_SERIAL = 1        # 序号（字符串数字，'1'、'2'…）
EXCEL_COL_INFO_UNIT = 2     # 信息报送单位（代理商自己，内部管理用，不同步给上级）
EXCEL_COL_OPER_TYPE = 3     # 操作类型
EXCEL_COL_LOCAL_PORT = 4    # 局数据端口（= 台账里的「主端口」）
EXCEL_COL_USAGE_RANGE = 5   # 码号使用范围
EXCEL_COL_PROVINCE = 6      # 接入省
EXCEL_COL_CITY = 7          # 接入地市（查询固定用它筛选）
EXCEL_COL_REAL_PORT = 8     # 真实发送端口号（核对键，可能含非数字字符）
EXCEL_COL_PORT_TYPE = 9     # 端口类型
EXCEL_COL_UNIT_NAME = 10    # 真实发送端口号的单位名称（= 台账里的「企业名称」）
# 下面两列模板里也有，但报备台账不需要证件信息，不读。
EXCEL_COL_CERT_TYPE = 11    # 单位证件类型
EXCEL_COL_CERT_NO = 12      # 单位证件号码（统一社会信用代码）
