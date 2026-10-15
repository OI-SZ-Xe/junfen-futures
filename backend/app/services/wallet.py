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
#   4) ★★【并发】「读余额 → 判断够不够 → 扣款」这三步**必须**用
#      `deduct_balance`（或先 `lock_wallet_row`），不能自己读一下再 `add_balance`。
#      原因：两个标签页同时下单时，两个事务会读到**同一个旧余额**，
#      各自判定“够”，然后都扣 —— 余额被扣两次（超扣）。
#      详见 `deduct_balance` / `lock_wallet_row` 的说明。
#      · `add_balance` 已改为**原子算术**（单条 UPDATE），不再丢更新；
#      · `deduct_balance` = 原子 + 守卫（`balance >= 金额` 写进 WHERE）；
#      · `lock_wallet_row` = 再做一层行锁，让**判断所依赖的其它数据**
#        （杠杆档位、纯资金）也不会基于旧余额算出来。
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
    "deduct_balance",
    "lock_wallet_row",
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
    :raises AppException: 频道钱包不存在 / 用户行不存在（数据不一致）

    ★★ 为什么一定要返回新余额：
      频道域下 `user.balance` 是 Mode A 的钱 —— 写完之后去读它，
      会得到一个合法但不是本域的数字。返回新余额让调用方**没机会**读错。
      （日志、审计、响应体里的 `balance_after` 都应使用本返回值。）

    ⚠️ 本函数**不阻止**余额变负：爆仓时亏损可能超过保证金，
       这正是「资不抵债 / 上天台」的触发路径（见 services/liquidation）。
       想要求“不得为负”的调用方请改用 `deduct_balance`（带守卫的扣款）。

    ★★ 【并发安全 2026-10-14】本条是**真正的修复**，请先读完再改：
      旧实现是 `user.balance = money(user.balance + delta)` ——
      在 Python 里做「读—算—写」。两个标签页/两台设备同时下单时：
        两个事务都读到 100000 → 都算成 95000 → 都写 95000
        ⇒ **其中一笔扣款凭空消失**（经典 lost update）。
      现在改成**一条原子 UPDATE**：`SET balance = balance + :delta`，
      算术交给数据库做 —— 两个并发事务会被行锁串行化，两笔都算得进。
      这不止修复「扣款丢失」，也修复了**加钱丢失**
      （分红 / 平仓回款 / 贷款入账同为读—算—写，同样会丢）。

    ★ 为何不依赖 `SELECT ... FOR UPDATE` 就以为安全：
      行锁需要调用方**先锁再读**，而本函数可能被任何地方调用。
      把「原子性」做进这一层，调用方就不用记这件事。
      （`lock_wallet_row` 仍然有用 —— 它保证「读余额 → 校验 → 扣款」
        这整段序列在 PG 上被串行化，见那里的说明。）
    """
    delta = money(amount)
    result = await _apply_delta(session, user, delta, channel_id, guard=None)
    if result is None:  # pragma: no cover - 只可能是行已被删除（数据不一致）
        raise AppException(
            "钱包行不存在，无法入账（数据不一致）",
            code=ErrorCode.INTERNAL_ERROR,
            status_code=500,
            detail={"user_id": user.id, "channel_id": channel_id},
        )
    return result


async def deduct_balance(
    session: AsyncSession,
    user: User,
    amount: Decimal,
    channel_id: Optional[int] = None,
) -> Decimal:
    """**带守卫的原子扣款**：余额不足则**一分钱也不扣**并报错。

    :param amount: 要扣的金额（**必须为正**；负数请调 `add_balance`）
    :return: 扣款后的新余额

    :raises ValueError: `amount` 不是正数（编程错误，早报早好）
    :raises InsufficientWalletBalanceError: 余额不足（或行不存在）

    ★★ 它修的是什么（与 `add_balance` 的分工）
      `place_order` / `repay` 这类流程是「**读余额 → 判断够不够 → 扣款**」：
        两个并发请求都读到 100000 → 都需要 60000 → 都判定“够”
        → 都扣 60000 → 余额 **-20000**（超扣！）。
      即使把写改成原子算术，也拦不住这个：两个事务各自看到的是**同一个旧余额**。
      正确做法是把「够不够」变成**扣款语句自己的条件**：
        `UPDATE ... SET balance = balance - :amt WHERE id = ? AND balance >= :amt`
      这条语句的 WHERE 由数据库在**行锁内部**求值：
        · PostgreSQL（READ COMMITTED）下，后到的事务会等前者提交，
          然后**重新求值** WHERE（EvalPlanQual）→ 看到已扣的新余额 → 影响 0 行；
        · SQLite 下写入本就串行，同理。
      于是「行数 = 0」就直接意味着“钱不够”，不再有竞态窗口。

    ★ 为何它也解决 SQLite 下 `FOR UPDATE` 失效的问题：
      SQLite **不支持** `SELECT ... FOR UPDATE`（SQLAlchemy 会静默去掉它，不报错），
      所以行锁在开发/测试环境是**不生效**的。而条件扣款不依赖任何锁特性 ——
      它是本修复里**唯一一种在两种数据库上都成立**的机制，也是测试真正验证到的机制。
    """
    value = money(amount)
    if value <= 0:
        raise ValueError(f"deduct_balance 的金额必须为正，收到 {value}（需要加钱请用 add_balance）")

    result = await _apply_delta(session, user, -value, channel_id, guard=value)
    if result is None:
        # 两种可能：余额不足（正常业务分支）或行不存在（数据不一致）。
        # 把**当前余额**一并报出来 —— 否则排查时只能猜“到底差多少”。
        current = await get_balance(session, user, channel_id)
        raise InsufficientWalletBalanceError(
            f"余额不足：需要 {value}，当前 {current}",
            channel_id=channel_id,
            available=float(current),
            required=float(value),
        )
    return result


async def _apply_delta(
    session: AsyncSession,
    user: User,
    delta: Decimal,
    channel_id: Optional[int],
    *,
    guard: Optional[Decimal],
) -> Optional[Decimal]:
    """**原子**增减余额的内部实现（单条 UPDATE），返回新余额。

    :param delta: 变动量（可负）
    :param guard: 非 None 时要求 `balance >= guard` 才执行（不够则返回 None）
    :return: 新余额；`None` = 守卫不满足或钱包行不存在

    ★ 为何要把「这条 UPDATE 的算术」而不是「Python 里的加减」交给数据库：
      并发下 Python 的读—算—写会互相覆盖（见 `add_balance` 的说明）。

    ★ 为何更新后还要一条 SELECT：
      要返回“新余额”，而 UPDATE 本身不告诉我们结果值。
      在同一个事务里紧跟一条 SELECT 能读到本次写入后的值（读自己的写）。
      （不用 `RETURNING` 是为了兼容 SQLite —— 它需要 3.35+ 才支持，
       而 aiosqlite 自带的版本不受本项目控制。）

    ★ 为何要把读回来的值写回 ORM 对象：
      `synchronize_session=False` 下 SQLAlchemy 不会自动同步身份映射里的对象，
      而调用方（API 层）后续会调 `get_balance()`，Mode A 分支返回的正是
      `user.balance` —— 不同步的话它会返回**扣款前**的旧值，
      接口响应里的 `balance_after` 就变成错的了（静默、且看起来很正常）。
    """
    # 保证待插入的钱包行已经落到事务里（否则 UPDATE 影响 0 行 ——
    # 而 autoflush=False，SQLAlchemy 不会自己替我们 flush）。
    await session.flush()

    from sqlalchemy import update

    if channel_id is None:
        stmt = (
            update(User)
            .where(User.id == user.id)
            .values(balance=User.balance + delta)
            .execution_options(synchronize_session=False)
        )
        if guard is not None:
            stmt = stmt.where(User.balance >= guard)
        result = await session.execute(stmt)
        if not _rowcount_ok(result.rowcount):
            return None
        new_value = (
            await session.execute(select(User.balance).where(User.id == user.id))
        ).scalar_one()
        # 同步身份映射（见上方第 3 条说明）
        user.balance = money(new_value)
        return money(new_value)

    account = await get_channel_account(session, user.id, channel_id)
    if account is None:
        raise AppException(
            f"你在频道 {channel_id} 没有账户（数据不一致）",
            code=ErrorCode.CHANNEL_ACCOUNT_NOT_FOUND,
            status_code=409,
            detail={"channel_id": channel_id, "user_id": user.id},
        )
    stmt = (
        update(ChannelAccount)
        .where(ChannelAccount.id == account.id)
        .values(balance=ChannelAccount.balance + delta)
        .execution_options(synchronize_session=False)
    )
    if guard is not None:
        stmt = stmt.where(ChannelAccount.balance >= guard)
    result = await session.execute(stmt)
    if not _rowcount_ok(result.rowcount):
        return None
    new_value = (
        await session.execute(
            select(ChannelAccount.balance).where(ChannelAccount.id == account.id)
        )
    ).scalar_one()
    account.balance = money(new_value)
    return money(new_value)


def _rowcount_ok(rowcount: Optional[int]) -> bool:
    """判断一条 UPDATE 是否**确实影响了一行**。

    ⚠️ 某些驱动会返回 `None` 或 `-1`（“未知”）。那种情况下不能当成 0，
       也不能盲目当成 1：
         · 对**扣款**（带守卫）而言，当成 1 = 可能超扣 → 必须**当成失败**；
         · 对**入账**而言，当成 0 = 把钱吞了 → 也会报错。
       两边都取“失败”是唯一安全的方向（宁可拒绝交易，不可静默算错钱）。
      本项目实际用到的 asyncpg 与 aiosqlite 都会给出真实行数，
      这里只是不让“驱动差异”变成一个静默的错账。
    """
    return rowcount is not None and int(rowcount) > 0


# ===========================================================================
# 并发安全：行锁（SELECT ... FOR UPDATE）
# ===========================================================================
async def lock_wallet_row(
    session: AsyncSession,
    user: User,
    channel_id: Optional[int] = None,
) -> None:
    """锁住「用户行 +（频道域下的）钱包行」，把整段“读—校验—写”串行化。

    :param channel_id: None = 只锁 users 行（Mode A）；数字 = 再锁该频道钱包行

    ★★ 为什么不靠 `deduct_balance` 的守卫就够了：
      守卫能保证「不会超扣」，但**拦不住用旧余额做的判断**。例如：
        · 杠杆档位上限是由**纯资金**决定的（services/trade.get_pure_capital）——
          两个并发请求都按“余额 10 万”算出可用 100 倍，各自开仓；
          最终余额只够一个仓，但**两个仓都已经建好了**（都在档位允许范围内）；
        · “开仓即爆”预检用的也是那一刻的余额。
      行锁让这些判断在同一时刻只有一个人在做，第二个请求拿到的是**已更新**的余额。

    ★★ 锁的顺序是固定的：**先 users，再 channel_accounts**。
      固定顺序是为了避免死锁（Two-Phase Locking 下，不同顺序加锁必然存在环形等待）。
      本函数是唯一入口，所以调用方不会各自发明顺序。
      同一用户的所有资金操作因此变成**串行**的 —— 对“两个标签页”正是想要的效果。

    ⚠️ **SQLite 上它是空操作**（不是不生效、是它本来就不支持行锁）：
       SQLAlchemy 的 SQLite 方言对 `with_for_update()` **静默忽略**，不报错。
       所以：
         · 开发/测试环境里，“不超扣”靠的是 `deduct_balance` 的条件 UPDATE；
         · 生产（PostgreSQL）上两层都在。
       不要写“用 SQLite 测过并发就一定没问题” —— 那两者能验证到的东西不同。

    ⚠️ 必须在**本流程第一次改余额之前**调用：
       它会用数据库里的当前值刷新身份映射（populate_existing），
       若之前已有未 flush 的余额改动，会被覆盖掉。

    ★★ 【为什么要先 `flush()` 再锁】—— 这里踩过一次，写下来避免重踩：
      第一版的实现直接 `select(...).with_for_update().execution_options(
      populate_existing=True)`，而 `populate_existing` 会把对象属性
      **从数据库重新赋值**。问题在于 `autoflush=False`（本项目刻意设的），
      SELECT 之前**不会**自动 flush —— 于是会话里“已改但未落库”的余额
      会被数据库里的旧值**静默盖掉**。
      实测后果：三个 `test_trade.py` 用例变红（它们直接写 `user.balance = 10`
      然后跑下单，期待“余额不足”），而下单却拿到了 100000 —— 看起来像业务逻辑坏了，
      实际是“锁把调用方的意图洗掉了”。
      修法：锁之前先 `flush()`，让待改的余额落到事务里，
      这样 `populate_existing` 读到的就是**调用方刚写的值**（同一事务内可见自己的写）。
      这比“去改测试”正确 —— 那是把实现的尖角藏起来。
    """
    # ★ 先把待处理的写入落库（见上方说明；autoflush=False 不会替我们做）
    await session.flush()

    # ---- 1. users 行 ----
    stmt = (
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked = (await session.execute(stmt)).scalars().first()
    if locked is None:  # pragma: no cover - 用户不可能不存在
        raise AppException(
            "用户行不存在（数据不一致）",
            code=ErrorCode.INTERNAL_ERROR,
            status_code=500,
            detail={"user_id": user.id},
        )
    # ★ 把权威值同步回调用方持有的对象：
    #   生产路径里 `locked is user`（同一请求会话），但在测试或跨会话调用时
    #   可能是两个不同实例 —— 不同步的话调用方读到的还是旧余额。
    if locked is not user:
        user.balance = money(locked.balance)

    # ---- 2. 频道钱包行（按固定顺序，见上方说明）----
    if channel_id is None:
        return

    account_stmt = (
        select(ChannelAccount)
        .where(
            ChannelAccount.user_id == user.id,
            ChannelAccount.channel_id == int(channel_id),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await session.execute(account_stmt)
    # 钱包不存在**不在这里报错**：错误语义由调用方决定
    # （`get_balance` / `_apply_delta` 都会给出 CHANNEL_ACCOUNT_NOT_FOUND，
    #   那里拿得到 user_id/channel_id，报得更清楚）。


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
