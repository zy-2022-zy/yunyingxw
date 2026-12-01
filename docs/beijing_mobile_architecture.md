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

本地验证页面：`/beijing-mobile`

## 初始状态

- `waiting_vpn`：任务已保存，等待人工连接 VPN。
- `ready`：内部网站连通性检测通过，等待接入自动化执行模块。

后续计划状态：`running`、`waiting_disconnect`、`uploading_result`、`success`、`failed`、`result_upload_failed`。

## 下一阶段

1. 明确北京移动登录方式、页面入口和业务数据字段。
2. 实现 `operators/beijing_mobile/automation.py`，并在服务层通过适配器调用。
3. 自动化执行前获取全局任务锁，避免多个 VPN/浏览器任务并发。
4. 自动化完成后关闭浏览器，将结果持久化并进入 `waiting_disconnect`。
5. VPN 断开、外网恢复后再回传业务平台；回传失败只重试回传，不重复执行运营商网站操作。
