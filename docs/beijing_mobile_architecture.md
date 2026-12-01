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
| POST | `/api/beijing-mobile/tasks` | 接收并持久化任务 |
| GET | `/api/beijing-mobile/tasks` | 获取任务列表 |
| GET | `/api/beijing-mobile/tasks/{task_id}` | 获取任务详情 |
| POST | `/api/beijing-mobile/tasks/{task_id}/vpn-check` | 检测该任务对应的内部网站连通性 |
| POST | `/api/beijing-mobile/tasks/{task_id}/open-page` | 打开或切回该任务的专用 Chrome |
| GET | `/api/beijing-mobile/tasks/{task_id}/pages` | 列出专用 Chrome 中可采集的页面 |
| GET | `/api/beijing-mobile/tasks/{task_id}/dom` | 按 `page_id` 采集指定页面及各 Frame 的可见菜单、控件和表头 |
| POST | `/api/beijing-mobile/tasks/{task_id}/end-session` | 关闭该任务的专用 Chrome |

## 本地采集步骤

1. 打开 `http://127.0.0.1:8000/`，在顶部切换到「北京移动」Tab 并创建任务。连接 VPN 后点击「检测内网」。
2. 点击「打开登录窗口」，在专用 Chrome 内手动完成登录，进入要采集的业务页面。
3. 保持目标页打开，切回本地工作台并点击「采集页面 DOM」。如果 Chrome 中打开了多个页面，按标题选择目标页。可复制或下载 JSON，进入下一业务页面后可重复采集。
4. 发送前检查页面标题、控件标签和标识，按需脱敏。采集不会读取输入框值、表格数据文本、Cookie 或完整 HTML，页面地址只保留来源和路径。

北京移动使用独立的 Chrome 配置目录。点击「结束采集会话」可释放当前任务的 Chrome，继续处理另一个北京移动任务。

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
