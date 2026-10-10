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
from app.core.exceptions import (
    AppException,
    ConflictError,
    DirectorApplicationNotFoundError,
    DirectorApplicationNotPendingError,
    ErrorCode,
    ResourceNotFoundError,
    SelfOperationForbiddenError,
    UsernameAlreadyExistsError,
)
from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.base import ChannelStatus, DirectorApplicationStatus, UserRole
from app.models.channel import Channel, ChannelMember
from app.models.director_application import DirectorApplication
from app.models.user import User
from app.schemas.admin import (
    AdminChannelListResponse,
    AdminChannelOut,
    AdminEventBroadcastResult,
    AdminEventPersistResult,
    AdminEventTriggerRequest,
    AdminEventTriggerResponse,
    AdminFreezeResponse,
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
from app.services.auth import get_user_by_username, normalize_username
from app.services.engine import EVENT_LABELS
# get_name 只从子模块导入（包出口 __all__ 里没有它，不动那个出口以免影响既有导出契约）
from app.services.engine.symbols import get_name
from app.services.position import money, now_utc
from app.tasks.event_task import trigger_event_now, verify_event_persisted
from app.ws.manager import manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["超级导演后台"])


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
