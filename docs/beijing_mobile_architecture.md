# 北京移动自动化基础架构

## 设计边界

- 本地前端只负责任务提交、状态展示和人工操作入口，不承载业务规则。
- FastAPI 是唯一任务状态与业务流程管理方；后续外部业务平台直接复用同一组 API。
- 北京移动网页自动化代码放在 `app/operators/beijing_mobile/`，不依赖前端。
- 任务记录保存在当前 Windows 用户的 `%LOCALAPPDATA%/yunyingxw/beijing_mobile_tasks.sqlite3`。
- VPN 连接期间只访问任务指定的北京移动内部系统；本地页面通过 loopback 与 FastAPI 通信。
- 不把账号密码写入任务 payload 或 SQLite；后续登录凭据应采用单次执行请求/安全凭据机制。

## 当前接口

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/beijing-mobile/login` | 一键打开北京移动登录门户，或切回已打开的专用 Chrome |
| POST | `/api/beijing-mobile/tasks` | 接收并持久化任务 |
| GET | `/api/beijing-mobile/tasks` | 获取任务列表 |
| GET | `/api/beijing-mobile/tasks/{task_id}` | 获取任务详情 |
| POST | `/api/beijing-mobile/tasks/{task_id}/vpn-check` | 检测该任务对应的内部网站连通性 |
| POST | `/api/beijing-mobile/tasks/{task_id}/open-page` | 打开或切回该任务的专用 Chrome |
| GET | `/api/beijing-mobile/tasks/{task_id}/pages` | 列出专用 Chrome 中可采集的页面 |
| GET | `/api/beijing-mobile/tasks/{task_id}/dom` | 按 `page_id` 采集指定页面及各 Frame 的可见菜单、控件和表头 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-management` | 按主端口号查询端口信息管理并读取全部分页 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-status/search/by-month` | 按主端口号或子端口列表查询，支持录入创建月份、主端口条数上限和待补查号码 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-import` | 接收端口 Excel 和可选的两组材料 Excel/ZIP，补齐运营商文件名并提交端口文件 |
| GET | `/api/beijing-mobile/port-imports` | 最近 10 次实际发起的端口文件提交，仅返回摘要 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-import-status/by-month` | 按上传记录中的子端口和所选创建月份执行录入与管理查询 |
| POST | `/api/beijing-mobile/tasks/{task_id}/end-session` | 关闭该任务的专用 Chrome |

## 本地采集步骤

1. 打开 `http://127.0.0.1:8000/`，切到「北京移动」Tab，点击「打开北京移动登录」。专用 Chrome 会直接尝试打开门户。如果页面无法加载，按需连接北京移动 VPN 后在同一窗口重试。
2. 在专用 Chrome 内手动完成登录，进入要采集的业务页面。再次点击「打开北京移动登录」会切回当前会话。
3. 保持目标页打开，切回本地工作台并点击「采集页面 DOM」。如果 Chrome 中打开了多个页面，按标题选择目标页。可复制或下载 JSON，进入下一业务页面后可重复采集。
4. 发送前检查页面标题、控件标签和标识，按需脱敏。采集不会读取输入框值、表格数据文本、Cookie 或完整 HTML，页面地址只保留来源和路径。

北京移动使用独立的 Chrome 配置目录和进程。重启本地服务时，已打开的 Chrome 窗口继续运行。服务重启后，采集和查询会接回原任务的浏览器会话。点击「结束采集会话」会关闭该窗口。VPN 或运营商系统要求再次认证时，需要在 Chrome 中手动登录。

通过「打开门户 Chrome」登录并进入「行业短信实名制系统」后，在「查询条件」中选择按主端口查询或按子端口批量查询。子端口批量查询只需粘贴子端口号。页面顶部的「创建年月」按北京时间默认本月，年份和月份可分别指定。「上月」支持跨年，例如 2027 年 1 月回到 2026 年 12 月。主端口、子端口和按上传文件查询共用所选年月。自动化只在录入页的年月与所选值不一致时切换，同一批的后续端口和补查复用已准备好的录入表单。录入页不限校验状态，管理页只核对本次录入校验通过的子端口。结果中优先展示导入失败、待补查和需确认的记录，两页原始记录均可展开查看。

录入和管理结果按页面列顺序保留所有表格字段，重名或空表头会分配独立列名。单元格内的完整提示和图标文字也会采集，`row_hints` 保存各行的补充信息。

按主端口查询时，可以设置「最多查询条数」，工作台留空默认查询 100 条。服务按录入页面顺序读取前 `max_rows` 条并停止翻页，随后只核对这部分记录中导入通过的子端口。逐个查询子端口时，单条失败会延后，整轮结束后最多补查两次。仍未完成的号码会单独列出，可复制或填入子端口批量查询。

从北京移动左侧菜单切换「端口查询」和「端口报备」。报备只使用状态为「正常生效」的签名核验材料和承诺书。查到其他状态时会在结果中显示原状态。没有符合条件的材料时暂缓提交端口文件。若同时存在唯一可用文件，则回填该文件名，并保留其他状态的提示。

端口文件提交时把业务人员选取的文件名、去重后的子端口号和提交状态保存到本地 SQLite。工作台展示最近 10 次上传，可用当前专用 Chrome 会话直接查询该文件的子端口，先查端口信息录入，再核对校验通过的端口信息管理记录。上传记录不保存 Excel 或附件，重启服务后仍可查询。

## 初始状态

- `waiting_vpn`：任务已保存，等待人工连接 VPN。
- `ready`：内部网站连通性检测通过，可以打开登录窗口。
- `waiting_manual_login`：登录窗口已打开，可手动登录和重复采集 DOM。

后续计划状态：`running`、`waiting_disconnect`、`uploading_result`、`success`、`failed`、`result_upload_failed`。

## 下一阶段

1. 使用本地 DOM 采集结果确认北京移动查询入口、流程与业务字段。
2. 在 `operators/beijing_mobile/automation.py` 实现查询，并在服务层调用。
3. 自动化执行前获取全局任务锁，避免多个 VPN/浏览器任务并发。
4. 自动化完成后关闭浏览器，将结果持久化并进入 `waiting_disconnect`。
5. VPN 断开、外网恢复后再回传业务平台；回传失败只重试回传，不重复执行运营商网站操作。
