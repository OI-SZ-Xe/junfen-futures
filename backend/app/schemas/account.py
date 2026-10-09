# 文件路径: backend/app/schemas/account.py
# 用途: 账号重置（「重新开始」）的响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么把明细也返回（清除持仓数 / 结清贷款数 / 免掉多少钱）】
#   「重新开始」是玩家情绪最强的时刻（刚上天台）。只回一句「已重置」
#   会让人不知道自己到底被清掉了什么。把这些数字都给出，
#   前端才能做出「你被免掉了 200,000 欠款，第 1 次重开」这种有交代的画面。
#
# 【balance_before 可能是负数】
#   重置的前提就是「资不抵债」，所以这个值通常是负的。
#   前端可以用它显示「你带着 -200,000 走上天台，现在一切归零」。
#   不要把它当作正数处理。

from __future__ import annotations

from typing import List, Literal

from pydantic import Field

from app.schemas.common import Money, OrmModel

__all__ = [
    "ResetUnlockedAchievement",
    "AccountResetResponse",
    "AccountOutcomeResponse",
    "OutcomeCode",
]

#: 结局代码（与后端 services/liquidation.py 的 AFTER_LIQUIDATION_LABELS 键名一致）
#: ⚠️ 用 Literal 而不是 str：既让 OpenAPI 文档能列出枚举，
#:    也让前端生成的类型/手写类型不易写错（写错会在请求时 422 而不是静默变成其它结局）。
OutcomeCode = Literal["buji", "stay", "rooftop"]


class ResetUnlockedAchievement(OrmModel):
    """重置时顺带解锁的成就（成就系统对 reset 事件的产出）。"""

    code: str = Field(description="成就代码")
    name: str = Field(description="成就名称")
    description: str | None = Field(default=None, description="成就描述")


class AccountResetResponse(OrmModel):
    """账号重置结果（POST /api/account/reset）。"""

    user_id: int = Field(description="用户 ID")
    balance_before: Money = Field(
        description="重置前余额。⚠️ 通常为**负数**（重置的前提是资不抵债）"
    )
    balance_after: Money = Field(description="重置后余额（= 初始资金 100000）")
    reset_count: int = Field(description="这是第几次重置（累加后的值，供成就统计）")

    # ---- 清理明细（前端「你被清掉了什么」面板）----
    closed_positions: int = Field(description="被清除的未平仓持仓数")
    cancelled_orders: int = Field(description="被取消的挂单（限价单）数")
    cleared_loans: int = Field(description="被结清的贷款笔数")
    waived_debt: Money = Field(description="被免掉的欠款合计（本金 + 利息）")

    unlocked: List[ResetUnlockedAchievement] = Field(
        default_factory=list, description="本次解锁的成就（可空）"
    )

    # ---- 本轮结局（★ 重置**前**的判定，见 services/account.py 第 0 步）----
    # 为什么重置响应要带结局：重置会把这些状态全部抹掉，
    # 若不在此刻把它算出来并返回，玩家永远不知道自己这一轮是怎么结束的。
    outcome_code: OutcomeCode = Field(
        description="本轮结局：buji（去布吉）/ stay（留在实验）/ rooftop（上天台）"
    )
    outcome_label: str = Field(description="结局按钮文案（与强平弹窗同一套文案）")
    outcome_assets: Money = Field(description="判定时的总资产（= 重置前余额）")
    outcome_debt: Money = Field(description="判定时的总欠款（本金 + 利息）")
    outcome_insolvent: bool = Field(description="是否资不抵债（assets < debt）")

    message: str = Field(default="已重新开始", description="提示文案")


class AccountOutcomeResponse(OrmModel):
    """**当前这一轮**的结局预览（GET /api/account/outcome）。

    ★ 为什么需要这个**只读**接口（没有它前端只能自己算）
      结局判定树（设计文档 9.2）涉及「余额」「进行中贷款的本金 + 利息」，
      并且要区分「还完之后是否正好归零」。前端若自己重算，
      就会成为这条规则的**第二个真源** —— 后端一改门槛，
      就会出现「弹窗说去布吉、重置后却发现是上天台」这类不一致，
      而且不会报错。所以判定只在后端做，前端只展示。

    ★ 典型用法：「重新开始」前先调本接口展示「本轮结局」，
      玩家确认后再调 POST /api/account/reset，避免结局画面与实际重置理由不符。

    ⚠️ 本接口**不修改任何状态**（可安全反复调用）。
    """

    code: OutcomeCode = Field(description="结局代码：buji / stay / rooftop")
    label: str = Field(description="结局按钮文案")
    total_assets: Money = Field(description="当前总资产（= 余额，可能为负）")
    total_debt: Money = Field(description="当前总欠款（本金 + 利息，无贷款时为 0）")
    is_insolvent: bool = Field(description="是否资不抵债（assets < debt）")

    # —— 便于前端展示判定依据，避免出现「为什么是这个结局」的疑问 ——
    balance: Money = Field(description="当前余额")
    net_after_repay: Money = Field(
        description="若立刻还清全部欠款后的余额（= 余额 − 欠款；负数表示还不清）"
    )
    can_reset: bool = Field(
        description="当前是否允许重置（唯一禁止原因是账号被封禁）"
    )
