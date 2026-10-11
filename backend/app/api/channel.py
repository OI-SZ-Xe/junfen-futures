# 文件路径: backend/app/api/channel.py
# 用途: 频道路由 —— 创建 / 加入 / 详情 / 玩家列表 / 离开。
#
# 设计说明（设计文档 11 频道系统 / 16.5 频道接口）
# ------------------------------------------------------------------
# 【权限矩阵（设计文档 4.3 / 11.7）】
#   创建频道  → 仅 director / super_director（玩家不能自己开频道）
#   加入频道  → 任意已注册玩家（凭邀请码），导演不能加入自己的频道
#   查看详情  → 本频道成员 / 该频道导演 / 超级导演
#   玩家列表  → 同上（观察者也能看他人盈亏，但**不能看他人持仓**）
#   离开频道  → 成员本人（导演请用 /api/director/end 结束频道）
#
# 【离开频道为什么要平仓（设计文档 11.5）】
#   频道的账户是场景内的：玩家走了，他的仓位还挂在这个频道的行情上，
#   谁来管？爆仓了算谁的？因此离开时必须把**本频道**的持仓全部平掉，
#   而不是留着不管（留着会造成「幽灵仓位」，反复参与保证金率计算）。
#   注意只平**本频道**的仓：玩家在 Mode A 或其它频道的仓不受影响。
#
# 【邀请码的生成与大小写】
#   6 位，字母数字混合，但**排除易混淆字符**（0/O、1/I/L）——
#   这是要念给同班同学听、或手抄在黑板上的码，
#   把 O 和 0 混在一起会让「输对了却进不去」变成高频投诉。
#   库里统一存大写，匹配时把输入转大写（大小写不敏感，用户确认规则）。
#
# 【事务边界】
#   与其它模块一致：本层负责 commit，服务逻辑（平仓等）只 flush。
#   离开频道 = 平多笔仓 + 删成员记录，必须整体原子提交。

from __future__ import annotations

import logging
import secrets
from decimal import Decimal
from typing import Dict, List, Optional, Sequence

from fastapi import APIRouter, Query, status
from sqlalchemy import delete, func, select
from typing import Annotated

from app.api.deps import CurrentUser, DbSession
from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    ChannelJoinFailedError,
    ChannelNotFoundError,
    ErrorCode,
    PermissionDeniedError,
)
from app.models.base import ChannelMemberRole, ChannelMode, ChannelStatus, PositionStatus, UserRole
from app.models.channel import Channel, ChannelMember
from app.models.news import News
from app.models.position import Position
from app.models.user import User
from app.schemas.channel import (
    ChannelAccountOut,
    ChannelCreateRequest,
    ChannelJoinRequest,
    ChannelLeaveResponse,
    ChannelListResponse,
    ChannelOut,
    ChannelPlayerOut,
    ChannelPlayersResponse,
    ChannelPlayOut,
)
from app.schemas.news import NewsListResponse, NewsOut
from app.services import channel_engine
from app.services.liquidation import sort_by_loss_desc
from app.services.position import (
    account_equity,
    calc_margin_ratio,
    close_position,
    fetch_open_positions_in_scope,
    money,
    total_margin,
    total_unrealized_pnl,
)
from app.services.wallet import ensure_channel_account, get_balance, get_channel_account
from app.ws.manager import manager

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/channel", tags=["频道"])

#: 邀请码字符表：去掉易混淆的 0 O 1 I L 与易读错的符号
INVITE_ALPHABET: str = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
INVITE_CODE_LENGTH: int = 6


#: 新闻接口默认返回条数 / 上限（与其它列表接口保持一致的量级）
NEWS_DEFAULT_LIMIT: int = 50
NEWS_MAX_LIMIT: int = 200


# ===========================================================================
# 工具
# ===========================================================================
def generate_invite_code(length: int = INVITE_CODE_LENGTH) -> str:
    """生成邀请码（默认 6 位，大写）。

    用 `secrets` 而不是 `random`：
    邀请码决定「谁能进这个房间」，属于访问凭据。`random` 是可预测的伪随机
    （Mersenne Twister），拿到若干历史码就能推出后续码 ——
    对校园模拟游戏风险有限，但这是零成本的正确做法。
    """
    return "".join(secrets.choice(INVITE_ALPHABET) for _ in range(length))


async def _generate_unique_invite_code(session: DbSession, max_attempts: int = 20) -> str:
    """生成一个库中不存在的邀请码。

    6 位、31 个字符 → 约 8.9 亿种组合，撞码概率极低；
    但 `invite_code` 有唯一索引，真撞上会在 flush 时抛 IntegrityError，
    对用户表现为 500。这里主动重试几次，把「运气问题」变成「不可能发生的重试」。
    """
    for _ in range(max_attempts):
        code = generate_invite_code()
        existing = (
            await session.execute(select(Channel.id).where(Channel.invite_code == code))
        ).scalars().first()
        if existing is None:
            return code

    # 连续 20 次都撞码：只可能是邀请码池被写脏（例如历史数据都是同一个码）
    raise AppException(
        "生成邀请码失败，请稍后重试",
        code=ErrorCode.INTERNAL_ERROR,
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


async def _get_channel_or_404(session: DbSession, channel_id: int) -> Channel:
    """取频道，不存在则 404。"""
    channel = await session.get(Channel, int(channel_id))
    if channel is None:
        raise ChannelNotFoundError(
            f"频道 {channel_id} 不存在", detail={"channel_id": channel_id}
        )
    return channel


def _is_director_of(user: User, channel: Channel) -> bool:
    """该用户是否是此频道的导演（超级导演也算）。"""
    if user.role == UserRole.SUPER_DIRECTOR:
        return True
    return user.role == UserRole.DIRECTOR and channel.director_id == user.id


async def _require_channel_access(session: DbSession, user: User, channel: Channel) -> None:
    """校验「该用户可以查看这个频道」（导演 / 超级导演 / 成员）。

    :raises PermissionDeniedError: 三者都不是
    """
    if _is_director_of(user, channel):
        return

    member = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel.id,
                ChannelMember.user_id == user.id,
            )
        )
    ).scalars().first()
    if member is None:
        raise PermissionDeniedError(
            "你不是该频道的成员",
            detail={"channel_id": channel.id},
        )


async def _member_roles(session: DbSession, channel_id: int) -> Dict[int, ChannelMemberRole]:
    """channel_id → {user_id: role}（一次查询，避免 N+1）。"""
    rows = (
        await session.execute(
            select(ChannelMember.user_id, ChannelMember.role).where(
                ChannelMember.channel_id == channel_id
            )
        )
    ).all()
    return {int(user_id): role for user_id, role in rows}


async def _player_count(session: DbSession, channel_id: int) -> int:
    """频道已加入的玩家数。"""
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(ChannelMember)
                .where(ChannelMember.channel_id == channel_id)
            )
        ).scalar_one()
    )


def _online_user_ids(channel_id: int) -> set[int]:
    """当前在该频道有 WebSocket 连接的用户 ID 集合。"""
    return {conn.user_id for conn in manager.connections_in_channel(channel_id)}


def _to_channel_out(channel: Channel, *, player_count: int = 0, online_count: int = 0) -> ChannelOut:
    """ORM → 导演视角的 ChannelOut（含邀请码）。"""
    return ChannelOut(
        id=channel.id,
        name=channel.name,
        mode=channel.mode,
        status=channel.status,
        invite_code=channel.invite_code,
        director_id=channel.director_id,
        initial_fund=money(channel.initial_fund),
        player_count=player_count,
        online_count=online_count,
        created_at=channel.created_at,
        ended_at=channel.ended_at,
    )


def _to_play_out(
    channel: Channel,
    *,
    member_role: Optional[ChannelMemberRole],
    player_count: int = 0,
    online_count: int = 0,
) -> ChannelPlayOut:
    """ORM → 玩家视角的 ChannelPlayOut（**不含邀请码**）。"""
    return ChannelPlayOut(
        id=channel.id,
        name=channel.name,
        mode=channel.mode,
        status=channel.status,
        initial_fund=money(channel.initial_fund),
        player_count=player_count,
        online_count=online_count,
        can_trade=channel.status == ChannelStatus.RUNNING,
        member_role=member_role,
        created_at=channel.created_at,
        ended_at=channel.ended_at,
    )


# ===========================================================================
# 创建频道
# ===========================================================================
@router.post(
    "/create",
    response_model=ChannelOut,
    status_code=status.HTTP_201_CREATED,
    summary="创建频道（导演）",
    description=(
        "导演创建一个 Mode B / Mode C 频道，状态为 waiting，返回 6 位邀请码。"
        "Mode A 是全局沙盒，不需要也不能创建频道。"
    ),
)
async def create_channel(
    payload: ChannelCreateRequest,
    user: CurrentUser,
    session: DbSession,
) -> ChannelOut:
    """创建频道（设计文档 11.2）。

    :raises PermissionDeniedError: 非导演 / 非超级导演
    """
    if user.role not in (UserRole.DIRECTOR, UserRole.SUPER_DIRECTOR):
        raise PermissionDeniedError(
            "只有导演可以创建频道",
            detail={"role": getattr(user.role, "value", str(user.role))},
        )

    invite_code = await _generate_unique_invite_code(session)
    fund = money(payload.initial_fund if payload.initial_fund is not None else settings.INITIAL_BALANCE)

    channel = Channel(
        director_id=user.id,
        name=payload.name,
        mode=payload.mode,
        invite_code=invite_code,
        status=ChannelStatus.WAITING,
        initial_fund=fund,
    )
    session.add(channel)
    await session.flush()  # 取到 channel.id

    # 立即建引擎：让导演创建后就能改价/预览行情，不必等第一个玩家进来。
    # Mode C 引擎初始价即各品种初始价（导演全手动，所以「还没改价」就是初始价）。
    await channel_engine.ensure_engine(session, channel)
    channel_engine.publish_prices(channel.id)
    await session.commit()

    logger.info(
        "导演 %s 创建频道 %s（%s，Mode %s，初始资金 %s，邀请码 %s）",
        user.id,
        channel.id,
        channel.name,
        channel.mode.value if isinstance(channel.mode, ChannelMode) else channel.mode,
        fund,
        invite_code,
    )

    return _to_channel_out(channel, player_count=0, online_count=0)


# ===========================================================================
# 我的频道
# ===========================================================================
@router.get(
    "/mine",
    response_model=ChannelListResponse,
    summary="我的频道",
    description="导演返回自己创建的全部频道；玩家返回自己加入的频道。",
)
async def list_my_channels(
    user: CurrentUser,
    session: DbSession,
) -> ChannelListResponse:
    """我的频道列表。

    ⚠️ 路由顺序注意：本接口必须声明在 `/{channel_id}` **之前**，
    否则 `/channel/mine` 会先匹配到 `/{channel_id}`，
    被解析成 channel_id="mine" → 422（数字解析失败）。
    下面还有一条测试专门钉住这个顺序。
    """
    if user.role in (UserRole.DIRECTOR, UserRole.SUPER_DIRECTOR):
        stmt = (
            select(Channel)
            .where(Channel.director_id == user.id)
            .order_by(Channel.id.desc())
        )
    else:
        # 玩家：join channel_members 拿到自己加入的频道
        stmt = (
            select(Channel)
            .join(ChannelMember, ChannelMember.channel_id == Channel.id)
            .where(ChannelMember.user_id == user.id)
            .order_by(Channel.id.desc())
        )

    channels: Sequence[Channel] = (await session.execute(stmt)).scalars().all()
    items: List[ChannelOut] = []
    for channel in channels:
        online = len(_online_user_ids(channel.id))
        items.append(
            _to_channel_out(
                channel,
                player_count=await _player_count(session, channel.id),
                online_count=online,
            )
        )

    return ChannelListResponse(channels=items, total=len(items))


# ===========================================================================
# 加入频道
# ===========================================================================
@router.post(
    "/join",
    response_model=ChannelPlayOut,
    summary="加入频道（玩家）",
    description=(
        "凭 6 位邀请码加入频道（大小写不敏感），默认角色为 trader（交易者）。"
        "频道已结束、或你已在频道内时会失败。"
    ),
)
async def join_channel(
    payload: ChannelJoinRequest,
    user: CurrentUser,
    session: DbSession,
) -> ChannelPlayOut:
    """玩家用邀请码加入频道（设计文档 11.3）。

    :raises ChannelNotFoundError:   邀请码不存在
    :raises ChannelJoinFailedError: 频道已结束 / 你已在频道内 / 你是该频道导演
    """
    code = payload.invite_code  # schema 里已转大写去空格

    channel = (
        await session.execute(select(Channel).where(Channel.invite_code == code))
    ).scalars().first()
    if channel is None:
        # 提示里**回显玩家输入的码**，便于排查「抄错一位」这类问题；
        # 但绝不下发「是否存在前缀匹配」之类的信息（那会变成邀请码枚举预言机）
        raise ChannelNotFoundError(
            f"邀请码 {code} 不存在",
            detail={"invite_code": code},
        )

    # ---- 频道已结束 ----
    if channel.status == ChannelStatus.ENDED:
        raise ChannelJoinFailedError(
            "该频道已结束，无法加入",
            detail={"channel_id": channel.id, "status": channel.status.value},
        )

    # ---- 导演不能加入自己的频道 ----
    #    导演身份记在 channels.director_id，不进 channel_members（见 models/channel.py）。
    #    若放行，会出现同一人既是导演又是成员的混乱状态。
    if channel.director_id == user.id:
        raise ChannelJoinFailedError(
            "你是该频道的导演，无需加入",
            detail={"channel_id": channel.id},
        )

    # ---- 已在频道内 ----
    existing = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel.id,
                ChannelMember.user_id == user.id,
            )
        )
    ).scalars().first()
    if existing is not None:
        # ★ 兼容分支：他已经是成员，但可能**没钱包**（比如老数据、或钱包被手工删过）。
        #   这里补建一次，而不是直接抬错 —— 否则他会卡在一个“在频道里但花不了钱”
        #   的状态，而原因很难看出来（报错只说“你已在该频道内”）。
        #   ensure 是幂等的：有钱包时它什么都不做（**不会重置余额**，D4）。
        await ensure_channel_account(session, user.id, channel.id)
        await session.commit()
        raise ChannelJoinFailedError(
            "你已在该频道内",
            detail={
                "channel_id": channel.id,
                "role": existing.role.value
                if isinstance(existing.role, ChannelMemberRole)
                else str(existing.role),
            },
        )

    member = ChannelMember(
        channel_id=channel.id,
        user_id=user.id,
        # 默认交易者（用户要求）；显式传 spectator 则成为观察者（设计文档 11.7）
        role=payload.role or ChannelMemberRole.TRADER,
    )
    session.add(member)
    await session.flush()

    # ---- 钱包：加入成功即建账户（余额 = 频道初始资金）----
    # ★★ 这一步是「频道资金独立」的真正入口：
    #   没它的话，玩家能进频道但一下单就会去花**大厅的钱**。
    #   ★ ensure 而不是 create：**已存在就不动余额**（D4：再次进入保留余额）。
    #     因此“离开频道 → 再回来”拿到的是上次剩下的钱，而不是重新发一份。
    #   ★ initial_fund 不传 → ensure 内部去读 channel.initial_fund，
    #     保证“发多少钱”只有一个真源（导演建频道时设的那个值）。
    account = await ensure_channel_account(session, user.id, channel.id)
    await session.commit()

    logger.info(
        "玩家 %s 加入频道 %s（role=%s，钱包余额 %s）",
        user.id,
        channel.id,
        member.role,
        account.balance,
    )

    return _to_play_out(
        channel,
        member_role=member.role,
        player_count=await _player_count(session, channel.id),
        online_count=len(_online_user_ids(channel.id)),
    )


# ===========================================================================
# 我的频道账户（新）
# ===========================================================================
# ⚠️⚠️ 路径注册顺序很重要：本路由必须写在 `/{channel_id}` **之前**！
#    FastAPI 按注册顺序匹配；若 /{channel_id} 在前，
#    请求 `/api/channel/5/my_account` 仍然能命中（因为路径段数不同），
#    但若将来有人加一个不带子路径的驼峰路由，就会抢走匹配。
#    项目已有同类先例（api/position.py 的 /settlements 必须在 /{position_id} 前），
#    因此这里沿用同一习惯：**具体路径写在参数路径之前**。
@router.get(
    "/{channel_id}/my_account",
    response_model=ChannelAccountOut,
    summary="我在该频道的账户",
    description=(
        "返回当前用户在该频道的钱包（余额 / 是否冻结 / 占用保证金 / 权益 / 保证金率）。\n\n"
        "★ 与 `/api/position/list` 的区别：后者返回的是**大厅**账户汇总；\n"
        "本接口返回的是**该频道**的那一套，两者完全隔离（D3）。"
    ),
)
async def get_my_channel_account(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> ChannelAccountOut:
    """频道钱包 + 本频道持仓汇总（前端频道页的余额面板数据源）。

    :raises ChannelNotFoundError:  频道不存在
    :raises PermissionDeniedError: 不是该频道成员/导演/超管
    :raises AppException:          钱包不存在（数据不一致）
    """
    channel = await _get_channel_or_404(session, channel_id)
    await _require_channel_access(session, user, channel)

    # ★ 钱包不存在就报错（不自动建）：
    #   get_balance 会抛 CHANNEL_ACCOUNT_NOT_FOUND。
    #   ⚠️ 不要在这里“顺手 ensure 一下”—— 那会让“数据不一致”变成一件
    #      被静默处理掉的事（而且 ensure 会按 initial_fund 发钱）。
    #      正确修法是去查为什么他的钱包没了（迁移？清库？）。
    balance = await get_balance(session, user, channel_id)

    # 同一行取出来，避免再查一次（get_balance 内部刚查过）
    account = await get_channel_account(session, user.id, channel_id)

    # 只统计**本频道**的持仓（与余额同一个域）
    positions = await fetch_open_positions_in_scope(session, user.id, channel_id)
    margin = total_margin(positions)
    floating = total_unrealized_pnl(positions)
    equity = account_equity(user, positions, balance=balance)
    ratio = calc_margin_ratio(user, positions, balance=balance) if positions else None

    return ChannelAccountOut(
        channel_id=channel_id,
        balance=balance,
        # ★ 用**频道账户自己的** frozen，而不是 users.frozen：
        #   两套钱包各自的会话状态，不要互相借用（尽管目前无人写这一列）。
        frozen=bool(account.frozen) if account is not None else False,
        equity=equity,
        margin_used=margin,
        unrealized_pnl=floating,
        position_count=len(positions),
        margin_ratio=ratio,
        initial_fund=money(channel.initial_fund),
    )


# ===========================================================================
# 频道详情
# ===========================================================================
@router.get(
    "/{channel_id}",
    response_model=ChannelPlayOut,
    summary="频道详情",
    description="本频道成员 / 该频道导演 / 超级导演可查看。玩家视角的返回**不含邀请码**。",
)
async def get_channel(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> ChannelPlayOut:
    """频道详情。

    返回的是**玩家视角**（无邀请码）：
    即使调用者是导演，也请用 /api/channel/mine 拿含邀请码的列表
    —— 一个接口只承担一种视角，前端不必写两套分支。
    """
    channel = await _get_channel_or_404(session, channel_id)
    await _require_channel_access(session, user, channel)

    member = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel.id,
                ChannelMember.user_id == user.id,
            )
        )
    ).scalars().first()

    return _to_play_out(
        channel,
        member_role=member.role if member is not None else None,
        player_count=await _player_count(session, channel.id),
        online_count=len(_online_user_ids(channel.id)),
    )


# ===========================================================================
# 玩家列表
# ===========================================================================
@router.get(
    "/{channel_id}/players",
    response_model=ChannelPlayersResponse,
    summary="频道玩家列表",
    description=(
        "含余额、权益、浮动盈亏、占用保证金、持仓数、在线状态。"
        "按设计文档 11.7：观察者也能看他人**盈亏**，但看不到他人**持仓明细**。"
    ),
)
async def list_players(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> ChannelPlayersResponse:
    """频道玩家列表（导演控制台左侧面板的数据源）。"""
    channel = await _get_channel_or_404(session, channel_id)
    await _require_channel_access(session, user, channel)

    members = (
        await session.execute(
            select(ChannelMember).where(ChannelMember.channel_id == channel.id)
        )
    ).scalars().all()

    online_ids = _online_user_ids(channel.id)
    players: List[ChannelPlayerOut] = []

    for member in members:
        player = await session.get(User, member.user_id)
        if player is None:
            continue  # 账号已删（外键 CASCADE 正常已清理，防御性跳过）

        # 只统计**本频道**的持仓：频道账户是场景内的，不能把 Mode A 的仓也算进来
        positions = (
            await session.execute(
                select(Position).where(
                    Position.user_id == player.id,
                    Position.channel_id == channel.id,
                    Position.status == PositionStatus.OPEN,
                )
            )
        ).scalars().all()

        # ★★ 余额/权益都用**频道钱包**（频道资金独立）：
        #   旧实现读 `player.balance`（即 users.balance）—— 那是**大厅**的钱，
        #   而这一行是“这一场里的他”。导演看频道面板时要的是后者。
        #   ⚠️ 钱包可能不存在（老数据 / 手工删过）——这里**允许缺失**并退化为 0，
        #      而不是抛错把整个导演面板打成 500：导演面板要能罗列所有人，
        #      一个人缺数据不应该把整张表干掉。
        account = await get_channel_account(session, player.id, channel.id)
        channel_balance = money(account.balance) if account is not None else Decimal("0")

        players.append(
            ChannelPlayerOut(
                user_id=player.id,
                username=player.username,
                role=member.role,
                # 频道钱包余额（不是 users.balance）
                balance=channel_balance,
                # 权益也要用**同一个钱包**：account_equity 默认读 user.balance，
                # 不传 balance 的话这里会变成“频道持仓 + 大厅余额”的混合口径
                equity=account_equity(player, positions, balance=channel_balance),
                unrealized_pnl=total_unrealized_pnl(positions),
                margin_used=total_margin(positions),
                position_count=len(positions),
                is_online=player.id in online_ids,
                frozen=bool(player.frozen),
                joined_at=member.joined_at,
            )
        )

    # 排序：在线优先 → 权益从高到低。导演最关心的就是「谁在线、谁快爆了」。
    players.sort(key=lambda item: (not item.is_online, -float(item.equity)))

    return ChannelPlayersResponse(
        channel_id=channel.id,
        players=players,
        total=len(players),
        online_count=sum(1 for item in players if item.is_online),
    )


# ===========================================================================
# 频道新闻
# ===========================================================================
@router.get(
    "/{channel_id}/news",
    response_model=NewsListResponse,
    summary="频道新闻",
    description=(
        "按时间倒序返回该频道的新闻（导演公告 / 插针 / 事件）。\n\n"
        "⚠️ **只返回本频道的新闻**，不含 Mode A 全局新闻（channel_id 为 null 的那些）：\n"
        "Mode B/C 每个频道一套行情，把 Mode A 的新闻混进来会出现"
        "「新闻说数学崩了，但本频道数学还在涨」这种矛盾。"
    ),
)
async def list_news(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=NEWS_MAX_LIMIT, description="返回条数")] = NEWS_DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0, description="跳过条数")] = 0,
) -> NewsListResponse:
    """频道新闻列表（本步补齐的读取出口，见 schemas/news.py 文件头说明）。

    ★ 为什么需要登录与成员校验：
      新闻里含导演公告（可能含「某某今天要搞事」这种只给本班看的消息），
      不能凭 channel_id 就让人拉走 —— 频道 ID 是自增整数，猜得出来。
      因此复用与「频道详情」同一套权限矩阵（成员 / 该频道导演 / 超管）。
    """
    channel = await _get_channel_or_404(session, channel_id)
    await _require_channel_access(session, user, channel)

    stmt = (
        select(News)
        .where(News.channel_id == channel.id)
        # 按 ts 倒序（最新在前）。
        # ⚠️ ts 是**毫秒整数**而不是 DATETIME，同一毫秒内可能写入多条
        #    （一次事件会生成多条新闻，共用同一个 ts）——
        #    因此次键用 id 倒序，否则同一毫秒内的条目顺序会随数据库实现而变，
        #    表现为「刷新一下新闻顺序就换了」。
        .order_by(News.ts.desc(), News.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(stmt)).scalars().all()

    total = int(
        (
            await session.execute(
                select(func.count()).select_from(News).where(News.channel_id == channel.id)
            )
        ).scalar_one()
    )

    return NewsListResponse(
        items=[NewsOut.model_validate(row) for row in rows],
        count=len(rows),
        channel_id=channel.id,
        total=total,
    )


# ===========================================================================
# 离开频道
# ===========================================================================
@router.post(
    "/{channel_id}/leave",
    response_model=ChannelLeaveResponse,
    summary="离开频道",
    description=(
        "离开并把**本频道**的持仓全部平掉（其它频道与 Mode A 的仓位不受影响）。"
        "导演请使用 /api/director/end 结束频道，而不是离开。"
    ),
)
async def leave_channel(
    channel_id: int,
    user: CurrentUser,
    session: DbSession,
) -> ChannelLeaveResponse:
    """离开频道（设计文档 11.5 → 平仓 + 清理成员记录）。

    平仓顺序沿用强平的「亏损最大优先」：若一次平不完（例如异常中断），
    先平掉最拖后腿的仓，风险敞口最小。
    """
    channel = await _get_channel_or_404(session, channel_id)

    # 导演不能「离开」自己的频道，否则频道就变成无主孤儿了
    if channel.director_id == user.id:
        raise AppException(
            "你是该频道的导演，请使用「结束频道」而不是离开",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"channel_id": channel.id},
        )

    member = (
        await session.execute(
            select(ChannelMember).where(
                ChannelMember.channel_id == channel.id,
                ChannelMember.user_id == user.id,
            )
        )
    ).scalars().first()
    if member is None:
        raise PermissionDeniedError("你不在该频道内", detail={"channel_id": channel.id})

    # ---- 1. 平掉本频道全部未平仓持仓 ----
    positions = (
        await session.execute(
            select(Position).where(
                Position.user_id == user.id,
                Position.channel_id == channel.id,
                Position.status == PositionStatus.OPEN,
            )
        )
    ).scalars().all()

    closed_count = 0
    total_pnl = money(0)
    total_fee = money(0)
    for position in sort_by_loss_desc(positions):
        if not position.is_open:
            continue  # 前面几笔平仓可能已把它平掉（防御性）
        result = await close_position(session, user, position)
        closed_count += 1
        total_pnl = money(total_pnl + result.pnl)
        total_fee = money(total_fee + result.fee)

    # ---- 2. 删除成员记录（复合主键，直接删）----
    await session.execute(
        delete(ChannelMember).where(
            ChannelMember.channel_id == channel.id,
            ChannelMember.user_id == user.id,
        )
    )
    await session.flush()
    await session.commit()

    # ★★ 平仓后余额取的是**本频道钱包**（频道资金独立）：
    #   旧实现读 `user.balance`（= users.balance）——
    #   而平仓释放的保证金**回到的是频道钱包**（close_position 按 position.channel_id 路由），
    #   于是响应里的 balance_after 会是一个与本次平仓**毫无关系**的数
    #   （大厅的钱），前端要拿它显示“离开后你还有多少钱”就会显示错。
    #   ⚠️ 钱包行不因“离开”而删除（存档制 D4），所以这里直接读得出来。
    channel_balance = await get_balance(session, user, channel.id)

    logger.info(
        "玩家 %s 离开频道 %s：平仓 %d 笔，盈亏 %s，频道余额 %s",
        user.id,
        channel.id,
        closed_count,
        total_pnl,
        channel_balance,
    )

    return ChannelLeaveResponse(
        ok=True,
        channel_id=channel.id,
        closed_count=closed_count,
        total_pnl=total_pnl,
        total_fee=total_fee,
        balance_after=money(channel_balance),
        message=(
            f"已离开频道，平掉 {closed_count} 笔持仓"
            if closed_count
            else "已离开频道（无持仓需要平仓）"
        ),
    )


__all__ = [
    "router",
    "INVITE_ALPHABET",
    "INVITE_CODE_LENGTH",
    "NEWS_DEFAULT_LIMIT",
    "NEWS_MAX_LIMIT",
    "generate_invite_code",
]
