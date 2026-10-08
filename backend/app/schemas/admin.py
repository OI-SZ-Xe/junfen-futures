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
from typing import Any, Dict, List, Optional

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
]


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
