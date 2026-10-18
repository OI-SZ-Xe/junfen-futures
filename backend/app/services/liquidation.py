# 文件路径: backend/app/services/liquidation.py
# 用途: 爆仓检查、强制平仓、爆仓后三选一去向、上天台记录。
#
# 设计说明（设计文档 8.3 强平 / 9.2 爆仓后处理 / 7.5 爆仓后处理）
# ------------------------------------------------------------------
# 【爆仓触发条件】（用户确认规则 + A145 分档改制）
#   保证金率 ≤ **该持仓开仓时锁定的维持保证金率**
#     保持按杠杆分档：1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%
#     （方案 A：门槛越低=触发越晚=越宽松，所以低杠杆档的值反而最小）
#     · 该门槛存在 positions.maintenance_margin_rate（开仓时锁定），
#       所以**新规则不会回头改动已持仓玩家的爆仓线**。
#     · 旧持仓（该列为 NULL）一律按改制前的 0.5% 处理。
#     · 账户层面：只要**任意一笔**自己的门槛被击穿，就进入强平流程。
#   保证金率 = (账户权益 − Σ 占用保证金) ÷ Σ 占用保证金
#
# 【强平顺序】（用户确认规则：先平亏损最大，已确认为最终规则）
#   按浮动盈亏**从小到大**排序（最亏的排最前），逐个平仓；
#   每平一个就重新计算保证金率，**逐笔**判该笔自己的门槛：
#   未被击穿的持仓**不会被连带平掉**（分档后不同持仓门槛不同，见 liquidate 内的长注释）。
#   依据：设计文档 8.3 的文字注释「按亏损最大排序」；
#   同一段伪代码里的 sorted(..., reverse=True) 与注释矛盾，已确认为**笔误**，
#   以文字注释为准（即升序）。
#
# 【爆仓后三选一】（设计文档 9.2；**口径已于 2026-10-15 修正，见下**）
#   total_assets = 用户余额
#   total_debt   = 剩余本金 + 未付利息（无贷款则为 0）
#
#   1) assets < 0            → rooftop   ★★ 穿仓优先（不看欠款）
#   2) 无欠款：
#        assets == 0         → buji   离开鹏城实验，前往布吉中学
#        assets > 0          → stay   留在深圳实验
#   3) 有欠款：
#        assets ≥ debt 且还完正好归零 → buji
#        assets ≥ debt 且还有剩余     → stay
#        assets < debt（还不上）      → rooftop  上天台
#
# ★★ 【2026-10-15 修正：旧裁定写反了，已推翻】
#   本文件原先记录的是「已确认**以 9.2 为准**」：
#     · 余额为负且无欠款 → buji（布吉）
#     · 余额为负且有欠款 → rooftop（上天台）
#   它把「资产 < 0」（穿仓）归进了布吉 —— 现场表现为：
#     总资产 -2,440,000,000,000.00、总欠款 0.00 → 系统判定「离开鹏城实验」。
#   用户拍板的口径（msg 43）是：
#     · 布吉   = 资产**归零**且无欠款
#     · 上天台 = **穿仓（资产 < 0）** 或 欠款还不上
#     · 其余   = 留在深圳实验
#   ⇒ 现在 **资产为负 → 直接上天台**（不看欠款），不再区分“有没有欠款”。
#   ⚠️ 这是一个**反直觉的反转**（旧注释里还专门把“负余额无欠款→布吉”写成“已确认”），
#      所以：不要再改回 `assets <= 0` —— 那正是本轮修的 bug。
#      也不要再引用旧的「以 9.2 为准」那句：它已被上表取代。
#
# 【事务边界】
#   与 trade / position 一致：只 flush，不 commit，由调用方掌控事务。
#   强平是多步写操作（多次平仓 + 可能的写天台记录），必须整体原子提交。

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, ErrorCode
from app.core.logging import get_logger
from app.models.base import RooftopReason, SettlementReason
from app.models.position import Position
from app.models.rooftop import RooftopRecord
from app.models.user import User
from app.services.achievement import (
    EVENT_LIQUIDATION,
    EVENT_ROOFTOP,
    safe_check_achievements,
)
from app.services.position import (
    CloseResult,
    calc_margin_ratio,
    close_position,
    fetch_open_positions,
    # ★ 按钱包域查持仓（频道资金独立）：巡张必须只看“本域”的仓
    fetch_open_positions_in_scope,
    is_liquidation_triggered,
    money,
    open_only,
    position_maintenance_margin,
    risk_snapshot,
    unrealized_pnl,
)
from app.services.trade import get_active_loan

logger = get_logger(__name__)

__all__ = [
    "AFTER_LIQUIDATION_LABELS",
    "AfterLiquidation",
    "LiquidationResult",
    "check_liquidation",
    "decide_outcome_code",
    "evaluate_run_outcome",
    "liquidate",
    "force_liquidate_for_loan",
    "finalize_liquidation",
    "handle_after_liquidation",
    "trigger_rooftop",
    "sort_by_loss_desc",
    "check_strategy_liquidation",
    "liquidate_strategy",
]

# ===========================================================================
# 爆仓后三种去向的按钮文案（设计文档 9.2 / 前端 LiquidationModal.vue）
# ===========================================================================
AFTER_LIQUIDATION_LABELS: Dict[str, str] = {
    "buji": "离开鹏城实验，前往布吉中学",
    "stay": "留在深圳实验",
    "rooftop": "上天台",
}


# ===========================================================================
# 结果对象
# ===========================================================================
@dataclass
class AfterLiquidation:
    """爆仓后的去向判定结果。"""

    code: str                 # buji / stay / rooftop
    label: str                # 前端按钮文案
    total_assets: Decimal     # 判定时的总资产（= 余额）
    total_debt: Decimal       # 判定时的总欠款
    is_insolvent: bool        # 是否资不抵债（assets < debt）

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "total_assets": float(self.total_assets),
            "total_debt": float(self.total_debt),
            "is_insolvent": self.is_insolvent,
        }


@dataclass
class LiquidationResult:
    """一次爆仓强平的结果。"""

    triggered: bool                                   # 是否真的触发了强平
    margin_ratio_before: Decimal                      # 强平前的保证金率
    margin_ratio_after: Decimal                       # 强平后（含剩余持仓）的保证金率
    closed: List[CloseResult] = field(default_factory=list)   # 被平掉的持仓（按平仓顺序）
    remaining_count: int = 0                          # 强平后仍持有的持仓数
    balance_after: Decimal = Decimal("0")             # 强平后的余额
    total_pnl: Decimal = Decimal("0")                 # 本次强平累计已实现盈亏
    total_fee: Decimal = Decimal("0")                 # 本次强平累计手续费（**平仓侧**）
    # ★ 本次强平涉及持仓的**开仓手续费应分摊额合计**（A140）。
    #   为什么需要它：手续费开平各收一次，开仓那笔在开仓时已扣。
    #   弹窗要回答「这一下账户少了多少」，就必须把两份费都算进去：
    #     真实亏损 = −(total_pnl − total_fee − total_open_fee)
    #   否则弹窗的金额会比账户实际减少额少一个开仓费（差得不多但让人怀疑）。
    #   ⚠️ 它与 `total_fee` **不能合并**：`total_fee` 是「本次强平产生的手续费」，
    #      而开仓费是**过去**发生的；合并后无法解释“为什么这次强平的手续费里
    #      包含了开仓的”。两者分开给，前端才能把拆分逐项对得上。
    total_open_fee: Decimal = Decimal("0")            # 开仓手续费分摊合计（推导值，见 position.CloseResult）
    action: Optional[AfterLiquidation] = None         # 爆仓后去向（含按钮文案）
    rooftop: Optional[RooftopRecord] = None           # 上天台记录（未上天台则为 None）

    @property
    def is_insolvent(self) -> bool:
        """强平后是否仍资不抵债。"""
        return self.balance_after < 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "triggered": self.triggered,
            "margin_ratio_before": _ratio_to_json(self.margin_ratio_before),
            "margin_ratio_after": _ratio_to_json(self.margin_ratio_after),
            "closed_count": len(self.closed),
            "closed": [item.as_dict() for item in self.closed],
            "remaining_count": self.remaining_count,
            "balance_after": float(self.balance_after),
            "total_pnl": float(self.total_pnl),
            "total_fee": float(self.total_fee),
            "total_open_fee": float(self.total_open_fee),
            # 净现金影响：账户真实变化额（含开仓费），弹窗大字用它
            "total_loss": float(-(self.total_pnl - self.total_fee - self.total_open_fee)),
            "is_insolvent": self.is_insolvent,
            "action": self.action.as_dict() if self.action is not None else None,
            "rooftop_id": self.rooftop.id if self.rooftop is not None else None,
        }


def _ratio_to_json(value: Decimal) -> Optional[float]:
    """把保证金率转成可 JSON 序列化的值。

    Decimal("Infinity") 无法被 json.dumps 序列化（也不是合法 JSON），
    因此无穷大统一输出为 None，前端把 None 理解为「无持仓 / 无穷安全」。
    """
    if value.is_infinite():
        return None
    return float(value)


# ===========================================================================
# 钱包域解析（频道资金独立）
# ===========================================================================
async def _resolve_wallet_balance(
    session: AsyncSession,
    user: User,
    channel_id: Optional[int],
) -> Decimal:
    """取**指定钱包域**的可用余额（频道资金独立）。

    :param channel_id: None = Mode A（读 `users.balance`）；数字 = 该频道钱包。

    ★ 为什么这个本地小助手（而不每处直接调 wallet）：
      本模块有 5 处需要余额（巡检、强平前、逐笔、收尾、通知），
      每一处都写一遍 `channel_id is None ? ... : ...` 就是 5 份容易漏改的复制。
      ⚠️ 它**不重写取值逻辑** —— 只是一个延迟导入的转发（避免模块顶层
         与 services.position 形成循环：wallet → position.money → ...）。
          真正的“域 → 钱包”映射仍然只在 services/wallet.py 里。
    """
    from app.services.wallet import get_balance  # 延迟导入：避免循环依赖

    return await get_balance(session, user, channel_id)


# ===========================================================================
# 排序工具
# ===========================================================================
def sort_by_loss_desc(positions: Sequence[Position]) -> List[Position]:
    """按「亏损最大优先」排序（用户确认规则 / 设计文档 8.3 注释）。

    浮动盈亏升序 → 最亏的（最负）排最前。
    亏损相同时按占用保证金从大到小，优先释放占用资金最多的一笔。
    """
    ordered = list(positions)
    # 只排未平仓的，已平仓的持仓即使混进来也不应参与
    ordered = open_only(ordered)
    ordered.sort(key=lambda p: (unrealized_pnl(p), -p.margin))
    return ordered


# ===========================================================================
# 强平
# ===========================================================================
async def liquidate(
    session: AsyncSession,
    user: User,
    positions: Optional[Sequence[Position]] = None,
    *,
    channel_id: Optional[int] = None,
    force: bool = False,
) -> LiquidationResult:
    """强制平仓（设计文档 8.3）。

    :param channel_id: None = Mode A（大厅）；数字 = 该频道。
        ★★ 必传且必须与 `positions` **同一个域** —— 否则会用大厅的余额
           去对频道的仓算保证金率，然后据此把钱平掉。
    :param force: ★★ 是否**忽略逐笔门槛**、把传入的持仓全部平掉。
        · False（默认）—— **自动巡检**的语义：只在“该笔自己的门槛被击穿”时才平，
          平到恢复即可（`check_liquidation` 用这条）。
        · True          —— **人工强平**的语义：导演点了按钮就是要平掉它，
          不看门槛（`api/director.py` 的 `/liquidate` 用这条）。
        ⚠️ 为什么必须区分（这是一个真实缺陷的修复）：
          A145 分档改制把本函数改成“逐笔判门槛、恢复即停”之后，
          **导演强平也变成受门槛门控** —— 于是一个保证金率 12500%（很安全）的账号
          被导演强平时会“平仓 0 笔”，而接口仍然返回 200。
          导演会以为自己点了、系统却什么都没做（而且**不报错**）。
          接口文档写的契约是「强制平掉指定玩家在本频道的持仓（亏损最大优先）」，
          所以人工路径必须 force。

    流程：
      1) 取全部未平仓持仓，按「亏损最大优先」排序
      2) 逐个平仓（reason=liquidated）—— **逐笔判该笔自己的门槛**（A145 分档改制）
      3) 每平一个就重新计算保证金率；该笔自己的门槛不再被击穿则跳过它
      4) 全部平完后判定爆仓后去向；若判定为 rooftop 则写上天台记录

    :param positions: 已查出的持仓；None 表示自行按 channel_id 查询
    :return: LiquidationResult

    ★★ 「去向判定」只对 Mode A 做（频道域跳过）：
       `handle_after_liquidation` 用的是「总资产 vs 总欠款」判 buji/stay/rooftop，
       而频道里没有贷款（D1），于是频道爆仓必然算出“无欠款” → 永远 stay/rooftop。
       更重要的是：**频道里的亏损不应该把玩家请上天台** ——
       “上天台”是对玩家在这局游戏里整体处境的重叙（设计文档 9.2），
       而频道只是沙盒里的一个房间（用户拍板 D2：频道数据不参全局排行）。
       因此频道强平只平仓，不判去向、不写 rooftop_records。
       （真实余额/欠款状态不受影响，玩家回大厅后该怎样还怎样。）
    """
    if positions is None:
        positions = await fetch_open_positions_in_scope(session, user.id, channel_id)

    # ★★ 【并发 2026-10-14】先锁钱包行。
    #   爆仓平仓本质是**入账**（释放保证金，可能为负），但强平要反复读余额：
    #     · ratio_before / 逐笔判定都要用当前余额；
    #     · 每平一笔都重算保证金率（循环里多次读）。
    #   而同一个用户可能同时在下单（另一个标签页）—— 不锁的话，
    #   强平过程中余额会在脚下变，导致“按旧余额算出该平、按新余额本不该平”，
    #   或结算单里的 balance_after 与玩家看到的对不上。
    #   ⚠️ 锁必须在**任何余额读/写之前**（lock_wallet_row 会刷新身份映射）。
    from app.services.wallet import lock_wallet_row

    await lock_wallet_row(session, user, channel_id)

    # ★ 本域余额：下面所有 ratio / 快照 / 结果里的 balance_after 都靠它
    balance = await _resolve_wallet_balance(session, user, channel_id)

    # ---- 1. 强平前状态 ----
    open_positions = open_only(positions)
    ratio_before = (
        calc_margin_ratio(user, open_positions, balance=balance)
        if open_positions
        else Decimal("Infinity")
    )

    # ★ 强平前风险快照日志。
    #   这是排查保证金率类问题最有用的一条 —— 它把
    #   「强平判定当时实际看到的四个数」一次性固定下来。
    #   没有它时只能从结果反推（本轮 P0 就是靠人工反推才定位到的）。
    #
    # ★ A145 起门槛按持仓分档，因此额外打出**逐笔门槛**：
    #   否则出现“为什么平了它、却没平另一笔”时无法回答。
    # ★ 本轮新增 channel=%s：多个频道并行时，日志必须能区分是哪一场爆仓。
    logger.warning(
        "强平开始 user=%s channel=%s force=%s 快照ratio=%s 逐笔门槛=%s | %s",
        user.id,
        channel_id,
        force,
        ratio_before,
        {p.id: str(position_maintenance_margin(p)) for p in open_positions},
        risk_snapshot(user, open_positions, balance=balance),
    )

    result = LiquidationResult(
        triggered=True,
        margin_ratio_before=ratio_before,
        margin_ratio_after=ratio_before,
        balance_after=money(balance),
    )

    # ---- 2. 逐个强平 ----
    #
    # ★ 这里**故意不做单笔隔离**（与 tick 的强平**通知**循环恰好相反）：
    #   本循环所做的修改共享**同一个事务**（本函数只 flush、不 commit）。
    #   若某一笔平仓抛异常却又被吞掉、继续平下一笔，
    #   就会出现「已经平了一半、但保证金率仍按全量算」的中间态 ——
    #   那种状态下余额与持仓对不上，比直接整个操作失败更难收拾。
    #   因此正确行为是**让异常向上抛**，由调用方回滚整笔事务。
    #   （通知循环不存在这个问题：发通知不改任何账目，所以它就应该隔笔隔离。）
    ordered = sort_by_loss_desc(open_positions)
    for position in ordered:
        # 双重保险：前面几笔平仓有可能已经把这笔平掉（本实现一仓只平一次，防御性判断）
        if not position.is_open:
            continue

        # ---- 3. 逐笔判门槛 → 恢复即停 ----
        #
        # ★★ 为什么在循环内逐笔判（A145 改制；旧行为是“全程用同一个 0.5%”）：
        #   门槛现在**跟着持仓走**（1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%，
        #   开仓时锁定）。而账户层面的保证金率只有一个，两者相遇时只能逐笔比：
        #     · 该笔：`ratio <= 该笔自己的门槛` → 平它；否则**跳过它**（不连带）。
        #   举例（ratio = 0.6%，手上一笔 1 倍 + 一笔 500 倍）：
        #     1 倍（门槛 0.10%）→ 未击穿，不动；500 倍（门槛 0.50%）→ 被击穿，平它。
        #   ★ 方案 A 之后“低杠杆更宽松”，所以先被击中通常是**高杠杆**那笔。
        #   若用“全账户取最大门槛”就会把 500 倍那笔一起平掉（比它自己的规则严）；
        #   若取最小门槛，1 倍那笔就永远不会爆（分档形同虚设）。
        #
        # ★ 退化性：当所有持仓门槛相同时（例如全是改制前的旧持仓 0.5%），
        #   本循环与旧实现逐字节等价 —— 旧行为不被本次改动破坏。
        remaining = open_only(positions)
        if not remaining:
            break  # 已无持仓，无需再平
        # ★ force=True（人工强平）时跳过门槛判断：导演要的就是“平掉它”，
        #   而不是“看它该不该被平”。其余（巡检）路径仍然逐笔判门槛。
        if not force and calc_margin_ratio(
            user, remaining, balance=balance
        ) > position_maintenance_margin(position):
            continue

        close_result = await close_position(
            session,
            user,
            position,
            reason=SettlementReason.LIQUIDATED,
        )
        result.closed.append(close_result)
        # ★★ 每平一笔就**更新本域余额**：
        #   平仓会把「盈亏 − 手续费 + 释放的保证金」加回钱包，
        #   而下一轮的 `calc_margin_ratio` 必须看到这个新余额 ——
        #   否则“恢复即停”会拿旧余额反复判，可能把不该平的仓也平掉。
        #   （旧实现读 user.balance，而它是同一个 ORM 对象、会被就地更新，
        #     所以看不出差别；改成显式变量后必须自己维护。）
        balance = await _resolve_wallet_balance(session, user, channel_id)

    # ---- 4. 强平后状态 + 爆仓后去向 ----
    return await finalize_liquidation(session, user, result, positions, channel_id=channel_id)


async def finalize_liquidation(
    session: AsyncSession,
    user: User,
    result: LiquidationResult,
    positions: Sequence[Position],
    *,
    channel_id: Optional[int] = None,
) -> LiquidationResult:
    """强平收尾：统计强平后状态 → 判定去向 → 必要时记录上天台。

    由 liquidate()（爆仓强平）与 force_liquidate_for_loan()（贷款逾期强平）共用，
    保证两条路径的「去向判定 + 上天台落库」逻辑完全一致。

    :param channel_id: None = Mode A；数字 = 该频道（此时**不判去向、不写天台**，见下）
    """
    # ---- 强平后状态 ----
    balance = await _resolve_wallet_balance(session, user, channel_id)
    remaining = open_only(positions)
    result.remaining_count = len(remaining)
    result.balance_after = money(balance)
    result.margin_ratio_after = (
        calc_margin_ratio(user, remaining, balance=balance)
        if remaining
        else Decimal("Infinity")
    )
    result.total_pnl = money(sum((item.pnl for item in result.closed), Decimal("0")))
    result.total_fee = money(sum((item.fee for item in result.closed), Decimal("0")))
    # 开仓费分摊合计（A140）：与 total_fee 分开累加，口径见 LiquidationResult 的字段说明
    result.total_open_fee = money(
        sum((item.open_fee for item in result.closed), Decimal("0"))
    )

    # ★ 强平后风险快照日志。
    #   注意打的是**剩余持仓**的状态 —— 若还有剩余持仓而 ratio 未回升，
    #   说明“恢复即停”的判定可能有偏差，日志里一眼能看出来。
    #   ⚠️ 剩余为空时 margin_ratio 会是 None（Infinity 不进日志），这是正常的。
    logger.warning(
        "强平完成 user=%s channel=%s 平仓 %s 笔 剩余 %s 笔 已实现盈亏=%s 平仓手续费=%s 开仓手续费=%s 净额=%s 平仓后余额=%s | %s",
        user.id,
        channel_id,
        len(result.closed),
        len(remaining),
        result.total_pnl,
        result.total_fee,
        result.total_open_fee,
        # 净额 = 账户真实减少额（含两份手续费，A140）；日志里直接给出，
        # 免得事后对账的人自己减（而少减一项正是本轮的起因）。
        result.total_pnl - result.total_fee - result.total_open_fee,
        result.balance_after,
        risk_snapshot(user, remaining, balance=balance),
    )

    # ---- 爆仓后去向（设计文档 9.2；口径 2026-10-15 修正：见文件头★★★★ 那段）----
    #
    # ★★ 频道域**不判去向、不写天台**（频道资金独立的必然结论）：
    #   "上天台 / 离开鹏城实验 / 留在深圳实验"是对玩家**整局处境**的叙事
    #   （设计文档 9.2），依据是「总资产 vs 总欠款」。而频道是沙盒里的一个房间：
    #     · 频道里没有贷款（D1）→ 总欠款恒为 0，判定树形同虚设；
    #     · 频道余额亏到 0 也不代表玩家在大厅的处境 ——
    #       若在这里写一条 rooftop_records，玩家回大厅会看到一张“天台”记录，
    #       而他大厅账户里可能还有十万。
    #   因此频道强平到止：平完仓就结束，**不返回 action**。
    #   ⚠️ 前端在频道页也因此不会显示“上天台”按钮（action 为 None，
    #      与“频道内不能贷款”是同一层的设计：频道的叙事边界在于盈亏本身）。
    if channel_id is not None:
        logger.info(
            "频道 %s 强平完成（不判去向、不写天台）：user=%s 平仓 %s 笔",
            channel_id,
            user.id,
            len(result.closed),
        )
        result.action = None
        return result

    action = await handle_after_liquidation(session, user)
    result.action = action
    if action.code == "rooftop":
        result.rooftop = await trigger_rooftop(
            session,
            user,
            total_assets=action.total_assets,
            total_debt=action.total_debt,
        )

    # ---- 成就判定（爆仓 / 天台类）----
    # 只在这一处挂钩：爆仓强平（liquidate）与贷款逾期强平（force_liquidate_for_loan）
    # 都走 finalize_liquidation，因此两条路径的成就判定完全一致，不会漏也不会重。
    # ⚠️ 成就失败不影响强平（safe_check_achievements 内部已兜住异常）。
    await safe_check_achievements(
        session,
        user,
        EVENT_LIQUIDATION,
        {
            "pnl": result.total_pnl,
            # ★ 用本域余额（上面已取好）；Mode A 下它等于 user.balance
            "balance": balance,
            "closed_count": len(result.closed),
            "is_insolvent": result.is_insolvent,
            "action_code": action.code,
            # ★ #10 肉身布吉，赛博深圳（A303）需要“主账户结局”与
            #   “当前有无盈利的策略在跑”。两者在这里都是现成的：
            #     · outcome_code = action.code（buji / stay / rooftop），
            #       而 buji/stay **不落库**（models/rooftop.py），
            #       所以只能在这一刻、在算出 action 的这个函数里传出去；
            #     · profitable_running_count 由下面一行查（见 _count_profitable_running）。
            "outcome_code": action.code,
            "profitable_running_count": await _count_profitable_running(session, user.id),
        },
    )
    if action.code == "rooftop":
        # 天台是独立事件：rooftop 类成就（天台见 / 上天台（进阶））由它驱动
        await safe_check_achievements(
            session,
            user,
            EVENT_ROOFTOP,
            {
                "balance": balance,
                "total_assets": action.total_assets,
                "total_debt": action.total_debt,
            },
        )

    return result


async def _count_profitable_running(session: AsyncSession, user_id: int) -> int:
    """统计该用户“正在运行 且 累计盈亏 > 0”的策略数（成就 #10 用）。

    ★ 为什么用 cumulative_pnl 而不是浮盈：
      成就叙事是“AI 还在替你赚钱”，那是一个**已实现的战绩**；
      用浮盈的话，一笔刚好在赚但还没平仓的单会把成就提前发出去，
      而下一秒回落了也收不回来（成就不可撤销）。
    ★ 只统计 running：玩家把策略停了就不叫“赛博分身还在赚钱”。
    ★ 查询失败返回 0（= 不发成就），不影响爆仓主流程。
    """
    try:
        from sqlalchemy import func, select

        from app.models.strategy import Strategy, StrategyStatus

        stmt = select(func.count(Strategy.id)).where(
            Strategy.user_id == int(user_id),
            Strategy.status == StrategyStatus.RUNNING,
            Strategy.cumulative_pnl > 0,
        )
        return int((await session.execute(stmt)).scalar() or 0)
    except Exception as exc:  # noqa: BLE001 - 成就是副作用，不能影响强平
        logger.debug("统计盈利策略数失败（成就判定按 0 处理）：%s", exc)
        return 0


async def force_liquidate_for_loan(
    session: AsyncSession,
    user: User,
    positions: Optional[Sequence[Position]] = None,
) -> LiquidationResult:
    """**贷款逾期**强制平仓（设计文档 10.4 check_overdue → force_liquidate_for_loan）。

    与 liquidate() 的唯一区别：
      · liquidate()  —— 保证金率 ≤ 0.5% 才触发，且**恢复即停**
      · 本函数      —— 不判断保证金率，直接平掉**全部**持仓

    为什么逾期要全平而不是只平一部分：
    逾期意味着「必须还钱」，而不只是「保证金不够」，
    因此没有“剩一点仓位博一把”的空间，必须清仓还债。
    剩余的欠款由后续还款流程处理；若清仓后仍资不抵债，则记上天台。

    :param positions: 已查出的持仓；None 表示自行查询
    :return: LiquidationResult（closed 为被平掉的全部持仓）

    ★ 本函数**只服务 Mode A**（不接 channel_id 参数，也不默认跨域）：
      它的触发源是「贷款逾期」，而贷款本身就是 Mode A 专有（规则 D1：
      频道内不支持贷款）。因此它读用户**全部**贷款对应的那一个钱包，
      也就是大厅钱包。
      ⚠️ 但这意味着它会把大厅与频道的仓**一起平掉**（因为逾期还钱靠的是
         总资产）—— 这是**符合语义**的：还债属于整局叙事，不是某个沙盒房间的事。
         若将来要改成“逾期只平大厅仓位”，请新开编号裁定，
         并想清楚“钱不够还债时怎么办”。
    """
    if positions is None:
        # ★ 排除策略仓：逾期还钱靠的是**玩家自己的**资产。
        #   策略池里的钱不是玩家能拿来还贷的（它甚至不能直接提出到余额 ——
        #   要先出金），把策略仓平掉去还债等于绕过了那条隔离规则。
        positions = [
            p for p in await fetch_open_positions(session, user.id) if p.strategy_id is None
        ]

    balance = money(user.balance)  # 逾期强平只走 Mode A，直接读大厅余额
    open_positions = open_only(positions)
    ratio_before = (
        calc_margin_ratio(user, open_positions, balance=balance)
        if open_positions
        else Decimal("Infinity")
    )

    result = LiquidationResult(
        triggered=True,
        margin_ratio_before=ratio_before,
        margin_ratio_after=ratio_before,
        balance_after=money(balance),
    )

    # 仍然按「亏损最大优先」顺序平，保证先释放最拖后腿的亏损仓，
    # 且在余额被中途打成负数时，剩余持仓的平仓顺序仍然可预期
    for position in sort_by_loss_desc(open_positions):
        if not position.is_open:
            continue
        result.closed.append(
            await close_position(session, user, position, reason=SettlementReason.LIQUIDATED)
        )

    return await finalize_liquidation(session, user, result, positions)


async def check_liquidation(
    session: AsyncSession,
    user: User,
    positions: Optional[Sequence[Position]] = None,
    *,
    channel_id: Optional[int] = None,
) -> Optional[LiquidationResult]:
    """爆仓巡检：保证金率 ≤ 该笔门槛时执行强平（设计文档 8.3）。

    :return: 触发了强平 → LiquidationResult；未触发 → None

    返回 Optional 而不是 bool，是为了让调用方（tick 任务 / WebSocket）既能做
    `if await check_liquidation(...):` 这样的真值判断，又能拿到被平了哪些仓的明细
    （广播「XX 爆仓」事件需要这些数据）。

    :param positions: 已查出的持仓（**必须是同一域**）；None 表示自行按 channel_id 查询
    :param channel_id: None = Mode A；数字 = 该频道。

    ★★ 为什么要按域分别巡检（channel_id 参数的存在意义）：
      钱包隔离以后，两套账户的“爆仓”是**两件独立的事**：
        大厅爆仓 → 可能同步“上天台”叙事；
        频道爆仓 → 只影响那个频道的余额。
      若合并成一次巡检（拿两套钱共用一个余额去算一个 ratio），
      结果是：大厅的钱多就能替频道垫着 → 频道的仓永远不爆（反之亦然）。
      因此调用方（tasks/tick_task）必须按 (user, channel) 分组分别调本函数。
    """
    # 无持仓时直接返回：没有仓位就不可能爆仓，也避免对空集求保证金率
    if positions is None:
        # ★★ `manual_only=True`：本函数的默认路径只服务**手动仓**。
        #   策略仓的保证金在 strategies.margin_pool 里，拿 users.balance 去判它,
        #   会把它“当成用户的钱” —— 而它的钱完全不在那里。
        #   策略仓由 check_strategy_liquidation() 单独巡检（见本文件末尾）。
        positions = await fetch_open_positions_in_scope(
            session, user.id, channel_id, manual_only=channel_id is None
        )

    open_positions = open_only(positions)
    if not open_positions:
        return None

    # ★ 本域余额：门槛判定必须用本域的钱（见函数说明）
    balance = await _resolve_wallet_balance(session, user, channel_id)

    # 用纯判断函数做门槛检查，逻辑集中在 position.is_liquidation_triggered
    if not is_liquidation_triggered(user, open_positions, balance=balance):
        return None

    return await liquidate(session, user, open_positions, channel_id=channel_id)


# ===========================================================================
# 本轮结局判定（设计文档 9.2）
# ===========================================================================
def decide_outcome_code(total_assets: Decimal, total_debt: Decimal) -> str:
    """**纯函数**：由「资产 + 欠款」判定结局代码。

    判定树（**2026-10-15 用户拍板，已推翻旧口径 —— 请先读下面的说明**）：

        1) assets < 0        → rooftop   ★★ 穿仓优先（不看欠款）
        2) 无欠款（debt ≤ 0）:
             assets == 0     → buji      （归零出局）
             assets > 0      → stay
        3) 有欠款：
             assets ≥ debt → 还完正好归零 ? buji : stay
             assets < debt → rooftop   （还不上）

    ★★ 本函数于 2026-10-15 修了一个真 bug（用户现场发现的）
    旧实现的第二条是 `return "buji" if total_assets <= 0 else "stay"` ——
    **把「资产 < 0」（穿仓）也归进了布吉**，因为漏了「资产为负」这一支的优先判定。

      现场症状：总资产 −2,440,000,000,000.00（明确穿仓）、总欠款 0.00
                → 系统判定「离开鹏城实验（布吉）」
      预期：上天台。

    为什么会这样：旧判定把「资产＝0」与「资产＜0」混成一个条件（`<= 0`）。
    用户原始规则（msg 43）：
      · 布吉   = **资产归零** 且 无欠款
      · 上天台 = **穿仓（资产 < 0）** 或 欠款还不上
      · 其余   = 留在深圳实验
    ⇒「资产为负」必须**先判**，否则永远被后面的 `<= 0` 抢走。

    ★ 为什么这一步必须放在最前面（而不能合并进“无欠款”那一支）：
      穿仓与欠款**无关**。realistically，资产为负必然已经还不上（无论有没有欠款），
      所以它是“还不上”的**最强形式**；把它留到分支里去判断，
      每加一个新分支就得重复判断一次，漏一处就是这个 bug 重现。

    ★ 与 `is_insolvent`（= `assets < debt`）的关系（**仍然自洽，勿改**）：
      新规则下 `code == "rooftop"` 与 `is_insolvent` **完全等价**：
        · assets < 0 时，assets < debt 必为真（负数 < 非负）→ is_insolvent 真；
        · assets = 0 且 debt = 0 时，0 < 0 为假 → buji；
        · assets = debt > 0（正好还清）时，为假 → buji。
      因此调用方（`handle_after_liquidation`）不需要改动。

    ★ 为什么先 `money()` 归一化两个入参：
      金额在全系统都是 4 位小数的 Decimal（`money()` 是统一入口）。
      不归一化的话，`0.00001` 与 `0` 会被判成不同支
      （而它们在界面上、在库里显示的是同一个数）—— 边界不可复现。

    :param total_assets: 判定时的总资产（= 余额，**可能为负**）
    :param total_debt:   判定时的总欠款（本金 + 利息，无贷款时传 0）
    :return: 'buji' | 'stay' | 'rooftop'
    """
    assets = money(total_assets)
    debt = money(total_debt)

    # ---- 1. ★★ 穿仓优先：资产为负 → 一律上天台（不看欠款）----
    #    这一支必须在所有分支之前：`assets <= 0` 会把“穿仓”与“归零”混淆。
    if assets < 0:
        return "rooftop"

    # ---- 2. 无欠款：归零去布吉，还有钱就留下 ----
    #    走到这里时 assets 必定 ≥ 0，所以「== 0」与「> 0」已覆盖全部情况。
    if debt <= 0:
        return "buji" if assets == 0 else "stay"

    # ---- 3. 有欠款但还得上：看还完之后是否正好归零 ----
    if assets >= debt:
        return "buji" if money(assets - debt) == 0 else "stay"

    # ---- 4. 有欠款且还不上 ----
    return "rooftop"


async def handle_after_liquidation(session: AsyncSession, user: User) -> AfterLiquidation:
    """根据资产与欠款判定爆仓后去向（设计文档 9.2）。

    ⚠️ **本函数只服务 Mode A**（大厅钱包）：它读的是 `user.balance` 与
       大厅的活跃贷款。频道域**不调它** —— 频道强平在 `finalize_liquidation`
       里就提前 return 了（见那里的说明：上天台叙事不属于沙盒房间）。
       因此这里不需要（也不应该）加 channel_id 参数。

    ⚠️ **本函数是只读的**：只读 `user.balance` 与进行中的贷款，
       不修改任何状态（落库「上天台记录」是在 `liquidate()` 里做的）。
       正因为它只读，重置流程（`reset_account`）也直接复用它，
       见 `evaluate_run_outcome`。

    :return: AfterLiquidation（code / label / 资产 / 欠款 / 是否资不抵债）
    """
    # Mode A 专用余额（见上方说明）—— 不要改成 wallet.get_balance，
    # 否则频道也会拿到“大厅还没爆”的结论，但调用方本就不该在频道里调它。
    total_assets = money(user.balance)

    loan = await get_active_loan(session, user.id)
    total_debt = money(loan.remaining + loan.interest) if loan is not None else Decimal("0")

    code = decide_outcome_code(total_assets, total_debt)

    return AfterLiquidation(
        code=code,
        label=AFTER_LIQUIDATION_LABELS[code],
        total_assets=total_assets,
        total_debt=total_debt,
        is_insolvent=total_assets < total_debt,
    )


async def evaluate_run_outcome(session: AsyncSession, user: User) -> AfterLiquidation:
    """**只读**评估「当前这一轮」的结局（buji / stay / rooftop）。

    ★ 为什么需要这个别名，而不是让重置流程直接调 `handle_after_liquidation`
      「重置账号」与「爆仓后处理」用的是**同一套判定树**（设计文档 9.2），
      但「重置时调用爆仓处理函数」读起来像在做两件不相干的事 ——
      下一个人很容易误以为重置挂了爆仓流程而改成别的实现。
      给同一实现一个语义化的名字，既保持「规则只有一份」，
      也让调用点的意图一目了然。

    ⚠️ 必须在**改余额之前**调用，否则读到的是重置后的初始资金，
       结局永远是 stay。
    """
    return await handle_after_liquidation(session, user)


async def trigger_rooftop(
    session: AsyncSession,
    user: User,
    total_assets: Any = None,
    total_debt: Any = None,
    channel_id: Optional[int] = None,
    reason: str | RooftopReason = RooftopReason.LIQUIDATION_INSUFFICIENT,
) -> RooftopRecord:
    """记录「上天台」（设计文档 8.6 / 9.2）。

    :param total_assets: 总资产快照；None 表示取当前余额
    :param total_debt:   总欠款快照；None 表示实时计算（剩余本金 + 未付利息）
    :param channel_id:   所属频道（Mode A 为 None）
    :param reason:       上天台原因，目前仅确认 liquidation_insufficient
    :return: 落库的 RooftopRecord

    为什么要把资产与欠款**快照**存下来：
    事后余额会被重置（设计文档 9.3 reset_account），如果只存 user_id，
    复盘与成就统计就拿不到当时的真实数字了。
    """
    if total_assets is None:
        # Mode A 专用默认值（与 handle_after_liquidation 同一理由：
        # 当前只有大厅爆仓会写天台）。若将来频道也要写，必须改为显式传入快照。
        total_assets = user.balance
    if total_debt is None:
        loan = await get_active_loan(session, user.id)
        total_debt = (loan.remaining + loan.interest) if loan is not None else Decimal("0")

    reason_value = reason.value if isinstance(reason, RooftopReason) else str(reason)
    try:
        reason_enum = RooftopReason(reason_value)
    except ValueError:
        reason_enum = RooftopReason.LIQUIDATION_INSUFFICIENT

    record = RooftopRecord(
        user_id=user.id,
        channel_id=channel_id,
        total_debt=money(total_debt),
        total_assets=money(total_assets),
        reason=reason_enum,
    )
    session.add(record)
    await session.flush()
    return record

# ===========================================================================
# AI 策略仓爆仓（2026-10-16）
# ===========================================================================
# ★★ 为什么策略仓必须有**自己的一套**爆仓巡检，而不能塞进用户巡检里
#
#   策略仓的保证金是从 strategies.margin_pool 扣的，**从未从 users.balance 扣过**。
#   如果把它交给普通的 check_liquidation（拿 users.balance 去算），会出现：
#     · 玩家主账户钱多 → 策略仓的保证金率被算得很高 → **永远不爆**；
#     · 主账户钱少 → 一开仓就判爆 → 平仓的钱回**主账户**（钱凭空转移）。
#   两者都不报错，只会让“策略池独立”这个核心规则在代码里 quietly 失效。
#
#   所以：
#     · 判定用 strategies.margin_pool 作余额、只看该策略自己的仓；
#     · 平仓走 close_position(to_pool=True)，钱回池子；
#     · 爆完如果池子 ≤ 0 → status='liquidated'（终态，见 models/base.StrategyStatus）。
async def check_strategy_liquidation(
    session: AsyncSession,
    strategy: Any,
    positions: Optional[Sequence[Position]] = None,
) -> Optional[LiquidationResult]:
    """策略仓爆仓巡检：保证金率 ≤ 门槛时把该策略的仓全部平掉。

    :param positions: 已查出的该策略持仓（避免重复查库；必须属于该策略）
    :return: 触发了 → LiquidationResult；未触发 → None

    ★ 与普通巡检的关键差别：**不看用户离线与否**。
      策略在本轮里应该是“运行中”才会被巡检；但如果玩家离线导致
      status 变成 paused，仓依然在那里 —— 而舱不会因为玩家下线就安全。
      因此调度器会对两者都调本函数（见 tasks/strategy_task）。
    """
    from app.models.strategy import Strategy
    from app.services.strategy_pool import get_pool_balance, lock_pool_row

    # 锁策略行：池子余额是判定依据，不能在读与平仓之间被入金/出金改掉
    await lock_pool_row(session, strategy)
    pool = await get_pool_balance(session, strategy)

    if positions is None:
        positions = await fetch_open_positions_in_scope(
            session, strategy.user_id, None, strategy_id=strategy.id
        )
    open_positions = open_only(positions)
    if not open_positions:
        return None

    user = await session.get(User, strategy.user_id)
    if user is None:  # pragma: no cover - 用户被硬删时策略也已被级联删除
        return None

    if not is_liquidation_triggered(user, open_positions, balance=pool):
        return None

    return await liquidate_strategy(session, strategy, open_positions, user=user)


async def liquidate_strategy(
    session: AsyncSession,
    strategy: Any,
    positions: Optional[Sequence[Position]] = None,
    *,
    user: Optional[User] = None,
) -> LiquidationResult:
    """把某条策略的全部持仓强制平掉（钱回策略池）。

    ★ 为什么是“全部平掉”而不是“平到恢复就停”（普通巡检是后者）：
      策略是**全自动**的：它不会因为“风险刚刚恢复”就自己减仓。
      留一笔仓在池子里，下一分钟 AI 可能又按信号加一笔 ——
      而它的保证金来自一个已经接近零的池子，下一次必然立刻再爆。
      一次平干净 + 置为 liquidated（终态）才是可解释的结局：
      “这个 AI 在这局里已经阵亡了”。

    ★ 本函数会在 `return` 前 `flush()` 一次（S32）：置终态 + 爆仓日志 + 累计盈亏
      必须对同一 session 内的调用方**立即可见**。仍然只 flush、不 commit。
      ⚠️ 目前只有**一条返回路径**（单笔强平失败用 `continue`，不提前 return）；
         若将来新增早退分支，**必须把 flush 挪到一个汇合点或给新分支也加上**。
    """
    from app.models.base import SettlementReason as _Reason
    from app.models.strategy import Strategy, StrategyLog, StrategyLogKind, StrategyStatus
    from app.services.strategy_pool import get_pool_balance

    if user is None:
        user = await session.get(User, strategy.user_id)
    if user is None:  # pragma: no cover
        raise AppException(
            "策略所有者不存在（数据不一致）",
            code=ErrorCode.STRATEGY_NOT_FOUND,
            status_code=404,
            detail={"strategy_id": getattr(strategy, "id", None)},
        )

    if positions is None:
        positions = await fetch_open_positions_in_scope(
            session, strategy.user_id, None, strategy_id=strategy.id
        )
    open_positions = open_only(positions)

    pool_before = await get_pool_balance(session, strategy)
    ratio_before = (
        calc_margin_ratio(user, open_positions, balance=pool_before)
        if open_positions
        else Decimal("Infinity")
    )

    result = LiquidationResult(
        triggered=True,
        margin_ratio_before=ratio_before,
        margin_ratio_after=ratio_before,
        balance_after=money(pool_before),
    )

    for position in sort_by_loss_desc(open_positions):
        if not position.is_open:
            continue
        try:
            closed = await close_position(
                session,
                user,
                position,
                None,
                _Reason.LIQUIDATED,
                strategy_id=strategy.id,
                to_pool=True,
            )
        except Exception as exc:  # noqa: BLE001 - 单笔失败不影响其它仓
            logger.error(
                "策略 %s 的持仓 %s 强平失败: %s", strategy.id, position.id, exc
            )
            continue
        result.closed.append(closed)
        result.total_pnl += closed.pnl
        result.total_fee += closed.fee
        result.total_open_fee += closed.open_fee
        # ★ 策略的累计盈亏同 runner 的口径（净额）：只减平仓费
        strategy.cumulative_pnl = money(strategy.cumulative_pnl + closed.pnl - closed.fee)

    pool_after = await get_pool_balance(session, strategy)
    result.balance_after = money(pool_after)
    result.margin_ratio_after = Decimal("Infinity")  # 已无持仓
    result.remaining_count = 0

    # ---- 置终态 + 写日志 ----
    strategy.status = StrategyStatus.LIQUIDATED
    strategy.position_snapshot = None
    session.add(
        StrategyLog(
            strategy_id=strategy.id,
            kind=StrategyLogKind.SYSTEM,
            message=(
                f"策略仓爆仓，已强制平仓 {len(result.closed)} 笔；"
                f"池子余额 {pool_after} 点，策略已停止"
            ),
            detail={
                "closed_count": len(result.closed),
                "pool_after": str(pool_after),
                "total_pnl": str(result.total_pnl),
                "margin_ratio_before": (
                    None if ratio_before.is_infinite() else str(ratio_before)
                ),
            },
        )
    )
    logger.warning(
        "策略 %s 爆仓：平仓 %d 笔，池子 %s → %s",
        strategy.id,
        len(result.closed),
        pool_before,
        pool_after,
    )

    # ★★ 本函数的唯一 flush 点（2026-10-16，S32）
    #
    #   本函数改了三样东西，但之前**一次都没 flush**：
    #     ① strategy.status = LIQUIDATED / position_snapshot = None
    #     ② 上面那条“爆仓”日志（session.add，未 flush）
    #     ③ 各笔持仓的 cumulative_pnl 扣减
    #   本项目的会话是 autoflush=False，所以同一 session 内回读会看到
    #   “策略还是 running + 没有爆仓日志”，而这是玩家点开面板时最需要看到的信息。
    #   生产环境不丢数据（外层 session_scope 退出时会 commit），但那是**碰巧**
    #   依赖调用方，与本函数“我写的东西对你可见”这个承诺不符（S32）。
    #
    #   ★ 为何放在 return 之前而不是每条路径都加：
    #     本函数只有**一条返回路径**（循环里的 continue 不是 return，
    #     “单笔强平失败”只记录并继续），所以一个汇合点就够。
    #     若将来有人加了新的 return，必须一起挪——因此在函数 docstring 里也写明了。
    #
    #   ⚠️ 仍只 flush、不 commit：事务边界由调用方（爆仓巡检任务）掌握。
    await session.flush()

    # ---- 成就（2026-10-18，A303）----
    #
    #  #4 人工智障 / #9 赛博久留美：策略状态变成了 liquidated。
    #    ⚠️ 必须在 flush **之后**：handler 读的是 ctx 里的值（这里显式传），
    #      但 #9 要的 balance 来自 user 对象，与 flush 无关；
    #      放后面是为了保证“先落库、再发奖”—— 万一后面抛异常，
    #      事务回滚时成就也会一起回滚，不会出现“钱没平、成就先发了”。
    #  ⚠️ 用 try 包住：成就失败绝不能把一次已完成的强平报成失败。
    try:
        from app.services.strategy_achievements import notify_status_change

        await notify_status_change(session, user, strategy)
    except Exception as exc:  # noqa: BLE001 - 成就失败不影响强平
        logger.debug("策略 %s 的爆仓成就判定失败（已忽略）：%s", strategy.id, exc)

    return result
