"""广西电信引流报备：静态配置。

站点地址、页面选择器、状态取值这类会随改版变动的东西集中放这里。

**浏览器配置不在这里** —— 引流和集团实名共用同一个 Chrome（9224 / ChromeGXTelecom），
浏览器操作一律转发给 ``guangxi_telecom.browser``，不要另开端口：
端口撞了会抢同一个 Chrome，profile 撞了登录态会串。
"""

from __future__ import annotations

import os
from pathlib import Path

#: 站点根地址。
SITE_ORIGIN = "https://sms.gxxcnet.cn"

#: 引流报备页面的 iframe 地址片段。
DRAINAGE_PATH = "/linghang/drainage"

#: 找业务页时用的 URL 片段。
BUSINESS_URL_KEYWORD = os.environ.get("GX_DRAINAGE_URL_KEYWORD", DRAINAGE_PATH)

# ── 数据目录 ────────────────────────────────────────────────────
# 和实名台账分开存 —— 两套业务的批次、状态语义都不同，混在一份 json 里
# 以后想单独清理或迁移都做不到。
DATA_DIR = Path(
    os.environ.get(
        "GX_DRAINAGE_DATA_DIR",
        os.path.join(
            os.environ.get("LOCALAPPDATA", str(Path.home())),
            "yunyingxw",
            "guangxi_drainage",
        ),
    )
)

# ── 按钮（实测，全部按 onclick 定位）────────────────────────────
# `a.btn-success` 在这个页面命中 2 个（导入 / 添加），靠 class 必点错。
IMPORT_BUTTON_SELECTOR = 'a[onclick="$.table.importExcel()"]'
SEARCH_BUTTON_SELECTOR = 'a[onclick="$.table.search()"]'
RESET_BUTTON_SELECTOR = 'a[onclick="$.form.reset()"]'

#: 页面自己的 JS 函数名，重置走函数调用比点按钮稳（不受搜索区折叠影响）。
SEARCH_FN = "$.table.search()"
RESET_FN = "$.form.reset()"
IMPORT_FN = "$.table.importExcel()"

# ── 时间筛选字段（实测）────────────────────────────────────────
# ⚠️ 引流页的时间输入框**没有 id**（集团实名是 #startTime / #endTime），
# 只能按 name 定位 —— 而且 name 是 `params[beginTime]`（大写 T），
# 和集团实名的 `params[begintime]`（小写 t）不一样。
START_TIME_SELECTOR = 'input[name="params[beginTime]"]'
END_TIME_SELECTOR = 'input[name="params[endTime]"]'

# ── 列表接口（实测 table.options）──────────────────────────────
LIST_URL = "/linghang/drainage/list"
IMPORT_URL = "/linghang/drainage/import"

#: 站点写死的每页行数。**引流页只有 10**（集团实名是 500）——
#: 这意味着读全表要翻很多页，大批量时会很慢，见 page_ops.read_all_rows。
PAGE_SIZE = 10

#: 页面表格的 DOM 定位（Bootstrap Table 三段结构，读 fixed-table-body 那个）。
TABLE_SELECTOR = ".fixed-table-body table"
TABLE_ROW_SELECTOR = ".fixed-table-body table tbody tr"

# ── 状态取值（实测）────────────────────────────────────────────
# 「状态」列：审核结果
STATUS_AUDIT_PASSED = "审核通过"
STATUS_AUDIT_FAILED = "审核失败"

#: 「处理状态」列：站点有没有处理完
MARK_HANDLED = "已处理"
MARK_UNHANDLED = "未处理"

#: 业务终态 —— 到这一步就不用再查了。
#: 引流页和实名页不一样：**没有跨页流转**，状态都在这一个页面上，
#: 所以终态判据只看「状态」列，不用两阶段。
FINAL_STATUSES: tuple[str, ...] = (STATUS_AUDIT_PASSED, STATUS_AUDIT_FAILED)

#: 单页读取的最长等待（秒）。
TABLE_WAIT_SECONDS = 60

#: 导入 ajax 的最长等待（秒）。
IMPORT_RESPONSE_TIMEOUT = 180
