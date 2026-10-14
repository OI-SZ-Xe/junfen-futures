# 文件路径: backend/app/api/admin.py
# 用途: 超级导演后台路由 —— 导演申请审批 / 用户管理（封禁）/ 审计日志 / 频道总览。
#
# 设计说明（P24：导演注册与审批）
# ------------------------------------------------------------------
# 【本模块的设计目标：把「谁有权限当导演」这件事变成可审计的流程】
#   在此之前，导演账号只能直接写库创建（tests/ 里就是这么干的），
#   也就是说系统里没有任何一条正规路径能产生导演 —— 这是 P24 点名的硬缺口。
#   本模块补上三段：申请（公开） → 审批（超级导演） → 留痕（audit_logs）。
#
# 【权限：只有一个 require_super_director】
#   除「申请」外，本模块**所有**接口都必须是超级导演。
#   注意不是 require_director —— 导演之间是互相隔离的租户（见 api/director.py），
#   若让普通导演能批准导演，就等于让任意玩家找任一导演互批，权限体系立刻失效。
#   require_super_director 已在 api/deps.py 中实现（本模块只引用，不重复实现）。
#
# 【「申请」为什么是公开接口】
#   P24 规则：任何人可申请。申请人此刻**还没有账号**（账号要等审批通过才创建），
#   因此无法携带令牌，必然是一个匿名可访问的接口。
#   代价：可被批量刷库。已按「同一用户名只允许一条待审批申请」做了约束，
#   并把来源 IP 记进申请记录，便于事后追责。若线上真被刷，再加验证码/限流。
#
# 【审批为什么必须校验「还是 pending」】
#   批准动作会**真正建一个 director 账号**（权限极高：能改所有频道的价格与玩家资产）。
#   若允许对同一条申请反复批准，轻则重复建号（撞用户名唯一约束报 500），
#   重则留下状态错乱的记录。因此所有审批路径的第一步都是「状态必须是 pending」，
#   否则 409 DIRECTOR_APPLICATION_NOT_PENDING。
#
# 【封禁为什么不能复用 users.frozen】
#   ws/manager.enforce_offline_policy 在巡检时会「认领」已冻结的账号
#   （置 frozen_by_us = True，以便玩家重连时解冻）。
#   若后台复用一个字段，被封禁的玩家**只要断线再重连，封禁就被静默解除**。
#   因此封禁写在独立的 users.banned 上（见 models/user.py 文件头说明）。
#
# 【事务边界（决策 T5）】
#   服务层只 flush、不 commit，因此本模块每个写接口都显式 await session.commit()。
#   读接口不 commit（会话关闭时自然回滚，无副作用）。

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.api.deps import ClientIp, DbSession, SuperDirectorUser
from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    BulkDeleteLimitExceededError,
    ConflictError,
    DirectorApplicationNotFoundError,
    DirectorApplicationNotPendingError,
    ErrorCode,
    InvalidPasswordError,
    ResourceNotFoundError,
    SelfOperationForbiddenError,
    SuperDirectorProtectedError,
    UserConfirmationMismatchError,
    UserHasActivePositionsError,
    UsernameAlreadyExistsError,
)
from app.core.security import hash_password, verify_password
from app.models.audit import AuditLog
from app.models.base import ChannelStatus, DirectorApplicationStatus, UserRole
from app.models.channel import Channel, ChannelAccount, ChannelMember
from app.models.director_application import DirectorApplication
from app.models.user import User
from app.schemas.ws import WS_CLOSE_FORBIDDEN
from app.schemas.admin import (
    AdminAdjustBalanceRequest,
    AdminAdjustBalanceResponse,
    AdminBulkDeleteRequest,
    AdminBulkDeleteResponse,
    AdminChannelListResponse,
    AdminChannelOut,
    AdminDeleteUserRequest,
    AdminDeleteUserResponse,
    AdminDeletedUserOut,
    AdminEventBroadcastResult,
    AdminEventPersistResult,
    AdminEventTriggerRequest,
    AdminEventTriggerResponse,
    AdminFreezeResponse,
    AdminUnlockRequest,
    AdminUnlockResponse,
    AdminUserActionRequest,
    AdminUserListResponse,
    AdminUserOut,
    AuditLogListResponse,
    AuditLogOut,
    DirectorApplicationListResponse,
    DirectorApplicationOut,
    DirectorApplyRequest,
    DirectorApproveRequest,
    DirectorRejectRequest,
    DirectorReviewResponse,
)
from app.services import circuit_notify, market_circuit
from app.services.auth import get_user_by_username, normalize_username
from app.services.broadcast import notify_player_update
from app.services.engine import EVENT_LABELS
# get_name 只从子模块导入（包出口 __all__ 里没有它，不动那个出口以免影响既有导出契约）
from app.services.engine.symbols import SYMBOLS, get_name
from app.services.position import money, now_utc
from app.services.user_admin import (
    adjust_global_balance,
    count_directed_channels,
    count_open_positions,
    normalize_prefix,
    purge_user,
)
from app.tasks.event_task import trigger_event_now, verify_event_persisted
from app.ws.manager import manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["超级导演后台"])

settings = get_settings()


# ===========================================================================
# 分页参数
# ===========================================================================
DEFAULT_PAGE_LIMIT: int = 50
#: 上限 200 —— 与 api/trade.py / api/position.py 的分页上限保持一致（P15）。
#: 前端应做「加载更多」而不是一次拉全量。
MAX_PAGE_LIMIT: int = 200

LimitQuery = Annotated[
    int,
    Query(ge=1, le=MAX_PAGE_LIMIT, description=f"每页条数，1~{MAX_PAGE_LIMIT}"),
]
OffsetQuery = Annotated[int, Query(ge=0, description="跳过的条数（用于翻页）")]


# ===========================================================================
# 通用工具
# ===========================================================================
def _to_naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    """把查询参数里的时间统一成「naive UTC」，与库里的 DATETIME 列对齐。

    为什么必须转换：
      · users 等表的时间列是 TIMESTAMP WITHOUT TIME ZONE（设计文档 DDL），
        PostgreSQL 不存时区；
      · 若前端传 `2026-10-07T12:00:00+08:00`（带时区），
        直接拿去比较会得到 8 小时的偏差，而且 SQLite 上行为还不一致。
    因此：带时区的先转 UTC 再去掉 tzinfo；不带时区的按开发者本意原样保留
    （全系统口径就是 naive UTC，见 services/position.now_utc）。
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


async def _write_audit(
    session: DbSession,
    *,
    user_id: Optional[int],
    action: str,
    detail: Optional[Dict[str, Any]] = None,
    ip: Optional[str] = None,
) -> None:
    """写一条审计日志（设计文档 15.2）。

    ⚠️ 必须显式 flush：本项目会话配置是 autoflush=False，
       SELECT 不会自动把待写对象刷进事务。不 flush 的话，
       同一个会话里紧接着查询 audit_logs 会看不到刚写的记录
       （表现为「审计没写」，实际是没刷）。
    """
    session.add(
        AuditLog(
            user_id=user_id,
            action=action,
            detail=dict(detail) if detail else None,
            ip=ip,
        )
    )
    await session.flush()


def _to_application_out(application: DirectorApplication) -> DirectorApplicationOut:
    """ORM → 响应模型。

    ★ 显式构造而不是 model_validate：这样每加一个字段都必须在此处
      主动决定是否外发，**password_hash 永远不会被顺手带出去**。
    """
    return DirectorApplicationOut(
        id=application.id,
        username=application.username,
        reason=application.reason,
        status=application.status,
        reviewed_by=application.reviewed_by,
        reviewed_at=application.reviewed_at,
        reject_reason=application.reject_reason,
        created_user_id=application.created_user_id,
        applied_ip=application.applied_ip,
        created_at=application.created_at,
    )


def _to_admin_user_out(user: User) -> AdminUserOut:
    """ORM → 后台用户视图（含 frozen 与 banned 两个独立的冻结位）。"""
    return AdminUserOut(
        id=user.id,
        username=user.username,
        role=user.role,
        email=user.email,
        balance=money(user.balance),
        frozen=bool(user.frozen),
        banned=bool(user.banned),
        last_login=user.last_login,
        last_ip=user.last_ip,
        reset_count=user.reset_count,
        created_at=user.created_at,
    )


# ===========================================================================
async def _verify_admin_password(admin: User, password: str, *, action: str) -> None:
    """超管敏感操作的**二次密码验证**（P25）。

    :raises InvalidPasswordError: 密码错误（**403**，不是 401）

    ★ 为什么与 api/director.py 的 `_verify_sensitive_password` 长得像却**不复用**：
      那是 director 模块的下划线私有函数（跨模块导入私有名会形成隐式耦合，
      本项目明确避免这么做，见 schemas/admin.py 文件头同一条理由）。
      两边行为必须一致（都是 403），因此这里用**同一个** InvalidPasswordError。

    ★ 为什么错误码用 INVALID_PASSWORD 而不是 FORBIDDEN：
      前端需要区分「密码打错了」（聚焦密码框、保留输入、不要刷新列表）
      与「你没有权限」（另一种处置）。与项目的既有约定一致：
      docs/03 第三节写明「改密码的旧密码错误也是 403 + INVALID_PASSWORD」。
    """
    if not verify_password(password, admin.password_hash or ""):
        logger.warning("超管二次验证失败：admin=%s action=%s", admin.id, action)
        raise InvalidPasswordError(
            "密码验证失败，操作已取消",
            detail={"action": action},
        )


def _escape_like_prefix(prefix: str) -> str:
    """把前缀转成 **LIKE 安全**的模式串（前缀里每个元字符都要转义）。

    ★★ 这一步不能省（很容易被当成多余的保险）：
      SQL 的 LIKE 里有两个元字符：`%`（任意多个字符）与 `_`（恰好一个字符）。
      而本功能的主力前缀恰恰是 `e2e_` —— **末尾就是一个下划线**！

      不转义时 `LIKE 'e2e_%'` 会匹配到 `e2e1foo`、`e2eXbar`（任何 `e2e` + 1 个字符），
      也就是“清测试账号”会顺手删掉一批**不在预期内**的账号。
      而 `%` 更糟：前缀写成 `%` 时就等于“删全库非超管用户”。

      转义后由 SQL 的 `ESCAPE '\\'` 声明转义符（两份方言都支持）。
    """
    safe = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{safe}%"


async def _match_users_by_prefix(
    session: DbSession, prefix: str
) -> List[User]:
    """按用户名前缀查用户（**大小写不敏感**，与登录查重同一口径）。

    ★ 为什么用 `func.lower(username) LIKE lower(prefix)%` 而不是 ILIKE：
      ILIKE 是 PostgreSQL 专属；本项目开发/测试跑 SQLite（只认 LIKE）。
      小写化两边都能跑，且与 services/auth.get_user_by_username 的口径一致
      （那里也是 `func.lower(...) ==`），不会出现“登录时认为同名、清理时又漏掉”的分歧。

    ★ 无名（匿名玩家 username 为 NULL）永远不会被匹配：
      NULL LIKE ... 结果为 NULL（不是 True），天然排除 —— 正是我们想要的：
      批量清理只能作用于**有名字的**账号，不可能误删匿名存档。
    """
    stmt = (
        select(User)
        .where(func.lower(User.username).like(_escape_like_prefix(prefix.lower()), escape="\\"))
        .order_by(User.id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def _channel_balances_of(session: DbSession, user_id: int) -> Dict[str, float]:
    """该用户在**各频道钱包**里的余额（不修改，仅供操作者知情）。

    ★ 为什么响应里要给这个（而不是乾脆不给）：
      本接口只改大厅余额（`users.balance`）。若该玩家在频道里还有钱，
      操作者会看到“我明明把他改成 0 了，他在频道里还有 5 万”——
      数字都对，但看上去像 bug。提前告知可以避免这种误判。
    """
    stmt = select(ChannelAccount).where(ChannelAccount.user_id == int(user_id))
    rows = list((await session.execute(stmt)).scalars().all())
    return {str(row.channel_id): float(money(row.balance)) for row in rows}


async def _get_application_or_404(session: DbSession, application_id: int) -> DirectorApplication:
    """按 ID 取申请，不存在则 404。"""
    application = await session.get(DirectorApplication, application_id)
    if application is None:
        raise DirectorApplicationNotFoundError(f"导演申请 {application_id} 不存在")
    return application


async def _find_active_application(
    session: DbSession, username: str
) -> Optional[DirectorApplication]:
    """找出该用户名「仍然有效」的申请（pending 或 approved）。

    为什么用户名比较要 lower()：
      users.username 的查重是大小写不敏感的（services/auth.get_user_by_username），
      若申请侧按大小写敏感比较，玩家用 "Alice" 申请被拒后再用 "alice" 申请，
      就会出现两条记录，审批时才发现用户名已被占用 —— 体验与安全都不好。

    为什么忽略 rejected：
      规则明确允许「被拒后重新申请」，因此 rejected 记录不构成阻塞。
    """
    stmt = (
        select(DirectorApplication)
        .where(func.lower(DirectorApplication.username) == username.lower())
        .where(
            DirectorApplication.status.in_(
                [DirectorApplicationStatus.PENDING, DirectorApplicationStatus.APPROVED]
            )
        )
        .order_by(DirectorApplication.id.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


# ===========================================================================
# 1) 申请成为导演（公开接口）
# ===========================================================================
@router.post(
    "/director/apply",
    response_model=DirectorApplicationOut,
    status_code=status.HTTP_201_CREATED,
    summary="申请成为导演",
    description=(
        "**公开接口**：任何人可申请，无需登录。"
        "提交后进入 pending 状态，等待超级导演审批。"
        "审批通过时系统才会真正创建该导演账号（用户名与密码即为本次提交的值）。"
    ),
)
async def apply_director(
    payload: DirectorApplyRequest,
    session: DbSession,
    ip: ClientIp,
) -> DirectorApplicationOut:
    """提交导演申请（P24）。

    :raises UsernameAlreadyExistsError: 该用户名已被注册用户占用
    :raises ConflictError:             该用户名已有待审批 / 已通过的申请
    """
    clean = normalize_username(payload.username)

    # ---- 1. 用户名是否已被注册用户占用 ----
    # 审批通过时会创建 users 行，因此这里必须先拦：否则玩家申请时用户名空闲、
    # 等超级导演批准时才发现被占用，审批人就只能拒绝一条本可通过的申请。
    existing_user = await get_user_by_username(session, clean)
    if existing_user is not None:
        raise UsernameAlreadyExistsError(f"用户名 {clean!r} 已被占用")

    # ---- 2. 是否已有生效中的申请 ----
    # 与步骤 1 用同一个比较口径（大小写不敏感），避免 "Alice"/"alice" 绕过。
    active = await _find_active_application(session, clean)
    if active is not None:
        if active.status == DirectorApplicationStatus.PENDING:
            raise ConflictError("该用户名已有待审批的导演申请，请耐心等待")
        raise ConflictError("该用户名已通过导演审核，无需重复申请")

    # ---- 3. 落库（密码在此处哈希，库里不存明文）----
    application = DirectorApplication(
        username=clean,
        password_hash=hash_password(payload.password),
        reason=payload.reason,
        status=DirectorApplicationStatus.PENDING,
        applied_ip=ip,
    )
    session.add(application)
    await session.flush()  # 让 application.id / created_at 立即可读

    # ---- 4. 审计留痕 ----
    # user_id 为 None：申请人此刻还不是注册用户，没有可关联的 ID。
    await _write_audit(
        session,
        user_id=None,
        action="director_apply",
        detail={"application_id": application.id, "username": clean},
        ip=ip,
    )

    await session.commit()

    logger.info("收到导演申请: id=%s username=%s ip=%s", application.id, clean, ip)
    return _to_application_out(application)


# ===========================================================================
# 2) 查看导演申请列表（超级导演）
# ===========================================================================
@router.get(
    "/director/applications",
    response_model=DirectorApplicationListResponse,
    summary="导演申请列表",
    description="超级导演查看全部导演申请，可按状态筛选（pending / approved / rejected）。",
)
async def list_director_applications(
    _admin: SuperDirectorUser,
    session: DbSession,
    application_status: Annotated[
        Optional[DirectorApplicationStatus],
        Query(alias="status", description="按状态筛选；不传则返回全部"),
    ] = None,
    limit: LimitQuery = DEFAULT_PAGE_LIMIT,
    offset: OffsetQuery = 0,
) -> DirectorApplicationListResponse:
    """申请列表（按申请时间倒序）。

    参数名为什么是 application_status 而不是 status：
      本函数签名里已经有一个 SQLAlchemy 的 `status` 模块（from fastapi import status），
      同名会把模块遮蔽掉，导致 status.HTTP_* 常量在函数体里不可用。
      因此内部变量改名，对外的查询参数仍用 `status`（Query(alias="status")）。
    """
    conditions = []
    if application_status is not None:
        conditions.append(DirectorApplication.status == application_status)

    total = int(
        (
            await session.execute(
                select(func.count()).select_from(DirectorApplication).where(*conditions)
            )
        ).scalar_one()
    )

    stmt = (
        select(DirectorApplication)
        .where(*conditions)
        # 时间可能相同（同一秒内多条），再按 id 兜底排序，保证分页稳定不重不漏
        .order_by(DirectorApplication.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows: List[DirectorApplication] = list((await session.execute(stmt)).scalars().all())

    return DirectorApplicationListResponse(
        applications=[_to_application_out(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )


# ===========================================================================
# 3) 批准申请（超级导演）
# ===========================================================================
@router.post(
    "/director/approve",
    response_model=DirectorReviewResponse,
    summary="批准导演申请",
    description="超级导演批准申请，并把申请里提交的用户名 / 密码建成一个 director 账号。",
)
async def approve_director_application(
    payload: DirectorApproveRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> DirectorReviewResponse:
    """批准导演申请（P24）。

    :raises DirectorApplicationNotFoundError: 申请不存在
    :raises DirectorApplicationNotPendingError: 该申请已被审批过
    :raises UsernameAlreadyExistsError: 批准时用户名已被他人抢注
    """
    application = await _get_application_or_404(session, payload.application_id)

    # ---- 1. 状态必须仍是 pending ----
    if not application.is_pending:
        raise DirectorApplicationNotPendingError(
            f"申请 {application.id} 当前状态为 {application.status.value}，无法再次审批"
        )

    # ---- 2. 再查一次用户名 ----
    # 从申请到审批之间可能隔了很久，用户名可能已被别人注册
    # （申请校验只能保证「提交时」空闲）。这里不查就会撞唯一约束 → 500。
    existing_user = await get_user_by_username(session, application.username)
    if existing_user is not None:
        raise UsernameAlreadyExistsError(
            f"用户名 {application.username!r} 已被占用，请拒绝该申请并让玩家换个名字重新申请"
        )

    # ---- 3. 创建导演账号 ----
    # 直接复用申请里已哈希的密码，**不需要也不应该**让申请人再输一次明文。
    # 角色为 director（不是 super_director）：超级导演全系统唯一，不由申请产生。
    director = User(
        username=application.username,
        password_hash=application.password_hash,
        role=UserRole.DIRECTOR,
        # balance 用模型默认值（INITIAL_BALANCE = 100000）
    )
    session.add(director)
    await session.flush()  # 取 director.id

    # ---- 4. 回填审批结果 ----
    application.status = DirectorApplicationStatus.APPROVED
    application.reviewed_by = admin.id
    application.reviewed_at = now_utc()
    application.created_user_id = director.id
    # 拒绝理由保持 NULL：这条是通过的，留空才不会与 reject_reason 语义打架
    application.reject_reason = None

    # ---- 5. 审计留痕 ----
    # 这里写两条：一条记「申请被批准」，一条记「创建了一个高权限账号」。
    # 拆开写是因为排查时两种问法都要能查到：
    #   「这条申请后来怎么了」 / 「这个导演账号是谁造的」。
    await _write_audit(
        session,
        user_id=admin.id,
        action="director_approve",
        detail={
            "application_id": application.id,
            "applicant_username": application.username,
            "created_user_id": director.id,
        },
        ip=ip,
    )
    await _write_audit(
        session,
        user_id=director.id,
        action="director_account_created",
        detail={"application_id": application.id, "approved_by": admin.id},
        ip=ip,
    )

    await session.commit()

    logger.info(
        "导演申请已批准: application=%s 新导演 id=%s username=%s 审批人=%s",
        application.id,
        director.id,
        director.username,
        admin.id,
    )
    return DirectorReviewResponse(
        application=_to_application_out(application),
        message=f"已批准，导演账号 {director.username!r} 创建成功",
        created_user_id=director.id,
    )


# ===========================================================================
# 4) 拒绝申请（超级导演）
# ===========================================================================
@router.post(
    "/director/reject",
    response_model=DirectorReviewResponse,
    summary="拒绝导演申请",
    description="超级导演拒绝申请，必须填写拒绝理由（写入审计留痕）。",
)
async def reject_director_application(
    payload: DirectorRejectRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> DirectorReviewResponse:
    """拒绝导演申请（P24）。

    :raises DirectorApplicationNotFoundError: 申请不存在
    :raises DirectorApplicationNotPendingError: 该申请已被审批过
    """
    application = await _get_application_or_404(session, payload.application_id)

    # 与批准同理：只有 pending 的申请才允许被拒绝
    if not application.is_pending:
        raise DirectorApplicationNotPendingError(
            f"申请 {application.id} 当前状态为 {application.status.value}，无法再次审批"
        )

    application.status = DirectorApplicationStatus.REJECTED
    application.reviewed_by = admin.id
    application.reviewed_at = now_utc()
    application.reject_reason = payload.reason
    # created_user_id 保持 NULL：没建账号，这个字段必须指向空的真相

    await _write_audit(
        session,
        user_id=admin.id,
        action="director_reject",
        detail={
            "application_id": application.id,
            "applicant_username": application.username,
            "reason": payload.reason,
        },
        ip=ip,
    )

    await session.commit()

    logger.info(
        "导演申请已拒绝: application=%s username=%s 审批人=%s",
        application.id,
        application.username,
        admin.id,
    )
    return DirectorReviewResponse(
        application=_to_application_out(application),
        message=f"已拒绝 {application.username!r} 的导演申请",
        created_user_id=None,
    )


# ===========================================================================
# 5) 用户列表（超级导演）
# ===========================================================================
@router.get(
    "/users",
    response_model=AdminUserListResponse,
    summary="用户列表",
    description="超级导演查看全部用户，支持分页与角色筛选。",
)
async def list_users(
    _admin: SuperDirectorUser,
    session: DbSession,
    role: Annotated[Optional[UserRole], Query(description="按角色筛选；不传则返回全部")] = None,
    limit: LimitQuery = DEFAULT_PAGE_LIMIT,
    offset: OffsetQuery = 0,
) -> AdminUserListResponse:
    """用户列表（按注册时间倒序）。"""
    conditions = []
    if role is not None:
        conditions.append(User.role == role)

    total = int(
        (
            await session.execute(select(func.count()).select_from(User).where(*conditions))
        ).scalar_one()
    )

    stmt = (
        select(User)
        .where(*conditions)
        # 同一秒注册的用户很多（种子脚本批量造号），必须按 id 兜底排序，
        # 否则分页会出现「某些行重复出现、某些行永远看不到」。
        .order_by(User.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows: List[User] = list((await session.execute(stmt)).scalars().all())

    return AdminUserListResponse(
        users=[_to_admin_user_out(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )


# ===========================================================================
# 6) 封禁 / 解封用户（超级导演）
# ===========================================================================
@router.post(
    "/users/{user_id}/freeze",
    response_model=AdminFreezeResponse,
    summary="封禁 / 解封用户",
    description=(
        "超级导演封禁或解封某个账号。"
        "封禁写入 users.banned（与断线自动冻结 users.frozen **互不干扰**）。"
        "请求体里的 frozen=true 封禁、false 解封（幂等）。"
    ),
)
async def freeze_user(
    user_id: int,
    payload: AdminUserActionRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> AdminFreezeResponse:
    """封禁 / 解封用户。

    :raises ResourceNotFoundError:        用户不存在
    :raises SelfOperationForbiddenError:  试图封禁自己
    """
    target = await session.get(User, user_id)
    if target is None:
        raise ResourceNotFoundError(f"用户 {user_id} 不存在")

    # ---- 禁止封禁自己 ----
    # 超级导演全系统唯一。封了自己就再没人能解封（后台管理永久锁死，只能改库）。
    if target.id == admin.id:
        raise SelfOperationForbiddenError("不能封禁自己的账号")

    # ---- 幂等写入 ----
    # 用请求体里的布尔值而不是「翻转」：见 schemas/admin.py 的说明，
    # 翻转语义在超时重试下会静默把「封禁」变成「解封」。
    changed = bool(target.banned) != bool(payload.frozen)
    target.banned = bool(payload.frozen)

    await _write_audit(
        session,
        user_id=target.id,
        action="admin_unfreeze" if not payload.frozen else "admin_freeze",
        detail={
            "operator_id": admin.id,
            "operator_username": admin.username,
            "target_username": target.username,
            "changed": changed,
            "reason": payload.reason,
        },
        ip=ip,
    )

    await session.commit()

    logger.info(
        "用户封禁状态变更: target=%s username=%s banned=%s 操作人=%s",
        target.id,
        target.username,
        target.banned,
        admin.id,
    )
    return AdminFreezeResponse(
        user=_to_admin_user_out(target),
        message=("已封禁 " if payload.frozen else "已解封 ") + f"{target.username or target.id}",
    )


# ===========================================================================
# 6b) 删除用户（超级导演）—— P25
# ===========================================================================
async def _purge_and_audit(
    session: DbSession,
    target: User,
    *,
    admin: User,
    ip: Optional[str],
    via: str,
    reason: Optional[str] = None,
) -> Dict[str, int]:
    """删一个用户 + 写审计，返回逐表影响行数。

    ★★ 为什么审计与删除必须在**同一个事务**（本函数不 commit，由调用方提交）：
      若先删后写审计、且审计写失败，就留下「删了但不知道谁删的」——
      而硬删是不可逆的，没有审计就等于永久失去追溯线索。

    ★ 审计的 `user_id` 指向**被删的人**（与 admin_freeze 一致）：
      这样“查某人的历史”时能看到“他最后被删了”，而不是去查操作人的日志大海捞针。
      ⚠️ audit_logs **刻意没有外键**（models/audit.py 文件头），
         因此这条记录**不会被级联删掉** —— 审计链在用户消失后仍然完整。
      操作人身份放在 detail 里（operator_id / operator_username）。
    """
    snapshot = {
        "target_id": target.id,
        "target_username": target.username,
        "target_role": getattr(target.role, "value", str(target.role)),
        "target_balance": float(money(target.balance)),
        "via": via,
        "operator_id": admin.id,
        "operator_username": admin.username,
    }
    if reason:
        snapshot["reason"] = reason

    affected = await purge_user(session, target.id)

    # ★ 审计写在删除**之后**：detail 里带上真实的逐表影响行数
    #   （拆除前的预估与真实值可能不一致，比如并发下又新开了一仓）。
    await _write_audit(
        session,
        user_id=int(target.id),
        action="admin_delete_user",
        detail={**snapshot, "purged": dict(affected)},
        ip=ip,
    )
    return affected


@router.delete(
    "/users/{user_id}",
    response_model=AdminDeleteUserResponse,
    summary="删除单个用户（硬删，需二次确认用户名）",
    description=(
        "**仅超管**。硬删（不是软删/标记）：用户行与他的持仓/订单/成交/结算单/贷款/频道钱包\n"
        "会被一起清掉；而**频道、导演日志、审批历史、审计日志会保留**\n"
        "（前者只把 `director_id` 置空，后三者是历史记录，刻意不级联）。\n\n"
        "保护：不能删自己 / 不能删其他超管 / 有未平仓持仓时需 `?force=true`。\n"
        "二次确认：请求体里 `confirm_username` 必须与实际用户名**逐字一致**。"
    ),
)
async def delete_user(
    user_id: int,
    payload: AdminDeleteUserRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
    force: Annotated[
        bool,
        Query(description="目标还有未平仓持仓时，必须显式传 true 才允许删除"),
    ] = False,
) -> AdminDeleteUserResponse:
    """删除用户（P25）。

    :raises ResourceNotFoundError:           用户不存在
    :raises SelfOperationForbiddenError:     试图删自己
    :raises SuperDirectorProtectedError:     目标是超级导演
    :raises UserConfirmationMismatchError:   confirm_username 不匹配
    :raises UserHasActivePositionsError:     有持仓且未传 force=true（409）
    """
    target = await session.get(User, user_id)
    if target is None:
        raise ResourceNotFoundError(f"用户 {user_id} 不存在", detail={"user_id": user_id})

    # ---- 1. 保护：不能删自己 ----
    # 与封禁同理：超管全系统唯一，删了自己就再也没人能管理后台（只能改库）。
    if target.id == admin.id:
        raise SelfOperationForbiddenError(
            "不能删除自己的账号 —— 超级导演全系统唯一，删了将无法再管理后台"
        )

    # ---- 2. 保护：不能删其他超管 ----
    # 当前系统里超管唯一，所以走到这里意味着“数据里出现了第二个超管”
    # （手改库 / 未来的多超管）。那种情况下硬删是灾难性的，必须拦住。
    if target.role == UserRole.SUPER_DIRECTOR:
        raise SuperDirectorProtectedError(
            f"{target.username or target.id} 是超级导演，不可删除",
            detail={"user_id": target.id, "username": target.username},
        )

    # ---- 3. 二次确认：用户名逐字一致 ----
    # ⚠️ 比较用 `!=`（大小写敏感）：目标就是“让人看清楚自己删的是谁”。
    #    若做成不区分大小写，`E2E_1` 与 `e2e_1` 都能过，就失去防错意义了。
    if payload.confirm_username != (target.username or ""):
        raise UserConfirmationMismatchError(
            f"确认的用户名与目标不一致（目标是 {target.username!r}）",
            detail={
                "expected": target.username,
                "received": payload.confirm_username,
                "user_id": target.id,
            },
        )

    # ---- 4. 持仓预警（无 force 时 409）----
    open_positions = await count_open_positions(session, target.id)
    if open_positions > 0 and not force:
        raise UserHasActivePositionsError(
            f"{target.username or target.id} 还有 {open_positions} 个未平仓持仓",
            detail={
                "user_id": target.id,
                "username": target.username,
                "open_positions": open_positions,
                "force_required": True,
                "hint": "确实要连持仓一起删，请带上 ?force=true 重试",
            },
        )

    # ---- 5. 删除之前先把“快照”留下来（删完就查不到了）----
    snapshot = AdminDeletedUserOut(
        id=target.id,
        username=target.username,
        role=target.role,
        balance=money(target.balance),
    )
    orphaned_channels = await count_directed_channels(session, target.id)

    affected = await _purge_and_audit(
        session, target, admin=admin, ip=ip, via="single"
    )
    await session.commit()

    # ---- 6. 踢掉他的 WebSocket 连接（提交后做，失败不影响已完成的删除）----
    # ★ 为什么必须做：硬删之后他的 JWT 仍然签名有效（无状态令牌），
    #   若不断开，他的浏览器会继续收到行情推送、界面看起来一切正常，
    #   直到下一次请求报 401（那时他会以为是网络问题）。
    #   用 FORBIDDEN(4003) 而不是 KICKED(4005)：后者语义是「被踢出频道」，
    #   而这里是“账号已不存在”，前端应提示重新登录。
    kicked = 0
    try:
        kicked = await manager.kick_user_everywhere(
            target.id, code=WS_CLOSE_FORBIDDEN, reason="账号已被删除"
        )
    except Exception as exc:  # noqa: BLE001 - 踢线失败不能影响已完成的删除
        logger.warning("删除用户后踢线失败（忽略）：user=%s err=%s", target.id, exc)

    logger.warning(
        "用户已删除: target=%s username=%s 操作人=%s 持仓=%s 影响表=%s 踢线=%s",
        target.id,
        target.username,
        admin.id,
        open_positions,
        affected,
        kicked,
    )

    notes: List[str] = []
    if open_positions > 0:
        notes.append(f"（含 {open_positions} 个未平仓持仓，已强制删除）")
    if orphaned_channels > 0:
        notes.append(f"（{orphaned_channels} 个频道因此变成无导演状态）")

    return AdminDeleteUserResponse(
        ok=True,
        deleted=snapshot,
        purged=affected,
        open_positions=open_positions,
        orphaned_channels=orphaned_channels,
        message=f"已删除 {target.username or target.id}" + "".join(notes),
    )


# ===========================================================================
# 6c) 修改用户余额（超级导演）—— P25
# ===========================================================================
@router.post(
    "/users/{user_id}/balance",
    response_model=AdminAdjustBalanceResponse,
    summary="修改用户余额（仅全局钱包，需二次密码）",
    description=(
        "**仅超管**。按 `mode`（set 设为 / add 加 / subtract 减）调整用户的\n"
        "**大厅（全局）钱包** `users.balance`。\n\n"
        "⚠️ **不碰频道钱包**：`channel_accounts.balance` 属于某一场对局，\n"
        "改一个“玩家账号”的资产不应该连带改他在每局里的钱。\n"
        "响应里的 `channel_balances` 会把那些钱列出来，避免误以为“没改成功”。\n\n"
        "`reason` 必填（写进审计），并要求 `confirm_password` 二次验证。"
    ),
)
async def adjust_user_balance(
    user_id: int,
    payload: AdminAdjustBalanceRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> AdminAdjustBalanceResponse:
    """调整用户大厅余额（P25）。

    :raises ResourceNotFoundError: 用户不存在
    :raises InvalidPasswordError:  二次密码错误（403）
    """
    # ★ 先验密码，再查目标：避免“非本人/密码错”的请求也能探测出哪些 user_id 存在
    #   （账号枚举）。代价是密码正确但用户不存在时会多一次查询，无所谓。
    await _verify_admin_password(admin, payload.confirm_password, action="admin_adjust_balance")

    target = await session.get(User, user_id)
    if target is None:
        raise ResourceNotFoundError(f"用户 {user_id} 不存在", detail={"user_id": user_id})

    balance_before, balance_after = await adjust_global_balance(
        session, target, payload.mode, payload.amount
    )

    await _write_audit(
        session,
        user_id=int(target.id),
        action="admin_adjust_balance",
        detail={
            "operator_id": admin.id,
            "operator_username": admin.username,
            "target_username": target.username,
            "mode": payload.mode,
            "amount": float(payload.amount),
            "balance_before": float(balance_before),
            "balance_after": float(balance_after),
            "reason": payload.reason,
        },
        ip=ip,
    )
    await session.flush()

    # 顺手把“他在频道里还有多少钱”一并告诉他（本接口不改那些）
    channel_balances = await _channel_balances_of(session, target.id)

    await session.commit()

    # ---- 推送 player_update（在线才推得到）----
    # ★ 为什么要推：不推的话，那个玩家界面上的余额会一直停在旧值，
    #   直到下一次 tick / 操作才刷新 —— 看起来就像“后台改了但没生效”。
    #   与导演改资金（api/director.py）走同一套通知，保持一处口径。
    notified = False
    try:
        sent = await notify_player_update(target.id, balance=balance_after)
        notified = sent > 0
    except Exception as exc:  # noqa: BLE001 - 推送失败不能影响已提交的改动
        logger.debug("余额变更通知失败（忽略）: %s", exc)

    logger.warning(
        "超管改余额: target=%s username=%s mode=%s amount=%s %s → %s 操作人=%s 原因=%s",
        target.id,
        target.username,
        payload.mode,
        payload.amount,
        balance_before,
        balance_after,
        admin.id,
        payload.reason,
    )

    return AdminAdjustBalanceResponse(
        ok=True,
        user=_to_admin_user_out(target),
        mode=payload.mode,
        amount=money(payload.amount),
        balance_before=balance_before,
        balance_after=balance_after,
        channel_balances=channel_balances,
        notified=notified,
        message=(
            f"{target.username or target.id} 余额 {balance_before} → {balance_after}"
            + ("（已推送）" if notified else "（玩家不在线，未推送）")
        ),
    )


# ===========================================================================
# 6d) 批量清理用户（超级导演）—— P25
# ===========================================================================
@router.post(
    "/users/bulk-delete",
    response_model=AdminBulkDeleteResponse,
    summary="批量清理用户（按用户名前缀，先预览再删）",
    description=(
        "**仅超管**。按用户名前缀（大小写不敏感）找出用户，先预览再删。\n\n"
        "· `preview=true` → 只返回个数 + 前 10 个用户名（**不删任何东西**，无需密码）；\n"
        "· `preview=false`（默认）→ 真删，需 `confirm_password`。\n\n"
        "保护（三道）：\n"
        "1. **空前缀直接拒**（空串会匹配全体用户）；\n"
        "2. 若前缀**匹配到了超级导演** → **整批拒绝**（403，不删一个）；\n"
        "   ⚠️ 不会“跳过超管继续删”：静默跳过会让人以为这批已清干净。\n"
        "3. **单次上限** `settings.BULK_DELETE_MAX`（默认 200）：命中超过则 400，\n"
        "   返回 `BULK_DELETE_LIMIT_EXCEEDED` 与 `请缩小前缀范围`。\n"
        "   ⚠️ **预览不受上限限制**，但会在响应里回 `exceeds_limit`，\n"
        "   让界面在按下删除**之前**就能提醒。\n\n"
        "⚠️ 前缀里的 `%` / `_` 会被**转义**（`e2e_` 只匹配字面 `e2e_`，\n"
        "不会匹配 `e2e1foo`）—— 否则“清理测试账号”会误删一批账号。"
    ),
)
async def bulk_delete_users(
    payload: AdminBulkDeleteRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> AdminBulkDeleteResponse:
    """批量清理用户（P25）。

    :raises AppException(VALIDATION_ERROR 400):        前缀为空 / 缺确认密码
    :raises InvalidPasswordError:                        二次密码错误（403）
    :raises BulkDeleteLimitExceededError:                命中数超过单次上限（400）
    :raises SuperDirectorProtectedError:                 前缀命中超管（403）
    """
    prefix = normalize_prefix(payload.username_prefix)

    # ---- 1. 空前缀：schema 已拦一次，这里**再拦一次** ----
    # ★ 需求明确要求“禁止 prefix 为空”。两道都做不是冗余：
    #   本函数是服务端最后的门，而空串的后果是“删全库非超管用户”。
    #   即使将来有人从内部直接调用（比如脚本）绕过了 pydantic，也不该能走到底。
    if not prefix:
        raise AppException(
            "前缀不能为空（空前缀会匹配到全部用户）",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    matched = await _match_users_by_prefix(session, prefix)
    blocked = [u.username for u in matched if u.role == UserRole.SUPER_DIRECTOR]
    usernames = [u.username or f"#{u.id}" for u in matched[:10]]
    # ★ 单次上限（P25 补，settings.BULK_DELETE_MAX，默认 200）。
    #   在**预览与真删两处**都要算：预览要提前告诉用户“这批超了”，
    #   而不是让他填完密码再吃一个 400（那种体验会让人以为“是不是后端坏了”）。
    max_batch = int(settings.BULK_DELETE_MAX)
    exceeds_limit = len(matched) > max_batch

    # ---- 2. 预览分支：只读，直接返回 ----
    if payload.preview:
        return AdminBulkDeleteResponse(
            preview=True,
            username_prefix=prefix,
            matched=len(matched),
            usernames=usernames,
            blocked=blocked,
            limit=max_batch,
            exceeds_limit=exceeds_limit,
            deleted=0,
            purged={},
            orphaned_channels=0,
            message=(
                f"前缀 {prefix!r} 匹配到 {len(matched)} 个用户（尚未删除）"
                + (f"；⚠️ 其中包含受保护账号：{', '.join(blocked)}" if blocked else "")
                + (f"；⚠️ 超过单次上限 {max_batch} 个，请缩小前缀范围" if exceeds_limit else "")
            ),
        )

    # ---- 3. 真删分支：先验密码 ----
    # ⚠️ 放在“命中超管”检查**之前**：否则一个没密码的人也能通过 403 的区别
    #    探测出“这个前缀是否命中超管”（信息泄露很小，但顺序正确不花代价）。
    if not payload.confirm_password:
        raise AppException(
            "执行删除需要提供 confirm_password",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"field": "confirm_password"},
        )
    await _verify_admin_password(admin, payload.confirm_password, action="admin_bulk_delete")

    # ---- 4. 命中超管 → 整批拒绝（fail-closed）----
    # ★ 为什么它必须在**上限检查之前**（本轮修正了一处注释/代码不一致）：
    #   · 超管保护是**安全约束**，优先级高于“范围太大”这种操作提示；
    #   · 若先报上限（“请缩小前缀范围”），使用者会以为“我只要把范围改小一点就行”，
    #     而真正的障碍是“这个前缀碰到了超管” —— **提示必须给出真实原因**，
    #     否则他会反复试前缀却始终搞不明白（docs/09 S1：日志/提示要说真话）。
    if blocked:
        raise SuperDirectorProtectedError(
            f"前缀 {prefix!r} 匹配到了超级导演 {', '.join(blocked)}，已拒绝本次操作",
            detail={
                "username_prefix": prefix,
                "blocked": blocked,
                "matched": len(matched),
            },
        )

    # ---- 5. 单次上限（settings.BULK_DELETE_MAX，默认 200）----
    # ★ 必须放在**密码校验之后**：否则一个没密码的人就能通过本接口
    #   探测出“这个前缀命中了多少人”（信息泄露），而且他会以为是自己有权跟。
    if exceeds_limit:
        raise BulkDeleteLimitExceededError(
            f"匹配到 {len(matched)} 个用户，超过单次上限 {max_batch} 个，请缩小前缀范围",
            detail={
                "username_prefix": prefix,
                "matched": len(matched),
                "limit": max_batch,
                "hint": "把前缀写得更精确一些；也可以分批执行",
            },
        )

    # ---- 6. 先算“无导演频道”数（删完 director_id 就被置空了，事后算不出来）----
    matched_ids = [u.id for u in matched]
    orphaned_channels = 0
    if matched_ids:
        orphaned_channels = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Channel)
                    .where(Channel.director_id.in_(matched_ids))
                )
            ).scalar_one()
        )

    # ---- 7. 逐个删（每个都单独写一条审计）----
    # ★ 为什么逐条审计而不是只写一条汇总：
    #   排查“我这个账号怎么没了”的时候，需要按 user_id 查到那条记录。
    #   只有汇总行的话，只能看到“批量删了 37 个”，不知道包含谁。
    #   汇总行额外再写一条（admin_bulk_delete_users），用于回答“这一批干了什么”。
    #
    # ⚠️ 这里**不做逐项异常隔离**（与“发通知类必须隔离”相反）：
    #   本项目纪律：改账目/删数据类操作不能隔离 —— 删到一半失败必须整体回滚，
    #   否则会出现“删了几个、剩下一半”的中间态，比整个失败难收拾得多。
    total_purged: Dict[str, int] = {}
    for target in matched:
        affected = await _purge_and_audit(
            session, target, admin=admin, ip=ip, via="bulk", reason=None
        )
        for table, count in affected.items():
            total_purged[table] = total_purged.get(table, 0) + count

    await _write_audit(
        session,
        user_id=admin.id,
        action="admin_bulk_delete_users",
        detail={
            "operator_id": admin.id,
            "operator_username": admin.username,
            "username_prefix": prefix,
            "matched": len(matched),
            "deleted": len(matched),
            "usernames": usernames,
            "purged": dict(total_purged),
            "orphaned_channels": orphaned_channels,
        },
        ip=ip,
    )
    await session.commit()

    # ---- 8. 踢线（提交后，逐个尽力）----
    kicked = 0
    for user_id_ in matched_ids:
        try:
            kicked += await manager.kick_user_everywhere(
                user_id_, code=WS_CLOSE_FORBIDDEN, reason="账号已被清理"
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("批量删除后踢线失败（忽略）: user=%s err=%s", user_id_, exc)

    logger.warning(
        "批量清理完成: prefix=%s 匹配=%s 删除=%s 影响表=%s 踢线=%s 操作人=%s",
        prefix,
        len(matched),
        len(matched),
        total_purged,
        kicked,
        admin.id,
    )

    return AdminBulkDeleteResponse(
        preview=False,
        username_prefix=prefix,
        matched=len(matched),
        usernames=usernames,
        blocked=[],
        limit=max_batch,
        exceeds_limit=False,
        deleted=len(matched),
        purged=total_purged,
        orphaned_channels=orphaned_channels,
        message=(
            f"已删除 {len(matched)} 个用户（前缀 {prefix!r}）"
            + (f"（{orphaned_channels} 个频道因此变成无导演状态）" if orphaned_channels else "")
        ),
    )


# ===========================================================================
# 7) 审计日志查询（超级导演）
# ===========================================================================
@router.get(
    "/logs",
    response_model=AuditLogListResponse,
    summary="审计日志查询",
    description="超级导演按动作 / 用户 / 时间范围检索审计日志（设计文档 15.2）。",
)
async def list_audit_logs(
    _admin: SuperDirectorUser,
    session: DbSession,
    action: Annotated[Optional[str], Query(max_length=32, description="动作标识，精确匹配")] = None,
    user_id: Annotated[Optional[int], Query(ge=1, description="按操作用户 ID 筛选")] = None,
    start: Annotated[Optional[datetime], Query(description="起始时间（含），ISO 8601")] = None,
    end: Annotated[Optional[datetime], Query(description="结束时间（含），ISO 8601")] = None,
    limit: LimitQuery = DEFAULT_PAGE_LIMIT,
    offset: OffsetQuery = 0,
) -> AuditLogListResponse:
    """审计日志列表（按时间倒序），支持 action / user_id / 时间范围筛选。"""
    conditions = []
    if action is not None:
        conditions.append(AuditLog.action == action)
    if user_id is not None:
        conditions.append(AuditLog.user_id == user_id)

    start_at = _to_naive_utc(start)
    end_at = _to_naive_utc(end)
    if start_at is not None:
        conditions.append(AuditLog.created_at >= start_at)
    if end_at is not None:
        # 用闭区间（>= / <=）：前端习惯传「当天 23:59:59」，
        # 若用开区间会让最后一秒的记录查不到，属于经典的「差一条」bug。
        conditions.append(AuditLog.created_at <= end_at)

    total = int(
        (
            await session.execute(
                select(func.count()).select_from(AuditLog).where(*conditions)
            )
        ).scalar_one()
    )

    stmt = (
        select(AuditLog)
        .where(*conditions)
        # 同秒写入的日志很常见（一次强平会写多条），按 id 兜底保证分页稳定
        .order_by(AuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows: List[AuditLog] = list((await session.execute(stmt)).scalars().all())

    return AuditLogListResponse(
        logs=[
            AuditLogOut(
                id=row.id,
                user_id=row.user_id,
                action=row.action,
                detail=row.detail,
                ip=row.ip,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )


# ===========================================================================
# 8) 频道总览（超级导演）
# ===========================================================================
@router.get(
    "/channels",
    response_model=AdminChannelListResponse,
    summary="频道总览",
    description="超级导演查看全部频道（含导演、人数与在线数）。",
)
async def list_all_channels(
    _admin: SuperDirectorUser,
    session: DbSession,
) -> AdminChannelListResponse:
    """全部频道总览。

    为什么不做分页：频道由导演手动创建，校园场景数量很小（个位数~几十）。
    真到需要分页的规模时，本接口的聚合方式也要一并改（见下方说明）。
    """
    stmt = select(Channel).order_by(Channel.id.desc())
    channels: List[Channel] = list((await session.execute(stmt)).scalars().all())

    if not channels:
        return AdminChannelListResponse(
            channels=[],
            total=0,
            running_count=0,
            online_count=len(manager.online_user_ids()),
        )

    channel_ids = [channel.id for channel in channels]

    # ---- 一次把所有频道的玩家数查出来（避免 N+1）----
    # 若在循环里逐个 `select(count())`，50 个频道就是 50 次查询。
    count_rows = (
        await session.execute(
            select(ChannelMember.channel_id, func.count())
            .where(ChannelMember.channel_id.in_(channel_ids))
            .group_by(ChannelMember.channel_id)
        )
    ).all()
    player_counts: Dict[int, int] = {int(cid): int(cnt) for cid, cnt in count_rows}

    # ---- 一次把所有导演的用户名查出来（同样避免 N+1）----
    director_ids = [c.director_id for c in channels if c.director_id is not None]
    director_names: Dict[int, Optional[str]] = {}
    if director_ids:
        director_rows = (
            await session.execute(
                select(User.id, User.username).where(User.id.in_(director_ids))
            )
        ).all()
        director_names = {int(uid): uname for uid, uname in director_rows}

    items: List[AdminChannelOut] = []
    for channel in channels:
        items.append(
            AdminChannelOut(
                id=channel.id,
                name=channel.name,
                mode=channel.mode,
                status=channel.status,
                invite_code=channel.invite_code,
                director_id=channel.director_id,
                director_username=(
                    director_names.get(channel.director_id)
                    if channel.director_id is not None
                    else None
                ),
                initial_fund=money(channel.initial_fund),
                player_count=player_counts.get(channel.id, 0),
                # 在线数来自 WS 连接管理器（进程内状态），不查库
                online_count=len(manager.connections_in_channel(channel.id)),
                created_at=channel.created_at,
                ended_at=channel.ended_at,
            )
        )

    return AdminChannelListResponse(
        channels=items,
        total=len(items),
        running_count=sum(1 for c in channels if c.status == ChannelStatus.RUNNING),
        online_count=len(manager.online_user_ids()),
    )


# ===========================================================================
# 9) 手动触发考试事件（Mode A 全局）—— 拍摄 / 联调用
# ===========================================================================
@router.post(
    "/unlock/{symbol}",
    response_model=AdminUnlockResponse,
    summary="手动解除熔断（全局 + 所有频道）",
    description=(
        "解除行情熔断（某品种因涨跌幅过大被自动暂停新开仓）。\n\n"
        "symbol 传 `*` 或 `all` 表示**全部品种**；body 里的 scope 可限定只解某一个作用域"
        "（`global` 或 `ch:{频道ID}`），不传则解**全部**（Mode A + 所有频道）。\n\n"
        "⚠️ 与导演端的区别：导演只能解**自己频道**的熔断，超管可解**任意**作用域。\n\n"
        "★ 不需要二次确认密码（解锁可逆、无损失），但**会写审计日志**"
        "（action=`admin_unlock_symbol`），可事后追溯是谁解的。"
    ),
)
async def unlock_symbol(
    symbol: str,
    payload: AdminUnlockRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> AdminUnlockResponse:
    """超管手动解除熔断（全局 + 所有频道）。

    :raises AppException(400 VALIDATION_ERROR): 品种或作用域非法
    """
    # ---- 1) 解析品种（路径参数优先；"*"/"all" = 全部）----
    raw = (symbol or "").strip()
    path_symbol = None if raw in ("", "*", "all") else raw.upper()
    if path_symbol is None and payload.symbol:
        path_symbol = payload.symbol.strip().upper() or None
    if path_symbol is not None and path_symbol not in SYMBOLS:
        raise AppException(
            f"未知品种 {path_symbol!r}",
            code=ErrorCode.SYMBOL_NOT_FOUND,
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"symbol": path_symbol},
        )

    # ---- 2) 解析作用域 ----
    # ★ 非法 scope 直接 400 而不是“当成全部”：一个写错的 scope 若被静默忽略，
    #   超管会以为“只解了频道 3”，实际上全解了 —— 不可逆的误解。
    scope = (payload.scope or "").strip() or None
    if scope is not None and scope != market_circuit.GLOBAL_SCOPE:
        if not scope.startswith("ch:") or not scope[3:].isdigit():
            raise AppException(
                f"非法作用域 {scope!r}（应为 'global' 或 'ch:{{频道ID}}'）",
                code=ErrorCode.VALIDATION_ERROR,
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"scope": scope},
            )

    # ---- 3) 执行解除 ----
    targets = None if path_symbol is None else [path_symbol]
    before: Dict[str, Dict[str, int]] = {}
    released: Dict[str, List[str]] = {}
    if scope is None:
        # 全部作用域：逐个解（不用 unlock_all，因为它不便记录 before）
        for one_scope in _locked_scopes():
            before[one_scope] = market_circuit.locked_map(one_scope)
            got = market_circuit.unlock(one_scope, targets)
            if got:
                released[one_scope] = got
    else:
        before[scope] = market_circuit.locked_map(scope)
        got = market_circuit.unlock(scope, targets)
        if got:
            released[scope] = got

    # ---- 4) 写回 Redis（先持久化再广播：重启不该让锁“复活”）----
    touched = sorted(set(released) | set(before))
    if touched:
        try:
            await market_circuit.persist_scopes(touched)
        except Exception as exc:  # noqa: BLE001 - 持久化失败不影响解锁本身
            logger.warning("超管解锁后持久化失败（内存已解锁）: %s", exc)

    # ---- 5) 广播解除事件（逐作用域发到对应频道）----
    released_count = 0
    for one_scope, symbols in released.items():
        if not symbols:
            continue
        released_count += len(symbols)
        await circuit_notify.publish_release(
            symbols,
            scope=one_scope,
            channel_id=market_circuit.channel_id_of_scope(one_scope),
            reason="manual_admin",
        )

    # ---- 6) 审计日志 ----
    # ★ detail 里带 **both** before/after：审计要能回答“解的时候还剩多少秒”，
    #   用来区分“确实提前解开了”与“本来就快到期了”。
    await _write_audit(
        session,
        user_id=admin.id,
        action="admin_unlock_symbol",
        detail={
            "symbol": path_symbol or "*",
            "scope": scope or "*",
            "released": {k: v for k, v in released.items() if v},
            "locked_before": {k: v for k, v in before.items() if v},
            "released_count": released_count,
        },
        ip=ip,
    )
    await session.commit()

    # ---- 7) 回读：解除后仍锁着哪些（“我全解了”必须可核验）----
    still: Dict[str, int] = {}
    for one_scope in set(_locked_scopes()) | set(released):
        for one_symbol, seconds in market_circuit.locked_map(one_scope).items():
            still[f"{one_scope}:{one_symbol}"] = seconds

    logger.info(
        "超管解除熔断：操作人=%s 品种=%s 作用域=%s 解除=%d 项 仍锁着=%d 项",
        admin.id,
        path_symbol or "*",
        scope or "*",
        released_count,
        len(still),
    )

    return AdminUnlockResponse(
        ok=True,
        symbol=path_symbol,
        released={k: v for k, v in released.items() if v},
        released_count=released_count,
        still_locked=still,
    )


def _locked_scopes() -> List[str]:
    """当前**内存里存在锁定**的作用域（含 global 与各频道）。

    ★ 为什么不从频道注册表取：一个已结束/已下线的频道，
      其锁可能还留在内存里（尚未到期）—— 那种“幽灵锁”恰恰最需要能被解开。
      因此以“哪里还有锁”为准，而不是“哪些频道还活着”。
    """
    return list(market_circuit.state_summary()["scopes"].keys())


@router.post(
    "/events/trigger",
    response_model=AdminEventTriggerResponse,
    summary="手动触发考试事件（Mode A 全局）",
    description=(
        "以超级导演身份手动触发一次小测/月考/期末/适应性/黑天鹅，走**完整链路**："
        "落库（channel_events + news）→ 新闻生成 → 施加到 Mode A 价格引擎 → WebSocket 广播。\n\n"
        "⚠️ **它必须在 web 进程里执行** —— WS 连接注册表与价格引擎都是进程内存，"
        "在 Shell 里跑一个脚本得到的是一份空内存（广播发给了 0 个客户端）。"
        "该接口就是为了让触发发生在**真正的服务进程**里，此时命令 `backend/scripts/trigger_exam.py --via-api`。\n\n"
        "每次调用会写一条审计日志（action=`trigger_event_global`），可事后追溯。\n\n"
        "返回里的 `persisted` 是**回读校验**的结果（真去 SELECT 了行数），"
        "`broadcast.connections_before` 是广播前的连接数（0 = 没人在线，不可能弹窗）。"
    ),
)
async def trigger_global_event(
    payload: AdminEventTriggerRequest,
    admin: SuperDirectorUser,
    session: DbSession,
    ip: ClientIp,
) -> AdminEventTriggerResponse:
    """手动触发一次全局（Mode A）考试事件。

    :raises AppException(400 VALIDATION_ERROR): 事件类型 / 幅度 / 品种代码非法
    """
    # ---- 0) 广播前的连接快照 ----
    # ★ 必须在触发**之前**取：它回答的是“这次广播有几个潜在收件人”。
    #   事后取会把本次事件自己推高的计数算进去（`_total_sent` 也会变）。
    stats_before = manager.stats()

    # ---- 1) 触发（完整 8 步链路，与调度任务共用同一实现）----
    try:
        outcome = await trigger_event_now(
            payload.event_type,
            symbols=payload.symbols,
            magnitude=payload.magnitude,
        )
    except ValueError as exc:
        # 参数类错误（未知事件类型 / 幅度越界 / 未知品种）→ 400，
        # 而不是 500：这是调用方写错了，不是服务出错。
        # ⚠️ 刻意**不**把异常文案换成通用文案 —— 它包含可选事件类型/品种列表，
        #    直接给人看正是最有用的一条信息（与 docs/09 S1“日志要说真话”同源）。
        raise AppException(
            str(exc),
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"event_type": payload.event_type, "symbols": payload.symbols},
        ) from exc

    # ---- 2) 落库回读校验（不信“提交了”，只信“读到了”）----
    persisted = await verify_event_persisted(session, outcome)

    # ---- 3) 审计（谁在什么时候向全场放了一次多大的事件）----
    await _write_audit(
        session,
        user_id=admin.id,
        action="trigger_event_global",
        detail={
            "operator_id": admin.id,
            "operator_username": admin.username,
            "event_type": outcome.event_type,
            "symbols": list(outcome.symbols),
            "magnitude": float(outcome.magnitude),
            "news_count": len(outcome.news),
            "persisted_ok": persisted["ok"],
            "delivered_events": outcome.delivered_events,
            "delivered_news": outcome.delivered_news,
            "connections_before": int(stats_before.get("connections", 0)),
        },
        ip=ip,
    )
    await session.commit()

    # ---- 4) 给人看的提醒（专治“命令成功了但没弹窗”）----
    connections_before = int(stats_before.get("connections", 0))
    notes: List[str] = []
    if connections_before == 0:
        notes.append("触发时没有任何 WebSocket 连接，因此前端不会弹窗（数据与新闻已落库）")
    if not persisted["ok"]:
        notes.append(f"落库校验未通过：{persisted['reason']}")
    if payload.magnitude is not None and float(payload.magnitude) < 0:
        # 不静默：幅度符号确实被忽略了（引擎方向逐品种随机，设计文档 7.3）
        notes.append("传入的幅度是负数，但符号被忽略 —— 方向由引擎逐品种随机决定")

    label = EVENT_LABELS.get(outcome.event_type, outcome.event_type)
    return AdminEventTriggerResponse(
        ok=True,
        event_type=outcome.event_type,
        label=label,
        symbols=list(outcome.symbols),
        symbol_names=[get_name(symbol) for symbol in outcome.symbols],
        magnitude=float(outcome.magnitude),
        magnitude_applied=f"{float(outcome.magnitude) * 100:.2f}%（方向随机）",
        directions=dict(outcome.directions),
        news_count=len(outcome.news),
        news=[
            {
                "content": item.get("content"),
                "symbol": item.get("symbol"),
                "source": item.get("source"),
                "kind": item.get("kind"),
                "direction": item.get("direction"),
                "sentiment": item.get("sentiment"),
            }
            for item in outcome.news
        ],
        ts=int(outcome.ts),
        persisted=AdminEventPersistResult(**persisted),
        broadcast=AdminEventBroadcastResult(
            connections_before=connections_before,
            # manager.stats()['online_users'] 已经是一个 int（内部取了 len）
            online_users=int(stats_before.get("online_users", 0)),
            event_delivered=int(outcome.delivered_events),
            news_delivered=int(outcome.delivered_news),
        ),
        note="；".join(notes) if notes else None,
    )


# 供 __all__ 显式声明（避免静态检查把 SuperDirectorUser 等导入误判为无用）
__all__ = ["router"]
