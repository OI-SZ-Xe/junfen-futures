# 文件路径: backend/app/schemas/dividend.py
# 用途: 分红面板的响应模型（规则 / 我的分红明细 / 下次倒计时）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么需要这组模型（第 6 例「数据在内存、只缺出口」相关）】
#   分红是**直接改 user.balance** 的（services/dividend.py 第 6 步），
#   **不写结算单**（Settlement），只写审计日志 AuditLog(action="dividend")。
#   而审计日志只有超管后台能查（GET /api/admin/logs）—— 玩家**没有任何途径**
#   看到自己收到过多少分红。
#
#   ⚠️ 这一点很重要：前端需求写的是「累计分红（从结算单推导）」，
#      而**分红根本不在结算单里**。按那个思路做出来的面板会永远显示 0，
#      且不报任何错 —— 属于 docs/09 的 S5 那一类静默失效。
#      因此这里显式提供一个读取出口，数据源是审计日志。
#
# 【金额为什么用 Money】
#   与项目其它金额字段一致（schemas/common.Money）：Decimal → JSON 数字，
#   且不允许 NaN/Inf。分红金额是钱，不能用 float 累加。
#
# 【倒计时为什么标 estimated】
#   调度器用 APScheduler 的 IntervalTrigger，且启用了 coalesce 与
#   misfire_grace_time（见 tasks/scheduler.py 说明）——
#   服务器卡顿后「错过的执行会合并」，因此**真实发放时刻可能晚于推算值**。
#   另外「是否真的发钱」还取决于有没有人持有（无人持有则本期不发）。
#   所以字段名叫 `estimated`，前端文案用「约」。

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import Field

from app.schemas.common import Money, OrmModel

__all__ = [
    "DividendRuleOut",
    "DividendRecordOut",
    "DividendMineOut",
    "DividendScheduleOut",
    "OfflinePenaltyOut",
    "DividendStatusResponse",
]


class DividendRuleOut(OrmModel):
    """一条分红规则（品种 + 比例 + 间隔）。"""

    symbol: str = Field(description="品种代码，如 CLS1")
    name: str = Field(description="品种中文名，如 素养班")
    rate: float = Field(description="每期分红比例（0.05 = 5%）")
    interval_s: int = Field(description="分红间隔（秒）")
    scope: str = Field(description="所属调度分组：class / pe")


class DividendRecordOut(OrmModel):
    """我的一条分红记录（来自审计日志）。"""

    received: Money = Field(description="本期收到（0 表示本期没有收到）")
    deducted: Money = Field(description="本期被扣除（用于给持有者发分红；0 表示未参与）")
    symbols: List[str] = Field(default_factory=list, description="本期派息品种")
    scope: str = Field(default="", description="分组：class / pe")
    created_at: datetime = Field(description="记录时间")


class DividendMineOut(OrmModel):
    """我个人的分红汇总。

    ⚠️ `received_total` 与 `deducted_total` 都只统计**当前用户**的审计记录。
       `deducted_total` 不是「损失」而是「参与分红资金池」——
       设计文档的规则是「盈利者收分红、亏损者出资金」，
       因此亏损的玩家会看到自己被扣（这是规则的一部分，不是罚款）。
       界面必须把这一点写清楚，否则玩家会以为系统乱扣钱。
    """

    received_total: Money = Field(description="累计收到的分红")
    deducted_total: Money = Field(description="累计被扣除的分红资金（参与资金池）")
    net_total: Money = Field(description="净额 = 收到 − 被扣")
    record_count: int = Field(description="分红记录条数（收到或被扣都算一条）")
    last_at: Optional[datetime] = Field(default=None, description="最近一次分红时间；从未参与为 null")
    recent: List[DividendRecordOut] = Field(
        default_factory=list, description="最近若干条记录（倒序）"
    )


class DividendScheduleOut(OrmModel):
    """分红调度状态（用于倒计时）。"""

    initialized: bool = Field(
        description="调度器是否已经跑过第一轮；false 时倒计时为 null（而非编造一个值）"
    )
    class_interval_s: int = Field(description="班级分红间隔（秒）")
    pe_interval_s: int = Field(description="体育分红间隔（秒）")
    class_next_in_seconds: Optional[int] = Field(
        default=None, description="距下次班级分红还有多少秒；未初始化为 null"
    )
    pe_next_in_seconds: Optional[int] = Field(
        default=None, description="距下次体育分红还有多少秒；未初始化为 null"
    )
    estimated: bool = Field(
        default=True,
        description=(
            "倒计时是否为估算值。恒为 true —— 调度器启用 coalesce 与宽限期，"
            "且「无人持有则本期不发钱」，因此真实发放时刻可能晚于推算值"
        ),
    )


class DividendStatusResponse(OrmModel):
    """GET /api/dividend/status 的返回。"""

    rules: List[DividendRuleOut] = Field(
        default_factory=list, description="分红规则表（4 个品种）"
    )
    mine: DividendMineOut = Field(description="我的分红汇总")
    schedule: DividendScheduleOut = Field(description="调度状态与倒计时")
    dividend_symbols: List[str] = Field(
        default_factory=list, description="所有派发分红的品种代码（前端据此筛选持仓）"
    )
    offline_penalty: OfflinePenaltyOut = Field(
        description="挂机惩罚规则（离线时收益打折）—— 前端只展示，不自己拼数字"
    )


class OfflinePenaltyOut(OrmModel):
    """挂机惩罚规则（离线期间收益打折）。

    【为什么要把规则下发到前端】
      这是一个**玩家看不见就会吃亏**的机制：离线时分红默默变成十分之一。
      若只在后端生效、界面上一个字都不提，玩家看到一个比预期少 90% 的数字时，
      只会认为系统算错了（而这时客服/开发者要花很多时间去证明“没算错”）。

    【为什么 `description` 由后端生成】
      阈值（60）与倍数（0.1）是两个数字，前端若自己拼文案，这两个数就会
      在前端再写一遍 —— 改后端配置而前端不同步时，**界面会撒谎**
      （docs/09 S8：「同一个量两套口径」）。因此文案由后端出（单一真源），
      前端**只展示不拼装**。
    """

    threshold_s: int = Field(description="离线判定阈值（秒）：断线超过这么多秒算离线")
    multiplier: float = Field(description="离线时的收益倍数（0.1 = 十分之一；1.0 = 已关闭）")
    enabled: bool = Field(description="挂机惩罚是否生效（multiplier < 1 时为 true）")
    description: str = Field(description="人类可读的规则描述（后端生成，前端直接展示）")
