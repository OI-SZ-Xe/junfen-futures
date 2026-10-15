# 文件路径: backend/app/services/director_script.py
# 用途: **导演剧本库** —— 一键加载剧情（拍摄效率）。
#
# 背景
# ------------------------------------------------------------------
#   拍摄时需要反复复现同一段剧情（例如「朋友爆仓转学」）：
#   改价 → 触发事件 → 发新闻 → 强平某人。手工一步步点，每次重拍都要重来。
#   本模块把「一串导演动作 + 每步的等待时间」存成**具名剧本**，
#   之后一键运行即可复现。
#
# ★★ 分层（为什么动作不在本文件里实现）
# ------------------------------------------------------------------
#   本模块负责：**存储 + 校验 + 时序编排 + 进度/中止**。
#   具体的「动作怎么做」由调用方以 `handlers` 注入（见 `run_script`）。
#   理由：动作的实现就在 `api/director.py`（改价/事件/公告/强平都在那里，
#   带着审计、广播、成就等一整套编排）。若在这里再实现一遍，
#   就会出现「同一个动作两套实现」——`docs/09` S8 那类问题：
#   在 API 里改对了、脚本里没跟上（或者反过来），而且**两边都不报错**。
#   ⇒ 因此本文件**不 import api 层**，而是把 handler 表当参数传进来。
#
# ★ 存储位置：`channels.scripts`（JSONB）
#   结构固定，便于“只改一处口径”：
#     {"version": 1,
#      "items": [{"name": ..., "description": ..., "steps": [...],
#                 "created_at": <epoch_ms>, "updated_at": <epoch_ms>}, ...]}
#   ⚠️ JSONB 不追踪原地修改 —— 必须**整体重新赋值** `channel.scripts = {...}`。
#   ⚠️ 与同名相近的 `channels.script`（设计文档 12.6 的单条时间轴占位列，
#      全仓无读写方）**不是一回事**，详见 models/channel.py 的注释。
#
# ★ 为什么用 asyncio 后台任务而不是同步执行
#   一个剧本可能包含几十秒的等待（delay_s）。同步执行会：
#     · 把 HTTP 请求挂住几十秒（大概率触发网关超时，且导演界面卡住）；
#     · 无法中止。
#   因此 `run` 接口只负责**启动**，进度与中止走状态接口。

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, ErrorCode
from app.models.channel import Channel
from app.services.engine import EVENT_TYPES
from app.services.engine.symbols import SYMBOLS

logger = logging.getLogger(__name__)

__all__ = [
    "SCRIPTS_VERSION",
    "MAX_SCRIPT_STEPS",
    "MAX_STEP_DELAY_S",
    "MAX_SCRIPT_DURATION_S",
    "MAX_SCRIPT_NAME_LEN",
    "SCRIPT_ACTIONS",
    "ScriptValidationError",
    "normalize_steps",
    "read_library",
    "list_scripts",
    "get_script",
    "save_script",
    "delete_script",
    "ScriptRunState",
    "get_run_state",
    "reset_run_states",
    "run_script",
    "start_script_run",
]


# ===========================================================================
# 常量与限制
# ===========================================================================
#: 剧本库的存储版本。将来若改结构（例如加字段），靠它做兼容判断。
SCRIPTS_VERSION: int = 1

#: 单个剧本最多多少步。防“粘贴了一个巨大的 JSON”把后台任务占满。
MAX_SCRIPT_STEPS: int = 50

#: 单步最长等待（秒）。剧本是给拍摄用的，不是延时炸弹。
MAX_STEP_DELAY_S: float = 600.0

#: 一个剧本的总时长上限（秒）= 所有 delay 之和。超过说明剧本设计有问题。
MAX_SCRIPT_DURATION_S: float = 900.0

#: 剧本名最大长度
MAX_SCRIPT_NAME_LEN: int = 40

#: 新闻内容最大长度（与其它新闻写入路径保持一致的量级）
MAX_NEWS_CONTENT_LEN: int = 500

#: 支持的 4 种动作（**白名单**：不在表里的动作一律拒绝）。
#:
#: ★ 为什么必须白名单而不是“默认透传给 handler”：
#:   剧本是**存库、可被再次执行**的东西。开放的动作集合意味着
#:   将来某个 handler 加进注册表后，历史剧本里的同名步骤会自动变得可执行 ——
#:   那是“沉默地扩大了权限”。固定白名单让「剧本能做哪些事」是常量。
SCRIPT_ACTIONS: tuple[str, ...] = (
    "set_price",
    "trigger_event",
    "broadcast_news",
    "force_liquidate",
)

#: 剧本名允许的字符：中英文、数字、空格、下划线、连字符。
#: ⚠️ 不允许 `/` 与 `..` —— 名字会进 URL 路径（DELETE /script/{name}）。
_SCRIPT_NAME_RE = re.compile(r"^[\w\u4e00-\u9fff\- ]+$", re.UNICODE)


class ScriptValidationError(AppException):
    """剧本内容非法（结构/动作/参数）。

    ★ 用 400 而不是 500：这是**用户输入**问题，前端应把消息直接显示给导演，
      而不是当成“服务器出错，请稍后重试”。
    """

    code: str = ErrorCode.VALIDATION_ERROR
    message: str = "剧本格式不正确"


# ===========================================================================
# 校验（把「能执行的动作」收敛成一份明确的结构）
# ===========================================================================
def _fail(message: str) -> "ScriptValidationError":
    return ScriptValidationError(message)


def _as_decimal(value: Any, *, field_name: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise _fail(f"{field_name} 必须是数字，收到 {value!r}") from exc


def normalize_steps(steps: Any) -> List[Dict[str, Any]]:
    """校验并规范化剧本步骤。**这是唯一的入口**（保存与执行都走它）。

    :param steps: 原始列表（来自请求体或数据库）
    :return: 规范化后的步骤列表（字段齐全、类型正确）
    :raises ScriptValidationError: 任何结构/动作/参数问题

    ★ 为什么要“校验后再归一化”而不是直接用请求体：
      剧本会**存库并在以后被执行**。若保存时不校验，
      一个手写的脏剧本会在**运行时**才炸 —— 而且是在拍摄现场。
      因此在入口处就把结构固定下来（存库的就是规范化后的形式）。
    """
    if not isinstance(steps, list) or not steps:
        raise _fail("steps 必须是非空数组")
    if len(steps) > MAX_SCRIPT_STEPS:
        raise _fail(f"一个剧本最多 {MAX_SCRIPT_STEPS} 步，收到 {len(steps)}")

    normalized: List[Dict[str, Any]] = []
    total_delay = 0.0

    for index, raw in enumerate(steps):
        pos = f"第 {index + 1} 步"
        if not isinstance(raw, dict):
            raise _fail(f"{pos} 必须是对象")

        action = str(raw.get("action") or "").strip()
        if action not in SCRIPT_ACTIONS:
            raise _fail(
                f"{pos} 的动作 {action!r} 不受支持（可选：{'/'.join(SCRIPT_ACTIONS)}）"
            )

        # ---- 等待时间（在**前一步结束后**等这么久再执行本步）----
        delay_raw = raw.get("delay_s", 0)
        try:
            delay = float(delay_raw)
        except (TypeError, ValueError) as exc:
            raise _fail(f"{pos} 的 delay_s 必须是数字，收到 {delay_raw!r}") from exc
        if delay < 0:
            raise _fail(f"{pos} 的 delay_s 不能为负（{delay}）")
        if delay > MAX_STEP_DELAY_S:
            raise _fail(f"{pos} 的 delay_s 不能超过 {MAX_STEP_DELAY_S} 秒（{delay}）")
        total_delay += delay

        step: Dict[str, Any] = {"delay_s": delay, "action": action}

        if action == "set_price":
            symbol = str(raw.get("symbol") or "").strip().upper()
            if symbol not in SYMBOLS:
                raise _fail(f"{pos} 的品种 {raw.get('symbol')!r} 不存在")
            value = _as_decimal(raw.get("value"), field_name=f"{pos} 的 value")
            if value <= 0:
                raise _fail(f"{pos} 的价格必须为正（{value}）")
            step["symbol"] = symbol
            step["value"] = str(value)

        elif action == "trigger_event":
            event_type = str(raw.get("event_type") or "").strip()
            if event_type not in EVENT_TYPES:
                raise _fail(
                    f"{pos} 的事件类型 {event_type!r} 不存在"
                    f"（可选：{'/'.join(sorted(EVENT_TYPES))}）"
                )
            step["event_type"] = event_type

            symbols_raw = raw.get("symbols")
            if symbols_raw in (None, [], "*"):
                step["symbols"] = None  # None = 全部品种（与导演接口同一约定）
            else:
                if not isinstance(symbols_raw, (list, tuple)):
                    raise _fail(f"{pos} 的 symbols 必须是数组（或用 null 表示全部）")
                cleaned = [str(item).strip().upper() for item in symbols_raw if str(item).strip()]
                unknown = [code for code in cleaned if code not in SYMBOLS]
                if unknown:
                    raise _fail(f"{pos} 的品种不存在：{', '.join(unknown)}")
                if not cleaned:
                    raise _fail(f"{pos} 的 symbols 不能是空数组（不指定请传 null）")
                step["symbols"] = cleaned

            if "magnitude" in raw and raw.get("magnitude") is not None:
                magnitude = _as_decimal(raw.get("magnitude"), field_name=f"{pos} 的 magnitude")
                # 与导演接口同一上限：±100%（否则乘数为负，价格会变负）
                if abs(magnitude) > 1:
                    raise _fail(f"{pos} 的 magnitude 超出范围（±1，即 ±100%）")
                step["magnitude"] = float(magnitude)
            else:
                step["magnitude"] = None  # None = 按事件类型随机抽样

        elif action == "broadcast_news":
            content = str(raw.get("content") or "").strip()
            if not content:
                raise _fail(f"{pos} 的 content 不能为空")
            if len(content) > MAX_NEWS_CONTENT_LEN:
                raise _fail(f"{pos} 的 content 过长（上限 {MAX_NEWS_CONTENT_LEN} 字）")
            step["content"] = content
            step["source"] = (str(raw.get("source")).strip() if raw.get("source") else None)
            step["kind"] = (str(raw.get("kind")).strip() if raw.get("kind") else None)

        elif action == "force_liquidate":
            # username："auto" = 自动选亏损最大的玩家；其余按用户名精确匹配
            username = raw.get("username")
            if username is None:
                username = "auto"
            username = str(username).strip()
            if not username:
                raise _fail(f"{pos} 的 username 不能为空（自动选人请写 auto）")
            step["username"] = username
            # 可选：强平后是否广播（默认 True，与导演接口一致）
            step["broadcast"] = bool(raw.get("broadcast", True))

        normalized.append(step)

    if total_delay > MAX_SCRIPT_DURATION_S:
        raise _fail(
            f"剧本总时长 {total_delay:.0f} 秒超过上限 {MAX_SCRIPT_DURATION_S:.0f} 秒"
            "（请减少 delay_s 或拆成多个剧本）"
        )
    return normalized


def _validate_name(name: Any) -> str:
    value = str(name or "").strip()
    if not value:
        raise _fail("剧本名不能为空")
    if len(value) > MAX_SCRIPT_NAME_LEN:
        raise _fail(f"剧本名过长（上限 {MAX_SCRIPT_NAME_LEN} 字）")
    if not _SCRIPT_NAME_RE.match(value):
        raise _fail("剧本名只能用中文、字母、数字、空格、下划线、连字符")
    return value


# ===========================================================================
# 存储（读写 `channels.scripts`）
# ===========================================================================
def read_library(channel: Channel) -> Dict[str, Any]:
    """读出剧本库（容错：字段缺失/类型不对时返回空库，而不是抛异常）。

    ★ 为什么不抛异常：库里的 JSON 可能是**手改过的**或旧版本写下的。
      读的时候直接炸会让整个导演控制台打不开（一个坏剧本拖垮一整页），
      而正确反应是“忽略坏的部分、能显示多少显示多少”。
    """
    raw = channel.scripts
    if not isinstance(raw, dict):
        return {"version": SCRIPTS_VERSION, "items": []}
    items = raw.get("items")
    if not isinstance(items, list):
        items = []
    # 过滤掉结构不对的条目（同样是为了不让一条坏数据拖垮整页）
    clean: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and item.get("name"):
            clean.append(item)
    version = raw.get("version")
    return {"version": int(version) if isinstance(version, int) else SCRIPTS_VERSION, "items": clean}


def list_scripts(channel: Channel) -> List[Dict[str, Any]]:
    """列出该频道的全部剧本（按名字升序，保证顺序稳定）。"""
    items = read_library(channel)["items"]
    return sorted(items, key=lambda item: str(item.get("name", "")))


def get_script(channel: Channel, name: str) -> Optional[Dict[str, Any]]:
    """按名字取一个剧本（不存在返回 None）。"""
    for item in list_scripts(channel):
        if item.get("name") == name:
            return item
    return None


def save_script(
    channel: Channel,
    *,
    name: str,
    description: Optional[str],
    steps: Any,
    now_ms_value: Optional[int] = None,
) -> Dict[str, Any]:
    """新增或**覆盖**同名剧本（upsert），返回保存后的剧本。

    ★ 为什么同名覆盖而不是报错：
      拍摄中反复微调同一个剧本是常态（“把 -15% 改成 -20%”）。
      要求先删再存只会让导演多点两次，而且删掉的一瞬间剧本就没了 ——
      更糟的是如果保存失败，剧本**永久丢失**。
      覆盖则始终有一份可用版本。

    ★ 为什么用「整体重新赋值」而不是原地修改：
      JSONB 列不追踪原地修改（SQLAlchemy 不会把 `dict["k"]=v` 标为脏）。
      原地改的结果是“接口返回 200、库里没变”—— 最典型的一类静默失效。
    """
    now = int(now_ms_value if now_ms_value is not None else time.time() * 1000)
    clean_name = _validate_name(name)
    normalized_steps = normalize_steps(steps)
    clean_desc = str(description or "").strip()[:200]

    library = read_library(channel)
    items = list(library["items"])
    existing_index = next(
        (i for i, item in enumerate(items) if item.get("name") == clean_name), None
    )

    entry: Dict[str, Any] = {
        "name": clean_name,
        "description": clean_desc,
        "steps": normalized_steps,
        "updated_at": now,
        # 首次创建时记 created_at；覆盖时保留原值（便于分辨“哪些是老剧本”）
        "created_at": (
            items[existing_index].get("created_at", now)
            if existing_index is not None
            else now
        ),
    }

    if existing_index is None:
        items.append(entry)
    else:
        items[existing_index] = entry

    # ★ 整体重新赋值（见上方说明）
    channel.scripts = {"version": SCRIPTS_VERSION, "items": items}
    return entry


def delete_script(channel: Channel, name: str) -> bool:
    """删除剧本。返回是否真的删掉了（不存在返回 False）。

    ★ 返回 bool 而不是抛“不存在”：前端在列表里点删除，
      另一个标签页刚好也删了 —— 这时报错只会让人困惑。
      删除是幂等的，第二次删同一个名字“没删到东西”是正常结果。
    """
    library = read_library(channel)
    items = [item for item in library["items"] if item.get("name") != name]
    if len(items) == len(library["items"]):
        return False
    channel.scripts = {"version": SCRIPTS_VERSION, "items": items}
    return True


# ===========================================================================
# 运行状态（进度 / 中止）
# ===========================================================================
@dataclass
class ScriptRunState:
    """一个频道的剧本运行状态（内存，不落库）。

    ★ 为什么不落库：它是**瞬时进度**（“现在跑到第 3 步”），
      进程重启后那次运行本来就已经中断了，落库只会留下永远不更新的僵尸状态。
      （这也是 A251 熔断锁用 Redis、而这里用内存的同一取舍逻辑：
        要跨重启的东西才持久化。）
    """

    channel_id: int
    script_name: str
    total_steps: int
    #: 已完成（含失败）的步数
    done_steps: int = 0
    #: 正在执行/刚结束的那一步（1 起）
    current_step: int = 0
    #: 当前动作名（给界面显示“正在：触发事件”）
    current_action: Optional[str] = None
    #: running / finished / aborted / failed
    status: str = "running"
    #: 每步的执行结果（成功/失败 + 摘要），供界面展示
    results: List[Dict[str, Any]] = field(default_factory=list)
    started_at: int = 0
    finished_at: int = 0
    error: Optional[str] = None
    #: 中止请求标记（run_script 在每步之间检查）
    abort_requested: bool = False

    @property
    def is_running(self) -> bool:
        return self.status == "running"

    def as_payload(self) -> Dict[str, Any]:
        for_payload = {
            "channel_id": self.channel_id,
            "script_name": self.script_name,
            "status": self.status,
            "total_steps": self.total_steps,
            "done_steps": self.done_steps,
            "current_step": self.current_step,
            "current_action": self.current_action,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "results": list(self.results),
        }
        return for_payload


#: 按频道记录运行状态（同一时刻一个频道只允许一个剧本在跑）
_RUNS: Dict[int, ScriptRunState] = {}


def get_run_state(channel_id: int) -> Optional[ScriptRunState]:
    return _RUNS.get(int(channel_id))


def reset_run_states() -> None:
    """清空运行状态（测试用 / 频道结束后清理）。"""
    _RUNS.clear()


# ===========================================================================
# 执行器
# ===========================================================================
#: handler 的签名：(session, channel, step) -> 结果摘要（dict）
ActionHandler = Callable[[AsyncSession, Channel, Dict[str, Any]], Awaitable[Dict[str, Any]]]


async def run_script(
    channel_id: int,
    script: Dict[str, Any],
    *,
    handlers: Dict[str, ActionHandler],
    session_factory: Callable[[], Any],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    state: Optional[ScriptRunState] = None,
) -> ScriptRunState:
    """按顺序执行剧本的每一步（**每步一个独立事务**）。

    :param handlers: 动作 → 实现。缺失的动作会被记为失败（不抛异常）。
    :param session_factory: 零参可调用，返回一个异步上下文管理器（如 `session_scope`）。
        每步开一个新会话/事务 —— 一步失败不会把整段回滚掉
        （剧本的语义是“逐步施加”，不是“要么全做要么全不做”）。
    :param sleep: 注入的等待函数（测试用：可以立刻返回，让剧本瞬间跑完）。
    :return: 最终的运行状态

    ★★ 容错策略（每一层都是刻意的）
      · **单步失败不中断**：继续跑后面的步骤，失败记进 `results`。
        理由：剧本是“剧情的近似复述”，某一步失败（例如目标玩家不在线）
        不该让整段剧情停住；导演需要的是“跑完 + 知道哪步没生效”。
      · **永不抛异常**：本函数由后台任务调用，抛异常只会留下一个没有结尾的状态。
      · **可中止**：每步开始前检查 `abort_requested`，中止后 status=aborted。
      · **状态先记再执行**：`current_step` 在任何 await 之前更新，
        否则界面会看到“卡在 0/N”而不知道在等什么。

    ⚠️ `delay_s` 的语义：**本步执行前的等待**（第一步通常 0）。
    """
    state = state or ScriptRunState(
        channel_id=int(channel_id),
        script_name=str(script.get("name") or ""),
        total_steps=len(script.get("steps") or []),
        started_at=int(time.time() * 1000),
    )
    _RUNS[int(channel_id)] = state
    steps: Sequence[Dict[str, Any]] = script.get("steps") or []

    for index, step in enumerate(steps, start=1):
        action = str(step.get("action") or "")
        delay = float(step.get("delay_s") or 0)

        # ---- 等待（可被中止打断）----
        if delay > 0:
            # 分段等待：这样“中止”最多等 0.5 秒就生效，而不是等完整段
            waited = 0.0
            while waited < delay:
                if state.abort_requested:
                    break
                chunk = min(0.5, delay - waited)
                await sleep(chunk)
                waited += chunk
        if state.abort_requested:
            state.status = "aborted"
            state.finished_at = int(time.time() * 1000)
            logger.info(
                "剧本已中止 channel=%s script=%s（完成 %s/%s 步）",
                channel_id,
                state.script_name,
                state.done_steps,
                state.total_steps,
            )
            return state

        # ---- 先记状态，再执行（界面才不会显示“卡在 0/N”）----
        state.current_step = index
        state.current_action = action

        handler = handlers.get(action)
        if handler is None:
            # handler 缺失 = 接线问题（不是剧本内容问题）。记失败并继续。
            state.results.append(
                {"step": index, "action": action, "ok": False, "detail": "该动作未接线（后端未注册）"}
            )
            state.done_steps = index
            logger.error("剧本步骤未接线：action=%s（channel=%s）", action, channel_id)
            continue

        try:
            async with session_factory() as session:
                summary = await handler(session, index, step)
            state.results.append({"step": index, "action": action, "ok": True, "detail": summary})
        except Exception as exc:  # noqa: BLE001 - 单步失败不该中断整段剧情
            state.results.append(
                {
                    "step": index,
                    "action": action,
                    "ok": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
            logger.warning(
                "剧本步骤失败 channel=%s script=%s step=%s action=%s: %s",
                channel_id,
                state.script_name,
                index,
                action,
                exc,
            )
        finally:
            state.done_steps = index

    state.status = "finished"
    state.current_action = None
    state.finished_at = int(time.time() * 1000)
    failed = [r for r in state.results if not r.get("ok")]
    logger.info(
        "剧本执行完成 channel=%s script=%s 共 %s 步，失败 %s 步",
        channel_id,
        state.script_name,
        state.total_steps,
        len(failed),
    )
    return state


def start_script_run(
    channel_id: int,
    script: Dict[str, Any],
    *,
    handlers: Dict[str, ActionHandler],
    session_factory: Callable[[], Any],
) -> ScriptRunState:
    """**启动**一次剧本运行（后台任务），立即返回状态对象。

    :raises ScriptValidationError: 该频道已有一个剧本在跑

    ★ 为什么不允许并发跑两个：剧本之间会**互相干扰**
      （A 剧本刚要插针，B 剧本把价格设回原值；A 要强平，B 刚给人加了钱）。
      这种交织出来的结果无法解释，拍摄时也复现不出来。
      因此一个频道同时只允许一个剧本在跑（要换就先中止）。
    """
    existing = _RUNS.get(int(channel_id))
    if existing is not None and existing.is_running:
        raise ScriptValidationError(
            f"该频道正在运行剧本「{existing.script_name}」，请先中止或等它跑完"
        )

    state = ScriptRunState(
        channel_id=int(channel_id),
        script_name=str(script.get("name") or ""),
        total_steps=len(script.get("steps") or []),
        started_at=int(time.time() * 1000),
    )
    _RUNS[int(channel_id)] = state

    async def _job() -> None:
        try:
            await run_script(
                channel_id,
                script,
                handlers=handlers,
                session_factory=session_factory,
                state=state,
            )
        except Exception as exc:  # noqa: BLE001 - 后台任务绝不能把异常抛到事件循环外
            state.status = "failed"
            state.error = f"{type(exc).__name__}: {exc}"
            state.finished_at = int(time.time() * 1000)
            logger.exception("剧本执行异常 channel=%s script=%s", channel_id, state.script_name)

    asyncio.create_task(_job())  # noqa: RUF006 - 任务生命周期由 state 记录，见上
    return state
