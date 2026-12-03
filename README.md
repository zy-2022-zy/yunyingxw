# 运营商报备自动化助手

## 代码架构

项目按职责拆分，当前广东移动 的既有自动化能力已迁移到独立适配器目录：

- `app/main.py`：FastAPI 应用初始化、生命周期、路由注册和静态前端挂载。
- `app/api/`：健康检查、上传、调试、查询 HTTP 路由；路由层不再承载上传和查询的完整业务流程。
- `app/core/`：Chrome/Playwright 管理、VPN 连通性检测、任务锁和随机操作节奏。
- `app/operators/operator_a/`：广东移动 的登录、导航、页面定位、表格读取、上传、详情和解析能力。
- `app/services/`：上传和查询业务流程编排，保留原有接口参数、路径和响应结构。
- `app/config.py`：全局配置。

`app/browser.py` 和 `app/action_pacing.py` 保留为兼容导入入口，实际实现已迁移至 `app/core/`。


面向运营商业务报备场景的本机自动化项目。上游 Agent 将任务信息、账号凭据和业务文件一次性传入；本服务负责接收任务、暂存文件，并通过本机 VPN 和专用 Chrome 准备运营商页面。

## 当前设计原则

- VPN 由业务人员按客户要求手动连接，本程序不自动切换 VPN。
- FastAPI 启动时只初始化 Playwright，不主动弹出 Chrome。
- 收到业务任务时，才启动或复用专用 Chrome。
- 专用 Chrome 使用独立用户目录，与日常 Chrome 配置隔离。
- 多个业务任务通过操作锁串行使用同一个浏览器页面。
- 上游密码仅用于本次登录，不写入任务文件、日志或配置。
- 文件按 task_id 独立暂存，单个文件最大 50 MB；本阶段任务文件保存在系统临时目录下的 yunyingxw_tasks 文件夹。
- 当前版本完成任务接收、文件暂存、登录、导航、弹窗文件上传和业务确认。

## 环境要求

- Windows 10/11
- Conda、Python 3.11
- 已安装 Google Chrome
- 业务人员已按公司要求手动连接对应 VPN

## Windows 免安装部署

1. 将部署压缩包完整解压到本机目录，双击 `启动.bat`，保持启动窗口开启。
2. 在浏览器打开 `http://127.0.0.1:8000/`，选择对应运营商。使用广东移动和北京移动的浏览器功能前，安装 Google Chrome，并按运营商要求连接 VPN。
3. 使用杭州电信实际查询前，在解压目录的 `.env` 中填写平台发放的接口配置和密钥文件路径。配置项见下文。部署包已内置 Python 和 OpenSSL。

维护人员更新代码后，在项目目录的 PowerShell 中执行 `& '.\build_package.ps1'`。每次会在 `dist` 生成一个带时间戳的 ZIP，发给业务人员解压即可。

## 查询和上传排障日志

业务操作日志保存在 `%LOCALAPPDATA%\yunyingxw\logs\operations.jsonl`。工作台的查询或上传结果会显示「日志编号」，可以在日志里搜索这个编号，查看各步骤的起止时间、耗时、条数、异常类型和失败位置。北京移动还记录任务编号，单批部分失败会保留每一步的状态。日志按 5 MB 轮转，另保留最近 5 个归档文件。

日志记录业务步骤和统计，不写入账号密码、文件名、请求参数原文、查询明细、令牌或密钥。杭州电信的记录覆盖平台查询，工作台演示上报没有提交实际业务请求。

## 源码环境安装与启动

```powershell
conda activate yunyingxw
python -m pip install -r requirements.txt
python run.py
```

服务地址：http://127.0.0.1:8000  
接口文档：http://127.0.0.1:8000/docs

## Web 管理前端

启动后端服务后，浏览器访问：

```text
http://127.0.0.1:8000/
```

前端为项目内置的静态页面（`static/index.html`），无需额外安装 Node.js 或前端依赖。当前提供：
- 工作台：展示最近一次结果查询的统计摘要及 Chrome 连接状态。
- 一键上传：调用 `POST /api/product-order/batch-import`，提交运营商地址、账号密码、Excel 和附件。
- 结果查询：调用 `POST /api/pipeline/report-status`，提交运营商地址、账号密码和日期，按顺序执行批量处理结果解析、订购关系核验和产品订购申请补查。
- 报备明细：展示本次查询的子项核验结果，并支持导出 CSV。
- 北京移动：在顶部切换到「北京移动」Tab，连接 VPN 并通过专用 Chrome 登录后，可按主端口或按子端口批量查询。DOM 采集可在「维护工具」中使用。

前端不会持久化账号密码；上传和查询均使用统一登录逻辑。每次任务开始前，后端会从用户填写的运营商 URL 中提取主机和端口，先做一次 TCP 连通性检测；如果客户系统不可达，会提示先连接对应 VPN，并且不会启动 Chrome 或进入登录流程。检测通过后才执行原有业务流程。每次完整任务结束（成功或失败）都会关闭 Chrome。查询会在同一个浏览器会话中连续完成三个核验阶段，不会在阶段之间关闭浏览器；任务之间通过锁串行执行。上传成功表示网页上传确认完成，不代表运营商最终审核通过。

## 当前保留的接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/health` | 检查 FastAPI 服务是否正常运行 |
| GET | `/api/browser/status` | 查看 Chrome/CDP 连接状态，不会启动浏览器 |
| POST | `/api/product-order/batch-import` | 上游 Agent 一次性提交任务信息、账号密码和两个文件；服务暂存文件、登录进入产品订购申请页面，并自动上传 Excel 与附件后点击确认 |
| POST | `/api/pipeline/report-status` | 提交运营商 URL、账号密码及开始/结束日期；登录后执行完整三阶段结果核验，成功或失败后均关闭 Chrome |
| GET | `/api/page/dom` | 调试接口：读取当前页面和所有 Frame 的可见文本、控件及交互元素 |
| GET | `/api/page/product-order/query` | 按申请时间筛选产品订购申请列表，并自动读取全部分页 |

旧的独立打开浏览器、单独登录和站点连通性检查接口已合并或移除，业务入口统一为批量订购任务接口。

## 杭州电信子端口查询

在工作台切换到「杭州电信 → 运营商查询」，填写主端口，按需填写子端口，并选择「子端口记录」或「审核失败记录」。结果以端口为维度展示，无法单独确认某一次报备是否审核通过。

本机入口为 `POST /api/hangzhou-telecom/query`，请求示例为 `{"kind":"ports","pport":"10690000","cport":"106900000001","page":1,"rows":10}`。`kind` 还支持 `failures`，`cport` 可省略。

1. 在服务端 `.env` 中填入平台确认的接口基地址（至 `/zjpdtc/cportInfoByToken`）、APP_ID、APP_KEY、签名 secret、平台 SM2 公钥 PEM 路径和本方 SM2 私钥 PEM 路径。当前私钥文件须可由服务非交互读取，使用无口令 PEM，并限制文件权限。变量名见 `.env.example`。
2. 服务端需要支持 SM2 的 OpenSSL 3。如果系统找不到 `openssl`，请用 `HANGZHOU_TELECOM_OPENSSL` 指定可执行文件路径。修改配置后重启服务。
3. 默认按北京时间生成时间戳，采用带 `04` 前缀的十六进制 SM2 密文、`C1C3C2` 顺序和完整大写 SM3 值，签名覆盖密文字符串。协议示例未明确的密文顺序及签名取值可分别用 `HANGZHOU_TELECOM_SM2_ORDER` 和 `HANGZHOU_TELECOM_SIGN_DATA` 调整，联调以平台提供的完整报文为准。

快速上报在页面中保留演示模式。运营商查询直接使用后台接口凭证，不经过浏览器自动化。

## 上游 Agent 调用方式

调用 `POST /api/product-order/batch-import`，使用 `multipart/form-data`，当前只需要传入以下五个字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| url | 文本 | 运营商系统登录页或入口 URL；服务收到任务后会先打开该地址 |
| username | 文本 | 运营商登录账号 |
| password | 文本 | 运营商登录密码，仅用于本次请求 |
| excel_file | 文件 | 批量导入 Excel，支持 .xls、.xlsx |
| attachment_file | 文件 | 业务附件，支持 PDF、Office、压缩包及常见图片格式 |

任务编号由服务端自动生成，上游无需传入 task_id。

成功响应状态为 `submitted`，表示任务字段和两个文件已接收，浏览器已进入“产品订购申请”页面，并完成批量导入弹窗中的 Excel 与附件上传及确认提交；任务结束后 Chrome 会关闭。响应的 `message` 中会带上页面提示信息。响应不会返回本机文件绝对路径，也不会回显密码。

### PowerShell 本地联调示例

请使用测试账号和测试文件，不要把真实密码写入脚本或提交到 Git：

```powershell
$uri = "http://127.0.0.1:8000/api/product-order/batch-import"
$form = @{
  url = "http://10.253.61.35/cmopchannel/login"
  username = "测试账号"
  password = "测试密码"
  excel_file = Get-Item ".\测试批量导入.xlsx"
  attachment_file = Get-Item ".\测试业务附件.pdf"
}
Invoke-RestMethod -Uri $uri -Method Post -Form $form
```

### 结果查询调用方式

调用 `POST /api/pipeline/report-status`，使用 `multipart/form-data`，传入以下字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| url | 文本 | 运营商系统登录页或入口 URL |
| username | 文本 | 运营商登录账号 |
| password | 文本 | 运营商登录密码，仅用于本次请求 |
| start_date | 文本 | 查询开始日期，格式 `YYYY-MM-DD` |
| end_date | 文本 | 查询结束日期，格式 `YYYY-MM-DD` |

查询会在登录后按顺序执行批量处理结果解析、订购关系管理核验、产品订购申请补查。整个链路结束或任一阶段失败后，都会关闭 Chrome。账号密码不写入任务元数据，也不会出现在 URL 查询参数中。

## 文件暂存位置

文件暂存于系统临时目录下的 `yunyingxw_tasks/<task_id>/`。当前阶段失败时会清理本次任务目录；成功接收后暂时保留，供下一阶段网页上传流程读取。正式接入完整任务生命周期后，需要增加任务完成后的自动清理策略。

## 浏览器配置

专用 Chrome 默认使用独立配置目录 `%LOCALAPPDATA%\ChromeAutomationTest`。可在本地 `.env` 设置：

```ini
BROWSER_CDP_URL=http://127.0.0.1:9222
BROWSER_USER_DATA_DIR=C:/Users/你的Windows用户名/AppData/Local/ChromeAutomationTest
BROWSER_TIMEOUT_MS=20000
```

CDP 仅允许监听本机地址，不要将调试端口暴露到局域网或公网。每次上传或完整结果查询任务结束后都会主动关闭 Chrome；服务停止时也会执行浏览器清理。


### 产品订购申请列表查询

调用 `GET /api/page/product-order/query`，传入 `start_date`、`end_date`（格式均为 `YYYY-MM-DD`）。服务会复用当前 Chrome 会话，进入“我的产品-产品订购申请”，按申请时间筛选并顺序读取全部分页。该接口只查询和读取列表，不会执行新增、导入、删除等操作。
