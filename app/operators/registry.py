"""运营商注册表。

项目里的不同运营商业务逻辑完全独立，但对外接口形态保持一致。
本模块只负责「有哪些运营商、各自叫什么、接口路径是什么、界面长什么样」，
不含任何业务逻辑。

各运营商的具体实现放在 app/operators/<operator_id>/ 下，彼此不互相引用。

已有注册项继续对外提供通用接口和界面描述。上海移动前端使用其中的
表单和字段配置，其他运营商可在同一工作台提供专用页面。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FormField:
    """一个表单字段的描述。"""

    name: str
    label: str
    #: text / password / file / date / select
    type: str = "text"
    required: bool = False
    #: 是否独占一整行。
    full: bool = False
    #: file 类型时的 accept 属性。
    accept: str = ""
    placeholder: str = ""
    hint: str = ""
    #: select 类型的选项，元素为 (value, label)。
    options: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "type": self.type,
            "required": self.required,
            "full": self.full,
            "accept": self.accept,
            "placeholder": self.placeholder,
            "hint": self.hint,
            "options": [{"value": v, "label": lb} for v, lb in self.options],
        }


@dataclass(frozen=True)
class StatCard:
    """统计卡片的描述。"""

    key: str
    label: str
    tip: str

    def to_dict(self) -> dict:
        return {"key": self.key, "label": self.label, "tip": self.tip}


@dataclass(frozen=True)
class OperatorInfo:
    """一个运营商的对外描述。"""

    id: str
    name: str
    #: 批量导入接口的完整路径，例如 "/api/sh/port/batch-import"。
    upload_path: str
    #: 查询核对接口的完整路径；为空表示该功能尚未开发。
    query_path: str
    #: 查询接口的 HTTP 方法。
    query_method: str = "POST"
    #: 临时查询接口（按端口直接查页面状态，不写台账）；为空表示不支持。
    ad_hoc_path: str = ""
    #: 是否需要人工完成短信验证码登录（True 表示接口不接收账号密码）。
    manual_login: bool = True
    #: 该运营商支持的能力集合。
    capabilities: tuple[str, ...] = field(default_factory=tuple)
    #: 一键上传页的字段描述。
    upload_fields: tuple[FormField, ...] = ()
    #: 结果查询页的字段描述。
    query_fields: tuple[FormField, ...] = ()
    #: 结果表格的列描述，元素为 (表头, 数据键)。
    result_columns: tuple[tuple[str, str], ...] = ()
    #: 工作台统计卡片。
    stat_cards: tuple[StatCard, ...] = ()
    #: 各页面的补充说明，元素为 (页面标识, 说明文本)。
    notes: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "upload_path": self.upload_path,
            "query_path": self.query_path,
            "query_method": self.query_method,
            "ad_hoc_path": self.ad_hoc_path,
            "manual_login": self.manual_login,
            "capabilities": list(self.capabilities),
            "upload_fields": [f.to_dict() for f in self.upload_fields],
            "query_fields": [f.to_dict() for f in self.query_fields],
            "result_columns": [{"label": lb, "key": k} for lb, k in self.result_columns],
            "stat_cards": [c.to_dict() for c in self.stat_cards],
            "notes": {page: text for page, text in self.notes},
        }


_GD_UPLOAD_FIELDS = (
    FormField("url", "运营商系统登录地址 *", "text", True, full=True,
              placeholder="http://或https://运营商系统登录地址"),
    FormField("username", "登录账号 *", "text", True,
              placeholder="请输入运营商系统账号"),
    FormField("password", "登录密码 *", "password", True,
              placeholder="请输入登录密码"),
    FormField("excel_file", "批量导入 Excel *", "file", True,
              accept=".xls,.xlsx", hint="支持 .xls、.xlsx"),
    FormField("attachment_file", "业务附件 *", "file", True,
              accept=".pdf,.doc,.docx,.xls,.xlsx,.zip,.rar,.jpg,.jpeg,.png",
              hint="支持 PDF、Office、压缩包及常见图片"),
)

_GD_QUERY_FIELDS = (
    FormField("url", "运营商系统登录地址 *", "text", True, full=True,
              placeholder="http://或https://运营商系统登录地址"),
    FormField("username", "登录账号 *", "text", True,
              placeholder="请输入运营商系统账号"),
    FormField("password", "登录密码 *", "password", True,
              placeholder="请输入登录密码"),
    FormField("start_date", "开始日期", "date", True),
    FormField("end_date", "结束日期", "date", True),
)

_SH_UPLOAD_FIELDS = (
    FormField("excel_file", "待报备数据 Excel *", "file", True,
              accept=".xls,.xlsx", hint="真实发送端口报送模板，.xls / .xlsx"),
    FormField("attachment_file", "授权书 ZIP *", "file", True,
              accept=".zip", hint="码号证书或合同授权书压缩包"),
    FormField("skip_import", "导入方式", "select", False, full=True,
              hint="登记后的文件可在「状态查询」按审批状态导出核对",
              options=(("false", "导入并登记台账"),
                       ("true", "仅登记台账"))),
)

_GX_UPLOAD_FIELDS = (
    FormField("excel_file", "集团实名报备文件 *", "file", True, full=True,
              accept=".xls,.xlsx",
              hint="站点「集团实名导入模板」格式，.xls / .xlsx"),
)

_GX_DRAINAGE_UPLOAD_FIELDS = (
    FormField("excel_file", "引流报备文件 *", "file", True, full=True,
              accept=".xls,.xlsx",
              hint="站点「引流报备导入模板」格式，.xls / .xlsx"),
)

OPERATORS: dict[str, OperatorInfo] = {
    "gd_mobile": OperatorInfo(
        id="gd_mobile",
        name="广东移动",
        upload_path="/api/product-order/batch-import",
        query_path="/api/pipeline/report-status",
        query_method="POST",
        manual_login=False,
        capabilities=("batch_import", "verify_status"),
        upload_fields=_GD_UPLOAD_FIELDS,
        query_fields=_GD_QUERY_FIELDS,
        result_columns=(
            ("文件名", "文件名"),
            ("接入端口号", "接入端口号"),
            ("核验状态", "核验状态"),
            ("申请状态", "申请状态"),
            ("订购关系报备标志", "订购关系报备标志"),
            ("错误码", "错误码"),
            ("错误原因", "错误原因"),
        ),
        stat_cards=(
            StatCard("sTotal", "本次查询记录数", "最近一次查询结果"),
            StatCard("sSuccess", "最终成功", "订购关系报备成功"),
            StatCard("sFailed", "申请/导入失败", "包含导入失败与申请失败"),
            StatCard("sPending", "待跟进", "运营商审核或同步中"),
        ),
        notes=(
            ("upload", "1. 请先按客户要求手动连接对应 VPN。<br>2. 每次任务会启动/连接专用 Chrome，任务结束后自动关闭浏览器。<br>3. 密码仅用于本次登录请求，不会在页面中保存到任务记录。<br>4. 返回“提交成功”代表已完成网页上传确认，不代表运营商最终审核通过。"),
            ("query", "按状态时间范围查询批量处理结果，并联动订购关系和产品订购申请进行最终状态核验。"),
            ("records", "查看最近一次查询返回的全部父文件及子项核验结果。"),
            ("uploadSub", "填写运营商系统登录信息并上传两个业务文件，系统将调用本机 Chrome 自动完成提交。"),
        ),
    ),
    "sh_mobile": OperatorInfo(
        id="sh_mobile",
        name="上海移动",
        upload_path="/api/sh/port/batch-import",
        query_path="/api/sh/port/sync-status",
        query_method="GET",
        ad_hoc_path="/api/sh/port/ad-hoc-query",
        manual_login=True,
        capabilities=("batch_import", "verify_status", "ledger", "ad_hoc"),
        upload_fields=_SH_UPLOAD_FIELDS,
        query_fields=(
            FormField("filename", "指定文件（可选）", "text", False, full=True,
                      placeholder="留空则复查台账中全部未达终态的记录",
                      hint="按审批状态整档导出，再拿子端口号在本地匹配；"
                           "只查待审核、空值、同步中的记录"),
        ),
        result_columns=(
            ("序号", "序号"),
            ("真实发送端口号", "真实发送端口号"),
            ("状态", "状态"),
            ("端口类型", "端口类型"),
            ("企业名称", "企业名称"),
            ("操作类型", "操作类型"),
            ("审批状态", "审批状态"),
            ("同步集团时间", "同步集团时间"),
            ("同步网关时间", "同步网关时间"),
            ("集团回执", "集团回执"),
            ("网关回执", "网关回执"),
            ("上报时间", "上报时间"),
            ("失败原因", "失败原因"),
        ),
        stat_cards=(
            StatCard("sTotal", "台账记录总数", "所有文件累计的明细条数"),
            StatCard("sSuccess", "同步成功", "已达终态，不再纳入查询"),
            StatCard("sFailed", "上传失败", "未进入同步阶段，不再纳入查询"),
            StatCard("sPending", "待复查", "待审核 / 空值 / 同步中"),
        ),
        notes=(
            ("upload", "1. 点「开始上传」后系统会<b>自动唤起浏览器</b>，无需事先手动启动。<br>2. 上海移动需连续完成两段登录（政企网厅 → 合作伙伴自维护系统），均由人工在浏览器中完成短信验证码；系统会等待并自动继续。<br>3. 任务不会关闭浏览器，登录态会保留；业务页若被关闭需重新登录才能再次打开。<br>4. 上传结果会写入报备台账，后续「状态查询」据此复查。"),
            ("records", "查看报备台账：按文件分组，逐条展示真实发送端口号、状态、集团回执与网关回执两栏的取值及状态变更历史。"),
            ("uploadSub", "上传待报备数据 Excel 与授权书 ZIP，系统将调用本机 Chrome 完成导入，并把明细写入报备台账。审批与同步状态可在「状态查询」核对。"),
        ),
    ),
    "gx_telecom": OperatorInfo(
        id="gx_telecom",
        name="广西电信",
        upload_path="/api/gx/port/batch-import",
        query_path="/api/gx/port/sync-status",
        query_method="GET",
        manual_login=True,
        capabilities=("batch_import", "verify_status", "ledger"),
        upload_fields=_GX_UPLOAD_FIELDS,
        query_fields=(
            FormField("filename", "指定文件（可选）", "text", False, full=True,
                      placeholder="留空则查询台账中全部未终态的记录",
                      hint="两阶段查询：先查「子端口」拿审核/同步状态，"
                           "有未匹配再回「集团实名」补校验状态；"
                           "两页都按「入库时间 + 子端口号」双键匹配回填"),
        ),
        result_columns=(
            ("序号", "序号"),
            ("所属主端口", "所属主端口"),
            ("用途", "用途"),
            ("子端口号", "子端口号"),
            ("授权书开始时间", "授权书开始时间"),
            ("授权书结束时间", "授权书结束时间"),
            ("企业名称", "企业名称"),
            ("子端口签名", "子端口签名"),
            ("入网时间", "入网时间"),
            ("校验状态", "校验状态"),
            ("入库时间", "入库时间"),
            ("失败原因", "失败原因"),
            ("审核状态", "审核状态"),
            ("审核意见", "审核意见"),
            ("同步状态", "同步状态"),
            ("终审时间", "终审时间"),
        ),
        stat_cards=(
            StatCard("sTotal", "台账记录总数", "所有文件累计的明细条数"),
            StatCard("sPending", "待校验", "站点还没跑校验"),
            StatCard("sVerifyFailed", "校验不通过", "终态：数据不会同步到子端口页，要重报"),
            StatCard("sVerified", "校验通过待同步", "站点校验完了，等数据同步到子端口页"),
            StatCard("sAuditing", "审核中", "子端口页在初审 / 二审 / 开通复核"),
            StatCard("sAuditPassed", "审核通过", "终态：站点已审完"),
            StatCard("sAuditRejected", "审核不通过", "终态：审核被拒，见审核意见"),
        ),
        notes=(
            ("upload", "1. 点「开始上传」前请先点「打开广西电信 Chrome」并完成登录（需短信验证码）。<br>2. 上传后系统自动在站点「领航接口 → 集团实名」页面完成导入，并按入库时间筛出本批数据写入台账。<br>3. 同名文件会被直接拒绝，避免同一批数据重复报备。<br>4. 导入只登记明细，状态请用「状态查询」获取。"),
            ("query", "两阶段查询：先查「领航接口 → 子端口」拿审核状态 / 审核意见 / 同步状态；只有有未匹配时才回「领航接口 → 集团实名」补校验状态 / 失败原因（数据还没流转到子端口页）。<br>两页都按文件上传那天的入库时间整档筛选，再用「入库时间 + 子端口号」双键匹配 —— 按日期会带出同一天的其它批次，只用子端口号会因端口复用而误配。"),
            ("records", "查看报备台账：按文件分组，逐条展示子端口号、校验状态、审核状态、同步状态、失败原因及状态变更历史（含每个状态来自哪个页面）。"),
            ("uploadSub", "上传集团实名报备文件，系统将调用本机 Chrome 在站点完成导入，并把明细写入报备台账。"),
        ),
    ),
    # 引流报备和集团实名是**同一个站点、同一个 Chrome、同一个登录态**，
    # 所以它不占顶部运营商 Tab —— 只作为广西电信侧边栏下三个子视图的字段/卡片配置来源。
    "gx_drainage": OperatorInfo(
        id="gx_drainage",
        name="广西电信引流",
        upload_path="/api/gx/drainage/batch-import",
        query_path="/api/gx/drainage/sync-status",
        query_method="GET",
        manual_login=True,
        capabilities=("batch_import", "verify_status", "ledger"),
        upload_fields=_GX_DRAINAGE_UPLOAD_FIELDS,
        query_fields=(
            FormField("filename", "指定文件（可选）", "text", False, full=True,
                      placeholder="留空则查询引流台账中全部未终态的记录",
                      hint="引流状态都在同一个页面，**不用两阶段**；"
                           "按「入库日期 + 子端口号 + 模板名称」三级键匹配回填"),
        ),
        result_columns=(
            ("序号", "序号"),
            ("综合状态", "综合状态"),
            ("子端口号", "子端口号"),
            ("主端口号", "主端口号"),
            ("子端口企业名称", "子端口企业名称"),
            ("企业签名", "企业签名"),
            ("业务大类", "业务大类"),
            ("业务细类", "业务细类"),
            ("模板名称", "模板名称"),
            ("模板内容", "模板内容"),
            ("号码1", "号码1"),
            ("号码2", "号码2"),
            ("链接1", "链接1"),
            ("入库时间", "入库时间"),
            ("状态", "状态"),
            ("处理状态", "处理状态"),
            ("审核意见", "审核意见"),
        ),
        stat_cards=(
            StatCard("sTotal", "台账记录总数", "所有文件累计的明细条数"),
            StatCard("sPending", "待审核", "站点还没出审核结果"),
            StatCard("sPassed", "审核通过", "终态：站点已审完"),
            StatCard("sFailed", "审核失败", "终态：被拒，见审核意见"),
            StatCard("sUnfinal", "未终态", "还要继续跟进的数量"),
        ),
        notes=(
            ("upload", "1. 点「开始上传」前请先点「打开广西电信 Chrome」并完成登录（需短信验证码）。<br>2. 上传后系统自动在站点「领航接口 → 引流报备」页面完成导入，并按入库时间筛出本批数据写入引流台账。<br>3. 同名文件会被直接拒绝，避免同一批数据重复报备。<br>4. 导入只登记明细，状态请用「引流查询」获取。"),
            ("query", "引流状态、处理状态、审核意见**都在同一个页面**，所以查询只有一步，不用两阶段。<br>匹配键是「入库日期 + 子端口号 + 模板名称」—— 同一子端口可能有多个模板，只用双键会把它们配到同一行页面上。模板名对不上时自动用「入库日期 + 子端口号」兜一次。"),
            ("records", "查看引流台账：按文件分组，逐条展示子端口号、模板名称、状态、处理状态、审核意见及状态变更历史。"),
            ("uploadSub", "上传引流报备文件，系统将调用本机 Chrome 在站点完成导入，并把明细写入引流台账。"),
        ),
    ),
}


def list_operators() -> list[dict[str, Any]]:
    """所有已注册的运营商，供前端切换器渲染。"""
    return [info.to_dict() for info in OPERATORS.values()]


def get_operator(operator_id: str) -> OperatorInfo:
    """按 id 取运营商；未注册时抛 KeyError。"""
    return OPERATORS[operator_id]
