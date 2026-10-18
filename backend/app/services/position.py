# 文件路径: backend/app/services/position.py
# 用途: 持仓计算 + 平仓，以及交易三件套（trade / position / liquidation）共用的
#       「金额与时间」基础工具、以及价格接口占位。
#
# 设计说明（设计文档 8.2 平仓 / 9.1 持仓计算）
# ------------------------------------------------------------------
# 本模块是「资金数学」的唯一真源，三件套都从这里取公式，避免同一公式在多处各写一遍：
#
#   浮动盈亏   long : pnl = (当前价 − 开仓价) × 数量
#              short: pnl = (开仓价 − 当前价) × 数量
#   账户权益   equity = 余额 + Σ 占用保证金 + Σ 浮动盈亏（**净值**，见下）
#   保证金率   ratio  = (权益 − Σ 占用保证金) ÷ Σ 占用保证金
#   爆仓条件   ratio ≤ settings.MAINTENANCE_MARGIN（0.5%）
#
# 【关于手续费不计入盈亏】
#   文字版 6.3 明确：「手续费和滑点不计入盈亏，单独显示」。
#   因此 pnl 只由价差产生；手续费 fee 单独一列，从余额里扣。
#   平仓时余额变化 = pnl − fee + 释放的保证金。
#
# 【价格来源（已接入 market.py）】
#   get_current_price() 现在**委托**给 app.services.market，由它统一负责
#   「Redis 最新价 + 内存镜像」：
#     · 读：market.get_current_price() —— 同步读内存镜像，零 IO（本文件与 trade 全是同步调用）
#     · 写：market.update_price(s)()   —— 异步，写 Redis 并刷新镜像
#   本文件保留同名函数，是为了让既有调用方（trade / liquidation / 已有测试）无需改动，
#   并作为「旧接口 → market」的薄适配层。
#   ⚠️ 不要在别处再新建价格缓存 —— 全项目只允许 market 一处持有行情真源。

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    InvalidQuantityError,
    PositionNotFoundError,
)
from app.models.base import PositionSide, PositionStatus, SettlementReason
from app.models.position import Position
from app.models.settlement import Settlement
from app.models.user import User
from app.services import market
from app.services.achievement import EVENT_SETTLEMENT, safe_check_achievements
from app.services.engine.base import to_decimal

__all__ = [
    # 基础工具
    "MONEY_QUANT",
    "MIN_QUANTITY",
    "ZERO_LEVERAGE_EFFECTIVE",
    "money",
    "pnl_ratio",
    "fee_rate",
    "effective_leverage",
    "maintenance_margin",
    "maintenance_margin_for_leverage",
    "maintenance_margin_tier_table",
    "position_maintenance_margin",
    "positions_at_risk",
    "now_utc",
    # 价格接口（占位）
    "get_current_price",
    "set_current_price",
    "set_current_prices",
    "clear_price_cache",
    # 持仓查询
    "fetch_open_positions",
    "fetch_open_positions_in_scope",
    "open_only",
    # 持仓计算
    "pnl_for_quantity",
    "unrealized_pnl",
    "total_unrealized_pnl",
    "total_margin",
    "account_equity",
    "margin_ratio",
    "calc_margin_ratio",
    "projected_margin_ratio",
    "risk_snapshot",
    "is_liquidation_triggered",
    # 平仓
    "CloseResult",
    "close_position",
]

settings = get_settings()

# ===========================================================================
# 基础常量
# ===========================================================================
# 金额精度：与数据库 Numeric(18,4) 对齐。所有对外返回的金额都经过它量化，
# 避免出现「引擎里 8 位小数、入库被截断、对账对不上」这类问题。
MONEY_QUANT: Decimal = Decimal("0.0001")

# 最小下单量：1 手（设计文档 6.4 / 用户确认规则：1 手 = 1 币，最小 1 手）。
MIN_QUANTITY: Decimal = Decimal("1")

# 【杠杆 0 倍的含义】（决策 #1，已确认）
#   leverage=0 时保证金公式 price × quantity ÷ 0 会除零，
#   因此把 0 定义为「不加杠杆」= 等价的 1 倍，保证金 = 全额名义价值。
#   UI 约定：滑块最小值**显示为 0**，但提交给后端的值映射为 1；
#   后端同样接受 0（经本常量归一为 1），两条路径结果一致。
#
# ★★ 为什么它定义在 position.py 而不是 trade.py（A145 本轮搬迁，仅换位置、不改语义）：
#   维持保证金率现在也要按杠杆分档，而 0 → 1 的归一必须与保证金计算用**同一个函数**
#   （否则会出现“保证金按 1 倍算、阈值按 0 倍算”这种没人数得清的分歧）。
#   而 position.py 是「资金数学的唯一真源」，且 **trade.py 依赖 position.py**（反向不行）。
#   因此把它放这里，trade.py 再导出同名符号（from ... import effective_leverage），
#   既保持全项目单一实现，又不改动任何调用方的 import。
ZERO_LEVERAGE_EFFECTIVE: int = 1


def effective_leverage(leverage: Any) -> int:
    """把「0 倍」映射为实际参与保证金/门槛计算的有效杠杆。

    :param leverage: 杠杆倍数（允许 0、字符串、Decimal、None）
    :return: 有效杠杆（保证 ≥ 1）
    """
    try:
        value = int(to_decimal(leverage))
    except (TypeError, ValueError, ArithmeticError):
        # 脏数据不得拖曳计算：按最保守的“不加杠杆”处理
        return ZERO_LEVERAGE_EFFECTIVE
    return value if value > 0 else ZERO_LEVERAGE_EFFECTIVE


# ===========================================================================
# 基础工具
# ===========================================================================
def money(value: Any) -> Decimal:
    """把任意数值转成 4 位小数的 Decimal（金额统一入口）。

    用 to_decimal() 做中转：float 会先经 str() 再变 Decimal，
    否则 Decimal(0.1) 会把二进制浮点误差原样带进来。
    """
    return to_decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def pnl_ratio(pnl: Any, base: Any) -> Decimal:
    """单笔盈利率（正/负）：pnl ÷ base，base 为本次平仓释放的保证金。

    为什么用**保证金**做分母而不是名义价值：
      杠杆玩家的真实收益率是按保证金算的 —— 100 倍杠杆下价格波动 0.5%
      就是翻倍。若用名义价值作分母，则再高的杠杆也只得 0.5%，
      「一夜暴富（单笔 +100%）」这类成就永远解不开。

    :return: 有符号的比例（0.5 = +50%，-0.5 = -50%）；base ≤ 0 时返回 0
    """
    base_amount = money(base)
    if base_amount <= 0:
        return Decimal("0.0000")
    return (money(pnl) / base_amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def fee_rate() -> Decimal:
    """手续费率（成交金额的 0.01%）。

    settings.FEE_RATE 是 float（0.0001），必须经 str() 转 Decimal，
    直接 Decimal(0.0001) 会得到 0.000100000000000000004792...。
    """
    return Decimal(str(settings.FEE_RATE))


def maintenance_margin() -> Decimal:
    """**旧口径 / 高杠杆档**的维持保证金率（0.5%）。

    ⚠️ 自本轮（按杠杆分档）起，它不再等于“全系统唯一的爆仓线”：
        · 新开的仓：门槛按**开仓时的杠杆**分档（用 `maintenance_margin_for_leverage()`），
          并锁定在 `position.maintenance_margin_rate` 上；
        · 旧持仓（该列为 NULL）：仍然用本函数的 0.5% ——
          「已有持仓不因新规则变化」。
        · /api/trade/rules 的 `maintenance_margin` 字段也继续返回它，
          作为「高杠杆档」的值与向后兼容的默认值。

    ★ 想拿“某笔持仓的门槛”请用 `position_maintenance_margin(position)`；
      想拿“某个杠杆的门槛”请用 `maintenance_margin_for_leverage(leverage)`。
      不要在新代码里直接调本函数做判定 —— 那会把分档规则绕过掉。
    """
    return Decimal(str(settings.MAINTENANCE_MARGIN))


# ===========================================================================
# 维持保证金率分档（A145）
# ===========================================================================
def _maintenance_margin_tiers() -> tuple[tuple[int, Decimal], ...]:
    """分档表：(杠杆上限, 门槛)。**从低到高排列**，最后一项是“以上全包”。

    表由配置拼出（不是写死常量），以便部署时用环境变量调；
    但**边界与数量关系**由下方断言守住，避免配成“低杠杆门槛反而更低”。
    """
    return (
        (
            settings.MAINTENANCE_MARGIN_LOW_MAX_LEVERAGE,
            Decimal(str(settings.MAINTENANCE_MARGIN_LOW)),
        ),
        (
            settings.MAINTENANCE_MARGIN_MID_MAX_LEVERAGE,
            Decimal(str(settings.MAINTENANCE_MARGIN_MID)),
        ),
        # 高杠杆档与旧口径同一个值（= MAINTENANCE_MARGIN），故用 maintenance_margin()
        (10**9, maintenance_margin()),
    )


def _validate_tiers(tiers: tuple[tuple[int, Decimal], ...]) -> None:
    """配置自检：边界递增 + 门槛随杠杆升高而**非递减**（杠杆越低、要求留的缓冲越小）。

    ★★ 为什么这里的方向容易搞反，以及为什么必须用断言钉住它
      强平条件是 `ratio ≤ 门槛`。ratio = (可用资金 + 浮盈) ÷ 占用保证金，
      所以 **门槛越低 → 触发越晚 → 越宽松**。
      用户拍板的方案是「低杠杆更宽松」→ 低杠杆档的值必须**小于等于**高杠杆档。
      反过来（低杠杆给更大的门槛）会把低杠杆变得比现在更严 —— 那是被否掉的方案。
      而搞反是**静默的**：系统不会报错，只是低杠杆玩家被莫名其妙地提前爆掉，
      或高杠杆玩家怎么都不会爆。所以这里必须启动即崩，而不是等玩家上门。
    """
    max_so_far = 0
    rate_so_far: Optional[Decimal] = None
    for max_leverage, rate in tiers:
        if max_leverage <= max_so_far:
            raise ValueError(
                "维持保证金率分档的杠杆上限必须严格递增，"
                f"收到 {max_leverage}（上一个 {max_so_far}）"
            )
        if rate_so_far is not None and rate < rate_so_far:
            raise ValueError(
                "维持保证金率必须**随杠杆升高而单调不降**（门槛越低=触发越晚=越宽松；\n"
                "低杠杆应当更宽松，所以低杠杆档的值不能大于高杠杆档），"
                f"收到 {rate} < 上一档 {rate_so_far}"
            )
        max_so_far = max_leverage
        rate_so_far = rate


def maintenance_margin_for_leverage(leverage: Any) -> Decimal:
    """按**杠杆**取维持保证金率（本轮新规则）。

    分档（用户拍板方案 A：**低杠杆更宽松**）：
        1~10   倍 → 0.10%
        11~100 倍 → 0.25%
        101~1000 倍 → 0.50%

    ★ 门槛越低 = 触发越晚 = 越宽松（因为判定是 `ratio ≤ 门槛`）。
      1 倍杠杆下最大资金占用从 **99.4925%**（旧 0.5%）提到 **99.8999%**。

    ★ 三个必须写清楚的边界：
      1) `leverage = 0` 先经 `effective_leverage()` 归一到 **1 倍** → 用 0.10% 档。
         （0 在本项目语义是“不加杠杆、全额保证金”，风险特征等同 1 倍。）
      2) 边界含端点：**10 倍用 0.10%**（低档）、**11 倍用 0.25%**（中档）。
      3) 超出上限（>1000）与技术上的负数一律归入最高档（0.50%）——
         该情况下单入口已经拦住（validate_leverage），这里只做不得抛错的兑底。

    :param leverage: 杠杆倍数（允许 0；允许字符串/Decimal，内部会转 int）
    """
    try:
        raw = int(to_decimal(leverage))
    except (TypeError, ValueError, ArithmeticError):
        # 脏数据不拖垮行情巡检：归到最高档（最宽松），宁可少爆也不误爆。
        # （下单入口有 schema 校验，正常不可能走到这里。）
        return maintenance_margin()

    tiers = _maintenance_margin_tiers()
    _validate_tiers(tiers)

    # ★ 用 effective_leverage 把 0 → 1（与保证金计算用的是同一个函数，不会分叉）
    eff = effective_leverage(raw)
    for max_leverage, rate in tiers:
        if eff <= max_leverage:
            return rate
    return tiers[-1][1]  # 理论上不可达（最后一档上限极大）


def maintenance_margin_tier_table() -> list[dict[str, Any]]:
    """分档表（供 /api/trade/rules 下发与文档/前端展示）。

    :return: `[{min_leverage, max_leverage, rate}, ...]`（低 → 高）
             `max_leverage` 为 None 表示“该档及以上”。
    """
    tiers = _maintenance_margin_tiers()
    _validate_tiers(tiers)
    table: list[dict[str, Any]] = []
    low = 1  # 对外展示从 1 倍起（0 倍已归一到 1）
    for index, (max_leverage, rate) in enumerate(tiers):
        is_last = index == len(tiers) - 1
        table.append(
            {
                "min_leverage": low,
                "max_leverage": None if is_last else max_leverage,
                "rate": float(rate),
            }
        )
        low = max_leverage + 1
        if is_last:
            break
    return table


def position_maintenance_margin(position: Position) -> Decimal:
    """取**某笔持仓**的维持保证金率（爆仓线）。

    优先用开仓时锁定的 `position.maintenance_margin_rate`；
    为 NULL（改制前的旧持仓 / 手工造的测试数据）时退回旧规则 0.5%。

    ★★ 「不因新规则变化」是靠这一行实现的：
      旧持仓永远不会因为门槛分档而改变自己的爆仓线。
      反过来，若这里改成 `maintenance_margin_for_leverage(position.leverage)`，
      那么本次规则调整会**当场抬高**所有低杠杆老持仓的门槛 → 直接爆掉一批玩家。
      这正是用户明确要求避免的事，也是这个列存在的唯一理由。
    """
    locked = position.maintenance_margin_rate
    if locked is None:
        return maintenance_margin()
    return Decimal(str(locked))


def positions_at_risk(
    user: User,
    positions: Iterable[Position],
    *,
    balance: Any = None,
) -> list[Position]:
    """返回「**自身门槛已被击穿**」的持仓（按亏损最大优先）。

    ★ 为什么是“按持仓各自的门槛”而不是“全账户一个门槛”：
      门槛本身是随杠杆变的，而账户层面的保证金率只有一个。
      两者相遇时只能逐笔比：`账户ratio ≤ 该笔自己的门槛` 就算这笔该爆。
      举例：ratio = 0.3%，手上有一笔 1 倍（门槛 0.10%）与一笔 500 倍（门槛 0.50%）——
        · 1 倍那笔：0.3% > 0.10% → 未击穿，不该被爆；
        · 500 倍那笔：0.3% ≤ 0.50% → 击穿，应该爆。
      （方案 A 之后**低杠杆的门槛更低 = 更宽松**，所以先被击中通常是高杠杆那笔。）
      若改用“全账户取同一个门槛”，就会把不该爆的那笔一起爆（比它自己的规则严），
      或反过来让该爆的永远不爆（分档形同虚设）。

    ★ 退化性：当所有持仓门槛相同（例如全是改制前的旧持仓 0.5%）时，
      本函数等价于旧的“ratio ≤ 0.5% 就把全部持仓视为待平”——
      强平循环的表现与改制前逐字节一致（旧行为不被本次改动破坏）。

    排序用与强平相同的口径（浮盈升序、亏损最大在前；亏损相同时保证金大的先平），
    但**不调用 liquidation.sort_by_loss_desc** —— 那会造成 position ↔ liquidation 循环导入。

    :param balance: 钱包余额；None 表示 Mode A。频道域必须传频道余额（否则会用
        Mode A 的钱去对频道的仓，得到一个无关的门槛判定）。
    """
    open_positions = open_only(positions)
    if not open_positions:
        return []

    ratio = calc_margin_ratio(user, open_positions, balance=balance)
    breached = [p for p in open_positions if ratio <= position_maintenance_margin(p)]
    # 与 liquidation.sort_by_loss_desc 同一口径（见上方说明）
    breached.sort(key=lambda p: (unrealized_pnl(p), -p.margin))
    return breached


def now_utc() -> datetime:
    """当前时间：**naive UTC**。
    为什么不是 datetime.now(timezone.utc)（带时区）：
    模型层的时间列统一是 DateTime（TIMESTAMP WITHOUT TIME ZONE，见设计文档 DDL），
    PostgreSQL 不会存时区。写入带时区的 datetime 会被 asyncpg 拒绝或隐式丢弃时区，
    因此这里统一产出「去掉 tzinfo 的 UTC 时间」，全系统时间口径一致。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ===========================================================================
# 价格接口（薄适配层 → app.services.market）
# =========================================================================
def set_current_price(symbol: str, price: Any) -> Decimal:
    """写入某品种的最新价（**仅写内存镜像**，不碰 Redis）。

    正式写路径是 market.update_price()（异步，写 Redis + 镜像）。
    本函数供测试注入与降级场景使用，保持同步签名。

    :raises SymbolNotFoundError: 品种代码不存在
    :raises ValueError:          价格非正
    """
    return market.set_price_local(symbol, price)


def set_current_prices(prices: Mapping[str, Any]) -> None:
    """批量写入最新价（仅内存镜像）。未知品种与非法价格会被跳过。"""
    market.set_prices_local(prices)


def clear_price_cache() -> None:
    """清空价格镜像（测试之间隔离、频道重置时使用）。"""
    market.clear_price_cache()


def get_current_price(symbol: str, channel_id: Optional[int] = None) -> Decimal:
    """取某品种当前价格（同步，读 market 的内存镜像）。

    :param channel_id: 频道 ID。传了就**优先**用该频道的行情（Mode B/C），
        该频道没有这个品种的价格时回退到全局行情（Mode A）。
        不传（默认）则与改动前行为完全一致 —— 这是向后兼容的关键。
    :raises SymbolNotFoundError: 品种代码不存在
    """
    return market.get_current_price(symbol, channel_id)


def price_overrides() -> Dict[str, Decimal]:
    """返回内存价格镜像的一份拷贝（只读用途，供调试与测试断言）。"""
    return market.mirror_snapshot()


# ===========================================================================
# 持仓查询
# ===========================================================================
async def fetch_open_positions(session: AsyncSession, user_id: int) -> list[Position]:
    """查询某用户当前**未平仓**的全部持仓（**跨钱包域**）。

    只查 status='open'：已平仓的持仓保留在库里（历史记录），
    但绝不参与权益、保证金率、爆仓的计算。

    ⚠️⚠️ 本函数返回**所有域**（Mode A + 全部频道）的持仓。
       自「频道资金独立」改造起，绝大多数场景应该用
       `fetch_open_positions_in_scope()` —— 因为权益/保证金率/爆仓
       都必须在**一个钱包域内**计算：Mode A 的余额不应与频道的持仓相遇。

       保留本函数（而不是改成“默认只查 Mode A”）的原因：
       “默认值改变”是一类会静默扩散的破坏 —— 调用方看不出自己拿到的
       集合变少了。因此保留原语义，让每个调用点**显式选择**。
       仅当确实需要跨域统计（如“这个人在本系统的全部敞口”这类
       管理类查询）才用它。
    """
    stmt = select(Position).where(
        Position.user_id == user_id,
        Position.status == PositionStatus.OPEN,
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def fetch_open_positions_in_scope(
    session: AsyncSession,
    user_id: int,
    channel_id: Optional[int] = None,
    *,
    manual_only: bool = False,
    strategy_id: Optional[int] = None,
) -> list[Position]:
    """查询某用户**在指定钱包域内**的未平仓持仓。

    :param channel_id: None = Mode A（`channel_id IS NULL`）；数字 = 该频道
    :param manual_only: 只返回**手动仓**（strategy_id IS NULL）
    :param strategy_id: 只返回**该策略**的仓（与 manual_only 互斥）

    ★★ 为什么必须能按 strategy_id 过滤（2026-10-16 新增）
      “哪个钱包 ↔ 哪些持仓”的对应关系现在有**三套**而非两套：
        主账户余额 ↔ 手动仓（strategy_id IS NULL）
        频道余额   ↔ 该频道仓
        策略池余额 ↔ 该策略的仓
      如果把策略仓混进前两套里算，结果是：
        · 策略仓的保证金不是从余额扣的，却会被加进“账户权益” → 凭空多出钱；
        · 玩家手动仓的保证金率会被 AI 的仓抬高 → 该爆的不爆；
        · 反过来，AI 的仓也会被玩家的主账户余额“鹍着”而永不爆仓。
      三者都是**不报错**的错误，且都直接决定「要不要把钱平掉」。

    ★ manual_only 与 strategy_id 同时传时以 manual_only 为准（避免调用方写出歧义查询）；
      实际上两个都传是调用方写错了，这里不做异常（查询本身会返回空集，很容易发现）。
    """
    scope_condition = (
        Position.channel_id.is_(None) if channel_id is None else Position.channel_id == channel_id
    )
    stmt = select(Position).where(
        Position.user_id == user_id,
        Position.status == PositionStatus.OPEN,
        scope_condition,
    )
    if manual_only:
        stmt = stmt.where(Position.strategy_id.is_(None))
    elif strategy_id is not None:
        stmt = stmt.where(Position.strategy_id == int(strategy_id))
    stmt = stmt.order_by(Position.id)

    result = await session.execute(stmt)
    return list(result.scalars().all())


def open_only(positions: Iterable[Position]) -> list[Position]:
    """从给定持仓序列里挑出仍持仓的（内存过滤，用于平仓循环中反复取剩余持仓）。"""
    return [p for p in positions if p.is_open]


# ===========================================================================
# 持仓计算（设计文档 9.1）
# ===========================================================================
def pnl_for_quantity(position: Position, current_price: Any, quantity: Any = None) -> Decimal:
    """计算「指定数量」的浮动盈亏（设计文档 9.1 公式）。

    :param position:     持仓对象
    :param current_price:当前价（由调用方传入，便于整体只用一次行情快照）
    :param quantity:     数量；None 表示用持仓的**全部**数量

    为什么要单独提供 quantity 参数：
    部分平仓时只能按被平掉的那部分算盈亏，不能按全部持仓数量算。
    把公式收在这里，unrealized_pnl（全量）与 close_position（部分）共用同一实现。

    公式：
        做多 pnl = (当前价 − 开仓价) × 数量
        做空 pnl = (开仓价 − 当前价) × 数量
    """
    price = money(current_price)
    qty = position.quantity if quantity is None else to_decimal(quantity)

    if position.side == PositionSide.LONG:
        return money((price - position.entry_price) * qty)
    return money((position.entry_price - price) * qty)


def unrealized_pnl(position: Position, current_price: Any = None) -> Decimal:
    """单个持仓的浮动盈亏（设计文档 9.1）。

    :param current_price: 当前价；None 表示自动取 get_current_price(symbol, 持仓所属频道)

    ⚠️ 为什么要把 position.channel_id 传下去：
      Mode B/C 频道的行情是**每个频道独立**的（导演控制自己频道的价）。
      如果这里不传 channel_id，频道玩家的浮动盈亏会拿 Mode A 的全局价来算，
      导致「导演把 MAT 拉到 3.00，玩家的仓却说没亏」这种荒谬结果。
      Mode A 持仓的 channel_id 为 None，此时行为与改动前完全一致。
    """
    price = (
        get_current_price(position.symbol, position.channel_id)
        if current_price is None
        else to_decimal(current_price)
    )
    return pnl_for_quantity(position, price)


def total_unrealized_pnl(positions: Iterable[Position]) -> Decimal:
    """全部**未平仓**持仓的浮动盈亏合计。

    返回总浮盈（可正可负）。注意符号：
    纯资金要把浮盈减掉（见 trade.get_pure_capital），
    所以这里返回的是「浮盈为正、浮亏为负」的自然符号。
    """
    total = Decimal("0")
    for position in open_only(positions):
        total += unrealized_pnl(position)
    return money(total)


def total_margin(positions: Iterable[Position]) -> Decimal:
    """全部未平仓持仓占用的保证金合计。"""
    total = Decimal("0")
    for position in open_only(positions):
        total += position.margin
    return money(total)


def account_equity(
    user: User,
    positions: Iterable[Position],
    *,
    balance: Any = None,
) -> Decimal:
    """账户权益（**净值**）= 可用余额 + Σ 占用保证金 + Σ 浮动盈亏。

    :param balance: 可用余额；None 表示取 `user.balance`（Mode A）。
        ★ 频道域**必须**传入 `channel_accounts.balance`（经 services.wallet.get_balance）。
          传错不会报错 —— 只会用 Mode A 的钱去对频道的仓，得到一个
          看似合理但完全无关的保证金率，而它决定「要不要爆仓」。

    ★★★ 为什么必须把「占用保证金」加回来（本函数是保证金率秒爆 P0 的修复点）★

      本系统的开仓会把保证金从余额里**扣掉**（即“冻结”）：
        services/trade.place_order → `user.balance -= margin + fee`
      平仓时再加回来：
        services/position.close_position → `balance += pnl - fee + released_margin`
      所以 `user.balance` 是**可用资金（free cash）**，**不是**账户总资产。

      而设计文档 9.1 写的
        `权益 = 余额 + 浮盈`
        `保证金率 = (权益 − 占用保证金) ÷ 占用保证金`
      隐含假设是「余额**不**扣保证金」（即余额 = 总资金）。

      两者一混，公式就变成「把保证金减了两次」：
        ratio = (free + pnl − margin) ÷ margin
              = (free + pnl) ÷ margin − 1
      → 只要持仓占用了大部分资金，ratio 立即 ≈ −1（负数）→**一开仓就爆仓**
         （1 倍杠杆也一样）。现场现象正是如此。

      修法：让“权益”回到它的本义 —— **账户净值**：
        权益 = 可用资金 + 冻结保证金 + 浮动盈亏
      （平仓时保证金会解冻回 balance；而浮盈本来就是净值的一部分）
      于是：
        ratio = (权益 − margin) ÷ margin = (free + pnl) ÷ margin
      语义 = 「剩余资金能覆盖保证金的多少倍」：
        · 刚开满仓（free≈0）→ ratio≈0 → 立即爆仓 ✓
        · 1 倍杠杆开 95% 仓位 → free/margin ≈ 5.4% → 不会爆 ✓
        · 100 倍杠杆 → 约 1% 反向波动即爆 ✓（杠杆越高越易爆，符合直觉）

    ⚠️ **不要退回 `balance + pnl`** —— 那会让“保证金率”与“是否扣保证金”
       互相矛盾，而错误方向是**多扣一次保证金** → 秒爆。（本轮 P0 的根因）

    ⚠️ 若将来改成「开仓不扣保证金」（余额 = 总资金），本函数要改回 `balance + pnl`，
       同时 `place_order` 的资金校验与前端 MAX 手数计算都要跟着改 —— 三处必须同改。

    ⚠️ 与“余额”的区别：余额（可用资金）只在成交时变动；
       权益随行情实时变动，且含已冻结的保证金。

    ⚠️ 本函数**仍是纯函数**（不查库、不异步）：余额由调用方取好传进来。
       这是刻意的 —— 保证金率的计算在 tick 热路径上被高频调用，
       而它必须可被单测直接验公式（不经数据库）。
    """
    cash = money(user.balance) if balance is None else money(balance)
    return money(cash + total_margin(positions) + total_unrealized_pnl(positions))


def margin_ratio(equity: Any, total_margin_value: Any) -> Decimal:
    """保证金率 = (权益 − 占用保证金) ÷ 占用保证金（设计文档 9.1）。

    :param equity: **账户净值**（= 可用余额 + 占用保证金 + 浮动盈亏）。
                   ⚠️ 这里必须传 `account_equity()` 的结果，不要自己拼
                      `balance + pnl` —— 那个值比净值少一个保证金，
                      带进来会“多减一次保证金”导致秒爆（见 account_equity 的说明）。
    :param total_margin_value: Σ 占用保证金
    :return: 无持仓（占用保证金为 0）时返回 Decimal("Infinity")，
             表示「无穷安全」，与设计文档 9.1 伪代码返回 inf 一致。
             调用方若要做比较，Infinity <= 0.005 恒为 False，行为正确。

    这里刻意拆成「权益」与「保证金」两个纯数值参数，
    不接收 user/positions —— 计算与数据获取分离，便于单测直接验公式。
    """
    equity_value = money(equity)
    margin_value = money(total_margin_value)
    if margin_value <= 0:
        return Decimal("Infinity")
    return (equity_value - margin_value) / margin_value


def risk_snapshot(
    user: User,
    positions: Iterable[Position],
    *,
    balance: Any = None,
) -> Dict[str, Any]:
    """风险快照（专门给**日志**用）：下单与强平时打点。

    :return: `{balance, equity, total_margin, margin_ratio}`
             · balance —— 可用资金（**已扣**保证金）
             · equity  —— 账户净值（含保证金与浮盈）
             · margin_ratio —— 无持仓时为 None（Infinity 不好直接进日志/JSON）

    :param balance: 钱包余额；None 表示 Mode A。频道域必须传频道余额。

    ★ 为什么值得专门抽一个函数：
      这四个数必须**同时**看才有意义 —— 只看 `balance` 很容易误判，
      例如“余额 4,235 ⇒ 保证金率 4,235/78,702 = 5.4%”这个推论
      要先确认 balance 是否已扣保证金（见 account_equity 的长说明）。
      本轮 P0 正是“只看了余额与一个拼错的权益”而没发现两者矛盾。
      统一在一处产出，日志里永远是同一套口径。
    """
    position_list = list(positions)
    margin_value = total_margin(position_list)
    cash = money(user.balance) if balance is None else money(balance)
    snapshot: Dict[str, Any] = {
        "balance": float(cash),
        "equity": float(account_equity(user, position_list, balance=cash)),
        "total_margin": float(margin_value),
        # 无持仓时给 None（Infinity 不好直接进日志/JSON）；
        # 这里复用 calc_margin_ratio（同一函数，不在本地重算公式）
        "margin_ratio": (
            float(calc_margin_ratio(user, position_list, balance=cash))
            if margin_value > 0
            else None
        ),
    }
    return snapshot


def calc_margin_ratio(
    user: User,
    positions: Iterable[Position],
    *,
    balance: Any = None,
) -> Decimal:
    """便捷版：直接从 user + positions 算保证金率。

    :param balance: 钱包余额；None 表示 Mode A。频道域必须传频道余额。
    """
    position_list = list(positions)
    cash = money(user.balance) if balance is None else money(balance)
    return margin_ratio(
        account_equity(user, position_list, balance=cash),
        total_margin(position_list),
    )


def projected_margin_ratio(
    user: User,
    positions: Iterable[Position],
    new_position: Position,
    new_balance: Any,
) -> Decimal:
    """预估「在当前持仓基础上**再开一笔** `new_position`」之后的保证金率。

    :param user:         下单用户（只用到余额字段，但这里用 new_balance 覆盖）
    :param positions:    现有的未平仓持仓（不含 new_position）
    :param new_position: 待开的新持仓（**可以是未入库的对象**）
    :param new_balance:  开仓**之后**的余额（= 当前余额 − 保证金 − 手续费）
    :return: 预估保证金率；开仓后无持仓时为 Infinity

    ★★ 为什么需要这个函数（它防的是一笔**必然的亏损**）：
      `place_order` 原来只校验了「余额 ≥ 保证金 + 手续费」，
      但**没有校验开仓后的保证金率**。而在高杆杆 + 接近满仓时，
      开仓手续费本身就能把钱花到强平线以下：
        fee = 名义 × 0.01% = 保证金 × 杆杆 × 0.01%，门槛 = 保证金 × 0.5%
        → 100 倍时 fee 已达保证金的 1%，**单是手续费就超门槛**
      结果：下单成功 → 500ms 后被强平 → 白交两次手续费（开+平）。

    ★ 公式与 account_equity / margin_ratio **逐项对应**（改一处必须同时改这里）：
        总保证金 = 现有保证金 + 新保证金
        净值     = 开仓后余额 + 总保证金 + 现有浮盈 + 新仓浮盈
        ratio    = (净值 − 总保证金) ÷ 总保证金

    ★ 新仓的浮盈为什么不能直接假定为 0：
      市价单确实为 0（成交价就是当前价），但**限价单**不是 ——
      成交价是委托价，而挂单成交那一刻市场价未必与之相等。
      直接用 0 会在限价单上算错一个方向的钱。
      因此这里复用 `unrealized_pnl(new_position)`（它自己取当前价），
      与真实持仓走的是**同一条公式**。
    """
    position_list = list(positions)
    total_m = money(total_margin(position_list) + new_position.margin)
    if total_m <= 0:
        return Decimal("Infinity")

    equity = money(
        money(new_balance)
        + total_m
        + total_unrealized_pnl(position_list)
        + unrealized_pnl(new_position)
    )
    return (equity - total_m) / total_m


def is_liquidation_triggered(
    user: User,
    positions: Iterable[Position],
    *,
    balance: Any = None,
) -> bool:
    """是否应当爆仓：**任意一笔**持仓的自身门槛被击穿（`ratio ≤ 该笔门槛`）。

    门槛按**开仓时的杠杆**分档并锁定在持仓上，因此不同持仓可以有不同的门槛 ——
    逐笔比较的理由与举例见 `positions_at_risk()` 的说明。

    纯判断函数，不产生副作用（不写库、不平仓），
    便于在 tick 任务里高频调用做巡检。

    :param balance: 钱包余额；None 表示 Mode A。频道巡检必须传频道余额。
    """
    return bool(positions_at_risk(user, positions, balance=balance))


# ===========================================================================
# 平仓（设计文档 8.2）
# ===========================================================================
@dataclass
class CloseResult:
    """一次平仓的结果快照。

    返回 dataclass 而不是 ORM 对象，是为了让调用方拿到**结算那一刻的数值**：
    ORM 对象会在后续 flush/refresh 中继续变化，而结算单要求固化历史。
    """

    position_id: Optional[int]
    symbol: str
    side: str
    quantity: Decimal           # 本次平掉的数量
    close_price: Decimal        # 平仓价
    open_price: Decimal         # 开仓价
    pnl: Decimal                # 已实现盈亏（不含手续费，见文件头说明）
    fee: Decimal                # 平仓手续费
    open_fee: Decimal           # ★ 开仓手续费的**本次应分摊额**（见下）
    released_margin: Decimal    # 释放的保证金
    remaining_quantity: Decimal  # 平仓后剩余数量（全平时为 0）
    is_full_close: bool         # 是否一次全平
    reason: str                 # manual / liquidated
    settlement: Settlement      # 落库的结算单

    # ★★ 为什么要有 `open_fee`（A140）：
    #   手续费开平**各收一次**，但开仓那笔在开仓时就已从余额扣掉。
    #   强平弹窗要回答的是「这一下我账户少了多少」——
    #   只减平仓费会让弹窗写着 5,585.38、而账户实际少了 6,525.97（差 = 开仓费），
    #   玩家会怀疑系统算错账。因此把开仓费的**应分摊部分**一并带出来。
    #
    # ⚠️ 它是**推导出来的**，不是查库得来的：本系统的 trades 表**没有 position_id**，
    #    无法从持仓反查到那笔开仓成交。但开仓费的公式是确定的：
    #      开仓费 = 开仓价 × 开仓数量 × 费率（services/trade.compute_fee）
    #    而持仓的 entry_price 就是当时的成交价，因此
    #      本次应分摊 = entry_price × 本次平掉的数量 × 费率
    #    这部分金额恰好等于开仓时针对这些数量收的那笔费。
    #    部分平仓时按数量比例自然分摊，多次平仓分摊之和 = 全额开仓费**（无状态、不会重算/漏算）。
    #
    # ⚠️ 唯一的偏差来源：开仓与平仓之间如果改了 FEE_RATE（环境变量），
    #    推导值会用新费率。对模拟盘可接受（改费率本就是开发行为），但要知道这件事。

    def as_dict(self) -> Dict[str, Any]:
        """转成可直接 JSON 序列化的字典（供 WebSocket 广播结算单）。"""
        return {
            "position_id": self.position_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": float(self.quantity),
            "open_price": float(self.open_price),
            "close_price": float(self.close_price),
            "pnl": float(self.pnl),
            "fee": float(self.fee),
            "open_fee": float(self.open_fee),
            "released_margin": float(self.released_margin),
            "remaining_quantity": float(self.remaining_quantity),
            "is_full_close": self.is_full_close,
            "reason": self.reason,
        }


async def close_position(
    session: AsyncSession,
    user: User,
    position: Position,
    quantity: Any = None,
    reason: str | SettlementReason = SettlementReason.MANUAL,
    strategy_id: Optional[int] = None,
    to_pool: bool = False,
) -> CloseResult:
    """平仓（支持全平 / 部分平），设计文档 8.2。

    :param session:  异步会话；本函数只 flush，不 commit（事务边界由调用方掌握）
    :param user:     持仓所属用户（会校验归属，防止串号平仓）
    :param position: 待平仓的持仓
    :param quantity: 平仓数量；None 表示全平
    :param reason:   manual 手动平仓 / liquidated 爆仓或导演强平
    :param strategy_id: ★ AI 策略标识（仅落库到 settlements 用，供“累计盈亏”口径分流）
    :param to_pool:  ★★ 是否把「保证金 + 盈亏 − 手续费」退回**策略池**
        而不是退给 users.balance / 频道钱包。
        启用时：不碰任何钱包、不判成就，且 strategy_id 必须给出。
        （AI 的盈亏不该算到玩家头上；详见 place_order 的同类说明。）
    :return: CloseResult

    余额变化 = pnl − fee + 释放保证金（设计文档 8.2 伪代码）。
    ⚠️ 亏损大于保证金时余额会被打成负数，这正是爆仓与「上天台」的触发路径，
       本函数**不做**负余额拦截，交由 liquidation 处理。

    :raises PositionNotFoundError: 持仓不存在 / 已平仓 / 不属于该用户
    :raises InvalidQuantityError:  平仓数量非正或超过持仓数量
    """
    # ---- 1. 校验持仓状态与归属 ----
    if position.user_id != user.id:
        raise PositionNotFoundError("持仓不属于当前用户")
    if not position.is_open:
        raise PositionNotFoundError("持仓已平仓，无法重复平仓")

    # ---- 1.5 ★★ 【并发 2026-10-14】锁钱包行（必须在任何余额读写之前）----
    #   平仓本身是**入账**（不会超扣），但不锁会有两个问题：
    #     ① 并发入账若还是 Python 的读—算—写，会丢一笔
    #        （现已改成单条原子 UPDATE，详见 wallet.add_balance）；
    #     ② 结算单里的 `balance_after` 与风险快照可能读到一个**过期**的余额
    #        （两个标签页：一个下单、一个平仓）—— 不报错，只是数字对不上，
    #        而结算单是玩家对账的依据，不能含糊。
    #   锁的粒度是「这个用户 + 这个钱包域」，不影响其他玩家。
    from app.services.wallet import lock_wallet_row

    # ★ 策略仓不走用户钱包锁：它的钱在策略池里（见下方第 7 步）。
    #   锁钱包反而会误导后人以为“策略仓也动 users.balance”。
    if not to_pool:
        await lock_wallet_row(session, user, position.channel_id)

    # ---- 2. 规范化平仓数量 ----
    qty = position.quantity if quantity is None else to_decimal(quantity)
    qty = money(qty)
    if qty <= 0:
        raise InvalidQuantityError("平仓数量必须为正")
    if qty > position.quantity:
        raise InvalidQuantityError(f"平仓数量 {qty} 超过持仓数量 {position.quantity}")

    # ---- 3. 取平仓价：一次快照，后续全部沿用（避免同一笔平仓用到两个不同价格）----
    # 传入持仓所属频道：Mode B/C 用频道行情，Mode A（channel_id 为 None）用全局行情
    close_price = get_current_price(position.symbol, position.channel_id)

    # ---- 4. 盈亏与手续费 ----
    # pnl 不含手续费（文字版 6.3：手续费不计入盈亏，单独显示）
    pnl = pnl_for_quantity(position, close_price, qty)
    fee = money(close_price * qty * fee_rate())

    # ---- 4.5 开仓手续费的应分摊额（A140）----
    # ★ 为什么在这里算、而不是去查开仓成交：
    #   trades 表**没有 position_id**（一个持仓可能来自限价成交，也可能经历多次部分平仓），
    #   无法可靠地反查到“这个持仓当初收了多少开仓费”。
    #   但公式是确定的（开仓价 × 数量 × 费率），而 position.entry_price 就是当时的成交价，
    #   所以 `entry_price × 本次平掉的数量 × 费率` **恰好**等于开仓时对这些数量收的费。
    #   多次部分平仓时自然按比例分摊，分摊之和 = 全额开仓费（无状态、不会重算）。
    #
    # ⚠️ 公式必须与 services/trade.compute_fee 完全一致。
    #    **故意用函数内延迟导入而不是复制公式**，理由有两个：
    #      1) 复制公式就会出现「同一个量两套口径」——改一处漏一处（本项目已有 S7 教训）；
    #      2) 不能在模块顶层 import：trade.py 在顶层 `from app.services.position import ...`，
    #         反向导入会形成循环依赖（与 event_task↔scheduler 一类问题）。
    #    函数内导入每次只是 dict 查表（sys.modules 缓存），代价可忽略。
    from app.services.trade import compute_fee  # 延迟导入：避免循环依赖（见上）
    # ★★ 钱包抽象层也用**函数内延迟导入**，原因与上面那条完全相同：
    #   wallet.py 在模块顶层 `from app.services.position import money`
    #   （它必须复用同一个 money()，不能自己再写一份量化逻辑）。
    #   若这里在顶层反向导入 wallet，就先卡在“position 尚未定义 money”上 ——
    #   导入直接报 ImportError。函数内导入每次只是 dict 查表（sys.modules 缓存）。
    from app.services.wallet import add_balance

    open_fee = compute_fee(position.entry_price, qty)

    # ---- 5. 释放保证金：按平仓数量占比等比释放 ----
    #     released = 持仓保证金 × (本次平仓数量 ÷ 原持仓数量)
    released_margin = money(position.margin * qty / position.quantity) if position.quantity > 0 else Decimal("0")

    # ---- 6. 结算方向：持仓方向 long/short，而非订单方向 buy/sell ----
    side_value = position.side.value if isinstance(position.side, PositionSide) else str(position.side)
    reason_value = reason.value if isinstance(reason, SettlementReason) else str(reason)

    # ---- 7. 更新余额 ----
    # ★★ 走钱包抽象层（channel_id = 本笔记持仓所属频道）：
    #   Mode A 持仓（channel_id=None）→ 改 users.balance（行为与改制前完全一致）；
    #   频道持仓 → 改 channel_accounts.balance，**大厅余额一行不动**。
    #   ⚠️ 必须用 position.channel_id（本笔记自己的域），而不是调用方传进来的东西 ——
    #      平仓的钱回到哪个钱包，只取决于这笔仓属于哪个域。
    #   ⚠️ 下面所有需要余额的地方都用 new_balance（返回值），
    #      不再读 user.balance —— 频道域下那是 Mode A 的钱。
    # ---- 7. 更新余额 ----
    # ★★ 策略仓（to_pool=True）：钱回**策略池**，不碰任何用户钱包。
    #   若错写成 add_balance，后果是：策略亏的钱由玩家主账户承担、
    #   赚的钱进了玩家余额 —— 等于把策略池与主账户偷偷连通了，
    #   而两个数字都“合法”，完全不报错。
    if to_pool:
        from app.models.strategy import Strategy
        from app.services.strategy_pool import add_pool

        if strategy_id is None:
            # 钱没有口袋可以回：宁可报错，也不要默默退回主账户
            raise PositionNotFoundError("策略仓平仓必须指定 strategy_id")
        strategy = await session.get(Strategy, int(strategy_id))
        if strategy is None:
            raise PositionNotFoundError(f"策略 {strategy_id} 不存在")
        new_balance = await add_pool(session, strategy, pnl - fee + released_margin)
    else:
        new_balance = await add_balance(
            session, user, pnl - fee + released_margin, channel_id=position.channel_id
        )

    # ---- 8. 更新持仓 ----
    is_full_close = qty == position.quantity
    if is_full_close:
        # 全平：置为 closed 并记录时间。
        # ⚠️ 按设计文档 8.2，全平时**不**把 quantity / margin 清零，保留原始规模作为历史。
        #    所有聚合计算（权益、保证金率）都先用 open_only() 过滤 status，
        #    因此保留这两个字段不会影响任何数值。若日后要清零，改这里即可。
        position.status = PositionStatus.CLOSED
        position.closed_at = now_utc()
        remaining_quantity = Decimal("0")
    else:
        # 部分平：数量与保证金同步按比例递减，状态保持 open
        position.quantity = money(position.quantity - qty)
        position.margin = money(position.margin - released_margin)
        remaining_quantity = position.quantity

    # ---- 9. 写入结算单（固化历史快照）----
    settlement = Settlement(
        user_id=user.id,
        position_id=position.id,
        channel_id=position.channel_id,
        symbol=position.symbol,
        side=position.side,
        open_price=position.entry_price,
        close_price=close_price,
        quantity=qty,
        pnl=pnl,
        fee=fee,
        # ⚠️ 结算单**不落库**开仓费：settlements 表没有这个列（也不该为它加列 ——
        #    加列就要写迁移，而这个是纯展示口径，推导即可）。
        #    `fee` 保持原语义 = 平仓手续费（结算单的历史语义不变）。
        reason=coerce_settlement_reason(reason_value),
        # ★ 策略标识：让「累计盈亏」能只算策略自己的单（见 settlement.py 模型注释）
        strategy_id=strategy_id if strategy_id is not None else position.strategy_id,
        # 显式写入时间：不用 server_default，便于对象创建后立刻可读（测试与广播都需要）
        settled_at=now_utc(),
    )
    session.add(settlement)

    # flush 而非 commit：让 settlement 拿到 id，事务提交交给调用方
    await session.flush()

    # ---- 10. 成就判定（盈亏 / 连续 / 杠杆类：韭菜的自我修养、十连跪、杠杆拉满等）----
    # 为什么挂在 position 层：平仓是唯一产生「已实现盈亏」的地方，
    # 而 loss_pct / profit_pct / leverage_win / leverage_loss 都依赖这个数字。
    # ⚠️ 成就失败不影响平仓（safe_check_achievements 内部已兜住异常）。
    #
    # ★★ 策略仓（to_pool=True）**不判成就**：
    #   成就是给玩家操作的反馈（“韭菜的自我修养”、“十连跪”）。
    #   AI 自动平仓拿去解成就，等于把玩家的战绩归功于一个滑动条；
    #   更实际的问题是：把 AI 的盈亏计入 loss_pct/profit_pct 会让
    #   “十连跪”这类连续成就被机器刷出来。
    if not to_pool:
        await safe_check_achievements(
            session,
            user,
            EVENT_SETTLEMENT,
            {
                "pnl": pnl,
                # 盈利比例 / 亏损比例（正数，相对**本次平仓释放的保证金**计算）：
                #   用保证金做分母而不是名义价值，理由见 pnl_ratio() 的 docstring。
                #   gain=True 取盈利侧，gain=False 取亏损侧（取绝对值，保证是正数）。
                "profit_pct": max(pnl_ratio(pnl, released_margin), Decimal("0.0000")),
                "loss_pct": max(-pnl_ratio(pnl, released_margin), Decimal("0.0000")),
                "leverage": position.leverage,
                # ★ 用**本域**的新余额（见第 7 步）：
                #   频道平仓的盈亏影响的是频道余额，成就不应该拿大厅的钱去判。
                #   Mode A 下 new_balance == user.balance，与改制前完全一致。
                "balance": new_balance,
                "symbol": position.symbol,
                "side": side_value,
                "reason": reason_value,
                "is_full_close": is_full_close,
                "position_id": position.id,
            },
        )

    return CloseResult(
        position_id=position.id,
        symbol=position.symbol,
        side=side_value,
        quantity=qty,
        close_price=close_price,
        open_price=position.entry_price,
        pnl=pnl,
        fee=fee,
        open_fee=open_fee,
        released_margin=released_margin,
        remaining_quantity=remaining_quantity,
        is_full_close=is_full_close,
        reason=reason_value,
        settlement=settlement,
    )


def coerce_settlement_reason(reason_value: str) -> SettlementReason:
    """把平仓原因字符串转成 SettlementReason 枚举。

    写成独立函数是为了把「外部传字符串」与「ORM 要枚举」这两件事解耦：
    调用方（API 层、定时任务）传 "liquidated" 字符串即可，不必 import 枚举。
    """
    try:
        return SettlementReason(reason_value)
    except ValueError:
        # 未知原因不应让整笔平仓失败，退化为手动平仓并保留语义
        return SettlementReason.MANUAL
