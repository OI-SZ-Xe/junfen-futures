# 文件路径: backend/app/services/leaderboard.py
# 用途: 排行榜计算 —— 资金排行与盈利排行（设计文档 16.7）。
#
# 设计说明
# ------------------------------------------------------------------
# 【谁不上榜（这是**已确认规则**，不是我的发明）】
#   文字版 4.3：导演是独立注册的账号……**导演不能上排行榜，不能参与交易**。
#   文字版 4.2：匿名玩家……**不能上排行榜**（注册玩家才能上）。
#   因此过滤条件是固定的两条：
#     1) role = 'player'（排除 director / super_director）
#     2) username IS NOT NULL（排除匿名玩家）
#   注意：这两个条件也顺带保证了「上榜者一定是注册的普通玩家」，
#   与文字版 4.3 的权限矩阵一致。
#
# 【两种排行的差别（需你确认的口径）】
#   设计文档 16.7 只写了 `/api/leaderboard/balance` 与 `/profit` 都返回 `{list}`，
#   没有定义「盈利」怎么算。若两者都按 users.balance 排序，
#   因为初始资金是固定的 100000，两个接口会给出**完全相同的名次**，毫无意义。
#   因此本实现取一个能真正区分的口径：
#     · balance 排行 = 当前账户余额（含浮盈未实现部分之外的已实现结果）
#     · profit  排行 = 已实现盈亏合计 = Σ(settlements.pnl − settlements.fee)
#   即「靠交易赚了多少」，不含分红等非交易收入，也不含未平仓浮盈。
#   ⚠️ 本条属于设计文档未定义的补充口径，已登记在 docs/08 的待确认清单（P12）。
#      若你想改成「余额 − 初始资金」或「含浮盈的实时权益」，只需改 _profit_rows()。
#
# 【统计起点：重置后盈利榜必须归零（本步新增）】
#   用户需求：「重置会清空排行榜和资金和负债，但不会清除成就」。
#   但账号重置**刻意保留结算单**（成就与战绩统计需要它们），
#   而盈利榜的口径恰恰是 Σ(结算单盈亏) —— 于是重置后资金榜变了、
#   **盈利榜却纹丝不动**，玩家会问「我重开了怎么榜上还有我」。
#
#   修法：`users.stats_reset_at` 记录最近一次重置时刻，
#   盈利榜只统计该时刻**之后**的结算单（见 _reset_cutoff_filter）。
#   效果：结算单历史保留（成就可用），盈利榜回到 0 —— 两边都不丢。
#
#   ⚠️ 两个容易写错的点（都踩过）：
#     1) 结算单的时间列是 **`settled_at`**，**不是 `created_at`** ——
#        `Settlement` 只继承 IdMixin，自己声明了 settled_at（见 models/settlement.py），
#        根本没有 created_at 列。写成 created_at 会在运行时报 AttributeError。
#     2) 过滤条件必须**逐用户**生效（拿该用户自己的 stats_reset_at 做基准），
#        因此要 join users 后在 WHERE 里比较，不能在外层统一用一个时间点。
#
# 【排行榜缓存】
#   core/redis.RedisKeys.leaderboard() 已定义 ZSet 缓存键，但**当前未启用**：
#   原因是盈亏要按 settlements 实时聚合，缓存写入点分散在平仓/强平/重置多处，
#   漏一个写入点就会导致榜单长期错误（且不报错）。
#   先保证正确性，等数据量上来（>1000 玩家）再加缓存并统一失效入口。

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import UserRole
from app.models.channel import ChannelAccount, ChannelMember
from app.models.settlement import Settlement
from app.models.user import User
from app.schemas.leaderboard import LeaderboardEntry, LeaderboardResponse
from app.services.wallet import get_channel_account

logger = logging.getLogger(__name__)

__all__ = [
    "SCOPE_BALANCE",
    "SCOPE_PROFIT",
    "LEADERBOARD_SCOPES",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "ANONYMOUS_DISPLAY_NAME",
    "normalize_scope",
    "display_name_for",
    "get_balance_leaderboard",
    "get_profit_leaderboard",
    "get_leaderboard",
    "get_channel_leaderboard",
]
# 排行维度
SCOPE_BALANCE: str = "balance"
SCOPE_PROFIT: str = "profit"
LEADERBOARD_SCOPES: Tuple[str, ...] = (SCOPE_BALANCE, SCOPE_PROFIT)

# 分页限制
DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 200

# 匿名玩家在榜单上的统一展示名（不暴露任何标识，避免击穿匿名性）
ANONYMOUS_DISPLAY_NAME: str = "匿名玩家"

#: 统计起点的哨兵值：`stats_reset_at` 为 NULL（从未重置）时用它。
# 选 1970-01-01 而不是 datetime.min：
#   · datetime.min 是 year 1，某些数据库方言的 DATETIME 范围不覆盖，
#     且序列化/驱动层处理最小值时偶有边界问题；
#   · 1970 是 Unix 纪元，任何真实结算单都必然晚于它，语义清晰。
# 用真正的 datetime（而不是字符串 '1970-01-01'）：与 DateTime 列比较时类型一致，
# SQLite 与 PostgreSQL 都不需要隐式转换，也不存在时区解释差异。
_STATS_EPOCH: datetime = datetime(1970, 1, 1)


# ===========================================================================
# 统计起点过滤（本步新增：重置后盈利榜归零）
# ===========================================================================
def _reset_cutoff_filter() -> Any:
    """盈利榜的「统计起点」过滤条件（逐用户生效）。

    等价 SQL：`settlements.settled_at > COALESCE(users.stats_reset_at, '1970-01-01')`

    ★ 两个必须写对的点：
      1) 时间列是 **`Settlement.settled_at`**，不是 `created_at`
         —— Settlement 没有 created_at 列（见文件头说明）。
      2) 基准取**每个用户自己的** `stats_reset_at`，因此调用方必须先 join users。
         若在外层统一套一个时间点，就会变成「按全局最后一次重置过滤所有人」，
         把别人的历史盈亏也一并抹掉 —— 那是错的。

    :return: SQLAlchemy 表达式，供 .where() 使用
    """
    return Settlement.settled_at > func.coalesce(User.stats_reset_at, _STATS_EPOCH)


def _profit_sum_expr() -> Any:
    """盈利合计表达式：Σ(pnl − fee)，NULL 时取 0。

    抽成函数是为了让「主查询」与「我的名次」两处**必然使用同一个表达式** ——
    它们若各写一遍，以后改口径（比如扣分红）就会漏改一处，
    表现为「榜上的数和我的名次对不上」。
    """
    return func.coalesce(func.sum(Settlement.pnl - Settlement.fee), 0)


# ===========================================================================
# 工具
# ===========================================================================
def normalize_scope(scope: str) -> str:
    """规范化排行维度。

    :raises ValueError: 未知维度
    """
    key = (scope or SCOPE_BALANCE).strip().lower()
    if key not in LEADERBOARD_SCOPES:
        raise ValueError(f"未知排行维度 {scope!r}，可选：balance / profit")
    return key


def display_name_for(user: User) -> str:
    """展示名：有用户名用用户名，否则统一为「匿名玩家」。"""
    return user.username or ANONYMOUS_DISPLAY_NAME


def _clamp_limit(limit: int) -> int:
    """把 limit 夹到 [1, MAX_LIMIT]，防止前端传 100000 把库拖垮。"""
    return max(1, min(int(limit), MAX_LIMIT))


def _build_entry(
    user: User,
    value: Decimal,
    rank: int,
    me_id: Optional[int],
) -> LeaderboardEntry:
    """把用户 + 数值 + 名次组装成一行。"""
    return LeaderboardEntry(
        rank=rank,
        user_id=user.id,
        username=user.username,
        display_name=display_name_for(user),
        role=user.role,
        value=value,
        is_me=(me_id is not None and user.id == me_id),
    )


def _eligible_condition() -> List[Any]:
    """上榜资格过滤条件（见文件头说明：仅注册的普通玩家）。"""
    return [
        User.role == UserRole.PLAYER,
        User.username.is_not(None),
    ]


# ===========================================================================
# 资金排行
# ===========================================================================
async def _balance_rows(
    session: AsyncSession,
    limit: int,
    offset: int,
) -> Tuple[List[Tuple[User, Decimal]], int]:
    """取资金排行的前 N 名 + 总人数。

    :return: ([(用户, 余额)], 上榜总人数)
    """
    # 总人数：用于分页 meta，不随 limit 变化
    total = int(
        (await session.execute(select(func.count()).select_from(User).where(*_eligible_condition()))).scalar() or 0
    )

    stmt = (
        select(User, User.balance)
        .where(*_eligible_condition())
        # 余额相同时按注册先后（id 升序）稳定排序，避免同一分数出现名次抖动
        .order_by(User.balance.desc(), User.id.asc())
        .limit(limit)
        .offset(offset)
    )
    rows = [(row[0], row[1]) for row in (await session.execute(stmt)).all()]
    return rows, total


# ===========================================================================
# 盈利排行
# ===========================================================================
async def _profit_rows(
    session: AsyncSession,
    limit: int,
    offset: int,
) -> Tuple[List[Tuple[User, Decimal]], int]:
    """取盈利排行的前 N 名 + 总人数。

    盈利 = Σ(settlements.pnl − settlements.fee)，且**只统计统计起点之后**的结算单
    （见文件头「统计起点」说明）。
    使用 LEFT JOIN：没有任何结算记录的上榜用户盈利为 0（而不是被排除），
    否则新注册玩家会从榜单上消失，看起来像「账号没生效」。
    ⚠️ 重置过的玩家同样留在榜上，只是盈利归 0 —— 这是刻意的：
       「清空排行榜」指的是**分数归零**，不是「把人踢下去」。
    """
    profit_expr = _profit_sum_expr()
    settled = (
        select(Settlement.user_id.label("user_id"), profit_expr.label("profit"))
        # join users 才能逐用户地跟自己的 stats_reset_at 比较（见 _reset_cutoff_filter）
        .join(User, User.id == Settlement.user_id)
        .where(_reset_cutoff_filter())
        .group_by(Settlement.user_id)
        .subquery()
    )

    # 总人数与资金榜一致（都是「有资格上榜的人」），保证两个榜单分页口径相同
    total = int(
        (await session.execute(select(func.count()).select_from(User).where(*_eligible_condition()))).scalar() or 0
    )

    stmt = (
        select(User, func.coalesce(settled.c.profit, 0))
        .outerjoin(settled, settled.c.user_id == User.id)
        .where(*_eligible_condition())
        .order_by(func.coalesce(settled.c.profit, 0).desc(), User.id.asc())
        .limit(limit)
        .offset(offset)
    )
    rows = [(row[0], row[1]) for row in (await session.execute(stmt)).all()]
    return rows, total


# ===========================================================================
# 通用入口
# ===========================================================================
async def get_leaderboard(
    session: AsyncSession,
    scope: str = SCOPE_BALANCE,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    me_id: Optional[int] = None,
) -> LeaderboardResponse:
    """取排行榜。

    :param session: 异步会话
    :param scope:   balance / profit
    :param limit:   返回条数，自动夹到 [1, MAX_LIMIT]
    :param offset:  跳过条数
    :param me_id:   当前登录用户 ID（用于标注 is_me 与补全自己的名次）
    :return: LeaderboardResponse

    「自己的名次」处理：
      若自己不在本页返回的区间内，会单独查询自己的数值并计算名次
      （名次 = 严格大于自己数值的人数 + 1），随响应一并返回。
      这样前端无需翻页就能显示「我的排名」。
    """
    key = normalize_scope(scope)
    safe_limit = _clamp_limit(limit)
    safe_offset = max(0, int(offset))

    if key == SCOPE_PROFIT:
        rows, total = await _profit_rows(session, safe_limit, safe_offset)
    else:
        rows, total = await _balance_rows(session, safe_limit, safe_offset)

    items = [
        _build_entry(user, Decimal(str(value)), safe_offset + index + 1, me_id)
        for index, (user, value) in enumerate(rows)
    ]

    me_entry: Optional[LeaderboardEntry] = None
    if me_id is not None:
        # 自己是否已在当前页
        me_entry = next((item for item in items if item.user_id == me_id), None)
        if me_entry is None:
            me_entry = await _find_me(session, key, me_id)

    return LeaderboardResponse(
        scope=key,
        items=items,
        count=len(items),
        me=me_entry,
        updated_at_ms=None,  # 实时查询，无需时间戳；接入缓存后再填
    )


async def _find_me(
    session: AsyncSession,
    scope: str,
    me_id: int,
) -> Optional[LeaderboardEntry]:
    """查询指定用户自己的数值与名次。

    :return: 该用户有上榜资格则返回其条目；是导演/匿名玩家则返回 None
    """
    user = (await session.execute(select(User).where(User.id == me_id))).scalars().first()
    if user is None:
        return None
    # 无资格上榜（导演 / 匿名）时明确返回 None，而不是给一个假名次
    if user.role != UserRole.PLAYER or user.username is None:
        return None

    if scope == SCOPE_BALANCE:
        value = Decimal(str(user.balance))
        better = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(User)
                    .where(*_eligible_condition())
                    .where(User.balance > user.balance)
                )
            ).scalar()
            or 0
        )
    else:
        profit_expr = _profit_sum_expr()
        value = Decimal(
            str(
                (
                    await session.execute(
                        select(profit_expr)
                        # 同主查询：join users + 统计起点过滤（两处口径必须完全一致，
                        # 否则会出现「榜上显示 500、我的名次却按 0 算」这种自相矛盾）
                        .join(User, User.id == Settlement.user_id)
                        .where(Settlement.user_id == me_id)
                        .where(_reset_cutoff_filter())
                    )
                ).scalar()
                or 0
            )
        )
        better = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(
                        select(Settlement.user_id, profit_expr.label("profit"))
                        .join(User, User.id == Settlement.user_id)
                        .where(_reset_cutoff_filter())
                        .group_by(Settlement.user_id)
                        .having(profit_expr > value)
                        .subquery()
                    )
                )
            ).scalar()
            or 0
        )

    return _build_entry(user, value, better + 1, me_id)


# ===========================================================================
# 便捷别名
# ===========================================================================
async def get_balance_leaderboard(
    session: AsyncSession,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    me_id: Optional[int] = None,
) -> LeaderboardResponse:
    """资金排行。"""
    return await get_leaderboard(session, SCOPE_BALANCE, limit, offset, me_id)


# ===========================================================================
# 频道榜（频道资金独立）
# ===========================================================================
async def get_channel_leaderboard(
    session: AsyncSession,
    channel_id: int,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    me_id: Optional[int] = None,
) -> LeaderboardResponse:
    """频道内的排行榜：按**频道钱包余额**（`channel_accounts.balance`）倒序。

    :param channel_id: 频道 ID
    :param me_id:      当前登录用户（用于标注 is_me 与补全自己的名次）
    :return: LeaderboardResponse（与全局榜**同一结构**，前端可复用同一组件）

    ★★ 与全局榜的三处差异（都是有意的）
      1) **数据源不同**：全局榜读 `users.balance`，频道榜读 `channel_accounts.balance`
         （用户拍板 D2：频道数据不参全局排行，有独立频道排行）。
         → 同一个人在两个榜上的排名**本来就应该不一样**。
      2) **入围范围不同**：只统计**本频道成员**（join channel_members）。
         没加入频道的人没有钱包行，也不可能出现在这里。
      3) **榜单起点不叠加重置逻辑**：全局盈利榜会按 `users.stats_reset_at`
         切割统计区间（“清空排行榜”），而那是 Mode A 的“重新开始”语义。
         频道是个**存档制**的沙盒（D4：再次进入保留余额），
         把大厅的重置时刻拿来当频道的统计起点会让频道余额与榜单矛盾。

    ★ 「谁有资格上榜」沿用了全局榜的规则（`role=player` 且 `username IS NOT NULL`）：
      即**导演与匿名玩家不上榜**（文字版 4.2 / 4.3）。
      ⚠️ 这是**把现有规则沿用到新场景**，而不是新发明一条规则；
         但它确实有一个可见后果：**匿名玩家在频道里也看不到自己**。
         若拍摄场景需要匿名玩家上榜，请告诉我 —— 那是一条新裁定（要开编号）。

    ★ 观察者（spectator）**会**上榜：他是本频道成员、也有钱包，
      只是不能下单（设计文档 11.7）。榜单排的是“手里有多少钱”，
      而不是“能不能交易”—— 把他排掉反而会让人以为“这个人不在频道里”。
    """
    safe_limit = _clamp_limit(limit)
    safe_offset = max(0, int(offset))

    # ---- 入围条件：本频道成员 + 全局上榜资格 ----
    member_ids = select(ChannelMember.user_id).where(ChannelMember.channel_id == channel_id)

    eligibility = [
        User.id.in_(member_ids),
        *_eligible_condition(),
    ]

    # ⚠️ 这里**不**统计“频道总人数”：
    #   `LeaderboardResponse` 里没有 total 字段（只有 count = 本次返回人数），
    #   多算一次 COUNT 只是白花一次查询。
    #   （全局榜里那个 total 变量也因此是个死变量 —— 那是它自己的问题，
    #     不在本轮修改范围；不在新代码里重复这个模式。）

    # ---- 名次列表 ----
    # ⚠️ 必须 `join ChannelAccount` 而不是 `outerjoin`：
    #   外连接会把“没钱包的成员”也带进来（余额为 NULL），
    #   而那种行是整个榜单里最难解释的东西（“他是 0 还是没数据？”）。
    #   频道榜的语义是“谁在这一场里有多少钱”，没钱包就不该在一场里。
    stmt = (
        select(User, ChannelAccount.balance)
        .join(ChannelAccount, ChannelAccount.user_id == User.id)
        .where(ChannelAccount.channel_id == channel_id)
        .where(*eligibility)
        # 余额相同时按注册先后（id 升序）稳定排序，与全局榜同一做法
        .order_by(ChannelAccount.balance.desc(), User.id.asc())
        .limit(safe_limit)
        .offset(safe_offset)
    )
    rows = [(row[0], row[1]) for row in (await session.execute(stmt)).all()]

    items = [
        _build_entry(user, Decimal(str(value or 0)), safe_offset + index + 1, me_id)
        for index, (user, value) in enumerate(rows)
    ]

    me_entry: Optional[LeaderboardEntry] = None
    if me_id is not None:
        me_entry = next((item for item in items if item.user_id == me_id), None)
        if me_entry is None:
            me_entry = await _find_me_in_channel(session, channel_id, me_id)

    return LeaderboardResponse(
        # scope 固定为 balance：频道榜的口径就是“频道钱包余额”（见函数说明 3）
        scope=SCOPE_BALANCE,
        items=items,
        count=len(items),
        me=me_entry,
        updated_at_ms=None,
    )


async def _find_me_in_channel(
    session: AsyncSession,
    channel_id: int,
    me_id: int,
) -> Optional[LeaderboardEntry]:
    """查“我”在频道榜上的名次（不在当前页时用）。

    :return: 有资格上榜则返回条目；不是本频道成员 / 无上榜资格 / 无钱包 → None

    ★ 名次 = **严格大于自己余额的人数 + 1**，与全局榜同一算法。
      两处必须同算法，否则会出现“我明明比榜上第 5 名多 100 块，却显示第 9 名”。
    """
    account = await get_channel_account(session, me_id, channel_id)
    if account is None:
        return None  # 不是本频道成员（或钱包被删）——明确返回 None，不给假名次

    user = (await session.execute(select(User).where(User.id == me_id))).scalars().first()
    if user is None:
        return None
    if user.role != UserRole.PLAYER or user.username is None:
        return None

    value = Decimal(str(account.balance or 0))
    member_ids = select(ChannelMember.user_id).where(ChannelMember.channel_id == channel_id)
    better = int(
        (
            await session.execute(
                select(func.count())
                .select_from(User)
                .join(ChannelAccount, ChannelAccount.user_id == User.id)
                .where(ChannelAccount.channel_id == channel_id)
                .where(ChannelAccount.balance > account.balance)
                .where(User.id.in_(member_ids))
                .where(*_eligible_condition())
            )
        ).scalar()
        or 0
    )

    return _build_entry(user, value, better + 1, me_id)


async def get_profit_leaderboard(
    session: AsyncSession,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    me_id: Optional[int] = None,
) -> LeaderboardResponse:
    """盈利排行。"""
    return await get_leaderboard(session, SCOPE_PROFIT, limit, offset, me_id)
