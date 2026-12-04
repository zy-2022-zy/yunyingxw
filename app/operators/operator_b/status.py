"""上海移动：状态机与终态判定。

页面真实字段（实测于「上海移动-端口信息查询列表」）
------------------------------------------------
审批状态下拉共 6 个选项，这是**唯一的业务状态来源**：

    待审批 / 省管理员待审批 / 审批通过待同步 / 完成同步 / 审批驳回 / 导入失败

表格里的同步相关列（property 名，注意 AYNC 是页面的拼写，不是 ASYNC）：

    AYNC_GROUP_DATE     同步集团时间     5G 端口有值，普通短信有值
    AYNC_GATEWAY_DATE   同步网关时间     5G 端口恒为空
    GROUP_RESP_DESC     集团回执信息     形如「返回值代码:SUCCESS」
    GATEWAY_RESP_DESC   网关回执信息     形如「返回值代码:SUCCESS」，未同步到时为空

同步成功的判定依据是**同步时间列**
--------------------------------
    普通短信：同步网关时间 与 同步集团时间 都有值
    5G 消息：只需同步集团时间有值（不经过网关，同步网关时间恒空）

回执信息（GROUP_RESP_DESC / GATEWAY_RESP_DESC）不参与达标判定，
只用来解释「为什么没达标」——回执非 SUCCESS 时是错误码（如 D111、D116）。
注意这两者不等价：实测 5G 记录「网关回执信息=SUCCESS」但「同步网关时间」为空，
说明网关回执列对 5G 不适用，按回执判会得出错误结论。

状态流转
--------
    导入提交
      ├─ 提交被拒            → 上传失败（带原因）
      └─ 提交成功 → 逐条核对
            ├─ 审批状态=导入失败 → 上传失败（带原因）
            ├─ 审批状态=待审批/省管理员待审批 → 待审核
            └─ 查不到              → 空值

    待审核 ──运营商审核通过──▶ 审批通过待同步
                                  │
                                  ├─ 集团/网关有任一未到位 → 同步中
                                  └─ 达标                    → 同步成功（终态）

终态
----
「上传失败」根本没进入同步阶段，不纳入后续查询；
「同步成功」已达最终状态，不再纳入查询。
其余（待审核 / 空值 / 同步中）都需要在查询技能里复查。

空值语义
--------
同步有延迟，一次查询经常出现「集团已同步、网关尚为空」。
空值代表**尚未同步到**，不是失败，必须与失败区分展示。
"""

from __future__ import annotations

# ── 状态常量 ────────────────────────────────────────────────────
STATUS_UPLOAD_FAILED = "上传失败"
STATUS_PENDING = "待审核"
STATUS_EMPTY = "空值"
STATUS_SYNCING = "同步中"
STATUS_SYNC_SUCCESS = "同步成功"

#: 台账中所有可能出现的状态。
ALL_STATUSES = (
    STATUS_UPLOAD_FAILED,
    STATUS_PENDING,
    STATUS_EMPTY,
    STATUS_SYNCING,
    STATUS_SYNC_SUCCESS,
)

#: 终态：不再纳入查询对象。
TERMINAL_STATUSES = (STATUS_UPLOAD_FAILED, STATUS_SYNC_SUCCESS)

# ── 端口类型 ────────────────────────────────────────────────────
PORT_TYPE_SMS = "普通短信端口"
PORT_TYPE_5G = "5G消息端口"

# ── 页面审批状态（STATE 字段取值）──────────────────────────────
# 审批状态下拉的 6 个选项。
APPROVAL_PENDING = "待审批"
APPROVAL_PENDING_PROVINCE = "省管理员待审批"
APPROVAL_PENDING_SYNC = "审批通过待同步"
APPROVAL_SYNC_DONE = "完成同步"
APPROVAL_REJECTED = "审批驳回"
APPROVAL_IMPORT_FAILED = "导入失败"

#: 需要继续查（还没审完 / 审完了但没同步完）的审批状态。
APPROVAL_PENDING_STATES = (APPROVAL_PENDING, APPROVAL_PENDING_PROVINCE)

#: 终态审批状态。
APPROVAL_TERMINAL_STATES = (APPROVAL_SYNC_DONE, APPROVAL_REJECTED, APPROVAL_IMPORT_FAILED)

# ── 回执信息 ────────────────────────────────────────────────────
#: 集团 / 网关回执信息中代表成功的那一段文字。
RECEIPT_SUCCESS = "SUCCESS"

#: 同步网关时间恒为空的端口类型（5G 消息不经过网关）。
GATEWAY_NOT_APPLICABLE_TYPE = PORT_TYPE_5G


def is_5g(port_type: str) -> bool:
    """是否 5G 消息端口（不参与网关同步判定）。"""
    return str(port_type or "").strip() in (PORT_TYPE_5G, "2")


def receipt_is_success(receipt: str) -> bool:
    """回执信息是否表示成功。

    成功形如「返回值代码:SUCCESS」；
    失败是错误码（如 D111、D116）；
    空字符串表示尚未同步到。
    """
    text = str(receipt or "").strip()
    if not text:
        return False
    return RECEIPT_SUCCESS in text.upper()


def receipt_error_code(receipt: str) -> str:
    """从回执信息里提取错误码（成功时返回空）。"""
    text = str(receipt or "").strip()
    if not text or receipt_is_success(text):
        return ""
    # 形如「返回值代码:D116」→ D116
    if ":" in text:
        return text.rsplit(":", 1)[-1].strip()
    return text


def sync_is_success(
    port_type: str,
    group_time: str,
    gateway_time: str,
) -> bool:
    """判定是否已达「同步成功」。

    口径按**同步时间列**：
        普通短信：同步网关时间 与 同步集团时间 都有值
        5G 消息：只需同步集团时间有值

    回执不参与判定：实测 5G 记录「网关回执信息=SUCCESS」但「同步网关时间」
    为空，说明网关回执列对 5G 不适用，按回执判会误判成达标。
    """
    if not str(group_time or "").strip():
        return False
    if is_5g(port_type):
        return True
    return bool(str(gateway_time or "").strip())


def derive_status(
    port_type: str,
    approval_state: str = "",
    upload_failed: bool = False,
    group_receipt: str = "",
    gateway_receipt: str = "",
    group_time: str = "",
    gateway_time: str = "",
) -> str:
    """根据页面读到的字段推导台账状态。

    审批状态优先于同步时间——未进同步阶段时同步时间必然为空。
    """
    state = str(approval_state or "").strip()

    if upload_failed or state == APPROVAL_IMPORT_FAILED:
        return STATUS_UPLOAD_FAILED
    if state in APPROVAL_PENDING_STATES:
        return STATUS_PENDING
    if state == APPROVAL_REJECTED:
        # 审批驳回属于上传失败：没进同步阶段。
        return STATUS_UPLOAD_FAILED
    if state == APPROVAL_PENDING_SYNC:
        # 审批已通过、正在同步。页面已明示这个状态，
        # 即便同步时间还没回下来也算进入同步阶段 → 同步中，不是空值。
        if sync_is_success(port_type, group_time, gateway_time):
            return STATUS_SYNC_SUCCESS
        return STATUS_SYNCING
    if state == APPROVAL_SYNC_DONE:
        # 已完成同步，但仍要按端口类型核对同步时间是否都到位。
        if sync_is_success(port_type, group_time, gateway_time):
            return STATUS_SYNC_SUCCESS
        # 该有的时间列都空 = 尚未同步到（还没同步完），属空值；
        # 有值但不达标 = 某一侧未完成，属同步中。
        if str(group_time or "").strip() or str(gateway_time or "").strip():
            return STATUS_SYNCING
        return STATUS_EMPTY

    if sync_is_success(port_type, group_time, gateway_time):
        return STATUS_SYNC_SUCCESS
    # 已进同步阶段但未达标：区分「有一侧已同步」与「完全没同步」。
    if str(group_time or "").strip() or str(gateway_time or "").strip():
        return STATUS_SYNCING
    return STATUS_EMPTY


def is_terminal(status: str) -> bool:
    """是否终态（不再纳入查询对象）。"""
    return status in TERMINAL_STATUSES


def needs_query(status: str) -> bool:
    """是否需要纳入查询对象。

    待审核、空值、同步中都需要复查；
    上传失败（未进同步阶段）与同步成功（已达标）不再查。
    """
    return status not in TERMINAL_STATUSES


def gateway_applicable(port_type: str) -> bool:
    """网关同步对该端口类型是否适用。

    5G 消息不适用，页面上该列显示为空值。
    """
    return not is_5g(port_type)


def sync_failure_reason(
    port_type: str,
    group_receipt: str,
    gateway_receipt: str,
    group_time: str = "",
    gateway_time: str = "",
) -> str:
    """同步未达标时给出人可读的原因。

    判定依据是同步时间列，回执只用来补充「这一侧具体报了什么错」：
    有回执错误码就说错误码，没有就说「尚未同步」。
    """
    parts = []
    if not str(group_time or "").strip():
        if str(group_receipt or "").strip() and not receipt_is_success(group_receipt):
            code = receipt_error_code(group_receipt)
            parts.append(f"集团同步失败（{code}）")
        else:
            parts.append("集团尚未同步")
    if gateway_applicable(port_type) and not str(gateway_time or "").strip():
        if str(gateway_receipt or "").strip() and not receipt_is_success(gateway_receipt):
            code = receipt_error_code(gateway_receipt)
            parts.append(f"网关同步失败（{code}）")
        else:
            parts.append("网关尚未同步")
    return "；".join(parts)
