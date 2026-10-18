# 文件路径: backend/app/services/achievement.py
# 用途: 成就服务 —— 触发判定、幂等解锁、查询。
#
# 设计说明（设计文档 5.3.2 成就初始化 / 文字版 10 成就系统）
# ------------------------------------------------------------------
# 【成就定义从哪来】
#   app/constants.py 的 ACHIEVEMENTS（42 条）。**代码里不硬编码任何成就文案**，
#   这里只负责「判定 + 发放」。数据库 achievements 表是这份定义的落库副本，
#   由 `python -m scripts.seed_data` 灌入 —— 判定时按 code 去库里换 id。
#
# 【事件驱动】
#   业务写路径（下单 / 平仓 / 强平 / 借款 / 还款 / 重置）在完成动作后调用
#   `check_achievements(session, user, event, data)`，本模块只做：
#     1) 取用户的已解锁集合
#     2) 对每条**未解锁**的成就调 check_trigger() 判定
#     3) 命中就写 user_achievements（复合主键天然防重复）+ WebSocket 推送
#
# 【check_trigger 是纯函数】
#   不碰数据库、不碰网络，因此 42 条成就的判定逻辑可以完全脱离环境测试
#   （见 tests/test_achievement.py：每条成就各给一份「应命中」与一份「空数据」用例）。
#
# 【三处「不能抛异常」的防御（都是从本项目既有教训来的）】
#   1) achievements 表不存在（未跑迁移 / 测试环境未建表）→ 记一次 warning 后返回 []
#      理由：成就只是**锦上添花的副作用**，绝不能因为它让下单失败。
#   2) 定义未灌库（表在但 code 对不上）→ 记一次 warning 提示跑 seed_data。
#   3) WebSocket 推送失败 → 吞掉（推送失败不该影响已经落库的解锁记录）。
#
# 【未知 trigger.type 记 warning 不抛异常】
#   白名单是 constants.ACHIEVEMENT_TRIGGER_TYPES（34 个）。
#   库里若出现代码不认识的 type（例如先上线了数据、代码还没更新），
#   该成就永远不会解锁 —— 这是**静默故障**，所以必须留下 warning。
#   为避免每个 tick / 每笔结算都刷屏，同一 type 每个进程只警告一次。

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    ACHIEVEMENTS,
    ACHIEVEMENT_TRIGGER_TYPES,
    AchievementSpec,
    achievement_by_code,
)
from app.core.config import get_settings
from app.models.achievement import Achievement, UserAchievement
from app.models.base import SettlementReason
from app.models.director_log import DirectorLog
from app.models.loan import Loan
from app.models.rooftop import RooftopRecord
from app.models.settlement import Settlement
from app.models.user import User

logger = logging.getLogger(__name__)

__all__ = [
    # 事件名（调用方传这些字符串）
    "EVENT_BALANCE",
    "EVENT_DIRECTOR_LIQUIDATE",
    "EVENT_INSERT",
    "EVENT_LEVERAGE",
    "EVENT_LIQUIDATION",
    "EVENT_LOAN",
    "EVENT_NEWS",
    "EVENT_REPAY",
    "EVENT_RESET",
    "EVENT_ROOFTOP",
    "EVENT_SETTLEMENT",
    "EVENT_TRADE",
    "ALL_EVENTS",
    "TRIGGER_EVENTS",
    # 核心
    "check_achievements",
    "safe_check_achievements",
    "check_trigger",
    "unlock",
    "get_user_achievements",
    "get_all_achievements",
    "build_context",
    "reset_achievement_state",
]

settings = get_settings()


# ===========================================================================
# 时间工具（本地定义，**刻意不从 services.position 导入**）
# ===========================================================================
# 为什么不用 position.now_utc：
#   trade / position / liquidation 三个模块都要 import 本模块来挂钩子，
#   而本模块若反过来 import services.position，就会形成
#     position → achievement → position
#   的循环导入（本项目在 ws/__init__.py 上已经踩过一次）。
#   这里保持「零 services 依赖」，只依赖 models / constants / config。
def _now_utc() -> datetime:
    """当前 UTC 时间（naive，与数据库里的 DATETIME 列一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)

# ===========================================================================
# 事件名（业务写路径调用时传入）
# ===========================================================================
EVENT_LIQUIDATION: str = "liquidation"        # 爆仓强平完成（含导演强平、逾期强平）
EVENT_ROOFTOP: str = "rooftop"                # 判定为「上天台」
EVENT_LOAN: str = "loan"                      # 借款成功
EVENT_REPAY: str = "repay"                    # 还款成功
EVENT_SETTLEMENT: str = "settlement"          # 平仓结算
EVENT_LEVERAGE: str = "leverage"              # 带杠杆开仓
EVENT_TRADE: str = "trade"                    # 任意开仓（用于佛系/肝帝/夜猫子类）
EVENT_RESET: str = "reset"                    # 重置账户
EVENT_DIRECTOR_LIQUIDATE: str = "director_liquidate"  # 导演手动强平
EVENT_INSERT: str = "insert"                  # 导演插针
EVENT_NEWS: str = "news"                      # 新闻相关交易
EVENT_BALANCE: str = "balance"                # 余额变动（分红 / 到账等）

# ---- AI 量化（2026-10-18，A303）----
# ★ 为什么不能复用 EVENT_TRADE / EVENT_SETTLEMENT：
#   策略仓的「开仓 / 平仓」与玩家自己的手动单在业务上**不属于同一件事**。
#   虽然 to_pool=True 时 close_position 自己已经跳过成就判定（见该函数注释），
#   但若把策略事件混进 EVENT_SETTLEMENT，未来任何一处忘了加 `if not to_pool`
#   就会让「十连跪」「韭菜的自我修养」被 AI 刷出来 —— 这是 S8 那类隐患。
#   分开事件名后，「谁驱动谁」是**表里写死**的，不依赖调用点自觉。
EVENT_STRATEGY_STATUS: str = "strategy_status"   # 策略状态跃迁（running/paused/insufficient/liquidated）
EVENT_STRATEGY_DEPOSIT: str = "strategy_deposit" # 玩家给策略池入金
EVENT_STRATEGY_RUN: str = "strategy_run"         # 策略周期性运行（时长类成就）
EVENT_STRATEGY_OPEN: str = "strategy_open"       # 策略仓开仓完成
EVENT_STRATEGY_CLOSE: str = "strategy_close"     # 策略仓平仓完成（含玩家强制平仓）

ALL_EVENTS: frozenset[str] = frozenset(
    {
        EVENT_LIQUIDATION,
        EVENT_ROOFTOP,
        EVENT_LOAN,
        EVENT_REPAY,
        EVENT_SETTLEMENT,
        EVENT_LEVERAGE,
        EVENT_TRADE,
        EVENT_RESET,
        EVENT_DIRECTOR_LIQUIDATE,
        EVENT_INSERT,
        EVENT_NEWS,
        EVENT_BALANCE,
        EVENT_STRATEGY_STATUS,
        EVENT_STRATEGY_DEPOSIT,
        EVENT_STRATEGY_RUN,
        EVENT_STRATEGY_OPEN,
        EVENT_STRATEGY_CLOSE,
    }
)

#: trigger.type → 允许触发它的事件集合。
#:
#: 为什么需要这个映射：
#:   同一类数值（如 pnl）会出现在多个事件里。若不限定事件，就会出现
#:   「借款时因为 pnl 恰好是负的而解锁了亏损类成就」这种串味。
#:   这里把「哪个 type 应该由哪个事件驱动」写死，判定第一步先看事件是否对口。
TRIGGER_EVENTS: Dict[str, frozenset[str]] = {
    # 爆仓 / 天台
    "liquidation": frozenset({EVENT_LIQUIDATION}),
    "rooftop": frozenset({EVENT_ROOFTOP, EVENT_LIQUIDATION}),
    "liquidation_within": frozenset({EVENT_LIQUIDATION}),
    "director_liquidate": frozenset({EVENT_DIRECTOR_LIQUIDATE, EVENT_LIQUIDATION}),
    "insert_liquidation": frozenset({EVENT_INSERT, EVENT_LIQUIDATION}),
    # 贷款
    "loan": frozenset({EVENT_LOAN}),
    "loan_repay_within": frozenset({EVENT_REPAY}),
    "interest_over_principal": frozenset({EVENT_REPAY, EVENT_LOAN}),
    # 资金
    "negative": frozenset(
        {EVENT_BALANCE, EVENT_SETTLEMENT, EVENT_LIQUIDATION, EVENT_LOAN, EVENT_REPAY}
    ),
    "balance_double": frozenset(
        {
            EVENT_BALANCE,
            EVENT_SETTLEMENT,
            EVENT_LOAN,
            EVENT_REPAY,
            EVENT_LIQUIDATION,
        }
    ),
    "balance_zero": frozenset(
        {EVENT_BALANCE, EVENT_SETTLEMENT, EVENT_LIQUIDATION, EVENT_REPAY}
    ),
    "profit_pct": frozenset({EVENT_SETTLEMENT}),
    "loss_pct": frozenset({EVENT_SETTLEMENT}),
    "daily_profit_pct": frozenset({EVENT_SETTLEMENT, EVENT_BALANCE}),
    "daily_loss_pct": frozenset({EVENT_SETTLEMENT, EVENT_BALANCE}),
    # 连续 / 交易风格
    "win_streak": frozenset({EVENT_SETTLEMENT}),
    "loss_streak": frozenset({EVENT_SETTLEMENT}),
    "loss_pct_continue": frozenset({EVENT_SETTLEMENT}),
    "reopen_within": frozenset({EVENT_SETTLEMENT, EVENT_TRADE, EVENT_LEVERAGE}),
    "stable_loss_10": frozenset({EVENT_SETTLEMENT}),
    "sell_lowest_3": frozenset({EVENT_SETTLEMENT}),
    "buy_highest_3": frozenset({EVENT_SETTLEMENT}),
    "no_trade_1h": frozenset({EVENT_TRADE, EVENT_LEVERAGE, EVENT_SETTLEMENT}),
    "trade_4h": frozenset({EVENT_TRADE, EVENT_LEVERAGE, EVENT_SETTLEMENT}),
    "trade_2_5am": frozenset({EVENT_TRADE, EVENT_LEVERAGE, EVENT_SETTLEMENT}),
    # 杠杆
    "leverage": frozenset({EVENT_LEVERAGE, EVENT_TRADE, EVENT_SETTLEMENT}),
    "leverage_win": frozenset({EVENT_SETTLEMENT}),
    "leverage_loss": frozenset({EVENT_SETTLEMENT, EVENT_LIQUIDATION}),
    # 重置
    "reset": frozenset({EVENT_RESET}),
    "reset_3_no_buji_no_rooftop": frozenset({EVENT_RESET}),
    "reset_3_all_buji": frozenset({EVENT_RESET}),
    "reset_3_all_rooftop": frozenset({EVENT_RESET}),
    # 新闻
    "news_loss": frozenset({EVENT_SETTLEMENT, EVENT_NEWS}),
    "news_reverse_win": frozenset({EVENT_SETTLEMENT, EVENT_NEWS}),

    # ------------------------------------------------------------------
    # AI 量化（2026-10-18，A303）
    # ------------------------------------------------------------------
    # ★ 这里的一条核心设计：**每个 type 只由 1 个事件驱动**（除了 #10）。
    #   已有 type 常常挂 3~5 个事件（如 balance_double 挂了 5 个），
    #   代价是“哪个事件会真的触发它”变得难以预测。策略类成就
    #   都是**某个具体动作的直接后果**，所以能收窄就收窄 ——
    #   将来排查“为什么没解锁”时，只需要看那一个事件有没有人发。

    # 账单类：#1 赛博包身工 / #2 反向印钞机 / #3 赛博叛徒
    #   只能在「策略仓平仓」时判 —— 平仓是唯一会刷新 cumulative_pnl 的动作。
    "strategy_ai_cost_vs_pnl": frozenset({EVENT_STRATEGY_CLOSE}),
    # 状态类：#4 人工智障 / #7 赛博卒子 / #9 赛博久留美
    #   只在「状态跃迁」时判（爆仓、算力不足、暂停、启动……）。
    "strategy_status": frozenset({EVENT_STRATEGY_STATUS}),
    # 时长类：#5 全自动睡后收入
    "strategy_running_hours": frozenset({EVENT_STRATEGY_RUN}),
    # 三引擎：#8 全栈韭菜（也要周期性检查才能发现“第二个引擎也跑过”）
    "strategy_all_tiers": frozenset({EVENT_STRATEGY_RUN}),
    # 入金：#6 火力不足恐惧症
    "strategy_deposit_large": frozenset({EVENT_STRATEGY_DEPOSIT}),
    # 剧情彩蛋：#10 肉身布吉，赛博深圳
    #   ★ 为什么用 EVENT_LIQUIDATION 而不是 strategy_*：
    #     按拍板 Q4，它要在「主账户判为 buji/rooftop」的那一刻判，
    #     而那个时刻**只存在于爆仓强平流程**里（finalize_liquidation 已算好 action）。
    #     若改用 strategy_status 事件，就得在策略侧反向推断主账户结局 ——
    #     而 buji/stay **不落库**（models/rooftop.py），根本推不出来。
    "strategy_profit_after_ruin": frozenset({EVENT_LIQUIDATION}),
    # 反向单：#11 顶级对冲（只在策略开仓后判）
    "strategy_hedge_both_losing": frozenset({EVENT_STRATEGY_OPEN}),
    # 黑天鹅预警：#12 我早有预料（只在策略状态跃迁时判，实际调用点是 pause）
    "strategy_pause_before_black_swan": frozenset({EVENT_STRATEGY_STATUS}),
}


# ===========================================================================
# 进程级状态（日志降噪 + 测试重置）
# ===========================================================================
#: 已警告过的「未知 trigger.type」（避免每次结算都刷屏）
_warned_trigger_types: Set[str] = set()
#: 是否已警告过「成就定义未灌库」
_warned_seed_missing: bool = False
#: 是否已警告过「achievements 表不存在」
_warned_schema_missing: bool = False


def reset_achievement_state() -> None:
    """重置进程级日志状态（测试用，避免用例之间互相影响）。"""
    global _warned_seed_missing, _warned_schema_missing
    _warned_trigger_types.clear()
    _warned_seed_missing = False
    _warned_schema_missing = False


# ===========================================================================
# 纯函数：判定
# ===========================================================================
def _num(context: Mapping[str, Any], key: str) -> Optional[Decimal]:
    """从上下文里取一个数值；缺失 / 非数值 / None 一律返回 None。

    返回 None 而不是抛异常：调用方（各业务写路径）只会传自己知道的数据，
    漏传某个字段是正常情况，不应该让整笔交易失败。

    除 int/float/Decimal 外，**也接受数字字符串**：
      成就数据可能来自 JSON（如导演指令、WebSocket 报文），
      那里数字常常是字符串。解析失败（如 "abc"）则当作缺失。
    """
    value = context.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        # bool 是 int 的子类，这里必须拦掉，否则 True 会被当成 1
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except (ArithmeticError, ValueError):
            return None
    return None


def _flag(context: Mapping[str, Any], key: str) -> bool:
    """取一个布尔标记；只认真正的 True（避免 "false" 字符串被当真的）。"""
    return context.get(key) is True


def _dec_or_none(value: Any) -> Optional[Decimal]:
    """把 **trigger 里的参数** 转成 Decimal；缺失/无法解析返回 None。

    ★ 与 `_num()` 的区别：`_num` 从 **ctx** 里按 key 取值（业务数据），
      本函数直接接收一个值 —— 用于读 `trigger` 里的阀值
      （如 `trig.get("min_cost")`）。

    ★ 为何不直接 `Decimal(str(x))`：trigger 来自 JSONB，理论上可能被人
      手工写成 `"abc"` / `null` / 嵌套 dict。成就判定**永不能抛异常**，
      因此任何非法输入都返回 None，由 handler 判 False（宁可不发，不可乱发）。

    ★ 为何拦掉 bool：`bool` 是 `int` 的子类，`True` 会被 `Decimal("True")` 前
      当作 1 —— 那样 `min_cost: true` 这种错误配置会静默变成一个阀值 1。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except (ArithmeticError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except (ArithmeticError, ValueError):
            return None
    return None


def _ge(context: Mapping[str, Any], key: str, threshold: Any) -> bool:
    """context[key] ≥ threshold（缺失则 False）。"""
    actual = _num(context, key)
    if actual is None:
        return False
    return actual >= Decimal(str(threshold))


def _le(context: Mapping[str, Any], key: str, threshold: Any) -> bool:
    """context[key] ≤ threshold（缺失则 False）。"""
    actual = _num(context, key)
    if actual is None:
        return False
    return actual <= Decimal(str(threshold))


def _gain(context: Mapping[str, Any]) -> Optional[Decimal]:
    """单笔盈利比例（如 0.5 表示 50%）。"""
    return _num(context, "profit_pct")


def _loss(context: Mapping[str, Any]) -> Optional[Decimal]:
    """单笔亏损比例（正数，如 0.5 表示亏 50%）。"""
    return _num(context, "loss_pct")


# ---------------------------------------------------------------------------
# 各 type 的判定实现
#
# 统一约定：
#   trig  —— 成就定义里的 trigger dict（可能带 count / value / seconds）
#   ctx   —— 判定上下文（调用方 data + 本模块补齐的计数器）
# 全部返回 bool，且**绝不抛异常**（缺字段一律判 False）。
# ---------------------------------------------------------------------------
def _hit_liquidation(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """累计爆仓次数 ≥ count（默认 1）。"""
    return _ge(ctx, "liquidation_count", trig.get("count", 1))


def _hit_rooftop(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """累计上天台次数 ≥ count（默认 1）。"""
    return _ge(ctx, "rooftop_count", trig.get("count", 1))


def _hit_loan(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """贷款类：
    · 带 count → 累计借款笔数 ≥ count（first_loan: count=1）
    · 带 value → 单笔借款金额 ≥ value（loan_advanced / sorry_family: 100000）
    """
    if "count" in trig:
        return _ge(ctx, "loan_count", trig["count"])
    if "value" in trig:
        return _ge(ctx, "amount", trig["value"])
    return _ge(ctx, "loan_count", 1)


def _hit_negative(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """资产为负（穿仓）。"""
    balance = _num(ctx, "balance")
    return balance is not None and balance < 0


def _hit_loss_pct(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """单笔亏损比例 ≥ value（value=0.5 表示亏一半）。"""
    return _ge(ctx, "loss_pct", trig.get("value", 0))


def _hit_profit_pct(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """单笔盈利比例 ≥ value（value=1.0 表示翻倍）。"""
    return _ge(ctx, "profit_pct", trig.get("value", 0))


def _hit_balance_double(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """资产翻倍：balance ≥ 初始资金 × 2。"""
    balance = _num(ctx, "balance")
    initial = _num(ctx, "initial_balance")
    if balance is None or initial is None or initial <= 0:
        return False
    return balance >= initial * 2


def _hit_balance_zero(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """资产归零（≤ 0）。"""
    balance = _num(ctx, "balance")
    return balance is not None and balance <= 0


def _hit_daily_profit_pct(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """单日盈利比例 ≥ value（百分数形式的比例，如 5.0 表示 +500%）。"""
    return _ge(ctx, "daily_profit_pct", trig.get("value", 0))


def _hit_daily_loss_pct(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """单日亏损比例 ≥ value。"""
    return _ge(ctx, "daily_loss_pct", trig.get("value", 0))


def _hit_win_streak(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连胜 ≥ count。"""
    return _ge(ctx, "win_streak", trig.get("count", 1))


def _hit_loss_streak(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连亏 ≥ count。"""
    return _ge(ctx, "loss_streak", trig.get("count", 1))


def _hit_loss_pct_continue(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """单日亏损超 value 后**继续交易**：需要亏损幅度达标且带「继续交易」标记。"""
    return _ge(ctx, "loss_pct", trig.get("value", 0)) and _flag(ctx, "continued_trading")


def _hit_reopen_within(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """爆仓后 seconds 秒内再次开仓。"""
    seconds = _num(ctx, "reopen_seconds")
    if seconds is None:
        return False
    return seconds <= Decimal(str(trig.get("seconds", 60)))


def _hit_reset(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """重置次数 ≥ count。"""
    return _ge(ctx, "reset_count", trig.get("count", 1))


def _hit_reset_3_outcomes(expected: Sequence[str]) -> Callable[[Mapping[str, Any], Mapping[str, Any]], bool]:
    """「最近三次重开」的三种结局判定（实验之路春常在 / 布吉人 / 欸庄家）。

    上下文里 `last_3_outcomes` 是最近三次重开后的去向列表（code: buji / stay / rooftop）。
    要求**恰好三次**都已记录，才能判定（不足三次不触发）。
    """
    expected_set = set(expected)

    def _hit(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
        outcomes = ctx.get("last_3_outcomes")
        if not isinstance(outcomes, (list, tuple)) or len(outcomes) != 3:
            return False
        return set(outcomes) == expected_set

    return _hit


def _hit_leverage(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """使用杠杆 ≥ value（value=10 / 100 / 1000）。"""
    return _ge(ctx, "leverage", trig.get("value", 1))


def _hit_leverage_win(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """高杠杆且盈利。"""
    if not _ge(ctx, "leverage", trig.get("value", 1)):
        return False
    pnl = _num(ctx, "pnl")
    return pnl is not None and pnl > 0


def _hit_leverage_loss(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """高杠杆且亏损。"""
    if not _ge(ctx, "leverage", trig.get("value", 1)):
        return False
    pnl = _num(ctx, "pnl")
    return pnl is not None and pnl < 0


def _hit_loan_repay_within(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """借款后 value 秒内还清（value=3600 即 1 小时极限）。

    除了时间，还要求**本次借款金额达到大额门槛**吗？不要求 ——
    定义里的 trigger 只有 value=3600，这里只按时间判定（严格照定义）。
    """
    seconds = _num(ctx, "repay_seconds")
    if seconds is None or seconds < 0:
        return False
    return seconds <= Decimal(str(trig.get("value", 3600)))


def _hit_interest_over_principal(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """利息超过本金。"""
    interest = _num(ctx, "interest")
    principal = _num(ctx, "principal")
    if interest is None or principal is None:
        return False
    return interest > principal


def _hit_sell_lowest_3(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连续三次在最低点卖出（由结算判定方给出标记）。"""
    return _flag(ctx, "sell_lowest_3")


def _hit_buy_highest_3(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连续三次在最高点买入。"""
    return _flag(ctx, "buy_highest_3")


def _hit_stable_loss_10(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连续十次亏损且金额相近。"""
    return _flag(ctx, "stable_loss_10")


def _hit_no_trade_1h(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连续一小时未交易。"""
    return _flag(ctx, "no_trade_1h")


def _hit_trade_4h(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """连续交易四小时。"""
    return _flag(ctx, "trade_4h")


def _hit_trade_2_5am(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """凌晨 2~5 点交易。"""
    return _flag(ctx, "trade_2_5am")


def _hit_liquidation_within(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """爆仓后 value 秒内再次爆仓（value=600）。"""
    seconds = _num(ctx, "seconds_since_last_liquidation")
    if seconds is None or seconds < 0:
        return False
    return seconds <= Decimal(str(trig.get("seconds", 600)))


def _hit_director_liquidate(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """被导演强平次数 ≥ count（3 / 10）。"""
    return _ge(ctx, "director_liquidation_count", trig.get("count", 1))


def _hit_insert_liquidation(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """被导演插针导致爆仓。"""
    return _flag(ctx, "insert_caused_liquidation")


def _hit_news_loss(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """根据新闻交易后亏损。"""
    return _flag(ctx, "news_caused_loss")


def _hit_news_reverse_win(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """根据新闻反向交易后盈利。"""
    return _flag(ctx, "news_reverse_win")


# ---------------------------------------------------------------------------
# AI 量化（2026-10-18，A303）
#
# ★★ 全部保持**纯函数**（只读 ctx，不查库）。这不是洁癖，有三个实际好处：
#   1) `test_empty_context_never_hits` 能逐条覆盖（那条断言要求空 ctx 一律 False）；
#   2) 判定逻辑可脱离数据库单测（不需建表、不需会话）；
#   3) 代价可控：每个调用点自己知道“这次发生了什么”，它算好一个原始值传进来
#      比 handler 内部发 SQL 更便宜（策略 runner 每分钟对每个策略跑一次）。
# ---------------------------------------------------------------------------
def _hit_strategy_ai_cost_vs_pnl(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """账单类：#1 赛博包身工 / #2 反向印钞机 / #3 赛博叛徒。

    三者本质是同一个谓词 `(ai_cost, pnl)` 的不同阀值，所以合用一个 type，
    用 `mode` 区分（否则就是 3 份复制粘贴的 handler，改一处必漏另两处 = S8）。

    ctx 需要：`ai_cost`（累计 AI 消耗，正数）、`strategy_pnl`（累计净盈亏，可负）
    口径（Q2 拍板）：**单策略**，不是玩家全部策略汇总。

    :param mode:
      · ``negative``      —— cost > min_cost 且 pnl < 0            （#1）
      · ``cost_over_pnl`` —— cost > pnl 且 cost > min_cost         （#2）
      · ``small_loss``    —— |pnl| < max_abs_pnl 且 cost > min_cost（#3）
                             ⚠ Q3 拍板：绝对值。若写成 `pnl > -100`，
                             “赚了 50”也会命中，而成就叫“叛徒”（该亏不亏）。
    """
    cost = _num(ctx, "ai_cost")
    pnl = _num(ctx, "strategy_pnl")
    if cost is None or pnl is None:
        return False

    mode = str(trig.get("mode") or "negative")

    # 所有 mode 都要求“花了不少算力”，否则新建策略的 0 消耗会直接命中 #3
    min_cost = _dec_or_none(trig.get("min_cost"))
    if min_cost is not None and cost <= min_cost:
        return False

    if mode == "negative":
        return pnl < 0
    if mode == "cost_over_pnl":
        return cost > pnl
    if mode == "small_loss":
        max_abs = _dec_or_none(trig.get("max_abs_pnl"))
        if max_abs is None:
            return False
        return abs(pnl) < max_abs
    # 未知 mode：不猜，直接 False（宁可不解锁，也不乱发）
    return False


def _hit_strategy_status(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """状态类：#4 人工智障 / #7 赛博卒子 / #9 赛博久留美。

    ctx 需要：`strategy_status`（字符串）；可选 `pool`、`balance`（由 build_context 补齐）。

    ★ 为什么 #9 不单独加一个 type：它与 #4 是**同一个事件**（策略爆仓），
      只多一个「主账户还有钱」的条件。而 `build_context` **本来就无条件写入
      `ctx["balance"]`**（已有 42 条成就都要用它）→ 加个可选参数就够。
    """
    expected = trig.get("status")
    if not expected:
        return False
    # 不比较枚举对象，统一比字符串：上下文可能来自 JSON
    actual = ctx.get("strategy_status")
    if actual is None:
        return False
    if str(getattr(actual, "value", actual)) != str(expected):
        return False

    # 可选条件：池子余额 ≤ max_pool（#7 赛博卒子）
    if "max_pool" in trig:
        if not _le(ctx, "pool", trig["max_pool"]):
            return False

    # 可选条件：主账户余额 ≥ min_balance（#9 赛博久留美）
    if "min_balance" in trig:
        if not _ge(ctx, "balance", trig["min_balance"]):
            return False

    return True


def _hit_strategy_running_hours(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """#5 全自动睡后收入：单策略**连续**运行 ≥ hours 小时。

    ctx 需要：`running_seconds`（本次连续运行秒数）。

    ★ 为何不能直接拿 `now - created_at` 当运行时长：
      创建后可能放三天才启动，且暂停/离线都不应该算作在跑。
      真正的起点是 `strategies.started_at`（本轮新增的列，A303）。
    ★ 为何取 `>=`：边界值（恰好 24 小时）也该发 —— 玩家掐着点看到的话，
      差 1 秒不给会很别扭。
    """
    hours = _dec_or_none(trig.get("hours"))
    if hours is None or hours <= 0:
        return False
    return _ge(ctx, "running_seconds", hours * Decimal("3600"))


def _hit_strategy_all_tiers(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """#8 全栈韭菜：指定的每个 tier 都至少创建过策略并运行 ≥ min_seconds。

    ctx 需要：`qualified_tiers`（已满足时长要求的 tier 字符串列表）。

    ★ “运行 ≥ min_seconds”这个附加条件为何必要：
      若只看“创建过”，玩家把三个策略都创建→立刻停止就能拿到成就，
      那它就是一个「点了三次按钮」的成就，与“三种引擎都真正跑过”的叙事不符。
    """
    required = trig.get("tiers") or []
    if not isinstance(required, (list, tuple, set, frozenset)) or not required:
        return False
    # 上下文里可能是 list / set / tuple，统一成集合比较
    qualified = ctx.get("qualified_tiers")
    if not isinstance(qualified, (list, tuple, set, frozenset)):
        return False
    return {str(t) for t in required} <= {str(t) for t in qualified}


def _hit_strategy_deposit_large(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """#6 火力不足恐惧症：**单次**入金 ≥ min_amount。

    ctx 需要：`deposit_amount`（本次入金金额，不是累计）。

    ★ 为何是单次而不是累计：成就名里的“恐惧症”指的是“一次性灌一堆钱”这个动作，
      而累计口径下玩家分 10 次各存 10 万也能凑够，那就不叫“单次入金”了。
    """
    min_amount = _dec_or_none(trig.get("min_amount"))
    if min_amount is None:
        return False
    return _ge(ctx, "deposit_amount", min_amount)


def _hit_strategy_profit_after_ruin(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """#10 肉身布吉，赛博深圳：主账户结局为 buji/rooftop 且**当前有策略在盈利地跑**。

    ctx 需要：`outcome_code`（buji/stay/rooftop）、`profitable_running_count`（运行中且盈利的策略数）。

    ★ 为何需要“还在 running”：若只看“有过盈利策略”，那么玩家三个月前赚过一笔、
      现在全部停掉也能触发 —— 那就不是“赛博分身还在替你赚钱”了。
    """
    outcomes = trig.get("outcomes") or ["buji", "rooftop"]
    if not isinstance(outcomes, (list, tuple, set, frozenset)):
        return False
    actual = ctx.get("outcome_code")
    if actual is None or str(actual) not in {str(o) for o in outcomes}:
        return False
    return _ge(ctx, "profitable_running_count", 1)


def _hit_strategy_hedge_both_losing(trig: Mapping[str, Any], ctx: Mapping[str, Any]) -> bool:
    """#11 顶级对冲：手动单与策略仓方向相反，且两者都在亏。

    ctx 需要：`hedge_both_losing`（布尔）—— 由**调用点**算好（要 join 持仓 + 现价）。

    ★ 为何不在 handler 里查：handler 保持纯函数（见本节开头）。
      而且这个判定需要「现价」与「两个域的钱包快照」，
      调用点（trade 开仓后）恰好两样都已在手上，比在 handler 里重新取更便宜也更准。
    """
    return _flag(ctx, "hedge_both_losing")


def _hit_strategy_pause_before_black_swan(
    trig: Mapping[str, Any], ctx: Mapping[str, Any]
) -> bool:
    """#12 我早有预料：黑天鹅触发前 seconds 秒内有策略被**手动**暂停。

    ctx 需要：`seconds_before_black_swan`（暂停时刻距上一次黑天鹅的秒数）。

    ★ 必须要求 `>= 0`：若为负数，说明暂停发生在黑天鹅**之后** ——
      那是“事后捶胸”，不是“早有预料”。只看 `<= seconds` 会把两者混为一谈。
    ★ 为何“手动”：runner 的离线自动暂停不算 —— 人不在而自动暂停，
      不可能“预料”到下一只黑天鹅，那是巧合而不是预知。
      因此这个标记只由 API 层的 pause（玩家亲自点）传入。
    """
    seconds = _dec_or_none(trig.get("seconds", 60))
    if seconds is None or seconds <= 0:
        return False
    actual = _num(ctx, "seconds_before_black_swan")
    if actual is None:
        return False
    return Decimal("0") <= actual <= seconds


#: type → 判定函数（与 constants.ACHIEVEMENT_TRIGGER_TYPES 必须一一对应）
TRIGGER_HANDLERS: Dict[str, Callable[[Mapping[str, Any], Mapping[str, Any]], bool]] = {
    "liquidation": _hit_liquidation,
    "rooftop": _hit_rooftop,
    "loan": _hit_loan,
    "negative": _hit_negative,
    "loss_pct": _hit_loss_pct,
    "profit_pct": _hit_profit_pct,
    "balance_double": _hit_balance_double,
    "balance_zero": _hit_balance_zero,
    "daily_profit_pct": _hit_daily_profit_pct,
    "daily_loss_pct": _hit_daily_loss_pct,
    "win_streak": _hit_win_streak,
    "loss_streak": _hit_loss_streak,
    "loss_pct_continue": _hit_loss_pct_continue,
    "reopen_within": _hit_reopen_within,
    "reset": _hit_reset,
    "reset_3_no_buji_no_rooftop": _hit_reset_3_outcomes(("stay", "stay", "stay")),
    "reset_3_all_buji": _hit_reset_3_outcomes(("buji", "buji", "buji")),
    "reset_3_all_rooftop": _hit_reset_3_outcomes(("rooftop", "rooftop", "rooftop")),
    "leverage": _hit_leverage,
    "leverage_win": _hit_leverage_win,
    "leverage_loss": _hit_leverage_loss,
    "loan_repay_within": _hit_loan_repay_within,
    "interest_over_principal": _hit_interest_over_principal,
    "sell_lowest_3": _hit_sell_lowest_3,
    "buy_highest_3": _hit_buy_highest_3,
    "stable_loss_10": _hit_stable_loss_10,
    "no_trade_1h": _hit_no_trade_1h,
    "trade_4h": _hit_trade_4h,
    "trade_2_5am": _hit_trade_2_5am,
    "liquidation_within": _hit_liquidation_within,
    "director_liquidate": _hit_director_liquidate,
    "insert_liquidation": _hit_insert_liquidation,
    "news_loss": _hit_news_loss,
    "news_reverse_win": _hit_news_reverse_win,

    # ---- AI 量化（2026-10-18，A303）----
    "strategy_ai_cost_vs_pnl": _hit_strategy_ai_cost_vs_pnl,
    "strategy_status": _hit_strategy_status,
    "strategy_running_hours": _hit_strategy_running_hours,
    "strategy_all_tiers": _hit_strategy_all_tiers,
    "strategy_deposit_large": _hit_strategy_deposit_large,
    "strategy_profit_after_ruin": _hit_strategy_profit_after_ruin,
    "strategy_hedge_both_losing": _hit_strategy_hedge_both_losing,
    "strategy_pause_before_black_swan": _hit_strategy_pause_before_black_swan,
}

# 自检（导入期）：handler 表与白名单必须一致，否则「定义了但永远解锁不了」
_missing_handlers = ACHIEVEMENT_TRIGGER_TYPES - set(TRIGGER_HANDLERS)
if _missing_handlers:  # pragma: no cover - 属于编码错误，应在开发期暴露
    raise RuntimeError(f"成就 trigger.type 缺少判定实现：{sorted(_missing_handlers)}")


def check_trigger(
    trigger: Optional[Mapping[str, Any]],
    event: str,
    context: Optional[Mapping[str, Any]] = None,
) -> bool:
    """判定单条成就是否命中（纯函数）。

    :param trigger: 成就定义里的 trigger（如 {"type": "liquidation", "count": 1}）
    :param event:   本次业务事件名（EVENT_* 之一）
    :param context: 判定上下文（调用方 data + 计数器）
    :return: 是否命中

    判定顺序（每一步都可能直接返回 False）：
      1) trigger 为空 / type 为空 → False
      2) type 不在白名单 → **记 warning**（每进程每类型一次）+ False
      3) 事件不对口（type 不该由该事件驱动）→ False
      4) 交给具体 handler 比较数值

    ⚠️ 绝不抛异常：成就判定是业务写路径上的副作用，
       任何异常都不该让「下单 / 平仓 / 借款」失败。
    """
    ctx: Mapping[str, Any] = context or {}

    if not trigger or not isinstance(trigger, Mapping):
        return False
    trigger_type = trigger.get("type")
    if not trigger_type:
        return False

    # ---- 2. 白名单校验（未知 type 记 warning，不抛异常）----
    handler = TRIGGER_HANDLERS.get(str(trigger_type))
    if handler is None:
        if trigger_type not in _warned_trigger_types:
            _warned_trigger_types.add(str(trigger_type))
            logger.warning(
                "未知的成就 trigger.type=%r，该成就将永远无法解锁（请检查定义与代码是否同步）",
                trigger_type,
            )
        return False

    # ---- 3. 事件对口检查 ----
    allowed_events = TRIGGER_EVENTS.get(str(trigger_type))
    if allowed_events is not None and event not in allowed_events:
        return False

    # ---- 4. 数值判定 ----
    try:
        return bool(handler(trigger, ctx))
    except Exception as exc:  # noqa: BLE001 - 判定失败不能影响业务
        logger.warning("成就 trigger=%r 判定异常（按未命中处理）：%s", trigger, exc)
        return False


# ===========================================================================
# 上下文组装（把 DB 里的计数器补齐）
# ===========================================================================
async def _count_liquidations(session: AsyncSession, user_id: int) -> int:
    """累计爆仓次数（结算单里 reason=liquidated 的笔数）。

    直接用枚举比较而不是 `reason.like("liquidated")`：
    reason 列是 Enum 类型（VARCHAR + CHECK），用枚举比较才能保证绑定值正确。
    """
    stmt = select(func.count()).select_from(Settlement).where(
        Settlement.user_id == user_id,
        Settlement.reason == SettlementReason.LIQUIDATED,
    )
    return int((await session.execute(stmt)).scalar_one())


async def _count_rooftops(session: AsyncSession, user_id: int) -> int:
    """累计上天台次数。"""
    stmt = select(func.count()).select_from(RooftopRecord).where(
        RooftopRecord.user_id == user_id
    )
    return int((await session.execute(stmt)).scalar_one())


async def _count_loans(session: AsyncSession, user_id: int) -> int:
    """累计借款笔数（含已还清，用于「第一次贷款」这类里程碑）。"""
    stmt = select(func.count()).select_from(Loan).where(Loan.user_id == user_id)
    return int((await session.execute(stmt)).scalar_one())


async def _count_director_liquidations(session: AsyncSession, user_id: int) -> int:
    """被导演强平的次数（按 director_logs 统计）。

    ★ 为什么要额外过滤 `closed_count > 0`：
      导演可以点「强平」而玩家根本没有持仓（一次误点、或刚被平完）。
      这种**空操作**也会写一条 director_logs（因为要留痕），
      但它显然不构成「被强平一次」。
      若不过滤，「导演连点 3 次空强平」就能刷出「导演亲儿子」成就。
      （这个缺陷是被 tests/test_api_director.py 里的成就用例抓到的。）

    过滤规则：detail.closed_count 存在且为 0 → 不计；缺失（早期日志）→ 计入。
    后者是为了向后兼容：在加 closed_count 字段之前写下的日志仍然有效。

    ⚠️ 为什么用枚举/字符串前缀而不是 `reason.like`：
      本表是 director_logs，action 是普通 VARCHAR；这里用 like("%liquidat%") 是
      为了兼容 action 写作 "liquidate" 与 "director_liquidate" 两种写法。
    """
    stmt = select(DirectorLog.action, DirectorLog.detail).where(
        DirectorLog.action.like("%liquidat%")
    )
    rows = (await session.execute(stmt)).all()
    total = 0
    for _action, detail in rows:
        if not isinstance(detail, Mapping):
            continue
        target = detail.get("user_id")
        if target is None:
            continue
        try:
            if int(target) != int(user_id):
                continue
        except (TypeError, ValueError):
            continue

        # 空操作（没有任何持仓被平）不算「被强平」
        closed = detail.get("closed_count")
        if isinstance(closed, (int, float)) and closed <= 0:
            continue

        total += 1
    return total


async def build_context(
    session: AsyncSession,
    user: User,
    data: Optional[Mapping[str, Any]] = None,
    *,
    include_counters: bool = True,
) -> Dict[str, Any]:
    """组装判定上下文：**调用方 data 优先**，其次补齐 DB 计数器与账户信息。

    :param data: 业务写路径自己知道的数据（如 pnl / loss_pct / leverage / amount）
    :param include_counters: 是否补 4 类 DB 计数器（爆仓 / 天台 / 贷款 / 导演强平）。
        ★ 为什么需要这个开关（2026-10-18，A303）：
          那 4 个计数器是 4 次 count 聚合，原本**无条件**执行（当时成就少、调用点也少）。
          而 AI 量化成就一个都不用它们（它们看的是策略自己的字段），
          却会由策略 runner 每分钟触发 —— 白白多 4 次查询 × N 个策略。
          传 False 就跳过；默认 True 保持既有调用点行为不变。
        ⚠️ 若将来某个策略类成就用到计数器，必须改成 True，否则它永远拿不到值。
           （表现为“成就永远不解锁”，而不是报错 —— 所以这里只给一个开关、
             而不是“自动判断”，避免引入“猜哪些 type 需要计数器”的隐式逻辑。）
    :return: 判定上下文 dict

    为什么要有 DB 补数这一步：
      业务写路径只该关心「这笔操作发生了什么」，不该被迫去数
      「我一共爆仓过几次」。把计数器集中在这里，调用方就能写成一行
      `await check_achievements(session, user, EVENT_LIQUIDATION)`。
    """
    ctx: Dict[str, Any] = dict(data or {})

    # ---- 账户信息（余额类成就需要，任何事件都可用）----
    ctx.setdefault("balance", user.balance)
    ctx.setdefault("initial_balance", settings.INITIAL_BALANCE)
    if user.reset_count is not None:
        ctx.setdefault("reset_count", user.reset_count)

    if not include_counters:
        # ★ 提前返回：4 个 count 聚合全跳过（策略类成就只用上面那三个账户字段）
        return ctx

    # ---- DB 计数器（按需查询，避免无谓往返）----
    # 说明：这里只在「有未解锁成就可能用到该计数器」时才查，但为保持实现简单与可预测，
    #       统一补齐四类计数器；它们各自都是一次 count 聚合，成本很低。
    ctx.setdefault("liquidation_count", await _count_liquidations(session, user.id))
    ctx.setdefault("rooftop_count", await _count_rooftops(session, user.id))
    ctx.setdefault("loan_count", await _count_loans(session, user.id))
    ctx.setdefault(
        "director_liquidation_count", await _count_director_liquidations(session, user.id)
    )
    return ctx


# ===========================================================================
# 解锁
# ===========================================================================
@dataclass
class UnlockedAchievement:
    """一条刚解锁的成就（供广播与测试使用）。"""

    code: str
    name: str
    description: str

    def as_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "name": self.name, "description": self.description}


async def _load_achievement_ids(session: AsyncSession) -> Dict[str, int]:
    """取 code → achievements.id 映射。

    表不存在或定义未灌库时返回空 dict，并由调用方给出一次性告警
    （见文件头「三处不能抛异常」）。
    """
    global _warned_seed_missing, _warned_schema_missing

    try:
        rows = (await session.execute(select(Achievement.code, Achievement.id))).all()
    except Exception as exc:  # noqa: BLE001 - 表不存在（未迁移 / 测试未建表）
        if not _warned_schema_missing:
            _warned_schema_missing = True
            logger.warning(
                "achievements 表不可用，成就判定已跳过（不影响交易）：%s", exc
            )
        return {}

    mapping = {code: int(achievement_id) for code, achievement_id in rows}

    if not mapping and not _warned_seed_missing:
        _warned_seed_missing = True
        logger.warning(
            "achievements 表为空：成就定义尚未灌库，判定将不会解锁任何成就。"
            "请执行 `python -m scripts.seed_data`"
        )
    return mapping


async def unlock(
    session: AsyncSession,
    user_id: int,
    achievement_id: int,
    unlocked_at: Optional[datetime] = None,
) -> UserAchievement:
    """写入一条解锁记录（幂等：复合主键 (user_id, achievement_id) 防重复）。

    ⚠️ 调用方应先确认该成就**尚未解锁**（check_achievements 已做），
       否则这里会因主键冲突报错。本函数只 flush，不 commit（规则 T5）。
    """
    link = UserAchievement(
        user_id=user_id,
        achievement_id=achievement_id,
        unlocked_at=unlocked_at or _now_utc(),
    )
    session.add(link)
    await session.flush()
    return link


async def _notify(user_id: int, unlocked: Sequence[UnlockedAchievement]) -> None:
    """推送成就解锁消息（失败不影响已落库的解锁）。

    惰性导入 broadcast：
      services.broadcast 会 import ws.manager，而 ws 层未来可能反向依赖 services。
      惰性导入把这条边从「模块加载期」推迟到「调用期」，从根上避免循环依赖
      （本项目在 ws/__init__.py 上已经踩过一次循环导入）。
    """
    if not unlocked:
        return
    try:
        from app.services.broadcast import broadcast_achievement

        # ★★ 单笔隔离（本轮审计新增）：以前是 `for item in unlocked: await broadcast_achievement(...)`
        #   外头只有一个大 try —— 于是**第一条推失败就会中断整个循环**，
        #   同一次解锁里的后续成就永远不会出现在玩家屏幕上。
        #   现在每题独立（每次广播内部虽然也有 `_safe_broadcast`，
        #   但那个保险在 broadcast 模块里，不应被当成本条循环的依赖）。
        for item in unlocked:
            try:
                await broadcast_achievement(
                    user_id, code=item.code, name=item.name, description=item.description
                )
            except Exception as exc:  # noqa: BLE001 - 单条成就广播失败不影响其它条
                logger.debug("成就广播失败（已跳过该条）%s: %s", item.code, exc)
    except Exception as exc:  # noqa: BLE001 - 推送失败不该影响业务
        logger.debug("成就广播失败（已忽略）：%s", exc)


# ===========================================================================
# 主入口
# ===========================================================================
async def safe_check_achievements(
    session: AsyncSession,
    user: User,
    event: str,
    data: Optional[Mapping[str, Any]] = None,
    *,
    notify: bool = True,
    include_counters: bool = True,
) -> List[UnlockedAchievement]:
    """check_achievements 的**永不抛异常**版本（业务写路径请用这个）。

    为什么需要这层包装：
      成就解锁是挂在「下单 / 平仓 / 借款 / 强平」热路径上的**副作用**。
      它出任何问题都不能把已经完成的主操作（单下成了、钱了扣了、仓平了）拉回来。
      check_achievements 内部已经处理了大部分情况，这里再兜一层，
      把可能的意外（如会话状态异常、连接类故障）压成一条日志。

    :return: 新解锁的成就列表；异常时返回空列表
    """
    try:
        return await check_achievements(
            session, user, event, data, notify=notify, include_counters=include_counters
        )
    except Exception as exc:  # noqa: BLE001 - 成就失败不得影响主流程
        logger.warning("成就判定失败（已忽略，不影响本次操作）：%s", exc)
        return []


async def check_achievements(
    session: AsyncSession,
    user: User,
    event: str,
    data: Optional[Mapping[str, Any]] = None,
    *,
    notify: bool = True,
    include_counters: bool = True,
) -> List[UnlockedAchievement]:
    """检查并解锁成就（业务写路径在动作完成后调用）。

    :param session: 异步会话；只 flush，不 commit（规则 T5）
    :param user:    用户
    :param event:   业务事件名（EVENT_* 之一）
    :param data:    本次事件的数据（如 pnl / leverage / amount）
    :param notify:  是否通过 WebSocket 推送（测试 / 批处理可关掉）
    :param include_counters: 是否补 4 类 DB 计数器（策略类成就传 False，见 build_context）
    :return: 本次**新解锁**的成就列表（已解锁的不再返回）

    流程：
      1) 取全部成就定义（constants）与已解锁集合（DB）
      2) 组装判定上下文（data + DB 计数器 + 账户信息）
      3) 对未解锁的逐条判定，命中则写 user_achievements
      4) 推送 WebSocket

    本函数**永不抛异常**（除 DB 连接类异常外）：
    它是业务写路径上的**副作用**，绝不能因为成就系统的问题让玩家下单失败。
    """
    if event not in ALL_EVENTS:
        logger.warning("未知的成就事件名 event=%r（已忽略）", event)
        return []

    # 本函数会修改模块级告警标记（一次性告警，避免刷屏）
    global _warned_seed_missing

    # ---- 1. 定义与已解锁集合 ----
    achievement_ids = await _load_achievement_ids(session)
    if not achievement_ids:
        return []  # 表不可用 / 未灌库，已由 _load_achievement_ids 告警

    unlocked_stmt = select(UserAchievement.achievement_id).where(
        UserAchievement.user_id == user.id
    )
    unlocked_ids: Set[int] = {
        int(row) for row in (await session.execute(unlocked_stmt)).scalars().all()
    }

    # ---- 2. 上下文 ----
    context = await build_context(session, user, data, include_counters=include_counters)

    # ---- 3. 逐条判定 ----
    newly: List[UnlockedAchievement] = []
    now = _now_utc()

    for spec in ACHIEVEMENTS:
        achievement_id = achievement_ids.get(spec.code)
        if achievement_id is None:
            # 定义在代码里、但库里没有（例如新增成就后忘了重跑 seed_data）。
            # 这类不一致同样属于静默故障，用一次性告警暴露。
            if not _warned_seed_missing:
                _warned_seed_missing = True
                logger.warning(
                    "成就 %r 在代码定义里存在但数据库中缺失，请重跑 `python -m scripts.seed_data`",
                    spec.code,
                )
            continue
        if achievement_id in unlocked_ids:
            continue  # 已解锁，跳过（幂等的关键）

        if not check_trigger(spec.trigger, event, context):
            continue

        await unlock(session, user.id, achievement_id, now)
        unlocked_ids.add(achievement_id)
        newly.append(
            UnlockedAchievement(
                code=spec.code, name=spec.name, description=spec.description
            )
        )
        logger.info("成就解锁：user=%s code=%s（%s）", user.id, spec.code, spec.name)

    # ---- 4. 推送 ----
    if notify and newly:
        await _notify(user.id, newly)

    return newly


# ===========================================================================
# 查询
# ===========================================================================
@dataclass
class UserAchievementInfo:
    """已解锁成就（含解锁时间）。"""

    code: str
    name: str
    description: Optional[str]
    unlocked_at: datetime

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "unlocked_at": self.unlocked_at.isoformat(),
        }


async def get_user_achievements(
    session: AsyncSession, user_id: int
) -> List[UserAchievementInfo]:
    """取用户已解锁的成就（按解锁时间倒序）。"""
    stmt = (
        select(UserAchievement, Achievement)
        .join(Achievement, Achievement.id == UserAchievement.achievement_id)
        .where(UserAchievement.user_id == user_id)
        .order_by(UserAchievement.unlocked_at.desc(), Achievement.code.asc())
    )
    rows = (await session.execute(stmt)).all()
    return [
        UserAchievementInfo(
            code=achievement.code,
            name=achievement.name,
            description=achievement.description,
            unlocked_at=link.unlocked_at,
        )
        for link, achievement in rows
    ]


def get_all_achievements(*, include_hidden: bool = False) -> List[AchievementSpec]:
    """取全部成就定义。

    :param include_hidden: 是否包含隐藏成就。
        默认 False —— 未解锁的隐藏成就**不应展示**（设计文档 5.2.12），
        因此默认只返回非隐藏的 37 条。若前端已知道某隐藏成就已解锁，
        自行从 include_hidden=True 的结果里筛即可。

    注意：这里读的是**代码里的定义**（constants），不查库。
    需要「定义 + 用户解锁状态」请用 api/achievement.py 的 list 接口。
    """
    if include_hidden:
        return list(ACHIEVEMENTS)
    return [spec for spec in ACHIEVEMENTS if not spec.hidden]


def achievement_definition(code: str) -> Optional[AchievementSpec]:
    """按 code 取定义（便捷转发，避免调用方直接 import constants）。"""
    return achievement_by_code(code)
