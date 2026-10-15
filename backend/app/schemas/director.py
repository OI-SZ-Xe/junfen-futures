# 文件路径: backend/app/schemas/director.py
# 用途: 导演控制台的请求与响应模型（改价 / 事件 / 插针 / 强平 / 改资金 / 公告 / 状态 / 踢人）。
#
# 设计说明
# ------------------------------------------------------------------
# 【为什么每个请求都带 channel_id 而不是走 URL 路径】
#   设计文档 16.6 的请求体就是 `{channel_id, symbol, value}` 这种形式。
#   走 body 的好处：一个导演同时开多个频道时，前端只需换 body 里的 channel_id，
#   不用切换 base path；也便于把「连续多次导演操作」批量提交。
#
# 【敏感操作的二次验证】
#   强平（liquidate）与改资金（balance）会**直接改变玩家的钱**，
#   一次误点或一个被窃取的令牌就能毁掉整场游戏。因此这两个接口要求
#   在 body 里再传一次登录密码（`confirm_password`）。
#   校验走 core.security.verify_password（bcrypt），错误返回 403。
#   注意：密码**不写进 director_logs**（日志会被导出与排查，写密码等于泄露）。
#
# 【金额与幅度都用 Decimal】
#   金额（amount / value）用 Decimal：钱不能有浮点误差。
#   百分比幅度（pct / magnitude）也用 Decimal：它能精确表示 0.05，
#   而 float 的 0.05 是 0.05000000000000000277…，乘到价格上会留下尾巴。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from pydantic import Field, field_validator

from app.models.base import ChannelMode, ChannelStatus
from app.schemas.common import Money, OrmModel

__all__ = [
    "DirectorPriceRequest",
    "DirectorEventRequest",
    "DirectorPinRequest",
    "DirectorLiquidateRequest",
    "DirectorBalanceRequest",
    "DirectorAnnounceRequest",
    "DirectorChannelRequest",
    "DirectorKickRequest",
    "DirectorActionResponse",
    "DirectorPriceResponse",
    "DirectorEventResponse",
    "DirectorLiquidateResponse",
    "DirectorBalanceResponse",
    "DirectorKickResponse",
    "DirectorChannelStateResponse",
    "DirectorSymbolPrice",
    "DirectorPricesResponse",
    "DirectorLogOut",
    "DirectorLogsResponse",
    "DirectorUnlockRequest",
    "DirectorUnlockResponse",
    "DirectorScriptSaveRequest",
    "DirectorScriptSaveResponse",
    "DirectorScriptListResponse",
    "DirectorScriptOut",
    "DirectorScriptRunRequest",
    "DirectorScriptRunResponse",
    "DirectorScriptStatusResponse",
    "DirectorScriptDeleteRequest",
    "DirectorScriptDeleteResponse",
]

# 事件类型白名单（设计文档 7.3：小测 / 月考 / 期末 / 适应性考试 / 黑天鹅）
DIRECTOR_EVENT_TYPES: tuple[str, ...] = (
    "quiz",
    "monthly",
    "final",
    "adaptive",
    "black_swan",
)

# 插针幅度上限：±100%。
# 为什么限制：幅度 ≤ -100% 会让价格变成 0 或负数（引擎会拒绝），
# 而 ±100% 已经足够表达「腰斩 / 翻倍」这类戏剧效果；
# 不设上限的话，导演手滑输入 50（= 涨 5000%）会让所有空头瞬间爆仓，
# 这属于「事故」而不是「玩法」。
MAX_PIN_PCT: Decimal = Decimal("1.0")


# ===========================================================================
# 请求模型
# ===========================================================================
class _ChannelScoped(OrmModel):
    """所有导演操作共有的 channel_id 字段。"""

    channel_id: int = Field(gt=0, description="目标频道 ID")


class DirectorPriceRequest(_ChannelScoped):
    """POST /api/director/price 请求体。"""

    symbol: str = Field(min_length=1, max_length=16, description="品种代码，如 MAT")
    value: Decimal = Field(gt=0, description="新价格（必须为正）")

    @field_validator("symbol")
    @classmethod
    def _upper(cls, value: str) -> str:
        """品种代码统一大写：前端可能传 'mat'，引擎里键是 'MAT'。"""
        return value.strip().upper()


class DirectorEventRequest(_ChannelScoped):
    """POST /api/director/event 请求体。"""

    event_type: str = Field(description=f"事件类型：{ ' / '.join(DIRECTOR_EVENT_TYPES) }")
    symbols: Optional[List[str]] = Field(
        default=None, description="受影响品种；不传 = 全部品种"
    )
    magnitude: Optional[Decimal] = Field(
        default=None,
        description="幅度，方向即正负（-0.05 = 跌 5%）；不传则按概率分布随机抽取",
    )

    @field_validator("event_type")
    @classmethod
    def _check_event_type(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in DIRECTOR_EVENT_TYPES:
            raise ValueError(
                f"未知事件类型 {value!r}；可选：{' / '.join(DIRECTOR_EVENT_TYPES)}"
            )
        return normalized

    @field_validator("symbols")
    @classmethod
    def _upper_symbols(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        cleaned = [item.strip().upper() for item in value if item and item.strip()]
        if not cleaned:
            raise ValueError("symbols 不能是空列表（不指定请直接不传该字段）")
        return cleaned


class DirectorPinRequest(_ChannelScoped):
    """POST /api/director/pin 请求体（手动插针）。"""

    symbol: Optional[str] = Field(
        default=None, description="品种代码；不传或传 * 表示对全部品种插针"
    )
    pct: Decimal = Field(
        description="幅度，方向即正负（-0.08 = 瞬间砸低 8%）；范围 ±100%"
    )
    shift_path: bool = Field(
        default=True,
        description="是否同步平移剩余路径（Mode B）。默认 True：否则插针会在下一帧被回归抹掉",
    )

    @field_validator("symbol")
    @classmethod
    def _normalize_symbol(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip().upper()
        if stripped in {"", "*", "ALL"}:
            return None  # None 统一表示「全部品种」
        return stripped

    @field_validator("pct")
    @classmethod
    def _check_pct(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("插针幅度不能为 0（没有意义）")
        if abs(value) > MAX_PIN_PCT:
            raise ValueError(f"插针幅度必须在 ±{MAX_PIN_PCT} 之间，收到 {value}")
        if value <= -MAX_PIN_PCT:
            raise ValueError("幅度 ≤ -100% 会让价格变为非正数，已拒绝")
        return value


class _SensitiveAction(OrmModel):
    """需要二次验证的敏感操作（强平 / 改资金）共有字段。"""

    confirm_password: str = Field(
        min_length=1,
        max_length=128,
        description="二次验证：再输入一次登录密码",
    )


class DirectorLiquidateRequest(_ChannelScoped, _SensitiveAction):
    """POST /api/director/liquidate 请求体（强平指定账户）。"""

    user_id: int = Field(gt=0, description="被强平的玩家 ID")
    reason: str = Field(
        default="director_forced",
        max_length=32,
        description="强平原因（写进结算单与导演日志）",
    )


class DirectorBalanceRequest(_ChannelScoped, _SensitiveAction):
    """POST /api/director/balance 请求体（修改玩家资金）。"""

    user_id: int = Field(gt=0, description="目标玩家 ID")
    amount: Decimal = Field(
        description="变动金额，**正为加钱、负为扣钱**（不是设定为多少）"
    )
    reason: str = Field(default="director_adjust", max_length=64, description="变动原因")


class DirectorAnnounceRequest(_ChannelScoped):
    """POST /api/director/announce 请求体（广播公告）。"""

    content: str = Field(min_length=1, max_length=500, description="公告内容")

    @field_validator("content")
    @classmethod
    def _strip(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("公告内容不能为空")
        return stripped


class DirectorChannelRequest(_ChannelScoped):
    """start / pause / resume / end 共用的请求体。"""


class DirectorKickRequest(_ChannelScoped):
    """POST /api/director/kick 请求体（踢出玩家）。"""

    user_id: int = Field(gt=0, description="被踢出的玩家 ID")
    reason: str = Field(default="director_kick", max_length=64, description="踢出原因")
    close_positions: bool = Field(
        default=True,
        description="是否同时平掉该玩家在本频道的持仓（默认平，避免留下无人管理的仓）",
    )


# ===========================================================================
# 响应模型
# ===========================================================================
class DirectorActionResponse(OrmModel):
    """通用导演操作结果（`{ok: true}` 的加强版）。"""

    ok: bool = True
    action: str = Field(description="动作标识（与 director_logs.action 一致）")
    channel_id: int
    detail: Dict[str, Any] = Field(default_factory=dict, description="动作补充信息")
    message: str = Field(default="")


class DirectorPriceResponse(OrmModel):
    """改价结果。"""

    ok: bool = True
    channel_id: int
    symbol: str
    old_price: Money
    new_price: Money
    delivered: int = Field(description="收到 tick 广播的连接数")


class DirectorEventResponse(OrmModel):
    """事件触发结果。"""

    ok: bool = True
    channel_id: int
    event_type: str
    symbols: List[str] = Field(description="实际受影响的品种")
    magnitude: Optional[Decimal] = Field(default=None, description="实际幅度（含符号）")
    description: str = Field(default="", description="人类可读的事件描述")
    delivered_events: int = Field(default=0, description="事件消息送达连接数")
    delivered_news: int = Field(default=0, description="新闻消息送达连接数")


class DirectorLiquidateResponse(OrmModel):
    """强平结果。"""

    ok: bool = True
    channel_id: int
    user_id: int
    closed_count: int = Field(description="被平掉的持仓笔数")
    total_pnl: Money = Field(description="强平累计已实现盈亏")
    balance_after: Money = Field(description="强平后余额")
    action_code: Optional[str] = Field(
        default=None, description="爆仓后去向：buji / stay / rooftop"
    )
    action_label: Optional[str] = Field(default=None, description="去向按钮文案")
    unlocked: List[str] = Field(default_factory=list, description="本次新解锁的成就 code")


class DirectorBalanceResponse(OrmModel):
    """改资金结果。"""

    ok: bool = True
    channel_id: int
    user_id: int
    amount: Money = Field(description="本次变动金额（正加负减）")
    balance_before: Money
    balance_after: Money
    message: str = Field(default="")


class DirectorKickResponse(OrmModel):
    """踢人结果。"""

    ok: bool = True
    channel_id: int
    user_id: int
    disconnected: int = Field(description="被断开的 WebSocket 连接数")
    closed_count: int = Field(description="被平掉的持仓笔数")
    balance_after: Optional[Money] = Field(default=None, description="平仓后余额")
    message: str = Field(default="")


class DirectorChannelStateResponse(OrmModel):
    """频道状态切换结果（start / pause / resume / end）。"""

    ok: bool = True
    channel_id: int
    status: ChannelStatus
    can_trade: bool = Field(description="切换后是否允许交易")
    engine_mode: Optional[str] = Field(default=None, description="频道引擎模式 B / C")
    online_count: int = Field(default=0, description="当前在线连接数")
    delivered: int = Field(default=0, description="状态消息送达连接数")
    message: str = Field(default="")


class DirectorSymbolPrice(OrmModel):
    """一个品种的当前价（导演视角）。"""

    symbol: str
    price: Money


class DirectorPricesResponse(OrmModel):
    """频道当前价（GET /api/director/prices）。

    ★ 为什么需要这个接口（本步新增，第 5 例「数据在内存、只缺出口」）
      导演控制台的核心操作是「改价」与「插针」，两者都需要知道**基准价**：
        · 改价：不知道当前价，就得盲填一个数（填错一个数量级全场爆仓）
        · 插针：`pct` 是相对幅度，没有基准价就算不出「这一针会打到多少」
      但全仓核对后确认：**没有任何 REST 接口能读到频道当前价** ——
      `channel_engine.sorted_row_prices()` 一直存在，只被内部调用；
      唯一能拿到频道行情的是 WS `/ws/director/{id}` 的 snapshot，
      而导演端 WS 本轮不接（三方行情源问题，见 docs/08 A62）。

      因此补一个**只读**接口。它不做任何写入、不需要二次验证（没有副作用）、
      仍然要求「你是该频道的导演」（别的导演的频道价属于商业机密）。

    ⚠️ 本接口返回的是**内存当前值**，会随 tick 变化；
       前端应对它做**轮询**（与玩家列表同一节拍），不要当成一次性快照。
    """

    ok: bool = True
    channel_id: int
    mode: Optional[str] = Field(default=None, description="引擎模式 B / C")
    status: ChannelStatus = Field(description="频道状态")
    running: bool = Field(description="引擎是否在推进 tick（仅 running 为真）")
    prices: List[DirectorSymbolPrice] = Field(
        default_factory=list, description="各品种当前价（顺序固定，便于前端对齐）"
    )
    tick_count: int = Field(default=0, description="该频道累计推进的 tick 数")
    broadcast_count: int = Field(default=0, description="累计广播次数")
    online_count: int = Field(default=0, description="当前在线连接数")


class DirectorLogOut(OrmModel):
    """一条导演操作日志。"""

    id: int
    action: Optional[str] = None
    detail: Optional[Dict[str, Any]] = None
    ip: Optional[str] = None
    created_at: datetime


class DirectorLogsResponse(OrmModel):
    """GET /api/director/logs 的返回。"""

    channel_id: int
    logs: List[DirectorLogOut] = Field(default_factory=list)
    total: int = 0


# 供服务层复用的说明常量
DIRECTOR_ACTION_LABELS: Dict[str, str] = {
    "set_price": "改价",
    "trigger_event": "触发事件",
    "pin": "插针",
    "liquidate": "强平玩家",
    "balance": "修改资金",
    "announce": "广播公告",
    "start": "开始频道",
    "pause": "暂停频道",
    "resume": "恢复频道",
    "end": "结束频道",
    "kick": "踢出玩家",
}

# 频道模式别名（供响应里展示）
CHANNEL_MODE_LABELS: Dict[ChannelMode, str] = {
    ChannelMode.A: "Mode A 纯随机沙盒",
    ChannelMode.B: "Mode B 导演控趋势 + 扰动",
    ChannelMode.C: "Mode C 导演全手动",
}


# ===========================================================================
# 行情熔断解锁（2026-10-13）
# ===========================================================================
class DirectorUnlockRequest(_ChannelScoped):
    """POST /api/director/unlock/{symbol} 的请求体。

    ★ 为什么只有 channel_id（没有别的字段）：
      品种在路径里，作用域由 channel_id 唯一确定 ——
      导演**只能**解除自己频道的熔断（见 api/director.py 的权限校验），
      不允许传 scope 去解 Mode A 或别的频道（那是超管的接口）。
    """


class DirectorUnlockResponse(OrmModel):
    """POST /api/director/unlock/{symbol} 的返回。"""

    ok: bool = Field(description="是否处理成功")
    channel_id: int = Field(description="频道 ID")
    symbol: Optional[str] = Field(
        default=None, description='路径里的品种；"*" 表示全部（此时回显 "*"）'
    )
    released: List[str] = Field(
        default_factory=list, description="**实际**被解除的品种（本来没锁的不算）"
    )
    remaining: Dict[str, int] = Field(
        default_factory=dict,
        description="解除后该频道仍锁着的品种 → 剩余秒数（前端据此刷新界面）",
    )


# ===========================================================================
# 剧本库（一键加载剧情，2026-10-15）
# ===========================================================================
# ★ 为什么请求体里用 `List[Dict[str, Any]]` 而不是给每种动作建一个 Pydantic 子模型：
#   这里存在**两份**校验，且分工明确：
#     · 本层的 Field 只负责“形状便宜的那部分”（非空、长度上限）；
#     · 真正的动作语义校验（品种存在吗？事件类型在白名单里吗？delay 超限吗？）
#       在 `services/director_script.normalize_steps` ——
#       它与**执行器**同一份实现，是唯一真源。
#   若在 schema 层再写一套「哪些动作合法」的规则，就会出现两套口径：
#   保存时按 schema 放行、执行时被服务层拒绝（或反过来），而后者是**运行时**才炸。
#   ⇒ 宁可少一层“好看的类型”，也不要两份规则。
class DirectorScriptSaveRequest(_ChannelScoped):
    """POST /api/director/script/save 请求体（新增或覆盖同名剧本）。"""

    name: str = Field(min_length=1, max_length=40, description="剧本名（同名则覆盖）")
    description: str = Field(default="", max_length=200, description="用一句话说明这段剧情")
    steps: List[Dict[str, Any]] = Field(
        min_length=1,
        description=(
            "步骤数组。每步：{delay_s, action, ...}\n"
            "· set_price:        {symbol, value}\n"
            "· trigger_event:    {event_type, symbols(可 null), magnitude(可 null)}\n"
            "· broadcast_news:   {content, source?, kind?}\n"
            "· force_liquidate:  {username（auto = 自动选亏损最大者）}"
        ),
    )


class DirectorScriptDeleteRequest(_ChannelScoped):
    """DELETE /api/director/script/{name} 的请求体。

    ★ 为什么 DELETE 也要 body：channel_id 是本项目导演接口的统一约定
      （见 schemas/director.py 文件头）——只写路径参数会逼前端去拼 query，
      而本项目只有 /prices 与 /logs 用 query。
      ⚠️ 与本项目 A231 同一取舍：后端直连时 DELETE body 可用；
         上 CDN 前要评估反代是否透传 DELETE body。
    """


class DirectorScriptOut(OrmModel):
    """一个剧本（列表与保存响应共用，避免两处各写一份字段）。"""

    name: str
    description: str = ""
    steps: List[Dict[str, Any]] = Field(default_factory=list)
    step_count: int = Field(default=0, description="步数（前端列表直接显示，免去自己数）")
    total_delay_s: float = Field(default=0.0, description="总等待秒数（提示剧本长度）")
    created_at: Optional[int] = Field(default=None, description="首次创建时间（epoch 毫秒）")
    updated_at: Optional[int] = Field(default=None, description="最后修改时间（epoch 毫秒）")


class DirectorScriptSaveResponse(OrmModel):
    """保存结果。"""

    ok: bool = True
    channel_id: int
    script: DirectorScriptOut
    message: str = Field(default="已保存")


class DirectorScriptListResponse(OrmModel):
    """剧本列表。"""

    ok: bool = True
    channel_id: int
    scripts: List[DirectorScriptOut] = Field(default_factory=list)
    count: int = Field(default=0)


class DirectorScriptRunRequest(_ChannelScoped):
    """POST /api/director/script/run 请求体。"""

    script_name: str = Field(min_length=1, max_length=40, description="要运行的剧本名")


class DirectorScriptRunResponse(OrmModel):
    """启动结果（**注意：这是“已启动”，不是“已跑完”**）。"""

    ok: bool = True
    channel_id: int
    script_name: str
    status: str = Field(
        default="running",
        description="running（已启动）；进度用 GET /script/status 查",
    )
    total_steps: int = Field(default=0)
    message: str = Field(default="")


class DirectorScriptStatusResponse(OrmModel):
    """运行进度（前端轮询它画进度条 / 决定中止按钮是否可点）。

    ★ 为什么单独一个接口而不是让 /run 一直挂着：剧本里有几十秒的等待，
      同步等会把 HTTP 请求挂死（网关超时 + 界面卡住），而且无法中止。
    """

    ok: bool = True
    channel_id: int
    running: bool = Field(description="此刻是否有剧本在跑")
    state: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "进度快照：{script_name, status, total_steps, done_steps, "
            "current_step, current_action, results, error}"
            "；从未跑过时为 null"
        ),
    )


class DirectorScriptDeleteResponse(OrmModel):
    """删除结果。"""

    ok: bool = True
    channel_id: int
    name: str
    deleted: bool = Field(description="是否真的删掉了（剧本本来不存在时为 false，**不是错误**）")
    remaining: int = Field(default=0, description="删除后剩余的剧本数")
