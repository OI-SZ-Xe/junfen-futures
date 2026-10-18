# 文件路径: backend/app/api/strategy.py
# 用途: AI 量化策略的 HTTP 接口 —— 市场 / 解锁 / 创建 / 详情 / 入金 / 出金
#       / 启动 / 暂停 / 恢复 / 停止 / **强制平仓** / 日志。
#
# 设计说明
# ------------------------------------------------------------------
# 【权限：所有接口都要求登录，且只能操作**自己的**策略】
#   `_get_owned_strategy()` 是唯一入口：
#     · 策略不存在 → 404
#     · 策略存在但不是你的 → **也是 404**（不暴露存在性）
#   ★ 为什么“不是你的”要报 404 而不是 403：
#     403 等于告诉攻击者“这个 ID 真实存在”，可以据此枚举全局有多少策略、
#     哪些 ID 被占用。这与项目其它资源的处理一致。
#
# 【敏感操作二次密码】
#   入金 / 出金 / 解锁 / 创建 / **强制平仓** 都要求 body 里再传一次登录密码。
#   ★ 为什么“创建”也要密码：创建会立刻从主账户扣掉初始入金。
#     一个被窃取的令牌就能把钱搬进一个玩家看不见的池子。
#   ★ 为什么“强制平仓”也要密码（2026-10-18，A302）：
#     它会立即按市价兑现浮亏/浮盈，且**不可撤销**（没有任何“撤销平仓”的接口）。
#     它不移动主账户的钱（钱只从策略池出来），但“把浮亏变成实亏”这个动作
#     是不可逆的，敏感度与出金同级。
#   ★ 为什么“暂停 / 恢复 / 停止”不要密码：
#     它们不移动钱、也不产生已实现盈亏。
#     要密码反而会让玩家对密码弹窗脱敏，真正危险的操作就被顺手点过了。
#   ★ 密码**绝不写进任何日志**（与 api/director.py 同一条纪律）。
#
# 【状态机：所有流转都走同一个校验】
#   `_assert_status()` 负责“当前状态是否允许这个动作”，
#   避免每个端点各写一遍 if —— 那种写法最容易出现「两条路径对同一个状态判断不一致」，
#   表现为“暂停能成功、恢复却报错”，而两个判断单独看都像是对的。
#
# 【为什么详情一次返回 strategy + income + logs】
#   面板每 10 秒刷新一次。拆成三个接口会让三份数据在时间上错开，
#   出现“日志已经显示平仓了、占用保证金还是旧值”这种一秒钟的谎言。

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession
from app.core.exceptions import (
    ActiveStrategyExistsError,
    InsufficientBalanceError,
    InvalidPasswordError,
    PoolTooSmallError,
    StrategyAlreadyUnlockedError,
    StrategyCannotStartError,
    StrategyHasPositionError,
    StrategyNotFoundError,
    StrategyNotUnlockedError,
    StrategyParamsInvalidError,
)
from app.models.base import SettlementReason, StrategyLogKind, StrategyStatus
from app.models.position import Position
from app.models.strategy import ACTIVE_STATUSES, Strategy, StrategyLog, StrategyUnlock
from app.models.user import User
from app.schemas.strategy import (
    StrategyActionResponse,
    StrategyAmountRequest,
    StrategyCreateRequest,
    StrategyDetailResponse,
    StrategyIncomeSummary,
    StrategyLogOut,
    StrategyMarketItem,
    StrategyMarketResponse,
    StrategyOut,
    StrategyParamMeta,
    StrategyPasswordRequest,
    StrategyUnlockRequest,
)
from app.services.position import (
    close_position,
    fetch_open_positions_in_scope,
    money,
    open_only,
)
from app.services.strategy_runner import log_event, sync_position_snapshot
from app.services.strategy_achievements import (
    notify_close,
    notify_deposit,
    notify_status_change,
)
from app.services.strategy_engine import (
    STRATEGY_CODES,
    StrategyParamError,
    get_strategy_class,
    get_strategy_meta,
    validate_params,
)
from app.services.strategy_pool import add_pool, get_pool_balance
from app.services.wallet import add_balance, deduct_balance, InsufficientWalletBalanceError
from app.core.security import verify_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/strategy", tags=["AI 量化策略"])

__all__ = ["router"]

#: 启动 / 恢复前要求的最少池子余额（单次算力 × 该倍数）。
#:
#: ★ 为什么是 2：只够一次的池子启动后第一分钟就停，
#:   玩家会看到“刚点启动就变红”，像是坏了（详见 exceptions.PoolTooSmallError）。
MIN_POOL_MULTIPLIER: Decimal = Decimal("2")

#: 创建时初始入金的下限倍数（需求 6.3：初始入金要求 ≥ cost_per_call × 10）。
#:
#: ★ 为什么创建就要有下限：一个池子为 0 的策略能创建出来，
#:   但它永远启动不了、也不需要 — 玩家会对着一个“什么都不做”的面板发呆。
#:   要求至少够跑 10 分钟，是让“创建”这个动作本身有意义。
MIN_INITIAL_DEPOSIT_MULTIPLIER: Decimal = Decimal("10")


# ===========================================================================
# 内部工具
# ===========================================================================
def _now_utc() -> datetime:
    """当前 UTC（naive）。

    ★ 与 services/strategy_runner._now 同口径：项目所有 DATETIME 列都不带时区，
      混用 aware/naive 会让 `started_at` 在比较时抛 TypeError（或更糟：偏 8 小时）。
      这里不 import runner 的那个私有函数（下划线命名表示模块内部），
      而是重复三行 —— 比跨模块引用私有符号安全。
    """
    from datetime import timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)


def _verify_password(user: User, password: str, *, action: str) -> None:
    """敏感操作的二次验证。

    :raises InvalidPasswordError: 密码错误（403，不是 401 —— 用户已登录，
        只是这次操作授权不足；用 401 会让前端误以为令牌过期而把人踢下线）
    """
    if not verify_password(password, user.password_hash or ""):
        logger.warning("策略敏感操作二次验证失败：user=%s action=%s", user.id, action)
        raise InvalidPasswordError("密码验证失败，操作已取消")


async def _get_owned_strategy(
    session: DbSession, user: User, strategy_id: int
) -> Strategy:
    """取「属于当前用户」的策略。

    :raises StrategyNotFoundError: 不存在 / 不是你的（两种情况同一个响应）
    """
    strategy = await session.get(Strategy, int(strategy_id))
    if strategy is None or strategy.user_id != user.id:
        raise StrategyNotFoundError(
            "策略不存在", detail={"strategy_id": strategy_id}
        )
    return strategy


async def _get_unlocked_codes(session: DbSession, user_id: int) -> set[str]:
    """当前用户已解锁的策略代码集合。"""
    rows = (
        await session.execute(
            select(StrategyUnlock.strategy_code).where(StrategyUnlock.user_id == user_id)
        )
    ).scalars().all()
    return set(rows)


async def _get_active_strategy(session: DbSession, user_id: int) -> Optional[Strategy]:
    """当前用户的活跃策略（若存在）。

    ★ 这里的「活跃」= running / paused / **insufficient_funds**。
      与部分唯一索引（只含 running/paused）**故意不同**，原因见 models/strategy.py
      的说明：算力耗尽的策略也占着“每人最多 1 个”的名额，
      但把它放进索引会让“没钱”的玩家彻底锁死（既不能建新的、又要入金才能继续）。
      所以索引只管数据库能稳定拦住的那两个状态，剩下的这条在应用层拦。
    """
    stmt = select(Strategy).where(
        Strategy.user_id == user_id,
        Strategy.status.in_(
            [s.value for s in ACTIVE_STATUSES]
            + [StrategyStatus.INSUFFICIENT_FUNDS.value]
        ),
    )
    return (await session.execute(stmt)).scalars().first()


async def _occupied_margin(session: DbSession, strategy: Strategy) -> Decimal:
    """该策略当前占用的保证金合计（策略仓仍是 1 倍杠杆，所以就是 Σmargin）。"""
    positions = await fetch_open_positions_in_scope(
        session, strategy.user_id, None, strategy_id=strategy.id
    )
    return money(sum((p.margin for p in open_only(positions)), Decimal("0")))


async def _has_position(session: DbSession, strategy: Strategy) -> bool:
    """该策略是否还有未平仓持仓。"""
    positions = await fetch_open_positions_in_scope(
        session, strategy.user_id, None, strategy_id=strategy.id
    )
    return bool(open_only(positions))


def _to_params_json(params: Dict[str, Decimal], strategy_code: str) -> Dict[str, Any]:
    """把引擎的 Decimal 参数转成可存进 JSONB 的值。

    ★ 为什么必须转：`Decimal` 不是 JSON 可序列化类型，
      直接塞进 JSONB 会在 `session.flush()` 时抛
      `TypeError: Object of type Decimal is not JSON serializable`——
      而这**发生在事务中途**，整笔创建会失败，错误信息还指不到参数上。
    ★ 为什么 int 型参数存 int：前端会把它绑到整数滑条上；
      存成 5.0 会让 `el-input-number` 显示 "5.0"（用户会以为可以填小数）。
    """
    from app.services.strategy_engine import PARAMS_META

    cls = get_strategy_class(strategy_code)
    out: Dict[str, Any] = {}
    for key in cls.param_keys:
        value = params[key]
        if PARAMS_META[key]["kind"] == "int":
            out[key] = int(value)
        else:
            out[key] = float(value)
    return out


async def _build_out(session: DbSession, strategy: Strategy) -> StrategyOut:
    """把 ORM 策略组装成响应体（含代码映射出来的 name/tier 与占用保证金）。

    ★★★ 为什么这里必须先 `refresh` 一次 `updated_at`（2026-10-16，A297）

    【现象】
      8 个接口测试报 `sqlalchemy.exc.MissingGreenlet: greenlet_spawn has not been
      called`，异常栈指向本函数的 `updated_at=strategy.updated_at`。

    【根因（不是 commit 导致的）】
      本项目的 session 本来就是 `expire_on_commit=False`（core/database.py 与
      tests/conftest.py 两处都是），所以 commit **不会**把对象置为 expired。
      真正的原因在模型定义：`models/base.py` 的 `UpdatedAtMixin`
          updated_at = mapped_column(..., onupdate=func.now())
      `onupdate=func.now()` 是**数据库端**生成的表达式。ORM 发出 UPDATE 时
      不知道数据库最终算出的时间值，于是把这一列标记为 expired，等下次访问再取。
      访问 → 惰性 SELECT → 在 async 上下文里没有 greenlet → MissingGreenlet。

      最有力的佐证是**异常行号**：隔壁的 `created_at`（同一列定义家族，也是
      server_default）读得到，只有 `updated_at` 炸 —— 因为只有它带 onupdate。
      而 `create()` 只做 INSERT，ORM 用 RETURNING 把两列都取回来了，所以不炸。
      ⇒ 这解释了“为什么刚好是那几个**做过 UPDATE** 的端点失败”。

    【为何选择 refresh 而不是别的方案】
      a) `session.refresh(..., ["updated_at"])` ← **本实现**：只补一列，改动局限在本函数；
      b) 在 commit 前先读成局部变量：做不到 —— flush 一执行它就 expired 了，
         突变**之后**读同样炸；在突变**之前**读则是旧值（把“刚改过”显示成“没改过”）；
      c) 改 `expire_on_commit=True`：前提本来就不成立（已经是 False），且会让
         全项目每一处“commit 后读属性”全炸。
      ⚠️ 刻意**没有**用 `inspect(obj).unloaded` 做条件判断：多一次轻量 SELECT
         换代码简单，值得（少一个分支就少一处将来会漂的地方）。

    ⚠️ 对调用方的顺序要求：本函数内部会 `refresh(updated_at)`，它**只影响这一列**，
       不会丢其他脏字段。但调用方仍应在改动已 flush 或 commit 之后调用 ——
       否则面板显示的是数据库里的旧 `updated_at`，不是本次改动后的时刻。
    """
    # ---- 先补一列：`updated_at` 在 UPDATE 之后处于 expired 状态（见上方长注释）----
    #   ★ 只刷这一列而不是整个对象：整对象 refresh 会把别的列也用库里的值覆盖，
    #     一旦调用方有未 flush 的意图（如刚赋值的 status），会被静默抹掉。
    await session.refresh(strategy, ["updated_at"])

    meta = get_strategy_meta(strategy.strategy_code)
    occupied = await _occupied_margin(session, strategy)
    cost = money(meta["cost_per_call"])
    cls = get_strategy_class(strategy.strategy_code)
    return StrategyOut(
        id=strategy.id,
        strategy_code=strategy.strategy_code,
        name=meta["name"],
        tier=meta["tier"],
        status=strategy.status.value if hasattr(strategy.status, "value") else str(strategy.status),
        params=dict(strategy.params or {}),
        margin_pool=money(strategy.margin_pool),
        cumulative_ai_cost=money(strategy.cumulative_ai_cost),
        cumulative_pnl=money(strategy.cumulative_pnl),
        occupied_margin=occupied,
        position_snapshot=strategy.position_snapshot,
        last_signal_at=strategy.last_signal_at,
        last_run_at=strategy.last_run_at,
        created_at=strategy.created_at,
        updated_at=strategy.updated_at,
        cost_per_call=cost,
        # 能否启动与 start 端点的判据**同一份逻辑**（见 _assert_can_start）
        can_start=(
            strategy.status
            in (StrategyStatus.IDLE, StrategyStatus.PAUSED, StrategyStatus.INSUFFICIENT_FUNDS)
            and money(strategy.margin_pool) >= money(cost * MIN_POOL_MULTIPLIER)
        ),
    )


def _assert_can_start(strategy: Strategy, pool: Decimal, cost: Decimal) -> None:
    """校验“现在能不能启动 / 恢复”。

    :raises StrategyCannotStartError: 状态不对
    :raises PoolTooSmallError:        池子太小
    """
    allowed = (
        StrategyStatus.IDLE,
        StrategyStatus.PAUSED,
        StrategyStatus.INSUFFICIENT_FUNDS,
    )
    if strategy.status not in allowed:
        current = strategy.status.value if hasattr(strategy.status, "value") else str(strategy.status)
        raise StrategyCannotStartError(
            "当前状态不允许启动该策略（已停止或已爆仓的策略不能重启，请新建）",
            status_value=current,
        )
    required = money(cost * MIN_POOL_MULTIPLIER)
    if money(pool) < required:
        raise PoolTooSmallError(
            f"池子余额不足：至少需要 {required} 点才能启动，当前 {pool} 点（请先入金）",
            pool=float(pool),
            required=float(required),
        )


# ===========================================================================
# 市场
# ===========================================================================
@router.get(
    "/market",
    response_model=StrategyMarketResponse,
    summary="策略市场（全部策略 + 我的解锁状态）",
)
async def get_market(session: DbSession, user: CurrentUser) -> StrategyMarketResponse:
    """返回所有策略的元信息与当前用户的解锁状态。

    ★ 这个接口**不查 strategies 表**，只查 unlocks 与活跃策略：
      市场页是玩家最常打开的页面，能少一次查询就少一次。
    """
    unlocked = await _get_unlocked_codes(session, user.id)
    active = await _get_active_strategy(session, user.id)
    active_id = active.id if active is not None else None
    # ★ 活跃策略属于哪张卡片：只有 id 不够（三张卡上的 id 相同），
    #   必须下发 code 前端才能把"那一张"的按钮改成可点击的「管理此策略」（A298）。
    active_code = active.strategy_code if active is not None else None

    items: List[StrategyMarketItem] = []
    for code in STRATEGY_CODES:
        meta = get_strategy_meta(code)
        cls = get_strategy_class(code)
        items.append(
            StrategyMarketItem(
                code=code,
                name=meta["name"],
                tier=meta["tier"],
                unlock_cost=money(meta["unlock_cost"]),
                cost_per_call=money(meta["cost_per_call"]),
                tagline=meta.get("tagline", ""),
                self_statement=meta.get("self_statement", ""),
                params_meta=[StrategyParamMeta(**item) for item in cls.params_meta()],
                unlocked=code in unlocked,
                active_strategy_id=active_id,
                active_strategy_code=active_code,
            )
        )
    return StrategyMarketResponse(strategies=items)


# ===========================================================================
# 解锁
# ===========================================================================
@router.post(
    "/unlock",
    response_model=StrategyMarketResponse,
    status_code=status.HTTP_201_CREATED,
    summary="解锁策略（一次性买断，需二次密码）",
)
async def unlock(
    payload: StrategyUnlockRequest, session: DbSession, user: CurrentUser
) -> StrategyMarketResponse:
    """解锁一个策略。

    :raises StrategyNotFoundError:        策略代码不存在
    :raises StrategyAlreadyUnlockedError: 已解锁（不再扣钱）
    :raises InvalidPasswordError:         密码错
    :raises AppException:                 主账户余额不足（INSUFFICIENT_BALANCE）
    """
    code = payload.strategy_code
    if code not in STRATEGY_CODES:
        raise StrategyNotFoundError(f"未知策略 {code!r}", detail={"strategy_code": code})

    _verify_password(user, payload.password, action="strategy_unlock")

    # ★ 先查已解锁，再扣钱：反过来会出现“扣了钱但解锁失败”（重复解锁场景）
    if code in await _get_unlocked_codes(session, user.id):
        raise StrategyAlreadyUnlockedError("该策略已解锁，无需重复购买")

    meta = get_strategy_meta(code)
    cost = money(meta["unlock_cost"])

    if cost > 0:
        try:
            # ★ 原子扣款（条件 UPDATE）：两个并发请求不会把钱扣两次
            await deduct_balance(session, user, cost, channel_id=None)
        except InsufficientWalletBalanceError as exc:
            # ★ 这里必须是 INSUFFICIENT_BALANCE 而不是 STRATEGY_NOT_UNLOCKED：
            #   前者提示「钱不够」，后者提示「你还没买」—— 玩家看到的下一步动作完全不同
            raise InsufficientBalanceError(
                f"余额不足：解锁需要 {cost} 币",
                required=float(cost),
                available=float((exc.detail or {}).get("available") or 0),
            ) from exc

    session.add(StrategyUnlock(user_id=user.id, strategy_code=code))
    await session.flush()
    await session.commit()

    logger.info("用户 %s 解锁策略 %s（花费 %s）", user.id, code, cost)
    # 复用市场返回：前端解锁后直接拿新状态渲染，不必再发一次 GET
    return await get_market(session, user)


# ===========================================================================
# 创建
# ===========================================================================
@router.post(
    "/create",
    response_model=StrategyActionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建策略实例（需二次密码）",
)
async def create(
    payload: StrategyCreateRequest, session: DbSession, user: CurrentUser
) -> StrategyActionResponse:
    """创建一条策略（初始 status=idle）。

    ★ 为什么创建后不是 running：玩家还需要检查参数与入金额度。
      直接开跑意味着“点了创建就开始烧钱”，而那时他连面板都没看过。
    """
    code = payload.strategy_code
    if code not in STRATEGY_CODES:
        raise StrategyNotFoundError(f"未知策略 {code!r}", detail={"strategy_code": code})

    _verify_password(user, payload.password, action="strategy_create")

    if code not in await _get_unlocked_codes(session, user.id):
        raise StrategyNotUnlockedError(f"尚未解锁策略 {code}")

    # ---- 参数校验（引擎是唯一真源）----
    try:
        params = validate_params(code, payload.params or {})
    except StrategyParamError as exc:
        # ★ 把“哪个参数错了”透给前端：创建页是一个表单，玩家需要知道改哪一项
        raise StrategyParamsInvalidError(str(exc)) from exc

    # ---- 每人同时最多 1 个活跃策略 ----
    if await _get_active_strategy(session, user.id) is not None:
        raise ActiveStrategyExistsError("你已有一条运行中的策略，请先停止后再创建")

    strategy = Strategy(
        user_id=user.id,
        strategy_code=code,
        params=_to_params_json(params, code),
        margin_pool=money(0),
        cumulative_ai_cost=money(0),
        cumulative_pnl=money(0),
        deposited_total=money(0),
        status=StrategyStatus.IDLE,
        position_snapshot=None,
    )
    session.add(strategy)
    await session.flush()

    logger.info("用户 %s 创建策略 %s（id=%s）", user.id, code, strategy.id)
    await session.commit()
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message="策略已创建，入金后即可启动",
    )


# ===========================================================================
# 详情 / 日志
# ===========================================================================
async def _build_detail(session: DbSession, strategy: Strategy) -> StrategyDetailResponse:
    """组装详情响应（策略 + 盈亏构成 + 最近日志）。"""
    occupied = await _occupied_margin(session, strategy)
    income = StrategyIncomeSummary(
        deposited_total=money(strategy.deposited_total),
        ai_cost=money(strategy.cumulative_ai_cost),
        trading_pnl=money(strategy.cumulative_pnl),
        occupied_margin=occupied,
        pool_balance=money(strategy.margin_pool),
    )
    logs = await _fetch_logs(session, strategy.id, limit=20)
    return StrategyDetailResponse(
        strategy=await _build_out(session, strategy),
        income=income,
        logs=logs,
    )


async def _fetch_logs(session: DbSession, strategy_id: int, *, limit: int) -> List[StrategyLogOut]:
    """取最近 N 条日志（**按 id 倒序**）。

    ★★ 为什么排序用 id 而不是 created_at：
      同一事务内写入的多条日志共用 `server_default=now()` ——
      在 PostgreSQL 上那是**事务开始时间**，完全一样。
      只按 created_at 排序时它们的先后是**未定义**的，
      表现为“先显示‘买入’，再显示‘分析’”，看着像日志乱了。
      用 id（BIGSERIAL，单调递增）兜底才稳定。
    """
    stmt = (
        select(StrategyLog)
        .where(StrategyLog.strategy_id == int(strategy_id))
        .order_by(StrategyLog.id.desc())
        .limit(max(1, min(int(limit), 200)))
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [
        StrategyLogOut(
            id=row.id,
            kind=row.kind.value if hasattr(row.kind, "value") else str(row.kind),
            message=row.message,
            detail=row.detail,
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.get(
    "/{strategy_id}",
    response_model=StrategyDetailResponse,
    summary="策略详情（含盈亏构成与最近日志）",
)
async def get_detail(
    strategy_id: int, session: DbSession, user: CurrentUser
) -> StrategyDetailResponse:
    strategy = await _get_owned_strategy(session, user, strategy_id)
    return await _build_detail(session, strategy)


@router.get(
    "/{strategy_id}/logs",
    response_model=List[StrategyLogOut],
    summary="策略运行日志",
)
async def get_logs(
    strategy_id: int,
    session: DbSession,
    user: CurrentUser,
    limit: int = Query(default=100, ge=1, le=200),
) -> List[StrategyLogOut]:
    strategy = await _get_owned_strategy(session, user, strategy_id)
    return await _fetch_logs(session, strategy.id, limit=limit)


# ===========================================================================
# 入金 / 出金
# ===========================================================================
@router.post(
    "/{strategy_id}/deposit",
    response_model=StrategyActionResponse,
    summary="向策略池入金（需二次密码）",
)
async def deposit(
    strategy_id: int,
    payload: StrategyAmountRequest,
    session: DbSession,
    user: CurrentUser,
) -> StrategyActionResponse:
    """从主账户向策略池转入算力点（1 点 = 1 币）。

    ★ 两步顺序：**先扣主账户（带守卫）→ 再加池子**。
      反过来（先加池子再扣主账户）在余额不足时会留下“池子已经多了钱、
      主账户没扣成”的中间态 —— 而这个中间态在事务回滚前是**可见的**：
      同一请求里后面的代码若读了池子，就会基于这笔不存在的钱做判断。
    """
    strategy = await _get_owned_strategy(session, user, strategy_id)
    _verify_password(user, payload.password, action="strategy_deposit")

    amount = money(payload.amount)
    if amount <= 0:
        raise StrategyParamsInvalidError("入金金额必须为正")

    try:
        await deduct_balance(session, user, amount, channel_id=None)
    except InsufficientWalletBalanceError as exc:
        raise StrategyParamsInvalidError(
            f"主账户余额不足：需要 {amount} 币，当前 {(exc.detail or {}).get('available')} 币"
        ) from exc

    await add_pool(session, strategy, amount)
    strategy.deposited_total = money(strategy.deposited_total + amount)
    await session.flush()
    # ★ 传入的是**本次**入金金额（不是 deposited_total）——
    #   成就 #6 火力不足恐惧症的语义是“单次灌一大笔”。
    await notify_deposit(session, user, strategy, amount)
    await session.commit()

    logger.info("用户 %s 向策略 %s 入金 %s", user.id, strategy.id, amount)
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message=f"已入金 {amount} 点",
    )


@router.post(
    "/{strategy_id}/withdraw",
    response_model=StrategyActionResponse,
    summary="从策略池出金（需二次密码）",
)
async def withdraw(
    strategy_id: int,
    payload: StrategyAmountRequest,
    session: DbSession,
    user: CurrentUser,
) -> StrategyActionResponse:
    """把池子里的钱转回主账户。

    :raises StrategyHasPositionError: 还有持仓（必须先等策略平仓）
    """
    strategy = await _get_owned_strategy(session, user, strategy_id)
    _verify_password(user, payload.password, action="strategy_withdraw")

    amount = money(payload.amount)
    if amount <= 0:
        raise StrategyParamsInvalidError("出金金额必须为正")

    # ★ 有持仓不许出金：出金后池子可能变成负数，而那笔仓已经没人管
    if await _has_position(session, strategy):
        raise StrategyHasPositionError("策略还有未平的持仓，请先等策略平仓后再出金")

    pool = await get_pool_balance(session, strategy)
    if amount > pool:
        raise StrategyParamsInvalidError(
            f"出金金额超过池子余额：当前 {pool} 点"
        )

    await add_pool(session, strategy, -amount)
    # ★ 顺序与入金相反：先把钱从池子拿出来，再进主账户。
    #   池子的减少有守卫（上面已校验 pool ≥ amount），主账户的入账不会失败。
    await add_balance(session, user, amount, channel_id=None)
    strategy.deposited_total = money(strategy.deposited_total - amount)
    await session.flush()
    await session.commit()

    logger.info("用户 %s 从策略 %s 出金 %s", user.id, strategy.id, amount)
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message=f"已出金 {amount} 点",
    )


# ===========================================================================
# 状态流转
# ===========================================================================
@router.post("/{strategy_id}/start", response_model=StrategyActionResponse, summary="启动策略")
async def start(
    strategy_id: int, session: DbSession, user: CurrentUser
) -> StrategyActionResponse:
    strategy = await _get_owned_strategy(session, user, strategy_id)
    meta = get_strategy_meta(strategy.strategy_code)
    cost = money(meta["cost_per_call"])
    pool = await get_pool_balance(session, strategy)
    _assert_can_start(strategy, pool, cost)

    strategy.status = StrategyStatus.RUNNING
    # ★ 记录本次运行的起点（A303）：成就「全自动睡后收入」（连续运行 24h）
    #   与「全栈韭菜」（每个引擎跑过 1 分钟）都靠它算时长。
    #   ⚠️ 必须写在 flush 之前。
    strategy.started_at = _now_utc()
    await session.flush()
    await notify_status_change(session, user, strategy)
    await session.commit()
    logger.info("用户 %s 启动策略 %s", user.id, strategy.id)
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message="策略已启动，AI 每分钟分析一次行情",
    )


@router.post("/{strategy_id}/pause", response_model=StrategyActionResponse, summary="暂停策略")
async def pause(
    strategy_id: int, session: DbSession, user: CurrentUser
) -> StrategyActionResponse:
    """暂停（不再扣算力，持仓保留）。

    ★ 暂停**不**平仓：暂停的语义是“AI 停止分析”，不是“清仓离场”。
      玩家想清仓应该按“停止”（它会先等 AI 平仓或提示先平仓）。
    """
    strategy = await _get_owned_strategy(session, user, strategy_id)
    if strategy.status != StrategyStatus.RUNNING:
        current = strategy.status.value if hasattr(strategy.status, "value") else str(strategy.status)
        raise StrategyCannotStartError(
            "只有运行中的策略才能暂停", status_value=current
        )
    strategy.status = StrategyStatus.PAUSED
    await session.flush()
    # ★ manual_pause=True：只有玩家亲手按的暂停才去查「距上一次黑天鹅多少秒」
    #   （成就 #12 我早有预料）。离线自动暂停不走这里，也不该算预判。
    await notify_status_change(session, user, strategy, manual_pause=True)
    await session.commit()
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message="策略已暂停，不再消耗算力",
    )


@router.post("/{strategy_id}/resume", response_model=StrategyActionResponse, summary="恢复策略")
async def resume(
    strategy_id: int, session: DbSession, user: CurrentUser
) -> StrategyActionResponse:
    """从 paused / insufficient_funds 恢复到 running。

    ★ 与 start 用**同一个**校验函数（_assert_can_start）：
      两条路径各写一份判断，最容易出现“start 能过、resume 不能过”，
      而两个判断单独看都像是对的。
    """
    strategy = await _get_owned_strategy(session, user, strategy_id)
    meta = get_strategy_meta(strategy.strategy_code)
    cost = money(meta["cost_per_call"])
    pool = await get_pool_balance(session, strategy)
    _assert_can_start(strategy, pool, cost)

    strategy.status = StrategyStatus.RUNNING
    # ★ resume 也要重写 started_at：它是**新的一次连续运行**。
    #   若不清空/重写，昨晚跑了 20 小时、今天暂停 3 小时后恢复，
    #   now - started_at 会包含那段暂停时间（21+ 小时），成就会提前解锁。
    strategy.started_at = _now_utc()
    await session.flush()
    await notify_status_change(session, user, strategy)
    await session.commit()
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message="策略已恢复",
    )


@router.post("/{strategy_id}/stop", response_model=StrategyActionResponse, summary="停止策略")
async def stop(
    strategy_id: int, session: DbSession, user: CurrentUser
) -> StrategyActionResponse:
    """停止（终态）。

    更新日志

    :raises StrategyHasPositionError: 还有持仓

    ★ 为什么有持仓时不允许停止：
      停止是终态，之后 AI 不再跑，也没有任何后续动作会去平这笔仓。
      它既没有 AI 来平（已停止）、若玩家也不能平 —— 这笔仓会永久挂在账户里，
      保证金永远释放不出来。玩家会以为钱丢了，而且没有任何操作能救回来。
      ⇒ **2026-10-18 A302 起玩家可以强制平仓**（ForceClose 按钮），
         所以上面的死锁已经有了逃生口；但这条守卫仍然保留，
         理由是“停止”应该是干净的终态，而不是一个会留下孤儿仓的动作。
    """
    strategy = await _get_owned_strategy(session, user, strategy_id)
    if strategy.status not in (StrategyStatus.RUNNING, StrategyStatus.PAUSED,
                               StrategyStatus.INSUFFICIENT_FUNDS):
        current = strategy.status.value if hasattr(strategy.status, "value") else str(strategy.status)
        raise StrategyCannotStartError("当前状态无法停止", status_value=current)

    if await _has_position(session, strategy):
        raise StrategyHasPositionError(
            "策略还有未平的持仓。请先点「强制平仓」或等 AI 平仓后再停止"
        )

    strategy.status = StrategyStatus.STOPPED
    strategy.position_snapshot = None
    await session.flush()
    await notify_status_change(session, user, strategy)
    await session.commit()
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message="策略已停止（终态，如需再做请新建策略）",
    )


# ===========================================================================
# 强制平仓（2026-10-18，A302）
# ===========================================================================
@router.post(
    "/{strategy_id}/force_close",
    response_model=StrategyActionResponse,
    summary="强制平仓（需二次密码）",
)
async def force_close(
    strategy_id: int,
    payload: StrategyPasswordRequest,
    session: DbSession,
    user: CurrentUser,
) -> StrategyActionResponse:
    """玩家强制平掉策略仓（推翻旧设定「策略仓不支持手动平仓」）。

    【为什么现在需要这个功能（A302）】
      旧设计的叙事是「AI 是玩家的代理，玩家不能插手它的仓」。听起来很酷，
      但实测下来的实际后果是：AI 一旦扛单，玩家**只能干看**：
        · 不能平仓（旧设定明确禁止）；
        · 不能退圈（stop 要求无仓）；
        · 不能出金（withdraw 要求无仓）。
      ⇒ 资金被永久锁在一笔玩家完全无法干预的仓里，只能等 AI 自己想通。
      三个动作全被同一个前置条件卡住，这不是“拟真”，是死锁。

    【语义：“打断”而不是“接管”】
      平仓只清**当前这一笔仓**，**不**改策略状态：
        · running → 仍 running，AI 下一轮看到没仓，会按新信号重新开仓；
        · paused / insufficient_funds → 仍是那个状态，玩家自己决定何时恢复。
      为什么不自动把状态改成 paused：玩家按“强制平仓”的意图是「这笔我不想要」，
      不一定想「停下 AI」。把两件事绑在一起，玩家会发现
      “我只是想平个仓，它怎么自己停了”，而且还得再点一次启动。

    【钱去哪了】
      走 `close_position(to_pool=True)`：保证金 + 盈亏 − 手续费 **退回策略池**，
      **不碰主账户**。这与 AI 自己平仓是同一条路径
      （所以“强平”与“AI 平仓”的账完全一致，不会出现两套口径）。

    :raises StrategyHasPositionError: 没有持仓时返回 400（而不是静默成功）
    """
    strategy = await _get_owned_strategy(session, user, strategy_id)
    _verify_password(user, payload.password, action="strategy_force_close")

    # ★ 取该策略下**未平**的持仓（真源是 positions 表，不是 position_snapshot）。
    #   快照是冗余字段（见 model 注释），若用它开仓判定，一旦快照漏同步
    #   就会出现“快照说有仓、实际没有”而平一个不存在的仓。
    all_positions = await fetch_open_positions_in_scope(
        session, user.id, None, strategy_id=strategy.id
    )
    positions = open_only(all_positions)
    if not positions:
        # ★ 为什么报错而不是返回“平了 0 笔”的成功：
        #   前端按钮只在有仓时显示，走到这里说明状态已经变了
        #   （比如 AI 刚好在同一秒自己平了）。返回 400 能让前端提示“当前没有持仓”，
        #   比一个“成功平仓 0 笔”更不容易让人误以为自己的操作生效了。
        raise StrategyHasPositionError("当前没有可平仓的策略仓")

    closed: List[Dict[str, Any]] = []
    total_pnl = Decimal("0")
    total_fee = Decimal("0")

    for position in positions:
        # ★ 逐笔平仓，而不是只平第一笔：
        #   当前阶段策略只开单品种单仓，但同一策略理论上可能有历史遗留的多笔。
        #   只平一笔会留下“平了一半”的状态，而玩家以为全平了。
        result = await close_position(
            session,
            user,
            position,
            # quantity 不传 = 全平（不做部分平仓：这个按钮的语义就是“清干净”）
            reason=SettlementReason.MANUAL,
            strategy_id=strategy.id,
            # ★★ 钱回策略池 —— 与 AI 自己的平仓走同一条路径（见 docstring）
            to_pool=True,
        )
        total_pnl += money(result.pnl)
        total_fee += money(result.fee)
        # ★★ 必须自己累加 cumulative_pnl —— `close_position(to_pool=True)` **只把钱
        #   退回池子，不动 cumulative_pnl**（真实现在 strategy_runner 的 _do_sell 里）。
        #   漏掉这一步的后果**不是报错，而是账单恒等式静默破裂**：
        #       池子 += pnl − fee + 保证金
        #       占用 −= 保证金
        #       但 cumulative_pnl 不动 → “累计交易盈亏”永远停在旧值，
        #       而面板上「入金 − 消耗 + 盈亏 − 占用」就会与池子对不上。
        #   口径与 runner 完全一致（只减**平仓费**，开仓费在开仓那一刻已减过）。
        strategy.cumulative_pnl = money(strategy.cumulative_pnl + result.pnl - result.fee)
        closed.append(
            {
                "symbol": result.symbol,
                "side": result.side,
                "quantity": str(result.quantity),
                "pnl": str(money(result.pnl)),
                "fee": str(money(result.fee)),
            }
        )

    # ★★ 用数据库结果**重算**快照，而不是手工置 None：
    #   `close_position` 不会动 strategy.position_snapshot（它不知道这个冗余字段），
    #   而快照错了的后果是 AI “以为自己还有仓” → 永远不再开仓（静默不动）。
    #   重算走的是同一份真源（positions 表），所以哪怕上面循环只平了一部分，
    #   快照也是对的。
    sync_position_snapshot(session, strategy, all_positions)

    # 写一条策略日志：让玩家（与下一个人排查时）在“AI 分析日志”里看到
    # 这次平仓是**人**做的，而不是 AI 自己做的。
    # ★ 用 log_event（strategy_runner 的单一日志写入点），不要在这里另写一份
    #   StrategyLog(...) —— 两份写入路径必然漂移（S8）。
    log_event(
        session,
        strategy.id,
        StrategyLogKind.SYSTEM,
        "玩家强制平仓"
        + (f"（{len(closed)} 笔，合计盈亏 {money(total_pnl)}，手续费 {money(total_fee)}）"
           if len(closed) > 1 else f"（盈亏 {money(total_pnl)}）"),
        {
            "trigger": "force_close",
            "closed": closed,
            "total_pnl": str(money(total_pnl)),
            "total_fee": str(money(total_fee)),
        },
    )

    await session.flush()

    # ★ 成就判定（与 AI 自己平仓走同一个挂点，因此 #1/#2/#3 不会因“人平的”漏判）。
    #   必须在 cumulative_pnl 已更新之后调（上面刚改完）。
    await notify_close(session, user, strategy)
    await notify_status_change(session, user, strategy)

    await session.commit()

    logger.info(
        "用户 %s 强制平仓策略 %s：%s 笔，盈亏 %s", user.id, strategy.id, len(closed), total_pnl
    )
    return StrategyActionResponse(
        strategy=await _build_out(session, strategy),
        message=f"已强制平仓 {len(closed)} 笔，资金已退回策略池",
    )
