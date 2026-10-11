# 文件路径: backend/app/services/wallet.py
# 用途: **钱包抽象层** —— Mode A 与频道内两套并行钱包的唯一读写入口。
#
# ★★ 这个文件为什么存在
# ------------------------------------------------------------------
#   改造前，全系统只有 `users.balance` 一个钱包：进频道玩一轮，
#   回大厅就发现余额被频道里的事改了。而 Mode A（交易大厅）与频道是
#   **两套并行的玩法**，必须各有各的账：
#
#     | 项       | Mode A            | 频道内                          |
#     |----------|-------------------|---------------------------------|
#     | 余额来源 | users.balance     | channel_accounts.balance        |
#     | 持仓筛选 | channel_id IS NULL| channel_id = 该频道              |
#     | 初始资金 | 100000 固定       | channels.initial_fund（导演可改）|
#
#   于是所有涉及余额的读写都要**知道自己在哪个域**。如果让业务代码各自
#   写 `if channel_id is None: user.balance += x else: ...`，那么
#   30 多个调用点就会有 30 多份判断 —— 漏一处就是「钱加到了另一个钱包里」，
#   而且**不会报错**（两边都是合法数字，只是进错了账）。
#   因此把「域 → 钱包」的映射收在这一个文件里。
#
# ★★ 统一约定（调用方必须遵守）
# ------------------------------------------------------------------
#   1) `channel_id=None`   → **Mode A**（读写 `users.balance`）
#      `channel_id=<int>`  → 该频道（读写 `channel_accounts.balance`）
#      没有「全部」这个概念 —— 钱包永远属于某一个域。
#
#   2) 写操作（set/add）**返回该钱包的新余额**。
#      ⚠️ **不要写完之后再去读 `user.balance`** —— 在频道域下那是 Mode A 的余额，
#         会得到一个“看起来正常但完全不对”的数字（例如日志里余额永远是 10 万）。
#         本模块把新余额作为返回值，就是为了让这件事**不必靠记忆**。
#
#   3) 只 flush，不 commit —— 与 services/trade、services/position 一致，
#      事务边界由调用方（API / 定时任务）掌握。否则「爆仓强平」这类多步操作
#      会出现“平了仓却没记结算”的中间态。
#
# ★★ 本模块**不做**的事（刻意的边界）
# ------------------------------------------------------------------
#   · 不做权限校验（谁能操作这个钱包是 API 层的事）
#   · 不做金额合法性校验（负数由业务层判断；本系统允许余额短暂为负，
#     因为爆仓损失可能超过保证金，见 services/liquidation）
#   · 不写审计日志（各业务自己写，它们的 action 名与 detail 各不相同）

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, ErrorCode
from app.models.channel import Channel, ChannelAccount
from app.models.user import User
# money()：与 services/trade / position 用的是**同一个函数**（trade 从 position 导入）。
# ⚠️ 不要在本地再写一份量化逻辑 —— 那就会出现「同一个量两套口径」，
#    改一处漏一处（本项目已有的 S7 教训）。
from app.services.position import money

__all__ = [
    "get_channel_account",
    "get_balance",
    "set_balance",
    "add_balance",
    "ensure_channel_account",
    "InsufficientWalletBalanceError",
]


# ===========================================================================
# 异常
# ===========================================================================
class InsufficientWalletBalanceError(AppException):
    """钱包余额不足（扣款后会是负数）。

    ★ 为什么不复用 `InsufficientBalanceError`（core/exceptions.py 里那个）：
      那个是**对外**的错误码（`INSUFFICIENT_BALANCE`），前端按它显示
      「余额不足，请先还款」这类文案，语义是「玩家钱不够下单」。
      而本类是**内部**的资金守卫：区分的是「哪个钱包」，且已经带了
      足够的 detail（channel_id / available / required）供日志与测试断言。
      两者混用会让「频道钱包不足」在界面上显示成 Mode A 的提示。

      实际上目前业务路径都已在调用前做过校验（trade 的第 8 步），
      本异常是**最后一道**防线：万一将来有人漏了校验，
      这里会给出明确的错误，而不是让余额静默变成负数。
    """

    code: str = ErrorCode.INSUFFICIENT_BALANCE
    message: str = "余额不足"

    def __init__(
        self,
        message: str = "余额不足",
        *,
        channel_id: Optional[int] = None,
        available: Optional[float] = None,
        required: Optional[float] = None,
    ) -> None:
        super().__init__(
            message,
            detail={
                "channel_id": channel_id,
                "available": available,
                "required": required,
            },
        )


# ===========================================================================
# 读
# ===========================================================================
async def get_channel_account(
    session: AsyncSession,
    user_id: int,
    channel_id: int,
) -> Optional[ChannelAccount]:
    """取某个频道钱包（不存在返回 None）。

    ★ 返回 None 而不是抛异常：`ensure_channel_account` 需要用它做
      「不存在则创建」的判断；而 `get_balance` 需要把 None 当成错误。
      两种需求在同一个查询上，因此这里返回 Optional，把语义留给调用方。
    """
    result = await session.execute(
        select(ChannelAccount).where(
            ChannelAccount.user_id == user_id,
            ChannelAccount.channel_id == channel_id,
        )
    )
    return result.scalars().first()


async def get_balance(
    session: AsyncSession,
    user: User,
    channel_id: Optional[int] = None,
) -> Decimal:
    """读余额。

    :param user:       用户 ORM 对象（Mode A 直接读它的 balance，不做额外查询）
    :param channel_id: None = Mode A；数字 = 该频道
    :return: 量化后的余额

    :raises AppException: 频道钱包不存在（`CHANNEL_ACCOUNT_NOT_FOUND`）

    ★ 为什么频道钱包不存在时要**报错**而不是返回 0 或自动创建：
      · 返回 0 → 玩家会发现「我的钱没了」，但没有任何解释（最坏的一种）；
      · 自动创建 → 会按 initial_fund 白送一笔钱（更坏：静默的凭空造钱）。
      这两种都属于「用错误的数据继续跑」，比直接失败危险得多。
      正确做法是把数据不一致暴露出来 —— 正常流程下加入频道时
      （api/channel.join_channel）一定会建钱包，所以走到这里说明
      有别的代码路径绕过了它，那正是需要被发现的 bug。
    """
    if channel_id is None:
        return money(user.balance)

    account = await get_channel_account(session, user.id, channel_id)
    if account is None:
        raise AppException(
            f"你在频道 {channel_id} 没有账户（数据不一致）",
            code=ErrorCode.CHANNEL_ACCOUNT_NOT_FOUND,
            status_code=409,  # Conflict：资源状态与预期不符，不是请求格式问题
            detail={"channel_id": channel_id, "user_id": user.id},
        )
    return money(account.balance)


# ===========================================================================
# 写
# ===========================================================================
async def set_balance(
    session: AsyncSession,
    user: User,
    amount: Decimal,
    channel_id: Optional[int] = None,
) -> Decimal:
    """**直接设置**余额（用于重置、导演改余额这类“覆盖式”操作）。

    :return: 设置后的余额
    :raises AppException: 频道钱包不存在

    ⚠️ 日常的资金流动请用 `add_balance`（增减）而不是本函数 ——
       「设置成某个值」隐含了“我知道当前是多少”，而并发下那个假设会失效。
       本函数只服务于**确实要覆盖**的场景（账号重置、导演微调）。
    """
    value = money(amount)

    if channel_id is None:
        user.balance = value
        return value

    account = await get_channel_account(session, user.id, channel_id)
    if account is None:
        raise AppException(
            f"你在频道 {channel_id} 没有账户（数据不一致）",
            code=ErrorCode.CHANNEL_ACCOUNT_NOT_FOUND,
            status_code=409,
            detail={"channel_id": channel_id, "user_id": user.id},
        )
    account.balance = value
    return value


async def add_balance(
    session: AsyncSession,
    user: User,
    amount: Decimal,
    channel_id: Optional[int] = None,
) -> Decimal:
    """增减余额（`amount` 可为负 = 扣款）。

    :return: **该钱包**的新余额
    :raises AppException: 频道钱包不存在

    ★★ 为什么一定要返回新余额：
      频道域下 `user.balance` 是 Mode A 的钱 —— 写完之后去读它，
      会得到一个合法但不是本域的数字。返回新余额让调用方**没机会**读错。
      （日志、审计、响应体里的 `balance_after` 都应使用本返回值。）

    ⚠️ 本函数**不阻止**余额变负：爆仓时亏损可能超过保证金，
       这正是「资不抵债 / 上天台」的触发路径（见 services/liquidation）。
       想要求“不得为负”的调用方，请在调用前自己校验余额。
    """
    delta = money(amount)

    if channel_id is None:
        user.balance = money(money(user.balance) + delta)
        return money(user.balance)

    account = await get_channel_account(session, user.id, channel_id)
    if account is None:
        raise AppException(
            f"你在频道 {channel_id} 没有账户（数据不一致）",
            code=ErrorCode.CHANNEL_ACCOUNT_NOT_FOUND,
            status_code=409,
            detail={"channel_id": channel_id, "user_id": user.id},
        )
    account.balance = money(money(account.balance) + delta)
    return money(account.balance)


# ===========================================================================
# 频道钱包的创建（加入频道时调用）
# ===========================================================================
def _insert_for_dialect(session: AsyncSession):  # noqa: ANN201 - 返回方言 insert 构造器
    """按当前方言返回 `insert` 实现（与 scripts/seed_data.py 同一做法）。

    ★ 为什么必须按方言选：
      `sqlalchemy.dialects.sqlite.insert()` 用 PostgreSQL 方言编译会直接抛
      `AttributeError: 'OnConflictDoUpdate' object has no attribute 'constraint_target'`。
      测试跑在 SQLite、生产跑在 PostgreSQL，两边都要能用。
    """
    try:
        dialect = session.bind.dialect.name if session.bind is not None else "postgresql"
    except Exception:  # pragma: no cover - 极端情况下拿不到方言，按生产默认走
        dialect = "postgresql"
    return sqlite_insert if dialect == "sqlite" else pg_insert


async def ensure_channel_account(
    session: AsyncSession,
    user_id: int,
    channel_id: int,
    initial_fund: Optional[Decimal] = None,
) -> ChannelAccount:
    """**确保**频道钱包存在：不存在则以 initial_fund 创建，已存在则原样返回。

    :param initial_fund: 初始余额；None 表示去读 `channels.initial_fund`
    :return: 该用户的频道钱包（新创建或已存在的）
    :raises AppException: 频道不存在

    ★★★ 为什么是「ensure」而不是「create」——这是 D4（再次进入保留余额）的实现点：
      玩家离开频道再回来，必须**拿到原来那笔钱**，而不是重新发一份 10 万。
      因此本函数**绝不修改已存在账户的余额**，只负责“第一次给钱”。
      `reset_channel_data.py` 清库后重建也是这条路径（先删账户行 → 再加入 → 重新发放）。

    ★ 并发/重复调用的处理（用 ON CONFLICT DO NOTHING）：
      同一个人快速点两次「加入」、或者 WS 重连触发了兜底调用时，
      两次都会走到这里。用 `ON CONFLICT DO NOTHING` + 回查：
        · 第一次插入成功 → 返回新建的账户；
        · 第二次什么都不做 → 回查到第一次那条（**余额不被重置**）。
      这样「重复调用」天然幂等，且不依赖调用方先去重。
    """
    # ---- 1. 已存在就直接返回（不动余额 —— D4 的关键）----
    existing = await get_channel_account(session, user_id, channel_id)
    if existing is not None:
        return existing

    # ---- 2. 确定初始资金 ----
    if initial_fund is None:
        channel = await session.get(Channel, channel_id)
        if channel is None:
            raise AppException(
                f"频道 {channel_id} 不存在",
                code=ErrorCode.CHANNEL_NOT_FOUND,
                status_code=404,
                detail={"channel_id": channel_id},
            )
        fund = money(channel.initial_fund)
    else:
        fund = money(initial_fund)

    # ---- 3. 插入（冲突则忽略）----
    insert = _insert_for_dialect(session)
    stmt = (
        insert(ChannelAccount)
        .values(user_id=user_id, channel_id=channel_id, balance=fund, frozen=False)
        # ⚠️ 冲突目标是**复合唯一约束** `uq_channel_accounts_user_id`：
        #    必须显式写 index_elements（而不是 ORM 对象上的某个字段），
        #    否则 PostgreSQL 无法确定要针对哪个唯一索引来判定“冲突”。
        .on_conflict_do_nothing(index_elements=["user_id", "channel_id"])
    )
    await session.execute(stmt)
    await session.flush()

    # ---- 4. 回查（拿到的可能是本次插入的，也可能是别人先插的）----
    account = await get_channel_account(session, user_id, channel_id)
    if account is None:  # pragma: no cover - 只有在并发删除时才会发生
        raise AppException(
            f"频道 {channel_id} 账户创建失败",
            code=ErrorCode.INTERNAL_ERROR,
            status_code=500,
            detail={"channel_id": channel_id, "user_id": user_id},
        )
    return account
