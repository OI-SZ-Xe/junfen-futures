# 文件路径: backend/app/schemas/admin.py
# 用途: 超级导演后台的请求与响应模型（导演申请审批 / 用户管理 / 审计日志 / 频道总览）。
#
# 设计说明
# ------------------------------------------------------------------
# 【password_hash 绝不出网（本文件最重要的一条）】
#   DirectorApplicationOut 里**根本没有** password_hash 字段。
#   这不是「记得别写」，而是从结构上杜绝：即使某处误写
#   `DirectorApplicationOut.model_validate(app)`，也不可能带出哈希。
#   理由：申请记录里存的是明文密码的 bcrypt 哈希，一旦出现在
#   管理后台列表的 JSON 里，就会被截图、被前端缓存、被日志采集。
#
# 【为什么申请接口用「公开」而不是登录后】
#   P24 规则：任何人可申请成为导演。申请人此时**还没有账号**
#   （账号要等审批通过才创建），所以自然不能要求带令牌。
#   代价是接口可被滥用（批量写库），已知取舍记在 docs/08。
#
# 【用户名与密码校验为什么不复用 schemas/auth 的私有函数】
#   schemas/auth.py 里的 _clean_username / _check_password_bytes 是下划线私有函数，
#   跨模块导入私有名会形成隐性耦合。这里只复用它们导出的**公开常量**
#   （USERNAME_MIN_LENGTH / USERNAME_MAX_LENGTH / BCRYPT_MAX_PASSWORD_BYTES），
#   保证两条注册路径的规则永远一致 —— 改常量两边同时生效。
#   注意：validator 必须写在各模型内联，不能抽到 Mixin 上
#   （pydantic v2 只收集 MRO 上的 field_validator，Mixin 里的可能静默失效，
#    详见 schemas/auth.py 的说明）。
#
# 【时间范围筛选为什么在 schema 里没有】
#   GET /api/admin/logs 的过滤参数走 query string（FastAPI 的 Query），
#   不经过请求体模型，因此这里只声明**响应**模型。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from pydantic import Field, field_validator

from app.models.base import ChannelMode, ChannelStatus, DirectorApplicationStatus, UserRole
from app.schemas.auth import BCRYPT_MAX_PASSWORD_BYTES, USERNAME_MAX_LENGTH, USERNAME_MIN_LENGTH
from app.schemas.common import Money, OrmModel

__all__ = [
    "DirectorApplyRequest",
    "DirectorApplicationOut",
    "DirectorApplicationListResponse",
    "DirectorApproveRequest",
    "DirectorRejectRequest",
    "DirectorReviewResponse",
    "AdminUserOut",
    "AdminUserListResponse",
    "AdminUserActionRequest",
    "AdminFreezeResponse",
    "AuditLogOut",
    "AuditLogListResponse",
    "AdminChannelOut",
    "AdminChannelListResponse",
    "AdminEventTriggerRequest",
    "AdminEventTriggerResponse",
    "AdminEventPersistResult",
    "AdminEventBroadcastResult",
    # ---- P25：用户销毁与资金调整 ----
    "AdminDeleteUserRequest",
    "AdminDeleteUserResponse",
    "AdminDeletedUserOut",
    "AdminAdjustBalanceRequest",
    "AdminAdjustBalanceResponse",
    "AdminBulkDeleteRequest",
    "AdminBulkDeleteResponse",
    # ---- 行情熔断解锁（2026-10-13）----
    "AdminUnlockRequest",
    "AdminUnlockResponse",
]

#: 一个品种的剩余锁定信息（{symbol: 剩余秒数} 的可读形式）
UnlockRemaining = Dict[str, int]

#: 余额调整模式（用 Literal 而不是 str：非法值在 422 阶段就被拦，
#: 且 OpenAPI 里会渲染成下拉枚举，前端不用猜有哪些值）
BalanceAdjustMode = Literal["set", "add", "subtract"]


# ===========================================================================
# 请求模型：导演申请
# ===========================================================================
def _clean_username(value: str) -> str:
    """去首尾空格并校验：非空、不含空格、长度与 users.username 对齐。

    与 schemas/auth._clean_username 规则一致（那边是注册玩家，这边是申请导演，
    两者最终都写进 users.username，规则不能有差异）。
    """
    username = value.strip()
    if not username:
        raise ValueError("用户名不能为空")
    if any(ch.isspace() for ch in username):
        raise ValueError("用户名不能包含空格")
    if not (USERNAME_MIN_LENGTH <= len(username) <= USERNAME_MAX_LENGTH):
        raise ValueError(
            f"用户名长度需在 {USERNAME_MIN_LENGTH}~{USERNAME_MAX_LENGTH} 个字符之间"
        )
    return username


def _check_password_bytes(value: str) -> str:
    """校验密码非空且 UTF-8 字节数不超过 bcrypt 的 72 字节上限。

    为什么按字节而不是字符：bcrypt 只处理明文前 72 字节，
    30 个中文字符（UTF-8 下 90 字节）按字符数校验会放过去，
    然后在 hash_password 阶段抛异常 → 500。这里提前拦成 422。
    """
    if not value:
        raise ValueError("密码不能为空")
    if len(value.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(
            f"密码过长（UTF-8 编码后不得超过 {BCRYPT_MAX_PASSWORD_BYTES} 字节）"
        )
    return value


class DirectorApplyRequest(OrmModel):
    """POST /api/admin/director/apply 请求体（公开接口）。"""

    username: str = Field(description=f"申请的登录名，{USERNAME_MIN_LENGTH}~{USERNAME_MAX_LENGTH} 字符")
    password: str = Field(min_length=6, max_length=64, description="密码，至少 6 位")
    reason: Optional[str] = Field(
        default=None,
        max_length=512,
        description="申请理由（可选，让超级导演有判断依据）",
    )

    @field_validator("username")
    @classmethod
    def _validate_username(cls, value: str) -> str:
        return _clean_username(value)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return _check_password_bytes(value)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: Optional[str]) -> Optional[str]:
        """理由去首尾空格；纯空白视作未填写（存 NULL 而不是空串）。"""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


# ===========================================================================
# 响应模型：导演申请
# ===========================================================================
class DirectorApplicationOut(OrmModel):
    """一条导演申请（**不含 password_hash**，见文件头说明）。"""

    id: int = Field(description="申请 ID")
    username: str = Field(description="申请的登录名")
    reason: Optional[str] = Field(default=None, description="申请理由")
    status: DirectorApplicationStatus = Field(
        description="审批状态：pending / approved / rejected"
    )
    reviewed_by: Optional[int] = Field(default=None, description="审批人用户 ID")
    reviewed_at: Optional[datetime] = Field(default=None, description="审批时间")
    reject_reason: Optional[str] = Field(default=None, description="拒绝理由")
    created_user_id: Optional[int] = Field(
        default=None, description="批准后创建的导演账号 ID"
    )
    applied_ip: Optional[str] = Field(default=None, description="申请来源 IP")
    created_at: datetime = Field(description="申请时间")


class DirectorApplicationListResponse(OrmModel):
    """GET /api/admin/director/applications 的返回。"""

    applications: List[DirectorApplicationOut] = Field(
        default_factory=list, description="申请列表（按申请时间倒序）"
    )
    total: int = Field(description="符合条件的记录总数")
    limit: int = Field(description="本次返回的最大条数")
    offset: int = Field(description="本次跳过的条数")
    has_more: bool = Field(description="是否还有下一页")


class DirectorApproveRequest(OrmModel):
    """POST /api/admin/director/approve 请求体。"""

    application_id: int = Field(gt=0, description="要批准的申请 ID")


class DirectorRejectRequest(OrmModel):
    """POST /api/admin/director/reject 请求体。"""

    application_id: int = Field(gt=0, description="要拒绝的申请 ID")
    # 拒绝理由必填：审批留痕的意义就在于「为什么没通过」。
    # 若允许留空，日后复盘时这条记录等于什么都没说。
    reason: str = Field(min_length=1, max_length=512, description="拒绝理由（必填）")

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("拒绝理由不能为空")
        return cleaned


class DirectorReviewResponse(OrmModel):
    """批准 / 拒绝的共同返回体。"""

    application: DirectorApplicationOut = Field(description="处理后的申请记录")
    message: str = Field(description="人类可读的结果说明")
    # 批准时才有值：新建的导演账号 ID
    created_user_id: Optional[int] = Field(
        default=None, description="批准时新建的导演账号 ID；拒绝为 null"
    )


# ===========================================================================
# 用户管理
# ===========================================================================
class AdminUserOut(OrmModel):
    """超级导演视角的用户信息。

    与公开的 UserPublic 的区别：这里**同时**暴露 frozen 与 banned，
    因为后台必须能区分「这人只是断线了」和「这人被封了」。
    """

    id: int = Field(description="用户 ID")
    username: Optional[str] = Field(default=None, description="登录名；匿名玩家为 null")
    role: UserRole = Field(description="角色：player / director / super_director")
    email: Optional[str] = Field(default=None, description="邮箱")
    balance: Money = Field(description="账户余额（虚拟币）")
    frozen: bool = Field(description="是否断线冻结（WS 自动维护）")
    banned: bool = Field(description="是否被封禁（运营手动设置）")
    last_login: Optional[datetime] = Field(default=None, description="最后登录时间")
    last_ip: Optional[str] = Field(default=None, description="最后登录 IP")
    reset_count: int = Field(description="账号重置次数")
    created_at: datetime = Field(description="注册时间")


class AdminUserListResponse(OrmModel):
    """GET /api/admin/users 的返回。"""

    users: List[AdminUserOut] = Field(default_factory=list, description="用户列表")
    total: int = Field(description="符合条件的记录总数")
    limit: int = Field(description="本次返回的最大条数")
    offset: int = Field(description="本次跳过的条数")
    has_more: bool = Field(description="是否还有下一页")


class AdminUserActionRequest(OrmModel):
    """POST /api/admin/users/{user_id}/freeze 请求体。

    用显式的 `frozen` 布尔而不是「每调一次翻转一次」：
    翻转语义在**重试**下会出错 —— 网络超时后前端重发一次，
    账号就被解封了，而调用方以为自己只是封了一次。
    """

    frozen: bool = Field(
        description="true 封禁该账号，false 解封（幂等：重复传同一个值结果相同）"
    )
    reason: Optional[str] = Field(
        default=None, max_length=512, description="操作理由（可选，写入审计日志）"
    )


class AdminFreezeResponse(OrmModel):
    """封禁 / 解封的返回体。"""

    user: AdminUserOut = Field(description="处理后的用户")
    message: str = Field(description="人类可读的结果说明")


# ===========================================================================
# 用户销毁与资金调整（P25）
# ===========================================================================
class AdminDeleteUserRequest(OrmModel):
    """DELETE /api/admin/users/{user_id} 的**请求体**。

    ★ 为什么 DELETE 还带 body：
      本操作不可逆（硬删，连带清掉他的持仓/订单/结算单）。
      路径里只有 id，很容易“手一抖点错行”；要求把**用户名**再敲一遍，
      能把「删错人」这件事从“完全可能”降到“得连续错两次”。
      部分代理/CDN 会丢弃 DELETE 的 body，但本项目前端直连自己的后端，
      且有测试钉住这个契约（docs/03 第三节）。

    ★ 为什么不是 confirm_password：
      密码只能证明“是本人”，不能证明“想清楚了删的是谁”。
      用户名要求**逐字一致**（含大小写），这是需求指定的二次确认形式。
    """

    confirm_username: str = Field(
        min_length=1,
        max_length=USERNAME_MAX_LENGTH,
        description="二次确认：逐字输入该用户的用户名（大小写敏感）",
    )

    @field_validator("confirm_username")
    @classmethod
    def _strip_confirm(cls, value: str) -> str:
        # 只去首尾空白：中间的空格与大小写都保留，因为要逐字比对。
        # 只空白时视为未填写（否则 `"   "` 会绕过 min_length=1）。
        stripped = value.strip()
        if not stripped:
            raise ValueError("请输入要删除的用户名以确认")
        return stripped


class AdminDeletedUserOut(OrmModel):
    """被删除用户的**快照**（删完之后再也查不到了，因此必须回给调用方）。"""

    id: int = Field(description="用户 ID")
    username: Optional[str] = Field(default=None, description="登录名；匿名玩家为 null")
    role: UserRole = Field(description="被删时的角色")
    balance: Money = Field(description="被删时的余额（快照）")


class AdminDeleteUserResponse(OrmModel):
    """DELETE /api/admin/users/{user_id} 的返回。"""

    ok: bool = Field(description="是否删除成功")
    deleted: AdminDeletedUserOut = Field(description="被删用户的快照")
    purged: Dict[str, int] = Field(
        default_factory=dict,
        description=(
            "逐表影响行数。key 带 `->NULL` 的是 **SET NULL** 的表（没有删行，只是把外键置空），"
            "例如 `channels(director_id->NULL): 1`。"
        ),
    )
    open_positions: int = Field(
        description="删除时的未平仓持仓数（>0 说明是带 force=true 强删的）"
    )
    orphaned_channels: int = Field(
        description="因这次删除而变成“无导演”的频道数（频道保留，director_id 置空）"
    )
    message: str = Field(description="人类可读的结果说明")


class AdminAdjustBalanceRequest(OrmModel):
    """POST /api/admin/users/{user_id}/balance 请求体。

    ★ `mode` 为什么不直接把导演那套 `amount 正负`搬过来：
      导演改资金用的是“正为加、负为减”的神式（services/director）。
      而超管这里是**三种模式语义必须分开**：
       `set`（设为）与 `add`（加）在审计与纠错时的含义完全不同 ——
       备份恢复时需要的是“设为 X”，而发奖励时需要的是“加 X”。
      把两者混在一个符号里，日后对账无法区分“他本想设为 10000，还是原本有 5000 加了 5000”。

    ★ `amount` 为什么统一要求 **≥ 0**（而不是允许负数）：
      若允许负数，`add(-100)` 与 `subtract(100)` 会产生两条记录不同、效果相同的审计，
      而导出流水时却只能看到不同文字。`subtract` 仍可使余额变负
      （扣得比余额多，钱包层刻意允许，那是“资不抵债”的合法状态）。
    """

    mode: BalanceAdjustMode = Field(description="set 设为 / add 加 / subtract 减")
    amount: Decimal = Field(
        ge=0,
        description="金额（非负）。`set` 允许 0（等于清零）；`add`/`subtract` 必须 > 0",
    )
    # 原因**必填**：改钱不留痕，事后只能看到余额变了却不知道为什么。
    # 与导演端改资金（reason 默认 director_adjust）刻意不同 —— 那里至少还有
    # 导演日志里“谁干的”，后台这里需要人自己写清楚。
    reason: str = Field(min_length=1, max_length=200, description="改动原因（必填，写入审计）")
    confirm_password: str = Field(
        min_length=1,
        max_length=128,
        description="二次验证：再输入一次超管自己的登录密码",
    )

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("改动原因不能为空")
        return stripped

    @field_validator("amount")
    @classmethod
    def _check_amount(cls, value: Decimal, info: Any) -> Decimal:
        """`add` / `subtract` 的金额必须 > 0（`set` 允许 0）。

        ★ 跨字段校验放这里（而不是在路由里）的原因：
          422 会带上字段定位，前端能把错误标在“金额”输入框上；
          写在路由里只能 400 + 一句笼统的话。
        """
        mode = (info.data or {}).get("mode")
        if mode in ("add", "subtract") and value == 0:
            raise ValueError(f"mode={mode} 时金额不能为 0（没有任何效果）")
        return value


class AdminAdjustBalanceResponse(OrmModel):
    """POST /api/admin/users/{user_id}/balance 的返回。

    ★ 同时回 `balance_before` / `balance_after`：
      只看 `after` 无法判断“到底动了多少钱”，
      而并发场景下（玩家自己同时在交易）事后也对不上 —— 这两个数字是审计的**现场快照**。
    """

    ok: bool = Field(description="是否调整成功")
    user: AdminUserOut = Field(description="调整后的用户（含最新余额）")
    mode: BalanceAdjustMode = Field(description="实际使用的模式")
    amount: Money = Field(description="本次传入的金额（非负）")
    balance_before: Money = Field(description="调整前的大厅余额")
    balance_after: Money = Field(description="调整后的大厅余额")
    channel_balances: Dict[str, float] = Field(
        default_factory=dict,
        description=(
            "该玩家在**各频道钱包**里的余额（本接口不改它们，但操作者需要知道它们存在）。"
            "key 是频道 ID 的字符串形式。空字典 = 他在任何频道里都没钱"
        ),
    )
    notified: bool = Field(
        description="是否给在线玩家推了 player_update（离线时为 false，属正常）"
    )
    message: str = Field(description="人类可读的结果说明")


class AdminBulkDeleteRequest(OrmModel):
    """POST /api/admin/users/bulk-delete 请求体（批量清理测试账号）。

    ★★ `confirm_password` 为什么是 **Optional**（与需求描述略有出入，如实说明）：
      · `preview=true` 是**只读**操作（只查个数与前 10 个名），不删任何东西；
        若它也强制密码，操作者每改一次前缀都要重输一次密码 ——
        这会直接导致他把密码留在输入框里不再清空（反而降低安全性）。
      · `preview=false`（真删）**缺失密码直接 400**。
      即：默认（preview 缺省为 false）的行为与需求一致，只有“预览”这一只读分支放宽。
    """

    username_prefix: str = Field(
        min_length=1,
        max_length=USERNAME_MAX_LENGTH,
        description=(
            "用户名前缀（大小写**不敏感**，与登录查重口径一致）。"
            "⚠️ 空串会匹配全体用户，所以服务端**二次**拒绝空前缀（不只依赖这里的 min_length）"
        ),
    )
    preview: bool = Field(
        default=False,
        description="true = 只回到个数与前 10 个名（不删）；false（默认）= 真删",
    )
    confirm_password: Optional[str] = Field(
        default=None,
        max_length=128,
        description="二次验证密码；`preview=false` 时**必填**（缺失返回 400）",
    )

    @field_validator("username_prefix")
    @classmethod
    def _strip_prefix(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("前缀不能为空（空前缀会匹配到全部用户）")
        return stripped


class AdminBulkDeleteResponse(OrmModel):
    """POST /api/admin/users/bulk-delete 的返回（预览与真删共用一个形状）。"""

    preview: bool = Field(description="本次是预览还是真删")
    username_prefix: str = Field(description="实际使用的前缀（已去首尾空白）")
    matched: int = Field(description="匹配到的用户数")
    usernames: List[str] = Field(
        default_factory=list,
        description="匹配到的用户名（**只列前 10 个**，避免响应体随规模膨胀）",
    )
    blocked: List[str] = Field(
        default_factory=list,
        description=(
            "匹配到的**受保护账号**（超级导演）。非空时："
            "预览会原样返回让你看，真删则**直接 403 拒绝整批**"
        ),
    )
    # ★ 上限相关信息（P25 补，settings.BULK_DELETE_MAX）
    #   为什么预览也要回：这样界面可以在用户按下删除**之前**就提示
    #   “命中 N 个，超过单次上限 200，请缩小前缀范围”，而不是让他填完密码再吃一个 400。
    limit: int = Field(description="单次批量删除的**上限**（来自服务端配置，不是写死值）")
    exceeds_limit: bool = Field(
        description="匹配数是否超过上限。⚠️ 预览为 true 时**仍然只是预览**（不会删）"
    )
    deleted: int = Field(description="实际删除数（预览时恒为 0）")
    purged: Dict[str, int] = Field(
        default_factory=dict, description="逐表影响行数（真删时才有；预览为空）"
    )
    orphaned_channels: int = Field(description="因本次删除而变成“无导演”的频道数")
    message: str = Field(description="人类可读的结果说明")


# ===========================================================================
# 审计日志
# ===========================================================================
class AuditLogOut(OrmModel):
    """一条审计日志。"""

    id: int = Field(description="日志 ID")
    user_id: Optional[int] = Field(default=None, description="操作用户 ID；系统动作为 null")
    action: Optional[str] = Field(default=None, description="动作标识，如 login / admin_freeze")
    detail: Optional[Dict[str, Any]] = Field(default=None, description="动作上下文")
    ip: Optional[str] = Field(default=None, description="来源 IP")
    created_at: datetime = Field(description="记录时间")


class AuditLogListResponse(OrmModel):
    """GET /api/admin/logs 的返回。"""

    logs: List[AuditLogOut] = Field(default_factory=list, description="日志列表（按时间倒序）")
    total: int = Field(description="符合条件的记录总数")
    limit: int = Field(description="本次返回的最大条数")
    offset: int = Field(description="本次跳过的条数")
    has_more: bool = Field(description="是否还有下一页")


# ===========================================================================
# 频道总览
# ===========================================================================
class AdminChannelOut(OrmModel):
    """超级导演视角的一个频道（含邀请码与导演名）。"""

    id: int = Field(description="频道 ID")
    name: str = Field(description="频道名称")
    # 用枚举类型而不是 str：pydantic 会序列化为其 value（"A" / "running"）。
    # 若声明为 str，枚举实例走 str 分支可能在 JSON 里变成 "ChannelMode.A"。
    # （与 schemas/channel.py 的 ChannelOut 保持一致的做法）
    mode: ChannelMode = Field(description="模式：A 随机 / B 半自动 / C 全手动")
    status: ChannelStatus = Field(description="状态：waiting / running / paused / ended")
    invite_code: str = Field(description="邀请码")
    director_id: Optional[int] = Field(default=None, description="导演用户 ID")
    director_username: Optional[str] = Field(default=None, description="导演登录名")
    initial_fund: Money = Field(description="频道初始资金")
    player_count: int = Field(description="已加入的玩家数")
    online_count: int = Field(description="当前在线玩家数（WS 连接数）")
    created_at: datetime = Field(description="创建时间")
    ended_at: Optional[datetime] = Field(default=None, description="结束时间")


class AdminChannelListResponse(OrmModel):
    """GET /api/admin/channels 的返回。"""

    channels: List[AdminChannelOut] = Field(default_factory=list, description="全部频道")
    total: int = Field(description="频道总数")
    running_count: int = Field(description="进行中的频道数")
    online_count: int = Field(description="全站在线用户数")


# ===========================================================================
# 手动触发考试事件（Mode A 全局）
# ===========================================================================
class AdminEventTriggerRequest(OrmModel):
    """POST /api/admin/events/trigger 请求体（**只给超级导演**）。

    ★ 为什么必须有这个接口，而不能只给一个命令行脚本：
      WebSocket 连接注册表（`ws/manager`）与 Mode A 价格引擎都是**进程内存**。
      在 Railway Shell 里跑脚本 = 新起一个进程，它自己的 `manager` 里
      **一条连接都没有** → 广播实际发给了 0 个客户端 → 前端永远不弹窗。
      做成运行中 web 进程里的一个接口，广播才能真正到达浏览器。
      （完整说明见 `scripts/trigger_exam.py` 文件头与 `docs/08` A128。）
    """

    event_type: str = Field(
        default="final",
        max_length=32,
        description="事件类型：quiz 小测 / monthly 月考 / final 期末 / adaptive 适应性 / black_swan 黑天鹅",
    )
    symbols: Optional[List[str]] = Field(
        default=None,
        max_length=32,
        description=(
            "候选品种池（不传 = 全部 11 个）。⚠️ 它**不是最终名单**："
            "小测从中抽 1~2 个、月考 2~4 个、期末/适应性取全部、黑天鹅 1~全部（设计文档 7.6）"
        ),
    )
    magnitude: Optional[float] = Field(
        default=None,
        gt=-1.001,
        lt=1.001,
        description=(
            "事件幅度（0.03 = 3%）；不传则按概率分布随机。"
            "⚠️ **符号会被忽略** —— 方向在引擎里是每个品种独立随机取正负（设计文档 7.3），"
            "实际方向请看响应里的 directions"
        ),
    )


class AdminEventPersistResult(OrmModel):
    """落库结果的**回读校验**（不是“我提交了”，而是“我真的读到了”）。"""

    channel_events: int = Field(description="channel_events 表里本次事件的行数（实际 SELECT 得到）")
    news: int = Field(description="news 表里本次新闻的行数（实际 SELECT 得到）")
    ok: bool = Field(description="两张表是否都写入成功（channel_events ≥ 1 且 news == 新闻数）")
    reason: Optional[str] = Field(
        default=None,
        description=(
            "失败原因；成功时为 null。"
            "例如「数据库不可用（DB 任务已被熔断跳过）」/「news 少写了 N 行」"
        ),
    )


class AdminEventBroadcastResult(OrmModel):
    """广播结果（真正入队的连接数）。"""

    connections_before: int = Field(
        description="广播前已注册的连接总数（0 = 没人在线，前端不可能弹窗）"
    )
    online_users: int = Field(description="广播前在线真实用户数（不含游客）")
    event_delivered: int = Field(description="event 消息入队成功的连接数")
    news_delivered: int = Field(
        description="news 消息入队成功次数（逐条推送，故可能大于连接数）"
    )


class AdminEventTriggerResponse(OrmModel):
    """POST /api/admin/events/trigger 的返回（可直接当作拍摄现场的施工单）。"""

    ok: bool = Field(description="是否触发成功（参数与链路都没出错）")
    event_type: str = Field(description="实际触发的事件类型")
    label: str = Field(description="事件中文名（小测/月考/期末/适应性考试/黑天鹅）")
    symbols: List[str] = Field(description="实际受影响品种（已按事件规则抽样，不是候选池）")
    symbol_names: List[str] = Field(description="受影响品种的中文名（与 symbols 一一对应）")
    magnitude: float = Field(description="实际施加的幅度（小数；0.03 = 3%）")
    magnitude_applied: str = Field(description="幅度的人读文案，如「3.00%（方向随机）」")
    directions: Dict[str, int] = Field(
        default_factory=dict,
        description="逐品种方向：+1 涨 / -1 跌（引擎随机决定，不可指定）",
    )
    news_count: int = Field(description="生成的新闻条数")
    news: List[Dict[str, Any]] = Field(
        default_factory=list, description="新闻明细（content/symbol/source/kind）"
    )
    ts: int = Field(description="本次事件的时间戳（epoch 毫秒）")
    persisted: AdminEventPersistResult = Field(description="落库结果（回读校验）")
    broadcast: AdminEventBroadcastResult = Field(description="广播结果")
    note: Optional[str] = Field(
        default=None, description="给操作者的提醒（如「当前无连接，前端不会弹窗」）"
    )


# ===========================================================================
# 请求 / 响应：行情熔断解锁（2026-10-13）
# ===========================================================================
class AdminUnlockRequest(OrmModel):
    """POST /api/admin/unlock/{symbol} 的**请求体**。

    ★ 为什么这里**不需要**二次确认密码：
      与删用户 / 改余额不同，解锁是**可逆且无损失**的操作 ——
      最坏的后果只是“多交易了 5 分钟”。要求密码只会让真出事时
      超管手忙脚乱地去找密码（而那一刻最需要的是快）。
      ⚠️ 但它仍然**会被审计**（audit_logs，action='admin_unlock_symbol'），
        事后可查是谁解的、解的哪个品种、解了多少个。
    """

    scope: Optional[str] = Field(
        default=None,
        description=(
            "只解除指定作用域：'global'（Mode A）或 'ch:{频道ID}'。"
            "不传 = 解除**全部**（Mode A + 所有频道）"
        ),
    )
    symbol: Optional[str] = Field(
        default=None,
        description="目标品种（路径参数已给则忽略此字段；两者都不给 = 该作用域下全部锁定品种）",
        max_length=16,
    )

    @field_validator("symbol")
    @classmethod
    def _upper(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        text = value.strip().upper()
        return text or None


class AdminUnlockResponse(OrmModel):
    """POST /api/admin/unlock/{symbol} 的返回。"""

    ok: bool = Field(description="是否处理成功（全都没锁时也是 true）")
    symbol: Optional[str] = Field(default=None, description="路径里指定的品种；未指定为 null")
    released: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="{作用域: [被解除的品种]}，例如 {\"global\": [\"MAT\"], \"ch:3\": [\"MAT\"]}",
    )
    released_count: int = Field(description="被解除的 (作用域, 品种) 总数")
    #: 解除后**仍然锁着**的品种（按作用域）。
    #: ★ 为什么必须回给调用方：解除是“尽力而为”的（可能只指定了某个作用域），
    #:   不给残留信息的话，超管会以为“我全解了”而实际上还有活着的锁。
    still_locked: Dict[str, int] = Field(
        default_factory=dict,
        description="解除后仍处于锁定状态的项 → 剩余秒数（键为 '作用域:品种'）",
    )
