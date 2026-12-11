# 运营商报备自动化助手

## 代码架构

项目按职责拆分，各运营商的自动化能力都在独立适配器目录中：

- `app/main.py`：FastAPI 应用初始化、生命周期、路由注册和静态前端挂载。
- `app/api/`：健康检查、上传、调试、查询 HTTP 路由；路由层不再承载上传和查询的完整业务流程。
- `app/core/`：Chrome/Playwright 管理、VPN 连通性检测、任务锁和随机操作节奏。
- `app/operators/registry.py`：运营商注册表。登记各运营商的 id、名称、接口路径、界面描述（表单字段、表格列、统计卡片、页面文案），上海移动的表单和结果列使用此配置。
- `app/operators/operator_a/`：广东移动的登录、导航、页面定位、表格读取、上传、详情和解析能力。
- `app/operators/operator_b/`：上海移动适配器，独立于广东移动，不引用其任何业务符号。
- `app/operators/beijing_mobile/`：北京移动实名制端口查询、材料导入与报备。
- `app/operators/hangzhou_telecom.py`：杭州电信端口平台接口。
- `app/services/`：上传和查询业务流程编排，保留原有接口参数、路径和响应结构。
- `app/config.py`：全局配置。

`app/browser.py` 和 `app/action_pacing.py` 保留为兼容导入入口，实际实现已迁移至 `app/core/`。

## 多运营商分支

各运营商业务逻辑完全独立，共享的只有接口形态和 `app/core/` 的基础设施：

| 分支 | 目录 | 登录方式 | 能力 |
|---|---|---|---|
| 广东移动 | `app/operators/operator_a/` | 接口传账号密码 | 一键上传、结果查询 |
| 北京移动 | `app/operators/beijing_mobile/` | VPN 和专用 Chrome 人工登录 | 端口查询、报备、材料导入 |
| 杭州电信 | `app/operators/hangzhou_telecom.py` | 平台接口凭证 | 端口查询、演示上报 |
| 上海移动 | `app/operators/operator_b/` | 两段人工短信验证码登录 | 上传、台账、状态查询和临时查询 |

顶部并列展示广东移动、北京移动、杭州电信和上海移动。切换标签后，侧栏显示当前运营商的功能。上海移动保留工作台、批量上报、台账状态查询、临时端口查询和台账导出。

### 上海移动

**登录**：需连续完成两段互相独立的登录，缺一不可。

1. 政企网厅首页 `https://www.sh.10086.cn/powerNew/service/index.html` —— 人工完成短信验证码登录；
2. 合作伙伴自维护系统 `https://www.sh.10086.cn/partner/login.do?method=index` —— 再人工完成一次登录。

两段完成后才停在承载「代理商行业端口实名登记」入口的页面。

**一次性入口**：「代理商行业端口实名登记」由 `jumpToJKWT(1)` 换取一次性 JKToken 后 `window.open` 新标签页。令牌一次性有效，业务页一旦关闭就必须重新走完两段登录才能再次打开。因此服务**不主动关闭浏览器**，任务结束只断开 CDP 连接，登录态得以保留。

**浏览器**：上海移动用独立的调试浏览器（默认 `http://127.0.0.1:9223`，profile 为 `%LOCALAPPDATA%\ChromeSHMobile`），与广东移动的专用 Chrome 完全分离。可用环境变量 `SH_MOBILE_CDP_URL`、`SH_MOBILE_LOGIN_WAIT` 覆盖。

**浏览器由服务自动唤起**：点一次「开始查询」或「开始上传」就够，不需要用户先手动起 Chrome。连不上 9223 端口时，服务会自动启动一个带调试端口的 Chrome 并接管它。两种情况：

- 端口上已有浏览器 → 直接接管；
- 端口上没有 → 服务启动 Chrome（profile 目录损坏导致秒退时自动换目录重试，端口被占用时给出明确提示）。

Chrome 以 `DETACHED_PROCESS` 启动，与服务进程解耦——服务重启不会把 Chrome 一起回收，人工登录态不丢。任务结束时只断开 CDP 连接，**绝不主动关闭浏览器**。

> **前提：服务必须活着。** 服务停了，Chrome 会跟着没（它是服务的子进程），
> 前端也会报「Failed to fetch」。双击根目录的 `启动服务.bat` 启动，
> 别关那个黑窗口。

**点「开始上传」时浏览器会弹到眼前**：前端在提交业务请求**之前**先调一次

```
GET /api/sh/port/browser-wakeup
```

这个接口一次做完四件事：

1. 浏览器不存在 → 服务唤起它；
2. 窗口不在主屏 / 最小化 → 摆好、恢复（坐标 `(-32000,-32000)` 就是最小化）；
3. 还没登录页 → 把第一段登录页打开，用户一眼知道要登录什么；
4. 把窗口**提到前台** → 用户屏幕上立刻能看见。

第 4 点实测踩过三种形态，对策各不相同：

| 形态 | 现象 | 对策 |
|---|---|---|
| 没启动 | 服务没跑，或 CDP 端口不通 | `connect()` 唤起 |
| 最小化 | 窗口坐标 `(-32000,-32000)`、尺寸 `160x28` | `ShowWindow(SW_RESTORE)` |
| 被盖住 | 窗口正常，但压在别的程序下面（实测 Edge 占满整块主屏） | `Page.bring_to_front()` + `AttachThreadInput` 抢焦点 |

抢焦点会被 Windows 的**前台锁定**拒绝（用户自己的 Edge/微信在活跃抢焦点），
所以要 `AttachThreadInput` 把线程挂到前台线程的输入队列上，置前才合法。

而且**短暂置顶再撤掉是不够的**——用户的 Edge 会在一两秒内抢回前台，
调试窗口又被盖回去（表现为「时好时坏」）。所以唤醒时会**保持置顶**，
等两段登录完成后（`run_two_stage_login` 末尾）再撤掉，
不让这个窗口一直压着用户自己的浏览器。

另外窗口标题会改成醒目标识「上海移动报备 · 请在此完成登录」——
用户屏幕上同时开着 Edge、Firefox、微信、企微，标题认不出来是哪个浏览器。

**窗口必须在主屏可见**：Chrome 会记住上次窗口的位置和状态，实测踩过两种「浏览器开着但用户看不到」的情况：

- **恢复到副屏**：多显示器机器上窗口被恢复成 x=1912（副屏起点），主屏是 (0,0,1920,1080)，窗口整个落在可视区外；
- **处于最小化**：窗口状态是 `minimized`，坐标 (-32000,-32000)，在主屏上也看不见。

对策有三层，缺一不可：
1. 启动参数 `--window-position=<主屏左上>` + `--window-size=1400,900` —— 决定初始位置和大小；
2. `--hide-crash-restore-bubble` —— 关掉「要恢复页面吗？」气泡（Chrome 上次异常退出后的遗留，会挡住页面左上角，登录的「获取验证码」按钮正好在那儿）；
3. 连上之后用 CDP `Browser.setWindowBounds` 把窗口强制摆到主屏并恢复成 `normal` —— 命令行参数解决不了「最小化」，因为 Chrome 仍会用保存下来的状态。

第 3 层要摆**两次**（中间等 1.5 秒）：Chrome 启动后会从 profile 恢复上次窗口状态，
这一步发生在 CDP 握手之后，会把刚摆好的窗口又改回「最小化」。

复用已有连接时（`connect()` 命中已有会话）也会重新摆一次窗口——用户可能自己把窗口拖到副屏或最小化了。

**从服务触发 vs 直接跑 CLI**：服务触发时 Chrome 由服务进程唤起，与服务解耦，最稳。直接跑 CLI 时 Chrome 是 CLI 进程唤起的——在某些受控终端环境下，进程结束会连带回收子进程树，Chrome 会跟着退出；这类环境下建议走服务或前端触发。

**登录阶段可见**：`/api/sh/port/browser-status` 会报出当前阶段与「这一步要人做什么」：

```json
{"browser_connected": true, "chrome_started_by_service": true,
 "stage": "等待第二段登录（合作伙伴自维护系统）",
 "hint": "请在浏览器「合作伙伴自维护系统」页填写登录账号、图片验证码，点「获取验证码」后填入短信验证码，再点登录。"}
```

阶段有：空闲 / 等待第一段登录（政企网厅）/ 等待第二段登录（合作伙伴自维护系统）/ 两段登录完成 / 业务页就绪 / 查询端口 xxx / 查询完成。

前端在等待期间会轮询这个接口，把 `hint` 实时显示在提示位上——否则用户只看到一个开着的浏览器窗口，不知道系统停在哪一步、该动手做什么。

**第二段登录要人工做的三件事**：合作伙伴自维护系统的登录表单有三个输入框，且图片验证码需要肉眼识别，脚本代替不了：
1. `mobileNum` —— 登录账号（手机号）；
2. `VERIFY_CODE` —— 图片验证码（页面上的图片，需肉眼识别，可点图换一张）；
3. `smsCode` —— 短信验证码（先点「获取验证码」，等短信到达）。

填完点登录（页面上的登录按钮是图片链接）。

**两个独立技能**：一键上传与查询各自可从零独立运行。到业务页为止的前置步骤完全一致，抽在 `app/operators/operator_b/session.py` 的 `reach_business_page` 里共用：

1. 接管调试浏览器（CDP 9223）——连不上就由服务自动唤起 Chrome；
2. 业务页已开着 → 直接复用；没开着 → 走上面两段人工登录；
3. 点「代理商行业端口实名登记」入口跳到业务页（校验 onclick 与落点 URL）；
4. 关掉「重要提示」弹窗（它 `showDialog` 初值就是 true，页面一加载就盖在「批量导入」按钮上，不关掉后面点不动）。

**分岔点在业务页上**：上传做导入，查询做状态复查。

**点一次按钮就跑完**：用户点「开始查询」或「开始上传」之后，服务自己从唤起浏览器一路跑到出结果，中间只在需要人工登录时停下来等。人工登录是**系统等待的环节**，不是用户必须先做完的前置。

**一键上传流程**（`POST /api/sh/port/batch-import`）：

1. 读取待报备 Excel（数据从第 7 行开始，序号列为字符串数字），取每行「真实发送端口号」（去除非数字字符）；
2. 打开「批量导入」弹窗，上传 ZIP（授权书）+ XLSX（数据文件），提交；
3. **到此结束**——上传阶段不查页面、不逐条核对。导入成功后生成**当次上传的数据明细**写入报备台账（`%TEMP%\sh_mobile_ledger\ledger.json`，累积不清空）：状态统一记「待审核」，页面侧字段（企业名称、审批状态、同步时间等）全部留空。这份明细就是查询的输入——查询拿着它逐条去页面查，再把状态写回来。

> 早期版本在上传后逐条核对「待审批 / 导入失败」，一次要跑几十秒到几分钟，用户看不到结果只能干等。现在把核对整体挪到查询，上传只负责把文件推进运营商系统。

**台账字段来源**——Excel 里有的当场填，只有页面才有的留空等查询：

| 台账字段 | 来源 |
|---|---|
| 序号 / 子端口号 / 端口类型 / 操作类型 / 码号使用范围 | Excel 第 1 / 8 / 9 / 3 / 5 列 |
| 主端口 | Excel 第 4 列「局数据端口」 |
| 接入省 / 接入地市 | Excel 第 6 / 7 列 |
| 信息报送单位 | Excel 第 2 列 |
| 企业名称 | Excel 第 10 列「真实发送端口号的单位名称」 |
| 上报时间 | 服务端记录的本次导入时间 |
| 状态 | 固定「待审核」 |
| 审批状态 / 审批时间 / 企业签名 / 同步集团时间 / 同步网关时间 / 集团回执 / 网关回执 / 失败原因 / 页面上传时间 | 页面上才有，等查询命中后回填 |

> 早期版本只读了 Excel 的前 5 个字段，企业名称等 5 项留空等查询，而查询回写又漏了这些字段，导致台账里企业名称长期空白。现在上传时就按上表填满。

**这条规则的固化方式**：`ledger.py` 里有 `EXCEL_FIELD_MAP`（台账字段 ↔ Excel 字段）与 `PAGE_ONLY_FIELDS`（只有页面才有的字段）两张表，`record_from_excel` 与回填脚本都按它们执行。以后 Excel 模板加列，只改 `EXCEL_FIELD_MAP` 一处，上传与回填自动跟上；测试里有「Excel 有值的字段，台账均已填」的契约断言，把它改回留空会直接报红。

**查询流程**（`GET /api/sh/port/sync-status`）：

1. 查询对象 = 台账里状态为「待审核 / 空值 / 同步中」的明细（「上传失败」未进同步阶段、「同步成功」已达标，都不再查）；
2. 每条按真实发送端口号逐条查页面，只设两个筛选条件：「接入地市」固定 `渠道管理部`，「审批状态」按档位顺序逐档切换（顺序见下方「查询次数」）；查询类型、操作类型、同步集团/网关状态一律留空（留空即不限）；
3. 命中后按**同步时间**两栏判定达标：普通短信需「同步网关时间」与「同步集团时间」都有值，5G 消息只需「同步集团时间」；回执两栏只用于说明失败原因，不参与达标判定；
4. 状态有变化就回写台账并留状态历史。

**查询次数**：每档一次查询约 15 秒（含下拉选择与等页面刷新），所以档位顺序与重试策略直接影响耗时。

档位顺序按台账情况自适应（`_query_order_for`）：

- **新记录**（`页面上传时间` 还是空，刚上传没查过）→ `待审批 → 导入失败 → 完成同步`。刚导入的记录一定还在待审批或导入失败，先查这两档能省掉「完成同步」那一次；
- **查过的记录**（`页面上传时间` 已有值）→ `完成同步 → 待审批 → 导入失败`。查询是为了看审批/同步有没有推进，完成同步最容易先命中。

| 场景 | 档位序列 | 次数 |
|---|---|---|
| 新记录，待审批命中 | 待审批 | 1 |
| 新记录，导入失败命中 | 待审批 → 导入失败 | 2 |
| 新记录，已同步完成 | 待审批 → 导入失败 → 完成同步 | 3 |
| 查过的记录，完成同步命中 | 完成同步 | 1 |
| 一轮都没命中（进重试） | 上述序列 + 完成同步 | 最多 4 |

「完成同步档有该端口号的记录」**不等于**「本次上报已完成同步」——可能是该端口号以前用过的历史复用记录。所以完成同步档没查到本次记录时，必须继续查待审批档。

重试轮只补查**完成同步**档：完成同步是唯一会随时间新增的档位（记录被审批通过、同步完成后才会出现）；待审批档查到了就是「还在审批中」，查不到也不会在重试时出现。

**查询轨迹**：每条记录都会记下本次查了哪几档、每档返回几行，格式为 `完成同步:12行 > 待审批:1行`。CLI 的进度行和结果明细里都会打印它，接口返回的 `查询轨迹` 字段也带上——线上跑完可以直接核对查询次数，不用再翻代码推断。

**技术要点**：端口列表表格使用 Element UI 虚拟滚动，DOM 中不渲染 `<tr>`，真实数据必须从 `ElTable` 组件实例的 `tableData` 读取，并配合 `vm.columns` 做 property↔label 映射。

**编码转中文**：页面返回的编码字段按 `app/operators/operator_b/config.py` 的映射转成中文（端口类型、操作类型、码号使用范围、审批状态）。

**审批状态要翻译才有**：表格列定义里**没有**「审批状态」这一列——审批状态编码藏在原始数据的 `STATE` 字段里（`03`=完成同步、`01`=待审批 等）。`read_table_rows` 只做 label→property 映射不做编码翻译，所以查询链路必须显式走 `translate_row`，否则读到的审批状态恒为空，台账里的「审批状态」会被清空，超窗提示也写不出状态。

**两个时间不能混**：
- **上报时间** = 服务端记录的本次导入时间（用户定的口径），与页面无关；
- **页面上传时间** = 本次上报在页面上的落库时间（`CREATE_DATE`），是 7 天复用窗口的比对基准。

两者混用会让复用窗口的基准错掉。「上报时间」还是明细身份键的一部分（子端口号 + 上报时间），填错会让后续查询把历史记录认成本次上报。

明细身份**不用**页面上传时间：上传阶段根本读不到它（那时还没查页面），拿它当键会让上传写入的明细和查询回填的明细对不上。上报时间是服务端写入台账时的导入时间，上传和查询两边都能稳定拿到。

**端口复用**：子端口号是阶段性复用的，页面上按端口号查会命中历史记录。只有「页面上传时间」与「本次导入时间」相差不超过 7 天才认定为本次上报；上传时间为空即不符合规则，直接忽略。

**CLI**（两个技能各自独立运行，职责同样分开——上传只导入，查询才核对）：

```bash
# 上传（只做文件导入并登记台账，跑完即结束；状态请用查询）
python -m app.operators.operator_b.cli --dir "D:\上海移动报备文件\待报备文件"
python -m app.operators.operator_b.cli --dir "..." --skip-import   # 只验证前置与业务页

# 查询
python -m app.operators.operator_b.query_cli --list          # 只列待查记录，不碰浏览器
python -m app.operators.operator_b.query_cli                 # 查台账中全部未达终态的记录
python -m app.operators.operator_b.query_cli --file "xxx.xlsx"  # 只查某个文件
```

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
3. 使用杭州电信实际查询前，在解压目录的 `.env` 中填写平台发放的接口配置和密钥文件路径。配置项见下文。部署包已内置 Python、OpenSSL 和长沙移动所需的 Node.js 运行环境。

维护人员安装 Windows x64 Node.js 20+ 和 npm 后，在项目目录的 PowerShell 中执行 `& '.\build_package.ps1'`。每次会在 `dist` 生成一个带时间戳的 ZIP。ZIP 验证通过后会清理本次构建的临时解压目录。需要保留该目录时使用 `-KeepExpanded`。部署包保留已编译的长沙工作进程、模板资源和运行依赖，TypeScript 构建工具由源码环境提供。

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

上海移动会在执行任务时唤起专用 Chrome。也可在「上海移动」标签点击「打开门户 Chrome」，提前完成两段登录。默认登录等待为 900 秒，通过系统环境变量 `SH_MOBILE_LOGIN_WAIT` 调整。

## Web 管理前端

启动后端服务后，浏览器访问：

```text
http://127.0.0.1:8000/
```

前端为项目内置的静态页面（`static/index.html`）。长沙移动的后台工作进程使用 Node.js。

- 广东移动「查询」集中展示查询统计、子项核验明细和 CSV 导出。查询调用 `POST /api/pipeline/report-status`。
- 广东移动「上报」通过 `POST /api/product-order/batch-import` 提交运营商地址、账号密码、Excel 和附件。
- 北京移动「端口查询」和「端口报备」都在执行前检查业务系统内网连通性，以及专用 Chrome 中已打开的实名制业务页面。先连接 VPN，再通过「打开门户 Chrome」完成登录并打开业务系统。
- 北京移动可以单独上传签名核验材料或承诺书，每种材料上传 Excel 和 ZIP。组合上报时，门户列表确认本次补传的材料全部正常生效后，服务才回填端口 Excel 并上报。只上传端口 Excel 时会查询门户已有材料。
- 长沙移动提供报备预检、门户上报、集团驳回查询和批次续查。

广东移动任务会先检测所填运营商地址的 TCP 连通性，任务结束后关闭本次使用的 Chrome。查询的三个核验阶段共用本次会话。前端不会持久化账号密码。上报提交成功后，可通过查询查看运营商审核结果。

### 长沙移动

从源码运行时，在项目目录安装并构建长沙移动工作进程。需要 Node.js 20+ 和 npm。

```powershell
npm.cmd --prefix app/operators/changsha_mobile/worker ci
npm.cmd --prefix app/operators/changsha_mobile/worker run build
```

工作台入口为 `/#changsha-mobile`，页面默认使用接口网关。在「上报」选择「普短 / 视频短信」或「5G 短信」，再选择相应模板进行批量导入。接口网关可一次选择多个不超过 2 MB 的文件，超限文件可先本地预检拆分。页面自动化和门户 JS 调用仍可通过原工作台接口使用。

「报备上报详情」显示当前页面发起的任务及其处理进度。「最近 10 次上报」按提交时间倒序展示正式上报记录，每条记录可单独查看详情和下载结果。任务详情提供门户批次号、通过及导入失败条数，还可按文件查看子端口结果和失败原因。结果文件保存到「本机文件 → 打开下载目录」。平台操作日志记录长沙移动任务的执行结果、续跑、明细查看和文件下载，任务详情提供可检索的日志编号。

长沙接口网关的登录、上传验证、正式提交、批次和端口查询、Excel 导出使用同一份操作日志。正式上报后，用上报详情或最近记录里的日志编号可追踪门户批次号和最终导入的成功、失败条数。最终结果在工作台同步到门户批次状态时记录，重复刷新同一结果只记一次。

对未出现在上报记录中的门户批次，可在上报页展开「按门户批次号补查」。请求接口为 `POST /api/changsha-mobile/import-result`，默认只读取导入状态，也可生成或下载已有的导入失败明细。

「集团驳回查询」仅用于普短和视频短信，按方法一进入真实端口数据管理，筛选「集团驳回」状态和北京时间的创建日期。列表接口为 `POST /api/changsha-mobile/group-reject/list`，支持指定页码。可以按日期创建门户导出，也可用方法一的已有真实端口批次号续查，结果条数按下载的文件统计。

长沙移动的「查询」按批次号显示两类报备的导入成功和失败数量。接口网关在普短和视频短信导入完成后，可从上报记录查看该批次的集团驳回原因。5G 只查询导入结果。提交回执缺失时，先在门户核对原任务和批次号。

接口网关的上报记录展示门户导入状态和成功、失败数量。「查询」可选择「导入结果查询」「端口信息查询」或「上传文件查流程」，明细统一显示子端口号、信息报送单位、时间、状态和错误原因。导入结果按文件名或批次号查询。端口信息可按完整子端口号或创建日期查询。上传原报备文件后，工作台按同名批次校验文件内容并展示导入和审核节点，导入失败的行不进入审核。5G 仅查看导入结果。升级时如果旧工作进程仍在运行，点击「连接新版门户」登录新版窗口，原门户窗口会保留。

工作台旧版任务 API 默认使用自动化，调用时可用 `mode: "api"` 切换到门户 JS。两种模式分别保存最近任务，串行使用本地工作进程。

可以用同一个门户导入批次号对照查询结果，用同一个集团驳回导出批次号分别验证下载。两种模式分别保存集团驳回下载结果。新报备的历史受理记录共用，重复提交同名同内容的文件会复用原任务或结果。

门户 JS 调用使用由独立进程管理的长沙门户窗口。点击「打开长沙门户」或启动首个查询时打开窗口，请在该窗口完成人工登录。工作台服务停止或重启后，窗口继续运行。重启后沿用原数据目录即可接回该窗口。门户会话失效时需重新登录，手动关闭窗口后下个接口任务会重新打开。任务、下载和浏览器资料保存在 `%LOCALAPPDATA%\yunyingxw\changsha-mobile`，可用 `CHANGSHA_MOBILE_DATA_DIR` 修改默认位置。原 WorkBuddy 的生产配置、历史任务、企业微信机器人和远程日志配置未随源码迁移。

## 长沙移动数据网关（门户认证 → 平台 Token → 接口取数）

工作台可以把「行业端口实名核验登记系统」的登录态桥接成自己平台的认证，然后由调用方带平台 Token 同步调接口取数，不再依赖 UI 自动化或任务队列轮询。

**链路**：

1. 人工在专用 Chrome 门户窗口完成登录（手机号 / 计算题 / 短信验证码）；
2. 常驻工作进程从门户 XHR 请求里捕获认证头，配合浏览器上下文的 cookie jar，把门户会话保存在本机，并写出只含名称/键名的认证快照 `%LOCALAPPDATA%\yunyingxw\changsha-mobile\api-session\auth\portal-auth.json`；
3. 工作台确认会话为 `signed_in` 后**签发自己的 API Token**（`Authorization: Bearer <token>`），明文只在签发那一次返回，磁盘只存 SHA-256 摘要；
4. 调用方带 Token 请求工作台接口 → 工作台用 `context.request` 带门户会话**直连门户 JSON API** → 同步返回结构化数据。

**配置**（`.env`）：

| 变量 | 说明 |
|---|---|
| `CHANGSHA_MOBILE_PORTAL_BASE_URL` | 门户基址。截图里的地址是 `https://wap.hn.10086.cn/temps/`，工作进程内置默认是 `/ismsports/`；不一致时在这里指定，或在登录接口传 `portal_base_url` |
| `CHANGSHA_MOBILE_SIGN_KEY` | 门户网关层 HMAC-SHA256 签名密钥，默认使用前端 JS 内置值；门户前端改版换密钥时在此覆盖 |
| `WORKBENCH_API_TOKEN` | 可选静态 Token，适合无人值守调用；留空则由 `/auth/login` 动态签发 |
| `WORKBENCH_API_ALLOW_REMOTE` | 默认 `false`，数据接口只允许 `127.0.0.1` 调用；需要其它机器调用时改为 `true` 并务必配置 Token |

### 三步调用

```bash
# 1. 查看门户会话与平台认证状态（不需要 Token）
curl http://127.0.0.1:8000/api/gateway/changsha/auth/status

# 2. 打开门户窗口并完成人工登录，成功后返回平台 Token（仅本次明文）
curl -X POST http://127.0.0.1:8000/api/gateway/changsha/auth/login \
  -H "Content-Type: application/json" \
  -d '{"wait_seconds":660,"portal_base_url":"https://wap.hn.10086.cn/temps/"}'

# 3. 带 Token 取数
TOKEN=<上一步返回的 token>
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/gateway/changsha/real-ports?start=2026-11-03&end=2026-11-28&page_num=1&page_size=10"
```

工作台前端入口为「长沙移动 → 接口网关」。支持本地预检、普短报备、查看最近 10 次受理记录及按批次查询。网关可将已读取的查询和批次失败明细生成 Excel，也可将完整的集团驳回查询结果转成 SEDP 文件。文件保存到「本机文件 → 打开下载目录」。门户原始导出文件仍通过原业务入口获取。

### 接口清单

| 方法 | 路径 | 鉴权 | 用途 |
|---|---|---|---|
| GET | `/api/gateway/changsha/auth/status` | 否 | 门户会话状态、认证快照、Token 是否已签发 |
| POST | `/api/gateway/changsha/auth/login` | 否 | 打开门户并等待人工登录，成功后签发平台 Token |
| POST | `/api/gateway/changsha/auth/logout` | 是 | 撤销动态签发的 Token |
| GET | `/api/gateway/changsha/endpoints` | 是 | 已知接口 + 门户页面实际调用过的接口清单 |
| POST | `/api/gateway/changsha/discover` | 是 | 切到指定门户路由（默认工作台 `#/portReport/portfolio`），记录页面调用的接口路径 |
| POST | `/api/gateway/changsha/portal-request` | 是 | 通用透传：`{"method":"GET","path":"port/real/pageList","params":{...},"timeout":30}` |
| GET | `/api/gateway/changsha/real-ports` | 是 | 真实端口数据管理列表（日期、状态、端口类型、分页） |
| GET | `/api/gateway/changsha/group-rejects` | 是 | 集团驳回列表（固定 `portStatus=31`、`portType=2`） |
| POST | `/api/gateway/changsha/group-reject/export` | 是 | 按创建日期批量导出真实端口的集团驳回，或按已有 `batch_id` 续查 |
| GET | `/api/gateway/changsha/import-batches` | 是 | 批量导入结果（可按 `task_id` 过滤） |
| GET | `/api/gateway/changsha/import-batch-search` | 是 | 按任务名称及报备类型查找批次，保留同名任务的上报时间和批次号 |
| POST | `/api/gateway/changsha/batch-audit` | 是 | 按 `task_id` 创建子端口状态核对任务，返回工作台任务 ID |
| POST | `/api/gateway/changsha/batch-audit-file` | 是 | 上传原报备文件并按所选批次核对流程，查询时不会提交报备 |
| GET | `/api/gateway/changsha/batch-audit/{job_id}` | 是 | 查询逐条核对进度和结果 |
| GET | `/api/gateway/changsha/port-info` | 是 | 按完整子端口号或创建日期查询普短和视频短信端口状态 |
| POST | `/api/gateway/changsha/import-real-ports` | 是 | 批量导入真实端口，`filing_type` 支持 `STANDARD`（默认）和 `5G`，默认 `dry_run=true` 时仅上传文件 |
| POST | `/api/gateway/changsha/filing-files` | 是 | 接收工作台选择的 XLSX 和可选 ZIP，根据表单 `filing_type` 执行上传验证或确认提交 |
| GET | `/api/gateway/changsha/filing-history` | 是 | 读取新版网关最近 10 次受理记录 |
| POST | `/api/gateway/changsha/result-files` | 是 | 将端口状态核对、集团驳回或失败明细生成为 Excel，支持集团驳回 SEDP 格式 |
| GET | `/api/gateway/changsha/import-batch-detail` | 是 | 批次详情 + 逐行失败原因（自动处理 `tMonth` 分表参数） |
| GET | `/api/gateway/changsha/export-tasks` | 是 | 批量导出任务 |
| GET | `/api/gateway/changsha/port-status-dict` | 是 | 端口状态字典 |

`path` 支持三种写法：`port/real/pageList`（自动补 `api/portal-api/`）、`admin-api/admin/dict/...`、`/api/portal-api/...`（相对门户应用根）。工作台自动从门户实际请求里识别应用基址（`/ismsports/`、`/temps/` 等），无需手拼完整 URL。

### 门户网关签名

门户所有 `/api/*` 接口在网关层都要校验签名，光有 `Portal-Token` 不够。工作进程在每次直连时按前端 JS 的公式**实时生成**签名头（见 `portal-session.ts` 的 `buildPortalSignature`）：

```
sc-nonce        = 随机 16 字节 → 32 位小写 hex
sc-timestamp    = 当前 13 位毫秒时间戳
sc-session-sign = HMAC-SHA256(key, "<Portal-Token>#<sc-nonce>#<sc-timestamp>").hex()
Authorization   = Bearer <Portal-Token>
```

密钥来自门户前端 JS 内置常量（`qazwsxhjifo12345670`），可用 `CHANGSHA_MOBILE_SIGN_KEY` 覆盖。待签消息**只含这三个值**，不签 URL、query 或 body，所以同一函数对所有接口通用；但 `nonce` / `timestamp` 每次必须现算，复用页面捕获的旧值会被判越界。

排错用服务端分层错误码（门户用 HTTP 200 包裹业务 code）：`code=405 签名校验失败` 说明签名头有问题（缺头、sign 错、时间戳越界、`Authorization` 缺失）；`code=500 内部服务器错误` 说明**签名已通过**、问题在凭证本身（通常是 token 过期）。工作台会把业务非 200 的响应标成 `ok=false` 并返回 502，不会把失败当成功。

**当前边界**：签名层对 GET 与 POST 同样生效。实测 GET 查询和明文 POST 查询（如 `portal-api/port/summary/pageList`）都能直连返回真实数据 —— 门户前端拦截器有 `encrypted` 开关，标了 `encrypted:false` 的请求不加密，所以并非所有 POST 都需要第二道加密。AES-CBC + RSA(`sc-naughty`) 请求体加密只在拦截器 `if (encrypted !== false && e.data)` 成立时触发：**JSON 请求体**的提交类请求才需要，`multipart` 上传和「只有 query 参数、没有 body」的 PUT 提交都不走加密。因此批量导入真实端口的整条链路（上传 xlsx → `PUT importPort`）已可由网关直连完成，见下节。其余带 JSON body 的提交类接口（登录等）仍走原有「门户 JS 调用 / 页面自动化」流程。

已实测可用（2026-12-10，登录态有效、Token 鉴权、签名直连）：`port-status-dict`、`real-ports`、`import-batches`、`import-batch-detail`、`export-tasks`、`admin-api/admin/user/getInfo`、以及 `POST portal-api/port/summary/pageList`，均返回 `code:200` 与真实业务数据。

### 批量导入真实端口（提交链路）

门户「批量导入真实端口」弹窗的规则：数据文件仅 xlsx、≤2M、≤2 万条；图片文件仅 ZIP（内含 jpg/png，单张 ≤100KB、ZIP ≤2M），一次一个文件；两个可选项分别是「新增时如果端口存在，则进行变更操作」(`updateIfExist`) 和「变更时如果端口不存在，则进行新增操作」(`addIfAbsent`)。

直连链路（不需要第二道加密）：

```
POST file-api/portFile/uploadDataFile     multipart: file=<xlsx>, type=6, updateIfExist/addIfAbsent/onlyDelete/deleteIfAbsent
  → data.fileId
POST file-api/portFile/uploadImageFile    multipart: file=<images.zip>   （可选）
  → data.fileId
PUT  portal-api/port/master/importPort/
  ?dataFileId=<id>&imgsFileId=<id>&dataType=2&updateIfExist=0&addIfAbsent=0&onlyDelete=0&deleteIfAbsent=0
  → msg = 门户批次号 taskId
```

`POST /import-real-ports` 默认 `dry_run=true`，只上传拿 `fileId`，不会在生产门户创建批次；显式传 `dry_run=false` 才执行最后的 PUT。**每次提交都会产生真实业务批次，请先确认材料。**

提交后用 `GET /import-batch-detail?task_id=<批次号>` 取结果。这里有个容易踩的坑：**失败明细按月分表**，必须把批次行里的 `tmonth` 字段作为 `tMonth` 参数传给 `file/importTask/pageFailDataList`，否则接口返回 `total=0`（门户前端 `importPortFailDetail` 组件也是从路由 `query.tMonth` 取这个值）。该接口已自动完成「查批次 → 取 tmonth → 分页拉全部失败行 → 按原因聚合」。

2026-12-10 实测：上传 xlsx（19 行、41 列、含 6 个浮动图片）成功，`importPort` 返回 `code:200` 与批次 `2130879297593905153`，导入任务列表从 7293 增至 7294。批次 `totalNum=19 / failNum=19 / taskStatus=30`，失败明细为 **18 条「真实端口已存在」+ 1 条「企业签名核验失败 / 未订购实名认证服务」**——材料本身是「台账重提」，操作类型写的是「新增」而未勾选 `updateIfExist`，门户业务层正确逐行驳回。这说明签名、上传、解析、逐行校验全链路已打通，失败原因在业务数据而非协议层。

### 会话过期与重新登录

目标形态：**人工短信登录一次 → 之后长期纯 HTTP 调用 → 会话过期自动提示 → 再登一次**。门户只提供用户级会话（`Portal-Token`，有 TTL、无 refresh endpoint），所以「零人工」做不到，但「一次登录后长期不碰网页」已经成立：persistent Chrome profile 保住登录态，常驻 worker 每次从 cookie jar 现取 token 并实时签名，重启工作台服务后也能自动恢复 `signed_in`。

过期检测采用保守判据（宁可误报也不漏报）：

| 判据 | 处理 |
|---|---|
| HTTP 401 / 业务码 401 | 确定失效，立即置 `expired` |
| 403、非 405 的 5xx、业务码 500 | 疑似失效 |
| 响应文案含「登录已失效 / 请重新登录 / 未登录」等 | 疑似失效 |
| 响应是登录页 HTML | 疑似失效（被重定向） |
| **405 签名校验失败** | **明确排除**：这是签名层问题，不是会话问题 |

- **主动探测**：worker 在 `signed_in` 状态下每 60 秒调用一次只读的 `admin-api/admin/user/getInfo`。疑似异常显示为连接待确认。下载接口返回 401 时，工作台用会话探测结果确认是否需要重新登录。
- **快速失败**：已判定失效的数据请求立刻返回，不再进 `session.ensure()` 最长 10 分钟的登录等待。
- **结构化响应**：网关接口统一返回 HTTP 401 + `{"code":"session_expired","message":...,"login_endpoint":"POST /api/gateway/changsha/auth/login"}`，不再是含糊的 502。
- **前端提示**：网关页纳入 3 秒状态轮询（此前被 `if (view === "gateway") return` 跳过），过期或疑似时显示红色徽标、醒目提示条和「重新登录」按钮；任何接口返回 `session_expired` 也会自动刷新状态面板。
- **重新登录**：再调 `POST /auth/login`（或点前端「重新登录」），worker 会跳到门户登录页等人工短信，成功后**签发新的平台 Token，旧 Token 立即失效**，调用方需同步更新 Bearer Token。

心跳文件 `api-session/worker/heartbeat.json` 额外写出 `session_warning` 与 `last_probe`，`GET /auth/status` 会把它们透出，便于外部系统自行判断是否需要提醒。

出现明确的会话失效后，点击工作台的「重新登录」并在长沙门户完成验证。

**生效条件**：以上改动需要重启工作台服务（`run.py` 以 `reload=False` 启动）并让常驻 worker 重新拉起才会加载；仅编译 TS 不会替换已经运行的进程。

**注意事项**：

- 门户会话仍是人工登录的服务端会话。会话失效时 `/auth/status` 会显示 `expired`，数据接口返回 401，需要重新调用 `/auth/login`；浏览器窗口在工作台重启后仍保留。
- 接口共用同一个门户窗口，串行执行；并发请求会收到 409，请排队重试。
- 门户页面结构或接口地址变动时，先用 `/discover` 或 `/endpoints` 查实际路径，再用 `/portal-request` 透传，不必改代码。
- 工作台不对外暴露门户 cookie / token 的值；认证快照只记录名称与键名。生产环境建议同时配置静态 Token 或限制 `WORKBENCH_API_ALLOW_REMOTE=false`。

## 当前保留的接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/health` | 检查 FastAPI 服务是否正常运行 |
| GET | `/api/browser/status` | 查看 Chrome/CDP 连接状态，不会启动浏览器 |
| POST | `/api/product-order/batch-import` | 上游 Agent 一次性提交任务信息、账号密码和两个文件；服务暂存文件、登录进入产品订购申请页面，并自动上传 Excel 与附件后点击确认 |
| POST | `/api/pipeline/report-status` | 提交运营商 URL、账号密码及开始/结束日期；登录后执行完整三阶段结果核验，成功或失败后均关闭 Chrome |
| GET | `/api/page/dom` | 调试接口：读取当前页面和所有 Frame 的可见文本、控件及交互元素 |
| GET | `/api/page/product-order/query` | 按申请时间筛选产品订购申请列表，并自动读取全部分页 |
| POST | `/api/sh/port/batch-import` | 上海移动一键上传：提交待报备 Excel 与授权书 ZIP，人工完成两段登录后只做文件导入并写入台账（状态统一待审核），不逐条核对 |
| GET | `/api/sh/port/sync-status` | 上海移动查询技能：复查台账里未达终态的记录，同步最新状态并回写台账 |
| GET | `/api/sh/port/ledger` | 读取上海移动报备台账 |
| GET | `/api/sh/port/ad-hoc-query` | 按主端口或子端口临时查询 |
| POST | `/api/sh/port/export/xlsx` | 导出上海移动查询结果或单份台账 |
| GET | `/api/sh/port/browser-wakeup` | 唤醒上海移动专用浏览器：没启动就启动、最小化就还原、被遮挡就置顶，并打开第一段登录页（前端点「开始上传 / 开始查询」时先调这个） |
| GET | `/api/sh/port/browser-status` | 查看上海移动专用浏览器的连接状态，不会启动浏览器 |
| GET | `/api/operators` | 提供注册表中的接口和表单配置 |

旧的独立打开浏览器、单独登录和站点连通性检查接口已合并或移除，业务入口统一为批量订购任务接口。

## 杭州电信子端口查询

在工作台切换到「杭州电信 → 运营商查询」，填写主端口，按需填写子端口，并选择「子端口记录」或「审核失败记录」。结果以端口为维度展示，无法单独确认某一次报备是否审核通过。

本机入口为 `POST /api/hangzhou-telecom/query`，请求示例为 `{"kind":"ports","pport":"10690000","cport":"106900000001","page":1,"rows":10}`。`kind` 还支持 `failures`，`cport` 可省略。

1. 在服务端 `.env` 中填入平台确认的接口基地址（至 `/zjpdtc/cportInfoByToken`）、APP_ID、APP_KEY、签名 secret 和 SM2 公私钥。密钥可填原始十六进制字符串（公钥以 `04` 开头）或本机 PEM 文件路径。私钥 PEM 须可由服务非交互读取。变量名见 `.env.example`。
2. 服务端需要支持 SM2 的 OpenSSL 3。如果系统找不到 `openssl`，请用 `HANGZHOU_TELECOM_OPENSSL` 指定可执行文件路径。修改配置后重启服务。
3. 默认按北京时间生成时间戳，采用带 `04` 前缀的十六进制 SM2 密文、`C1C3C2` 顺序和完整大写 SM3 值，签名覆盖密文字符串。协议示例未明确的密文顺序及签名取值可分别用 `HANGZHOU_TELECOM_SM2_ORDER` 和 `HANGZHOU_TELECOM_SIGN_DATA` 调整，联调以平台提供的完整报文为准。

后台取 Token、上传和查询均使用 `application/x-www-form-urlencoded`，表单字段 `data` 为 SM2 加密后的字符串。本机查询接口接收 JSON。

### 杭州电信实名报备导入与核对

在「杭州电信 → 子端口导入」提交平台模板 Excel 或包含 Excel 的 ZIP。Excel 内填写所属主端口和子端口。提交回执只表示平台已受理，在「导入日志」按 Excel 文件名或北京日期找批次。

操作日期默认留空，可以只按文件名查。页面只选一个日期时，查询当天的批次。

| 本机接口 | 入参 | 返回 |
| --- | --- | --- |
| `POST /api/hangzhou-telecom/imports` | `multipart/form-data` 的 `file`，支持 `.xls`、`.xlsx`、`.zip` | `status=submitted`、`archive_name`、`excel_files`、`submitted_at` |
| `POST /api/hangzhou-telecom/imports/query` | JSON，选填 `file_name`、成对的 `start_at`/`end_at`（北京时间）、`page`、`rows` | 批次和分页信息、两级状态、逐条处理结果、可下载的 CSV 文件名 |
| `POST /api/hangzhou-telecom/imports/download` | JSON，`file_name` 和 `operated_at` 对应查询结果，`stage` 取 `province` 或 `group` | 该批次的原始 CSV |
| `POST /api/hangzhou-telecom/imports/export` | JSON，当前查询结果中的一个批次对象 | 与页面明细对应的 XLSX，端口号按文本保存 |

省侧日志中的「录入成功」表示已进入后续处理。集团处理完成后，省侧送审的记录结合集团失败日志核对，省侧失败仍按省侧原因展示。上传异常时可先按文件名查日志，确认平台是否收单后再重试。

「导入日志」在当前浏览器保留最近 10 次成功查询的条件及当时的结果。点击历史项直接查看该页快照，原始 CSV 下载仍从平台读取对应批次。

## 上海移动调用方式

调用 `POST /api/sh/port/batch-import`，使用 `multipart/form-data`：

| 字段 | 类型 | 说明 |
|---|---|---|
| excel_file | 文件 | 待报备数据 Excel，支持 .xls、.xlsx；数据从第 7 行开始 |
| attachment_file | 文件 | 授权书 ZIP 压缩包 |
| skip_import | 文本 | 可选，`false`（默认）执行文件导入；`true` 跳过导入，只把 Excel 记录写进台账 |

**该接口不接收账号密码**——上海移动登录需要人工短信验证码。调用后服务会等待人工在浏览器中完成两段登录（默认最多 900 秒，可用 `SH_MOBILE_LOGIN_WAIT` 调整），超时返回 401 并说明当前卡在第几段。

响应结构：

```json
{
  "operator": "sh_mobile",
  "operator_name": "上海移动",
  "import": { "upload_status": [...], "messages": [...] },
  "rows": [
    {
      "excel_row": 7, "序号": "1",
      "真实发送端口号": "1069368977173393",
      "状态": "待审核",
      "端口类型": "5G消息端口", "操作类型": "新增", "码号使用范围": "全国",
      "上报时间": "2026-12-03 10:12:33",
      "页面上传时间": "", "企业名称": "", "审批状态": "",
      "查询备注": ""
    }
  ],
  "summary": {
    "total": 4,
    "status_counts": { "待审核": 4 },
    "empty_count": 0,
    "empty_rows": []
  }
}
```

`rows` 是本次导入的台账快照。上传阶段不查页面，所以除 Excel 自带的字段外，`页面上传时间`、`企业名称`、`审批状态`、同步时间、回执都为空——这些要跑一次 `GET /api/sh/port/sync-status` 才会回填，`状态` 也是那时才可能变成「同步成功 / 上传失败 / 同步中 / 空值」。

命令行调试方式（不经过 FastAPI）：

```powershell
cd yunyingxw-main
python -m app.operators.operator_b.cli --dir "D:\上海移动报备文件\待报备文件"
python -m app.operators.operator_b.cli --dir "D:\上海移动报备文件\待报备文件" --skip-import
```

CLI 上传同样只做文件导入 + 登记台账，导入成功即退出，不逐条核对。台账与 Web 接口共用同一个 `ledger.json`，所以 CLI 传过的记录，Web 端点「状态查询」也能直接查到。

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

## 常见问题排查

### 前端报「提交失败：Failed to fetch」

这是**网络层错误**，请求根本没到服务端。最常见的原因是**后端服务没在运行**（比如上次任务被中止时服务一并停了）。

先确认服务在不在：

```bash
curl http://127.0.0.1:8000/api/health    # 返回 200 才算正常
```

不通就启动：

```bash
python run.py
```

启动后**刷新一下前端页面**再操作。

> 服务在运行但请求仍失败，看服务端的访问日志：请求到了会记一行 `POST /api/sh/port/batch-import`。
> 日志里完全没有这行 → 请求没到服务端；日志里有这行但返回 401 → 那是登录超时（正常返回，带中文说明）。

### 点「开始上传」但浏览器没弹出来

先分清是**哪种没弹**——三种原因完全不同：

**一、服务没在跑。** 这时前端会报「Failed to fetch」，而且浏览器压根不会被唤起
。已打开的上海移动专用 Chrome 会在服务退出后保留。

```bash
curl http://127.0.0.1:8000/api/health    # 返回 200 才算正常
```

不通就双击根目录的 `启动服务.bat`，**别关那个黑窗口**（关了服务就停）。

**二、浏览器起来了但窗口最小化。** Chrome 进程在、CDP 也通、页面也加载了，
但窗口状态是 `minimized`——Windows 会把最小化窗口的坐标置成 `(-32000,-32000)`、
尺寸压成 `160x28`。屏幕上什么也没有，自然觉得「没唤起」。

**三、窗口正常但被别的程序盖住。** 实测这台机器上 Edge 占满整块主屏（1920x1080），
调试 Chrome 就在它下面，`IsWindowVisible` 是 True，看着一切正常，屏幕上一点都看不见。

对着这三种，代码里有四层自愈：

1. 启动参数 `--window-position` / `--window-size` —— 位置落在主屏；
2. CDP `Browser.setWindowBounds` —— 摆位 + 取消最小化（要摆**两次**，中间等 1.5 秒，
   因为 Chrome 启动后会从 profile 恢复上次窗口状态，把刚摆好的又改回最小化）；
3. Win32 兜底（`ShowWindow(SW_RESTORE)` + `MoveWindow`）—— CDP 也可能被覆盖；
4. `Page.bring_to_front()` + `AttachThreadInput` 抢焦点 —— 解决「被盖住」。
   光调 `SetForegroundWindow` 不行，Windows 的**前台锁定**会拒绝非前台进程抢焦点，
   必须把自己的线程挂到前台线程的输入队列上才合法。

前端的提交动作会**先调一次唤醒接口**再发业务请求：

```bash
curl http://127.0.0.1:8000/api/sh/port/browser-wakeup
```

它保证四件事：浏览器在、窗口在主屏且未最小化、第一段登录页已打开、窗口已提到前台。
窗口标题也会改成醒目标识「上海移动报备 · 请在此完成登录」——
用户屏幕上开着好几个浏览器时，标题认不出来是哪个。

### 阶段提示停在上一轮，不跟着本次走

`stage` 在任务结束（或异常退出）后会复位成「空闲」，`busy` 变成 `false`。前端按 `busy` 判断要不要显示提示——空闲时不显示。

所以「看到旧的『请完成登录』但这次浏览器没反应」有两种可能：任务还在跑（`busy: true`），或者上一轮异常退出后提示没清掉（现在的代码会自动清）。

### 查询/上传卡在等待登录

服务会等人工完成登录，默认 900 秒（`SH_MOBILE_LOGIN_WAIT`）。等待期间看当前在等哪一步：

```bash
curl http://127.0.0.1:8000/api/sh/port/browser-status
```

返回里的 `stage` 是当前阶段，`hint` 是这一步具体要人做什么。前端也会把 `hint` 实时显示在提示位上。

**「登录完了但不往下走」** 是踩过的坑，根因是等待循环死守一个 `page` 句柄：

用户登录过程中页面可能整页跳转 / 被替换，旧 `page` 句柄就失效了。
`locator()` 抛 `PlaywrightError`，被 `except: pass` 吞掉后**每 2 秒重试一次、永不返回** ——
表现就是服务一直卡在「等待第一段登录」，可用户明明已经登录完了。

现在等待循环每轮都从 `context` 里**按 URL 重新取最新页面**，并跳过已关闭的页；
同时把每轮判定的结果写进日志（`sh_mobile.login`），再遇到这类问题能直接看出卡在哪。

判定依据（两段都不一样）：

| 段 | 页面 | 判定 |
|---|---|---|
| 第一段 | 政企网厅 | 顶部 `a.login_a` 链接文案不再是「登录」（实测变成 `135****6148，下午好！`） |
| 第二段 | 合作伙伴自维护系统 | 出现「代理商行业端口实名登记」入口菜单 |

第二段不能用 URL 判定：实测登录成功后地址栏仍停在 `method=login`，会把已登录误判成未登录。

### 服务重启后人工登录态丢了

上海移动的登录态是**服务端 session**，Chrome 进程一换就没了（磁盘上只有 session cookie）。服务重启 → 唤起新 Chrome → 需要重新登录一次。

Chrome 进程本身不会因服务重启而被杀掉（`DETACHED_PROCESS`），所以**只要 Chrome 没换实例，登录态就在**。
