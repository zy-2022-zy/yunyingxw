"""广西电信「引流报备」适配器。

和集团实名（``guangxi_telecom``）是**同一个站点、同一个 Chrome、同一个登录态**，
所以这里**不自己接管浏览器** —— 浏览器操作一律转发给 ``guangxi_telecom.browser``。

只做业务层：引流页面的操作（``page_ops``）+ 引流台账（``ledger``）+ 查询回填（``query``）。

为什么单独一个包而不是塞进 guangxi_telecom
------------------------------------------
两页的表格结构、状态语义、导入方式都不一样（实测）：

    集团实名  13 列，pageSize=500，校验状态，importExcel()
    引流报备  20 列，pageSize=10， 状态/处理状态，$.table.importExcel()

混在一个模块里会让「列定义」「状态判据」「翻页策略」到处加 if 分支。
分开写各自独立演进，改引流不影响实名。
"""

from app.operators.guangxi_drainage import config  # noqa: F401
