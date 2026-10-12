# 文件路径: backend/app/services/dividend.py
# 用途: 分红服务 —— 班级现货与体育的定期分红（设计文档 9 分红系统 / 文字版 5.7）。
#
# 规则原文（文字版 5.7 / 9.1 / 9.2）
# ------------------------------------------------------------------
#   素养班（CLS1）每 5 分钟分红一次，比例 = 持有市值的 5%
#   平行班（CLS5）每 5 分钟分红一次，比例 = 持有市值的 2.5%
#   差班  （CLS8）每 5 分钟分红一次，比例 = 持有市值的 1%
#   体育  （PE）  每 10 分钟分红一次，比例 = 持有市值的 1%
#
#   分红来源：**先扣亏损者，不够系统补**。
#   系统统计当前所有亏损者的亏损金额；若亏损金额足以覆盖分红总额，
#   就从亏损者扣；若不够，就先扣完亏损者，剩下的由系统补。
#
# 【本模块的结构：纯函数 + 落库流程分开】
#   分红金额与资金池分摊是**纯计算**（compute_dividend / allocate_funding），
#   不碰数据库、不碰 Redis，因此可以脱离环境做单元测试（见 tests/test_dividend.py）。
#   distribute_dividend() 只负责取数、调用纯函数、写余额与审计日志。
#
# 【两处已确认/需知悉的口径】
#   1) 「持有市值」= 当前价 × 持仓数量，按**多头持仓**计算。
#      空头不派息：分红的语义是「持有现货吃息」，做空班级相当于借券卖出，
#      不应因价格波动而收到现金分派。若你希望空头也计入（甚至倒扣），
#      改 _is_dividend_eligible() 一处即可。
#   2) 「扣亏损者」= 从亏损者的**账户余额**扣减其亏损金额。
#      亏损金额取该用户全部未平仓持仓的**净浮动亏损**（浮盈浮亏相抵后为负的部分）。
#      这是设计文档未细化、由本实现补充的口径，已登记在 docs/08 的待确认清单。

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.audit import AuditLog
from app.models.base import PositionSide, PositionStatus
from app.models.position import Position
from app.models.user import User
from app.services.engine.base import now_ms
from app.services.market import get_current_price
from app.services.offline_income import apply_offline_factor, offline_income_factor
from app.services.position import money, unrealized_pnl

__all__ = [
    # 规则表与工具
    "DIVIDEND_RULES",
    "DIVIDEND_SYMBOLS",
    "SCOPE_CLASS",
    "SCOPE_PE",
    "SCOPE_ALL",
    "is_dividend_symbol",
    "dividend_rate",
    "dividend_interval_s",
    "symbols_for_scope",
    # 纯计算
    "compute_dividend",
    "position_market_value",
    "collect_losses",
    "FundingPlan",
    "allocate_funding",
    # 落库流程
    "DividendResult",
    "distribute_dividend",
]

# ===========================================================================
# 规则表（结构真源 + 默认值）
# ===========================================================================
# 【为什么保留这张表：它回答「哪些品种吃分红」，而不是「分多少」】
#   本表原本同时承担两个职责：键集（哪些品种吃息）+ 数值（比例与间隔）。
#   P10 接入配置后，**数值改由 core/config.py 提供**，本表退化为：
#     · 键集真源：DIVIDEND_RULES 的 key 就是「吃分红的品种」全集
#     · 默认值：与设计文档一致，也让本模块能脱离应用单独使用
#   因此 **不要** 直接从 DIVIDEND_RULES 读数值做计算 ——
#   一律走 dividend_rate() / dividend_interval_s()，它们会叠加配置。
#   （tests/test_dividend.py 里断言键集的用例语义不变）
#
# symbol -> (分红比例, 分红间隔秒数)
DIVIDEND_RULES: Dict[str, Tuple[Decimal, int]] = {
    "CLS1": (Decimal("0.05"), 300),   # 素养班：5% / 5 分钟
    "CLS5": (Decimal("0.025"), 300),  # 平行班：2.5% / 5 分钟
    "CLS8": (Decimal("0.01"), 300),   # 差班：1% / 5 分钟
    "PE": (Decimal("0.01"), 600),     # 体育：1% / 10 分钟
}

DIVIDEND_SYMBOLS: Tuple[str, ...] = tuple(DIVIDEND_RULES)

# 调度范围：班级（5 分钟一次）与体育（10 分钟一次）分开跑，因为间隔不同
SCOPE_CLASS: Tuple[str, ...] = ("CLS1", "CLS5", "CLS8")
SCOPE_PE: Tuple[str, ...] = ("PE",)
SCOPE_ALL: Tuple[str, ...] = DIVIDEND_SYMBOLS


# ===========================================================================
# 配置覆盖（P10：分红比例与间隔可中环境变量调）
# ===========================================================================
# 本模块属于 app 层（已经 import SQLAlchemy / models），读配置**不违反**
# 任何约束 —— 那条「只依赖标准库」的硬约束只针对 services/engine/。
# 用 float 经 str 转 Decimal（而非 Decimal(float)），避免 0.025 这种值
# 在二进制下变成 0.02500000000000000138… 的尾巴。
def _configured_rules() -> Dict[str, Tuple[Decimal, int]]:
    """把 DIVIDEND_RULES 的**键集**与配置里的**数值**合成为当前生效规则表。

    每次调用都重读 get_settings()：get_settings() 是进程级缓存，
    开销极小；这样也保证测试里 reset_settings_cache() 后能立刻生效。
    """
    settings = get_settings()

    # 按品种逐个取配置。写成显式映射（而不是循环拼字段名）：
    # 字段名写错会在导入时就报 AttributeError，而不是静默用默认值。
    configured: Dict[str, Tuple[Decimal, int]] = {
        "CLS1": (
            Decimal(str(settings.DIVIDEND_CLASS_ELITE_PCT)),
            int(settings.DIVIDEND_CLASS_ELITE_INTERVAL_S),
        ),
        "CLS5": (
            Decimal(str(settings.DIVIDEND_CLASS_NORMAL_PCT)),
            int(settings.DIVIDEND_CLASS_NORMAL_INTERVAL_S),
        ),
        "CLS8": (
            Decimal(str(settings.DIVIDEND_CLASS_POOR_PCT)),
            int(settings.DIVIDEND_CLASS_POOR_INTERVAL_S),
        ),
        "PE": (
            Decimal(str(settings.DIVIDEND_PE_PCT)),
            int(settings.DIVIDEND_PE_INTERVAL_S),
        ),
    }

    # 自检：两边键集必须完全一致。
    # 若不一致，说明「加了一个分红品种却没加配置项」（或反之），
    # 此时直接报错比默默漏算一个品种的分红安全得多。
    if set(configured) != set(DIVIDEND_RULES):
        missing = set(DIVIDEND_RULES) - set(configured)
        extra = set(configured) - set(DIVIDEND_RULES)
        raise RuntimeError(
            f"分红规则表与配置项不同步：缺配置 {sorted(missing)}，多配置 {sorted(extra)}"
        )
    return configured


# ===========================================================================
# 规则查询（纯函数）
# ===========================================================================
def is_dividend_symbol(symbol: str) -> bool:
    """该品种是否派发分红。

    注意：八个科目（语文…化学）**不吃分红**（文字版 8.1：
    「科目期货包括八个科目，不吃分红。班级现货包括三个班级，吃分红」）。
    体育（PE）单独在 9.2 规定了分红，故虽属科目也派息。
    """
    return symbol in DIVIDEND_RULES


def dividend_rate(symbol: str) -> Decimal:
    """该品种当前生效的分红比例（占持有市值的比例）。

    取值来自配置（P10），不再直接读 DIVIDEND_RULES 的数值。

    :raises KeyError: 该品种不派分红
    """
    return _configured_rules()[symbol][0]


def dividend_interval_s(symbol: str) -> int:
    """该品种当前生效的分红间隔（秒）。取值来自配置（P10）。"""
    return _configured_rules()[symbol][1]


def symbols_for_scope(scope: str = "all") -> Tuple[str, ...]:
    """把范围名解析为品种列表。

    :param scope: "class" 班级 / "pe" 体育 / "all" 全部
    :raises ValueError: 未知范围
    """
    key = (scope or "all").strip().lower()
    if key == "class":
        return SCOPE_CLASS
    if key == "pe":
        return SCOPE_PE
    if key == "all":
        return SCOPE_ALL
    raise ValueError(f"未知分红范围 {scope!r}，可选：class / pe / all")


# ===========================================================================
# 纯计算：单笔分红
# ===========================================================================
def position_market_value(
    symbol: str,
    quantity: Any,
    price: Any = None,
) -> Decimal:
    """持仓市值 = 数量 × 当前价。

    :param price: 当前价；None 表示取行情（market.get_current_price）
    """
    unit_price = money(get_current_price(symbol)) if price is None else money(price)
    return money(unit_price * money(quantity))


def compute_dividend(symbol: str, market_value: Any) -> Decimal:
    """计算分红金额 = 市值 × 该品种分红比例（量化到 4 位小数）。

    市值非正时返回 0（而不是负数）：分红不应变成「倒扣」，
    空头持仓在调用方已被排除，此处是防御性处理。
    """
    value = money(market_value)
    if value <= 0:
        return Decimal("0.0000")
    return money(value * dividend_rate(symbol))


# ===========================================================================
# 纯计算：资金池分摊
# ===========================================================================
@dataclass
class FundingPlan:
    """分红资金池来源方案。"""

    total_dividend: Decimal                       # 需要派发的分红总额
    deductions: Dict[int, Decimal] = field(default_factory=dict)  # user_id -> 从该用户扣的钱
    system_covered: Decimal = Decimal("0.0000")   # 系统补的差额
    loss_pool: Decimal = Decimal("0.0000")        # 全部亏损者的亏损合计

    @property
    def deducted_total(self) -> Decimal:
        """实际从亏损者扣到的总额。"""
        return money(sum(self.deductions.values(), Decimal("0")))

    @property
    def is_fully_covered_by_losses(self) -> bool:
        """是否完全由亏损者承担（系统没掏钱）。"""
        return self.system_covered <= 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "total_dividend": float(self.total_dividend),
            "deducted_total": float(self.deducted_total),
            "system_covered": float(self.system_covered),
            "loss_pool": float(self.loss_pool),
            "deductions": {str(uid): float(amount) for uid, amount in self.deductions.items()},
        }


def collect_losses(net_pnl_by_user: Mapping[int, Any]) -> Dict[int, Decimal]:
    """从「用户 → 净浮动盈亏」中挑出亏损者，返回 {user_id: 亏损金额(正数)}。

    浮盈（>0）与持平（=0）不参与出资。
    """
    losses: Dict[int, Decimal] = {}
    for user_id, pnl in net_pnl_by_user.items():
        value = money(pnl)
        if value < 0:
            losses[int(user_id)] = money(-value)  # 存正数，便于后续加总
    return losses


def allocate_funding(
    total_dividend: Any,
    losses: Mapping[int, Any],
) -> FundingPlan:
    """决定分红总额从哪些亏损者身上扣、系统补多少（文字版 9.3 / 5.7）。

    规则：
      · 亏损池 ≥ 分红总额 → 亏损者按**各自亏损占比**分摊，系统补 0
      · 亏损池 < 分红总额 → 扣完所有亏损者（每人正好扣掉其亏损额），差额系统补
      · 无亏损者          → 全额系统补

    两个必须守住的工程约束：
      1) **恒等式**：Σ扣款 + 系统补 = 分红总额，一分钱不差（对账友好）；
      2) **不超扣**：任何人的扣款都不超过其自身亏损额，也不能因为累计舍入
         而让总额超出分红总额。

    ★ 为什么是「逐个分配 + 封顶」而不是「先算好每人份额再求和」：
      逐笔量化到 4 位小数时，各笔四舍五入的方向可能不一致，
      简单求和会**超出**总额（极小金额时尤其明显，例如总额 0.0001、
      每人算出来都是 0.0001，两人一加变成 0.0002，凭空多扣一分钱）。
      改成「按顺序分配、每笔取 min(理论份额, 自身亏损, 剩余待分配)」后，
      剩余额始终单调递减且不为负，恒等式天然成立。
      （这处超额 bug 就是被 tests/test_dividend.py 的恒等式用例抓到的。）
    """
    total = money(total_dividend)

    # 只有正数才算有效亏损；0 与负数（不应出现，防御性）直接剔除，
    # 也不让它们进入亏损池 —— 否则负数会把池子算小，影响分摊判断。
    positive: Dict[int, Decimal] = {
        int(user_id): money(value) for user_id, value in losses.items() if money(value) > 0
    }
    pool = money(sum(positive.values(), Decimal("0")))

    # 没有分红要发 → 空方案
    if total <= 0:
        return FundingPlan(total_dividend=Decimal("0.0000"), loss_pool=pool)

    # 没有亏损者 → 全额由系统补
    if pool <= 0 or not positive:
        return FundingPlan(total_dividend=total, system_covered=total, loss_pool=Decimal("0.0000"))

    items: List[Tuple[int, Decimal]] = sorted(positive.items())

    # ---- 情形二：亏损池不够，扣完所有亏损者，差额系统补 ----
    if pool < total:
        return FundingPlan(
            total_dividend=total,
            deductions={user_id: loss for user_id, loss in items},
            system_covered=money(total - pool),
            loss_pool=pool,
        )

    # ---- 情形一：亏损池够，按占比分摊（逐个封顶）----
    shares: Dict[int, Decimal] = {}
    remaining = total  # 还剩多少待分摊

    for user_id, loss in items:
        if remaining <= 0:
            break
        theoretical = money(total * loss / pool)  # 按亏损占比的理论份额
        share = min(theoretical, loss, remaining)  # 三重封顶
        shares[user_id] = share
        remaining = money(remaining - share)

    # 舍入可能留下极小余量（各笔向下取整时）：补给还有空间的亏损者，
    # 仍然逐笔封顶，确保既不分超也不分漏。
    for user_id, loss in items:
        if remaining <= 0:
            break
        room = money(loss - shares.get(user_id, Decimal("0.0000")))
        if room <= 0:
            continue
        add = min(room, remaining)
        shares[user_id] = money(shares.get(user_id, Decimal("0.0000")) + add)
        remaining = money(remaining - add)

    # 所有人的亏损空间都用尽仍分不完（理论上不可能）→ 剩余归系统补，保证恒等式
    return FundingPlan(
        total_dividend=total,
        deductions=shares,
        system_covered=remaining if remaining > 0 else Decimal("0.0000"),
        loss_pool=pool,
    )


# ===========================================================================
# 落库流程
# ===========================================================================
@dataclass
class DividendResult:
    """一次分红的执行结果。"""

    scope: str
    symbols: Tuple[str, ...]
    ts: int
    total_dividend: Decimal
    #: ★★ 钱包域（频道资金独立）：None = Mode A（大厅）；数字 = 该频道。
    #:   为什么放在结果里而不是单独传给调用方：
    #:     调用方（dividend_task）拿到 result 后要干两件跟域有关的事：
    #:       ① 决定通知发到哪个“域”（信封 channel_id）；
    #:       ② 写日志时区分“这场发的是哪个钱包”。
    #:     把域放在结果里，这两件事就不可能忘（结果自带上下文）。
    #:   ⚠️ 默认值为 None（Mode A）：保证测试与旧调用点不需要改。
    channel_id: Optional[int] = None
    recipients: Dict[int, Decimal] = field(default_factory=dict)   # user_id -> 实际收到金额
    #: user_id -> 因**离线**被少发的金额（原始应收 − 实际发放）。
    #: 【为什么单独存一份】
    #:   ① 任务层要打「玩家 X 离线，分红 500 → 50」的日志（要两个数才写得出来）；
    #:   ② 审计日志/复盘要能回答「这笔为什么少了 90%」。
    #: ⚠️ 契约：`recipients` 里永远是**实际发放**金额（= 玩家余额真实的变化量），
    #:    所以原始应收 = `recipients[uid] + offline_discounts.get(uid, 0)`。
    #:    不要反过来把原始值放进 recipients —— 那样余额与明细会对不上账。
    offline_discounts: Dict[int, Decimal] = field(default_factory=dict)
    plan: Optional[FundingPlan] = None
    position_count: int = 0  # 参与分红的持仓笔数

    @property
    def offline_forgone_total(self) -> Decimal:
        """本期因离线被少发的总额（对账用：实发 + 少发 = 理论应收）。"""
        return money(sum(self.offline_discounts.values(), Decimal("0")))

    @property
    def system_covered(self) -> Decimal:
        return self.plan.system_covered if self.plan is not None else Decimal("0.0000")

    @property
    def deducted_total(self) -> Decimal:
        return self.plan.deducted_total if self.plan is not None else Decimal("0.0000")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "scope": self.scope,
            "channel_id": self.channel_id,
            "symbols": list(self.symbols),
            "ts": self.ts,
            "total_dividend": float(self.total_dividend),
            "recipient_count": len(self.recipients),
            "position_count": self.position_count,
            "offline_penalized_count": len(self.offline_discounts),
            "offline_forgone_total": float(self.offline_forgone_total),
            "system_covered": float(self.system_covered),
            "deducted_total": float(self.deducted_total),
            "funding": self.plan.as_dict() if self.plan is not None else None,
        }


def _is_dividend_eligible(position: Position, symbols: Iterable[str]) -> bool:
    """该持仓是否参与本次分红。

    条件：未平仓 + 品种在派息名单内 + **多头**（现货持有，见文件头口径说明 1）。
    """
    return (
        position.is_open
        and position.symbol in symbols
        and position.side == PositionSide.LONG
    )


async def distribute_dividend(
    session: AsyncSession,
    scope: str = "all",
    symbols: Optional[Sequence[str]] = None,
    now: Optional[int] = None,
    *,
    channel_id: Optional[int] = None,
    factor_for: Optional[Callable[[int], Decimal]] = None,
) -> DividendResult:
    """执行一次分红（设计文档 9）。

    :param session: 异步会话；只 flush，不 commit（事务由调用方掌握）
    :param scope:   class / pe / all
    :param symbols: 直接指定派息品种，覆盖 scope
    :param now:     epoch 毫秒时间戳（写入审计日志与结果）
    :param channel_id: None = **Mode A**；数字 = 该频道。
    :param factor_for: 挂机惩罚的倍数取数函数（user_id → 倍数）。
        None = 用真实的在线状态判定（`services/offline_income.offline_income_factor`）。
        ★ 可注入的目的是**让测试不依赖 WS 层**：传一个 lambda 就能确定性地
          验证「离线 ×0.1」与「在线全额」，而不需要真去建 WebSocket 连接。
          生产路径**不要**传这个参数（传了就等于绕过了真实在线判定）。

    ★★ 为什么必须按域分别调用（不能一次把全部持仓捞进来）——
      分红的钱是**从钱包里进出**的：
        · 收：按持仓派息 → “持仓在哪个域，钱就进哪个钱包”；
        · 扣：亏损者分摊 → “亏在哪个域，从哪个钱包扣”。
      旧实现把所有域的持仓混在一起算，再把 result 打给 `users.balance` ——
      改造后那就会变成“频道里的仓分红发到大厅钱包”以及
      “拿大厅的钱去替频道的亏損买单”（违反 D3：两套钱包不可互转）。
      因此本函数只处理**一个域**，由调用方（tasks/dividend_task）逐个域调用。

    ⚠️ `channel_id=None` 时**只算 Mode A**（`channel_id IS NULL`），
       不再是“全部域” —— 这是本改造有意改变的行为，且是**正确性要求**。

    执行顺序（顺序很重要）：
      1) 先算出每位持有者的应收分红与总额
      2) 再统计全体未平仓持仓的净浮动盈亏，得出亏损池
      3) 用**同一份行情快照**同时完成「扣亏损者」与「发给持有者」，
         避免两次取价不一致导致资金对不上账
    """
    target: Tuple[str, ...] = tuple(symbols) if symbols is not None else symbols_for_scope(scope)
    stamp = int(now) if now is not None else now_ms()

    # ---- 1. 取**本域**全部未平仓持仓（一次查询，后续全部基于它计算）----
    # ★ scope 条件：None → IS NULL（Mode A）；数字 → 等于该频道
    scope_condition = (
        Position.channel_id.is_(None) if channel_id is None else Position.channel_id == channel_id
    )
    stmt = select(Position).where(
        Position.status == PositionStatus.OPEN,
        scope_condition,
    )
    open_positions: List[Position] = list((await session.execute(stmt)).scalars().all())

    result = DividendResult(
        scope=scope,
        symbols=target,
        ts=stamp,
        total_dividend=Decimal("0.0000"),
        # ★ 把钱包域写进结果（见 DividendResult.channel_id 的说明）
        channel_id=channel_id,
    )
    if not open_positions:
        result.plan = allocate_funding(Decimal("0"), {})
        return result

    # ---- 2. 算每位持有者的应收分红 ----
    recipients: Dict[int, Decimal] = {}
    for position in open_positions:
        if not _is_dividend_eligible(position, target):
            continue
        market_value = position_market_value(position.symbol, position.quantity)
        amount = compute_dividend(position.symbol, market_value)
        if amount <= 0:
            continue
        recipients[position.user_id] = money(recipients.get(position.user_id, Decimal("0")) + amount)
        result.position_count += 1

    # ---- 2.5 ★ 挂机惩罚：离线超过阈值的玩家，本期分红 ×0.1 ----
    # ★★ 必须**在求和之前按人打折**，而不是「算出总额后再打一刀」。
    #    理由（这是很容易做反的地方）：分红资金池有一个硬约束——
    #      Σ从亏损者扣的钱 + 系统补的差额 = 分红总额
    #    （allocate_funding 就是按这个恒等式实现的，且有一条测试钉住了它）。
    #    而分红总额 = Σ各人的分红（↓下面那行）。所以：
    #      · 按人打折 → 总额自动变小 → 扣款/系统补同步变小 → 恒等式天然成立；
    #      · 先算总额再打折 → 总额小了一份，但亏損者仍被按**原额**扣款 →
    #        那少发的 90% **凭空消失**（钱从亏損者兜里出去、没有任何人收到）。
    #    两种写法的“分红数字”一模一样，但账目一个平、一个不平。
    discount_factor_of = offline_income_factor if factor_for is None else factor_for
    for user_id in list(recipients):
        factor = money(discount_factor_of(int(user_id)))
        if factor >= 1:
            continue  # 在线（或不打折）：保持原值，不多做一次乘除
        raw_amount = recipients[user_id]
        paid = apply_offline_factor(raw_amount, factor)
        if paid == raw_amount:
            continue  # 打折后四舍五入无变化（极小金额）：不必记一笔
        recipients[user_id] = paid
        result.offline_discounts[user_id] = money(raw_amount - paid)

    total_dividend = money(sum(recipients.values(), Decimal("0")))
    result.recipients = recipients
    result.total_dividend = total_dividend

    # ---- 3. 统计全体亏损者（净浮动盈亏 < 0）----
    net_pnl: Dict[int, Decimal] = {}
    for position in open_positions:
        net_pnl[position.user_id] = (
            net_pnl.get(position.user_id, Decimal("0")) + unrealized_pnl(position)
        )
    losses = collect_losses(net_pnl)

    # ---- 4. 决定资金来源 ----
    plan = allocate_funding(total_dividend, losses)
    result.plan = plan

    # ---- 5. 一次性取出涉及到的所有用户 ----
    involved = set(recipients) | set(plan.deductions)
    if not involved:
        return result

    users = {
        user.id: user
        for user in (await session.execute(select(User).where(User.id.in_(involved)))).scalars().all()
    }

    # ---- 6. 执行转帐：扣亏损者 → 发给持有者 ----
    # ★★ 全部走钱包抽象层，且**带着本域的 channel_id**：
    #    分红必须进/出“持仓所在的那个钱包”，不能溡到大厅（D3）。
    #    ⚠️ 用返回值而不是回头读 user.balance：频道域下后者是大厅的钱。
    #    ⚠️ 先扣后发（与旧实现一致）：先扣能保证“系统补”的金额与
    #       实际收到的钱一致；若先发再扣，中途失败会留下凭空多出的钱。
    from app.services.wallet import add_balance  # 延迟导入：避免与 position 循环

    for user_id, amount in plan.deductions.items():
        user = users.get(user_id)
        if user is None or amount <= 0:
            continue
        await add_balance(session, user, -amount, channel_id=channel_id)

    for user_id, amount in recipients.items():
        user = users.get(user_id)
        if user is None or amount <= 0:
            continue
        await add_balance(session, user, amount, channel_id=channel_id)

    # ---- 7. 写审计日志（每人一条，便于复盘「谁因为什么扣了钱」）----
    for user_id in sorted(involved):
        received = recipients.get(user_id, Decimal("0.0000"))
        deducted = plan.deductions.get(user_id, Decimal("0.0000"))
        # ★ 挂机惩罚：本笔因离线被少发的金额（在线时为 0）
        forgone = result.offline_discounts.get(user_id, Decimal("0.0000"))
        session.add(
            AuditLog(
                user_id=user_id,
                action="dividend",
                detail={
                    "scope": scope,
                    "symbols": list(target),
                    # ⚠️ received 始终是**实发**金额（下面的对账公式靠它成立）
                    "received": float(received),
                    "deducted": float(deducted),
                    "total_dividend": float(total_dividend),
                    "system_covered": float(plan.system_covered),
                    # ★ 审计必须标注钱包域：频道与大厅各有一份分红流水，
                    #   不带这个字段事后无法复盘“这 50 块到底进了哪个钱包”。
                    "channel_id": channel_id,
                    # ★★ 挂机惩罚的两个字段：为的是事后能回答「这笔为什么少了 90%」。
                    #    对账公式：received + offline_forgone = 理论应收。
                    #    （received 已是实发值，offline_forgone 是差额；两者不可互换）
                    "offline_discounted": forgone > 0,
                    "offline_forgone": float(forgone),
                    "ts": stamp,
                },
            )
        )

    await session.flush()
    return result
