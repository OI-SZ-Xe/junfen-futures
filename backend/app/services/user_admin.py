# 文件路径: backend/app/services/user_admin.py
# 用途: 超管后台的**用户销毁与资金调整**服务层（P25）。
#
# 设计说明
# ------------------------------------------------------------------
# 【一、为什么要一个服务层，而不是把代码写在 api/admin.py 里】
#   因为「删用户」不是一句 DELETE：
#     · 它要按 DDL 的 ON DELETE 规则处理 10 张关联表（CASCADE / SET NULL）；
#     · 它要在删除**之前**算清楚“会连带删掉什么”（提示、审计、返回值都要这些数）；
#     · 它还要能被「单删」与「批量删」两条路径共用 —— 否则批量那条会慢慢
#       长出一套自己的删除逻辑（docs/09 S8：同一个量两套口径）。
#   放在服务层后，api/admin.py 只管鉴权、校验与响应拼装。
#
# 【二、★★ 为什么显式删除关联数据，而不是“靠外键 CASCADE 自动清理”】
#
#   需求原文是「硬删（依赖外键 CASCADE 自动清理关联数据）」。
#   本模块**仍然是硬删**（真的 DELETE 用户行，不是软删/标记），但关联数据的清理
#   改成了**显式执行**，理由是实测出来的：
#
#     开发与测试环境用的是 **SQLite**（`sqlite+aiosqlite`），而 SQLite 的
#     外键约束**默认是关闭的**（`PRAGMA foreign_keys` 默认为 OFF，
#     除非编译时打开 `SQLITE_DEFAULT_FOREIGN_KEYS`）。
#     本仓库里**没有任何地方**设置过这个 pragma（已全仓搜索确认）。
#
#     后果：在 SQLite 上删一个用户，`positions` / `orders` / `trades` /
#     `settlements` / `loans` / `channel_accounts` 等表里属于他的行**会全部留下**，
#     变成引用一个不存在用户的孤儿行 —— 而且**不报任何错**。
#     排行榜、审计、直播间统计接着会把这些孤儿行当正常数据用。
#
#     ★ 这与 docs/09 反复讲的那类失效完全同源：
#       「PostgreSQL 上对、SQLite 上错」，而**测试跑在 SQLite 上** ——
#       所以靠 CASCADE 的实现会在测试里“看起来全绿”，却在开发机上留一堆垃圾。
#       （项目里已经踩过一次同类：迁移回填 `$1::VARCHAR` 在 SQLite 验不出来。）
#
#   因此本模块的做法是：**从 SQLAlchemy metadata 里发现外键规则，照 DDL 的语义显式执行**。
#     · 与「硬编码一张要删的表清单」不同 —— 那张清单会随时间腐坏：
#       日后新增一张引用 users 的表，谁也不会记得回来加一行，
#       而**失败是静默的**（删完还剩孤儿行，没有任何报错）。
#       从 metadata 推导则天然覆盖新表。
#     · 在 PostgreSQL 上，这些显式 DELETE 是**幂等且无害的**：
#       数据库自己也会做同样的事（我们先删子行、后删父行，顺序也对）。
#
#   ⚠️ 未做的事（如实记录）：没有去打开 `PRAGMA foreign_keys=ON`。
#      那会改变**所有** SQLite 连接的行为，可能让既有的 1544 条测试里
#      那些“本来就是坏数据”的 fixture 开始报错 —— 属于另一件事，
#      需要单独跑一次全量 pytest 才敢动（本轮按约定没有跑 pytest）。
#      见 docs/08 A232。
#
# 【三、SET NULL 与 CASCADE 的语义必须分开（否则会误删别人的数据）】
#   channels.director_id       → SET NULL：频道**保留**，只是变成“无导演”
#   director_logs.user_id      → SET NULL：导演日志保留（历史不可篡改）
#   settlements.position_id    → SET NULL：结算单保留，只是不再指向那笔持仓
#   director_applications.*    → SET NULL：申请记录保留（审批链不可断）
#   上面这些**绝不能**当成 CASCADE 处理，否则删一个测试账号会顺手抹掉
#   整个频道的存在与全部审批历史。
#
# 【四、事务边界（决策 T5）】
#   本模块**不 commit**（提交由调用方负责），也**不需要 flush**：
#     删除/置空都是 `DELETE` / `UPDATE` 语句，它们进入当前事务是即时的，
#     没有“待刷对象”。flush 只在“add 了 ORM 对象后还要在同一会话里 SELECT 它”时必须
#     （比如 api/admin.py 的 `_write_audit`）。
#   为什么不自己 commit：删除与审计必须是**同一个事务**。若本模块自己 commit，
#   审计一旦写失败，就会留下「删了但不知道谁删的」不可追溯状态。
#   ⚠️ 本节第一版写的是“本模块只 flush、不 commit”——与代码不符（本模块并不 flush），
#      是脚本里的断言（E12）把它拆出来的。文档跟代码一旦不同源，以后的人就只能靠猜。

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import Column, Table, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import Base
from app.core.exceptions import AppException, ErrorCode
from app.models.base import UserRole
from app.models.channel import Channel
from app.models.position import Position, PositionStatus
from app.models.user import User
from app.services.position import money

__all__ = [
    "CASCADE",
    "SET_NULL",
    "BALANCE_MODE_SET",
    "BALANCE_MODE_ADD",
    "BALANCE_MODE_SUBTRACT",
    "UserReference",
    "adjust_global_balance",
    "count_directed_channels",
    "count_open_positions",
    "discover_user_references",
    "is_super_director",
    "normalize_prefix",
    "purge_user",
]


# ===========================================================================
# 外键规则常量（与 DDL 里的字符串逐字一致）
# ===========================================================================
CASCADE = "CASCADE"
SET_NULL = "SET NULL"

#: 支持的三张“改余额”语义（与 schemas/admin.AdminAdjustBalanceRequest.mode 对齐）
BALANCE_MODE_SET = "set"
BALANCE_MODE_ADD = "add"
BALANCE_MODE_SUBTRACT = "subtract"


class UserReference:
    """一条「别的表引用了 users.id」的记录。

    :ivar table:      引用方表
    :ivar column:     引用方列（外键的**本表**列）
    :ivar ondelete:   DDL 上写的 ON DELETE 规则（CASCADE / SET NULL / ...）
    """

    __slots__ = ("table", "column", "ondelete")

    def __init__(self, table: Table, column: Column[Any], ondelete: Optional[str]) -> None:
        self.table = table
        self.column = column
        # 归一化：DDL 里写 `SET NULL`，SQLAlchemy 读出来也是 "SET NULL"
        self.ondelete = (ondelete or "").upper().replace("_", " ") or None

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<UserReference {self.table.name}.{self.column.name} ON DELETE {self.ondelete}>"


def discover_user_references() -> List[UserReference]:
    """扫描 metadata，找出**所有**引用 `users.id` 的外键及其 ON DELETE 规则。

    ★★ 为什么不能用硬编码清单（本模块最重要的一条）：
      清单会腐坏，而且腐坏时**没有任何提示** —— 新增一张引用 users 的表后，
      删除接口会静默留下孤儿行，直到某天排行榜上出现一个不存在的用户。
      从 metadata 推导则自动覆盖新表，且可在测试里断言“覆盖了全部 12 张表”。

    ★ 为什么在**运行时**扫（而不是模块导入时缓存）：
      `Base.metadata` 在测试里会被反复 create_all / drop_all，
      任何“导入期快照”都会在测试环境里变成过期数据（而且过期得没声音）。
      本函数只是遍历内存中的元数据，代价可忽略，因此每次调用都重新算。

    :return: 按表名排序（确定性输出，便于断言与日志）
    """
    references: List[UserReference] = []
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            # fk.column 是被引用的列；fk.parent 是引用方列
            if fk.column.table.name == "users":
                references.append(UserReference(table, fk.parent, fk.ondelete))
    references.sort(key=lambda ref: (ref.table.name, ref.column.name))
    return references


async def count_open_positions(session: AsyncSession, user_id: int) -> int:
    """该用户未平仓的持仓数（含大厅与所有频道）。

    ★ 口径说明：只数 `status == open`。
      「已平仓但 quantity 非 0」这种中间态不应该存在（services/position 会同时
      把 status 置 closed），因此不再叠加 quantity 条件 ——
      两个条件叠加会在未来某次“部分平仓”改动后产生分歧。
    """
    stmt = (
        select(func.count())
        .select_from(Position)
        .where(Position.user_id == int(user_id))
        .where(Position.status == PositionStatus.OPEN)
    )
    return int((await session.execute(stmt)).scalar_one())


async def count_directed_channels(session: AsyncSession, user_id: int) -> int:
    """该用户担任导演的频道数（删除后这些频道会保留但变成“无导演”）。"""
    stmt = (
        select(func.count())
        .select_from(Channel)
        .where(Channel.director_id == int(user_id))
    )
    return int((await session.execute(stmt)).scalar_one())


async def purge_user(session: AsyncSession, user_id: int) -> Dict[str, int]:
    """**硬删**用户，并按 DDL 的 ON DELETE 规则显式清理关联数据。

    :param user_id: 要删除的用户 ID（调用方须已确认它存在）
    :return: 逐表影响行数，形如
             `{"positions": 3, "orders": 5, "channels(director_id->NULL)": 1}`。
             key 里带 `->NULL` 的是 SET NULL 的表 —— 它们**没有删行**，
             而是在把外键置空，混在一起计数会让人误以为删了别人 1 行数据。

    :raises AppException: 遇到未支持的 ON DELETE 规则（宁可失败也不静默留孤儿）

    ★ 顺序：先处理所有子表，最后删 users 行。
      在启用了外键约束的库（生产 PostgreSQL）上，这个顺序是必须的；
      在未启用的库（SQLite）上也无害。
    """
    uid = int(user_id)
    affected: Dict[str, int] = {}

    for ref in discover_user_references():
        if ref.ondelete == CASCADE:
            result = await session.execute(
                delete(ref.table).where(ref.column == uid)
            )
            affected[ref.table.name] = int(result.rowcount or 0)
        elif ref.ondelete == SET_NULL:
            result = await session.execute(
                update(ref.table).where(ref.column == uid).values({ref.column.name: None})
            )
            affected[f"{ref.table.name}({ref.column.name}->NULL)"] = int(result.rowcount or 0)
        else:
            # NO ACTION / RESTRICT / 没写规则 —— 不猜、不硬删。
            # ★ 这里必须**失败**：如果将来有人新增一张 `RESTRICT` 的表（比如
            #   “有未结案件时不许删用户”），我们的显式删除会直接把它删掉，
            #   把 DDL 的意图绕过去。报错让人来补一行，比静默绕过安全。
            raise AppException(
                f"不支持的外键规则：{ref.table.name}.{ref.column.name} "
                f"ON DELETE {ref.ondelete or '(未声明)'}"
                "——请在本服务里显式处理（不要依赖数据库）",
                code=ErrorCode.INTERNAL_ERROR,
                status_code=500,
                detail={
                    "table": ref.table.name,
                    "column": ref.column.name,
                    "ondelete": ref.ondelete,
                },
            )

    # 最后删用户本体
    result = await session.execute(delete(User).where(User.id == uid))
    affected["users"] = int(result.rowcount or 0)

    return affected


async def adjust_global_balance(
    session: AsyncSession,
    target: User,
    mode: str,
    amount: Decimal,
) -> Tuple[Decimal, Decimal]:
    """按 mode 调整用户的**大厅（全局）钱包**余额，返回 `(before, after)`。

    :param mode: `set` / `add` / `subtract`
    :param amount: 非负金额（`set` 允许 0；`add`/`subtract` 由 schema 层保证 > 0）
    :return: `(改前余额, 改后余额)`，两者都经过 `money()` 量化

    ★★ 为什么只用 `users.balance`、**不碰频道钱包**：
      需求明确写「改的是 users.balance（全局钱包）」。这是刻意的：
      频道钱包属于**某一场对局**，它的钱从哪来由导演在那个频道里说了算；
      超管在后台改一个“玩家”的余额，改的应该是他的账号资产。
      ⚠️ 但这条取舍有可观察的后果，必须让操作者知道：
      若该玩家在某个频道里还有钱，**这个接口看不见也改不着**它们
      （删除用户时那些行会随 CASCADE 一起消失）。
      因此响应体里带了 `channel_balances`，见 api/admin.py 的实现说明。

    ★ 为什么用 `wallet.set_balance` / `add_balance` 而不是直接写 `target.balance`：
      那是钱包的**唯一写入口**（含 `money()` 量化与频道域分派）。
      绕过它自己写，会在未来钱包规则变化时（比如加个流水表）静默失效。
    """
    # 延迟导入：services.wallet 会 import api 层的依赖链，
    # 顶层导入会形成 service ↔ service 的循环（钱包也依赖 position 的 money）。
    from app.services.wallet import add_balance, get_balance, lock_wallet_row, set_balance

    # ★★ 【并发 2026-10-14】先锁再读：本函数的返回值是 `(before, after)`，
    #   而 before 是**读出来**的。不锁的话，玩家正在下单/平仓时，
    #   审计日志里的 before/after 会与真实变化脱节（差一笔）。
    #   对超管操作而言这是对账凭据，不能含糊。
    await lock_wallet_row(session, target, None)

    before = await get_balance(session, target, None)

    if mode == BALANCE_MODE_SET:
        after = await set_balance(session, target, money(amount), None)
    elif mode == BALANCE_MODE_ADD:
        after = await add_balance(session, target, money(amount), None)
    elif mode == BALANCE_MODE_SUBTRACT:
        # ★ 减法走 add_balance(负数)：仍然只有一条写路径
        after = await add_balance(session, target, money(-amount), None)
    else:  # pragma: no cover - schema 层已用 Literal 限制
        raise AppException(
            f"未知的余额调整模式：{mode}",
            code=ErrorCode.VALIDATION_ERROR,
            status_code=400,
            detail={"mode": mode},
        )

    return money(before), money(after)


def normalize_prefix(prefix: str) -> str:
    """归一化批量删除的前缀（去掉首尾空白）。

    ★ 单独抽出来是为了**在两处用同一个口径**（api 层校验 + 查询构造），
      以及让「空前缀」的判定只有一处实现 —— 空前缀会匹配**全体用户**，
      包括超管，是本功能最危险的一个输入。
    """
    return (prefix or "").strip()


def is_super_director(user: User) -> bool:
    """是否是超级导演（受保护账号）。"""
    return user.role == UserRole.SUPER_DIRECTOR
