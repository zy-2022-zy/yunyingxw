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
| POST | `/api/beijing-mobile/tasks/{task_id}/port-status/search/file-history` | 按端口号查询，可附门户文件名先查文件历史 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-status/search/by-file-history` | 从 Excel 读取子端口号，先查文件历史，再按导入结果继续 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-import` | 接收端口 Excel 和可选的两组材料 Excel/ZIP，补齐运营商文件名并提交端口文件 |
| GET | `/api/beijing-mobile/port-imports` | 最近 10 次实际发起的端口文件提交，仅返回摘要 |
| POST | `/api/beijing-mobile/tasks/{task_id}/port-import-status/file-history` | 按最近上传记录先查文件历史，再按导入结果继续 |
| POST | `/api/beijing-mobile/tasks/{task_id}/end-session` | 关闭该任务的专用 Chrome |

## 本地采集步骤

1. 打开 `http://127.0.0.1:8000/`，切到「北京移动」Tab，点击「打开北京移动登录」。专用 Chrome 会直接尝试打开门户。如果页面无法加载，按需连接北京移动 VPN 后在同一窗口重试。
2. 在专用 Chrome 内手动完成登录，进入要采集的业务页面。再次点击「打开北京移动登录」会切回当前会话。
3. 保持目标页打开，切回本地工作台并点击「采集页面 DOM」。如果 Chrome 中打开了多个页面，按标题选择目标页。可复制或下载 JSON，进入下一业务页面后可重复采集。
4. 发送前检查页面标题、控件标签和标识，按需脱敏。采集不会读取输入框值、表格数据文本、Cookie 或完整 HTML，页面地址只保留来源和路径。

北京移动使用独立的 Chrome 配置目录和进程。重启本地服务时，已打开的 Chrome 窗口继续运行。服务重启后，采集和查询会接回原任务的浏览器会话。点击「结束采集会话」会关闭该窗口。VPN 或运营商系统要求再次认证时，需要在 Chrome 中手动登录。

通过「打开门户 Chrome」登录并进入「行业短信实名制系统」后，可在「查询条件」按主端口或子端口查询。录入页的「创建年月」按北京时间默认本月，「上月」支持跨年。自动化只在年月不一致时切换，同批查询和补查复用已准备的录入表单。按文件查失败原因时优先使用文件历史中的创建年月。仅按端口查询时，先查不限校验状态的录入页，再对通过校验的子端口查管理页。结果可按状态筛选，并展开两页原始记录。

录入和管理结果按页面列顺序保留所有表格字段，重名或空表头会分配独立列名。单元格内的完整提示和图标文字也会采集，`row_hints` 保存各行的补充信息。

按主端口查询时，可以设置「最多查询条数」，工作台留空默认查询 100 条。服务按录入页面顺序读取前 `max_rows` 条并停止翻页，随后只核对这部分记录中导入通过的子端口。逐个查询子端口时，单条失败会延后，整轮结束后最多补查两次。仍未完成的号码会单独列出，可复制或填入子端口批量查询。

从北京移动左侧菜单切换「端口查询」和「端口报备」。报备只使用状态为「正常生效」的签名核验材料和承诺书。同类型有多份可用文件时，按门户的创建时间选最新的一份。时间相同取列表中先出现的一份。结果中会注明所选文件和查到的其他状态。没有符合条件的材料或多份材料的创建时间无法核实，暂缓提交端口文件。

端口文件提交时把原文件名、实际提交给门户的文件名、去重后的子端口号和提交状态保存到本地 SQLite。工作台展示最近 10 次上传。旧记录可以补填门户文件历史里显示的完整文件名。上传记录不保存 Excel 或附件，重启服务后仍可查询。

按文件查询先到「文件历史查询」。导入尚未处理完成时直接返回状态。处理完成且有失败记录时，按批次 ID 和创建月份查询「端口信息录入」中的失败原因。处理完成且失败为零时，按文件子端口直接查「端口信息管理」。手工按文件名查零失败批次时，可填写子端口号以进一步核对。普通短信要求集团和网关都上报成功，5G 仅以集团成功为准。管理页未返回明确结果时显示审核中，失败时展示相应渠道的原因。

「从 Excel 查询」接受端口导入模板或带「真实发送端口号」「子端口号」表头的 .xlsx 清单。工作台提取并去重子端口号，优先使用手填的门户文件名或本机匹配的上传记录，再以该文件名查文件历史。未匹配时使用所选 Excel 的文件名，匹配到多个本机批次时需要确认门户文件名。后续使用相同的文件历史分支。Excel 仅在本地服务读取，不用于提交报备。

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
