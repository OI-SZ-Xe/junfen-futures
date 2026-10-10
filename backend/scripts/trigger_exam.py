# 文件路径: backend/scripts/trigger_exam.py
# 用途: 手动触发一次考试事件（小测/月考/期末/适应性/黑天鹅），走**完整链路**：
#       生成事件 → 施加 Mode A 价格引擎 → 发布行情 → 生成新闻 → 落库 → WebSocket 广播。
#       用于联调 / 拍摄现场「让前端弹一次窗」。
#
# 用法（Railway Shell / 本地都可）
# ------------------------------------------------------------------
#   # 默认：期末（在当前进程内执行）
#   python -m scripts.trigger_exam
#
#   # 指定类型 / 科目 / 幅度
#   python -m scripts.trigger_exam --event adaptive
#   python -m scripts.trigger_exam --event final --symbols MAT,PHY
#   python -m scripts.trigger_exam --event black_swan --magnitude 0.05
#
#   # ★★ 推荐：打到「正在运行的服务」上（这样前端才会真的弹窗）
#   python -m scripts.trigger_exam --via-api
#   python -m scripts.trigger_exam --via-api --url https://xxx.up.railway.app --event final
#
#   # 只校验参数、打印将要做什么（不触发、不写库）
#   python -m scripts.trigger_exam --dry-run
#
#   # 机器可读（CI / 脚本消费）
#   python -m scripts.trigger_exam --via-api --json
#
# ★★★ 读这一段，否则你会以为脚本“坏了”（本轮最重要的一个事实）★★★
# ------------------------------------------------------------------
#   WS 连接注册表（app/ws/manager.py 的 `manager`）与 Mode A 价格引擎
#   **都是进程内存**。而在 Shell 里执行本脚本 = **新起一个进程**：
#
#     执行方式              落库   价格引擎          广播到浏览器
#     ─────────────────────────────────────────────────────────────
#     python -m ...（默认）   ✅     ❌ 只动本进程     ❌ 0 个连接
#     ... --via-api          ✅    ✅ 动服务进程     ✅ 真的推到浏览器
#     在服务进程内调用接口     ✅    ✅               ✅
#
#   → 所以：**拍摄 / 联调请用 `--via-api`**（它本质是打个 HTTP 请求给运行中的服务，
#     由服务进程调用 `event_task.trigger_event_now()`，见 `POST /api/admin/events/trigger`）。
#     默认的进程内模式仍然有用：它真的会写库（前端刷新后能在新闻里看到），
#     也能验证「引擎 + 新闻 + 落库」这三段逻辑是否正确。
#
#   为什么“落库”两种模式都有效：数据库是**共享**的（同一个 DATABASE_URL）；
#   而 WS 连接与价格引擎是**每进程一份**的内存。
#
# 为什么本脚本不重新实现一遍链路
# ------------------------------------------------------------------
#   全部复用 `app/tasks/event_task.py` 的 `trigger_event_now()` ——
#   它就是调度器（每分钟自动事件）走的那份实现。
#   这一点很关键：如果脚本自己写一套，就会出现
#   「自动事件会落库 + 广播，手动触发只发了条 WS」这种偏差，
#   而那正是这类“测试脚本”最常见的失效方式（屏幕上弹了，库里没记录）。
#
# 退出码
# ------------------------------------------------------------------
#   0 = 触发成功且校验通过；1 = 触发/校验失败；2 = 参数或用例环境配置错误

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# 让 `python scripts/trigger_exam.py`（而不仅是 `python -m scripts.trigger_exam`）也能跑。
#
# ★ 为什么要试**两个**候选目录：
#   1) 脚本所在目录的上一级 —— 正常安装位置（backend/scripts/trigger_exam.py）
#   2) **当前工作目录** —— 有人会把这个文件单独拷出来用
#      （例如从交付包里直接取 `trigger_exam.py`，然后 `cd backend && python ..\trigger_exam.py`）。
#      此时 parents[1] 指向的是拷贝所在的目录，里面并没有 app/ 包 ——
#      不补这一步会直接 ModuleNotFoundError，而错误信息完全指不出“跑错目录了”。
BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    try:
        has_app = (_candidate / "app").is_dir()
    except OSError:  # pragma: no cover - 极端路径权限问题
        has_app = False
    if has_app and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

# 提前给出可理解的提示（否则会是一个裸的 ModuleNotFoundError）。
# ★ 用 find_spec() **只探测可导入性**，不真的 import：
#   · 不能写 `import app.tasks.event_task` —— 名字未使用，pyflakes 会报 F401
#     （⚠️ pyflakes **不认 `# noqa`**，那是 flake8 的特性，写了也不生效）；
#   · 也不能 `from app.tasks.event_task import XXX` —— 与下面的正式 import
#     同名重定义，pyflakes 会报 F811。
from importlib.util import find_spec as _find_spec

for _mod in ("app", "app.tasks.event_task"):
    try:
        _find_spec(_mod)
    except ModuleNotFoundError:  # pragma: no cover - 只在跑错目录时触发
        print(
            "\n❌ 找不到 app 包（请在 backend/ 目录下执行，或用 `python -m scripts.trigger_exam`）\n"
            f"   当前工作目录：{Path.cwd()}\n"
            f"   脚本位置    ：{Path(__file__).resolve()}\n",
            file=sys.stderr,
        )
        raise SystemExit(2)

from app.core.config import get_settings  # noqa: E402
from app.services.engine import (  # noqa: E402
    EVENT_LABELS,
    EVENT_TYPES,
    SYMBOLS,
    get_all_symbols,
)
from app.tasks.event_task import (  # noqa: E402
    MAX_MANUAL_MAGNITUDE,
    ManualTrigger,
    trigger_event_now,
    verify_event_persisted,
)

# 事件影响品种的**规则**（用于 dry-run 里如实描述，而不是编一个具体数字）。
# 与 engine.events.event_symbol_count 一一对应；这里只用于**展示**，
# 真正的抽样仍由引擎完成（脚本不自己抽，避免与规则分叉）。
SYMBOL_COUNT_RULES: Dict[str, str] = {
    "quiz": "从候选池随机抽 1~2 个",
    "monthly": "从候选池随机抽 2~4 个",
    "final": "候选池**全部**",
    "adaptive": "候选池**全部**",
    "black_swan": "从候选池随机抽 1 个 ~ 全部",
}

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


# ===========================================================================
# 参数解析
# ===========================================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.trigger_exam",
        description="手动触发一次考试事件（走完整链路：引擎 + 新闻 + 落库 + WS 广播）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m scripts.trigger_exam                        # 期末（本进程）\n"
            "  python -m scripts.trigger_exam --event adaptive       # 适应性考试\n"
            "  python -m scripts.trigger_exam --event black_swan     # 黑天鹅\n"
            "  python -m scripts.trigger_exam --event final --symbols MAT,PHY\n"
            "  python -m scripts.trigger_exam --event final --magnitude 0.03\n"
            "  python -m scripts.trigger_exam --via-api              # ★ 推荐：真广播到浏览器\n"
            "  python -m scripts.trigger_exam --dry-run              # 只校验参数\n"
        ),
    )
    parser.add_argument(
        "--event",
        "-e",
        default="final",
        help=f"事件类型（默认 final=期末）。可选：{'、'.join(EVENT_TYPES)}",
    )
    parser.add_argument(
        "--symbols",
        "-s",
        default=None,
        help="候选科目（逗号分隔，如 MAT,PHY；不传=全部 11 个）。"
        "⚠️ 它只是候选池，最终影响几个按事件规则抽样",
    )
    parser.add_argument(
        "--magnitude",
        "-m",
        type=float,
        default=None,
        help="幅度（0.03 = 3%；不传=按概率分布随机）。⚠️ 符号会被忽略："
        "方向是每个品种独立随机取正负",
    )
    parser.add_argument(
        "--via-api",
        action="store_true",
        help="★ 通过 HTTP 打到**正在运行的服务**（这样广播才会真的到浏览器）",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="服务地址（--via-api 用）；默认取 TRIGGER_BASE_URL / RAILWAY_PUBLIC_DOMAIN / "
        "http://127.0.0.1:8000",
    )
    parser.add_argument(
        "--username",
        default=None,
        help="超级导演用户名（默认取 settings.SUPER_DIRECTOR_USERNAME）",
    )
    parser.add_argument(
        "--password",
        default=None,
        help="超级导演密码（默认取 settings.SUPER_DIRECTOR_PASSWORD，即 backend/.env）",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP 超时（秒），默认 30")
    parser.add_argument("--dry-run", action="store_true", help="只校验参数并打印计划，不触发")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告（便于脚本消费）")
    return parser


def parse_symbols(raw: Optional[str]) -> Optional[List[str]]:
    """把 `MAT,PHY` 解析成 `['MAT','PHY']`；空串/None → None（= 全部）。"""
    if raw is None:
        return None
    parts = [item.strip().upper() for item in raw.split(",") if item.strip()]
    return parts or None


def run_async(coro):
    """执行一个协程，**即使当前已经在一个事件循环里**。

    ★ 为什么不能直接 `asyncio.run()`：
      它在「已有运行中的事件循环」时会直接抛
      `RuntimeError: asyncio.run() cannot be called from a running event loop`。
      CLI 里通常没这个问题，但本脚本还会被**内嵌调用**
      （例如在异步测试/验证脚本里 import 后直接调 `main()`），
      那时就会碰到。这不是“测试才有的怪癖”——同一个坑也会出现在
      `python -c "import asyncio, ...; asyncio.run(...)"` 这类一行式里。
      做法：已有循环 → 在**另一个线程**里起一个新循环跑完再返回
      （不能在原循环里 run_until_complete —— 同样会被拒绝）。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # 常见路径：没有正在运行的循环
        return asyncio.run(coro)

    result: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - 原样回抛给调用线程
            result["error"] = exc

    thread = threading.Thread(target=_worker, name="trigger_exam-async")
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


# ===========================================================================
# 报告结构
# ===========================================================================
def build_report(
    *,
    mode: str,
    outcome: Dict[str, Any],
    persisted: Optional[Dict[str, Any]],
    broadcast: Optional[Dict[str, Any]],
    notes: Sequence[str],
) -> Dict[str, Any]:
    """把「一次触发」整理成统一结构的报告（两种模式共用，因此输出完全一致）。"""
    symbols: List[str] = list(outcome.get("symbols") or [])
    magnitude = float(outcome.get("magnitude") or 0.0)
    return {
        "mode": mode,
        "ok": bool(outcome.get("ok", True)),
        "event_type": outcome.get("event_type"),
        "label": outcome.get("label"),
        "symbols": symbols,
        "symbol_names": [SYMBOLS.get(code, {}).get("name", code) for code in symbols],
        "symbol_count": len(symbols),
        "magnitude": magnitude,
        "directions": outcome.get("directions") or {},
        "news": list(outcome.get("news") or []),
        "news_count": len(outcome.get("news") or []),
        "ts": outcome.get("ts"),
        "persisted": persisted,
        "broadcast": broadcast,
        "notes": list(notes),
    }


def render_text(report: Dict[str, Any]) -> str:
    """人类可读报告（Railway Shell 里直接看这一个就够）。"""
    line = "=" * 66
    out: List[str] = [line, "手动触发考试事件 · 报告", line]
    mode_text = (
        "via-api（★ 打到正在运行的服务，广播会真的到浏览器）"
        if report["mode"] == "api"
        else "in-process（本进程执行：会写库，但广播到不了浏览器）"
    )
    out.append(f"执行模式    : {mode_text}")
    out.append(f"事件类型    : {report['event_type']}（{report['label']}）")

    # ---- 受影响科目 ----
    out.append(f"受影响科目  : {report['symbol_count']} 个")
    if report["symbols"]:
        pairs: List[str] = []
        for code in report["symbols"]:
            direction = report["directions"].get(code)
            arrow = "↑" if direction and direction > 0 else ("↓" if direction and direction < 0 else "—")
            pairs.append(f"{code}({SYMBOLS.get(code, {}).get('name', code)}){arrow}")
        # 每行 4 个，避免窄屏 Shell 里折行成一团
        for index in range(0, len(pairs), 4):
            prefix = "                  " if index else "                  "
            out.append(prefix + " ".join(pairs[index : index + 4]))

    # ---- 幅度 ----
    out.append(
        f"事件幅度    : {report['magnitude'] * 100:.2f}%（方向逐品种随机，见上面的箭头）"
    )

    # ---- 新闻 ----
    out.append(f"新闻条数    : {report['news_count']}")
    for item in report["news"]:
        content = item.get("content") or ""
        source = item.get("source") or "-"
        kind = item.get("kind") or "-"
        symbol = item.get("symbol") or "-"
        out.append(f"              · [{symbol}/{kind}] {content}（来源：{source}）")

    # ---- 落库 ----
    persisted = report["persisted"]
    if persisted is None:
        out.append("落库结果    : —（未校验）")
    elif persisted.get("ok"):
        out.append(
            "落库结果    : ✅ 成功（channel_events "
            f"{persisted.get('channel_events')} 行 / news {persisted.get('news')} 行，已回读校验）"
        )
    else:
        out.append(
            "落库结果    : ❌ 失败 —— "
            f"channel_events {persisted.get('channel_events')} 行 / "
            f"news {persisted.get('news')} 行（期望 news {report['news_count']} 行）"
        )
        out.append(f"              原因：{persisted.get('reason')}")

    # ---- 广播 ----
    broadcast = report["broadcast"]
    if broadcast is None:
        out.append("广播结果    : —（未采集）")
    else:
        delivered = int(broadcast.get("event_delivered") or 0)
        before = int(broadcast.get("connections_before") or 0)
        icon = "✅" if delivered > 0 else "⚠️"
        out.append(
            f"广播结果    : {icon} event 已入队 {delivered} 个连接；"
            f"news 已入队 {int(broadcast.get('news_delivered') or 0)} 次"
        )
        out.append(
            f"              （触发前：连接 {before} 个，在线用户 "
            f"{int(broadcast.get('online_users') or 0)} 人）"
        )
        if delivered == 0:
            out.append(
                "              ⚠️ 0 个连接 = 前端什么都不会弹。"
                "若你在 Shell 里跑，请改用 `--via-api`"
            )

    # ---- 提醒 ----
    for note in report["notes"]:
        out.append(f"⚠️ 提醒     : {note}")

    out.append(line)
    return "\n".join(out)


# ===========================================================================
# 模式一：进程内执行
# ===========================================================================
async def run_in_process(manual: ManualTrigger) -> Tuple[Dict[str, Any], int]:
    """在当前进程里触发（会写共享库，但不影响运行中的服务进程）。

    :return: (报告, 退出码)
    """
    from app.core.database import session_scope
    from app.ws.manager import manager

    # ---- 广播前的连接快照（本进程的 manager；通常是 0）----
    stats_before = manager.stats()

    # ---- 触发（**复用**调度任务的那份实现）----
    try:
        outcome = await trigger_event_now(
            manual.event_type,
            symbols=manual.symbols,
            magnitude=manual.magnitude,
        )
    except ValueError as exc:
        print(f"\n❌ 事件参数非法：{exc}\n", file=sys.stderr)
        return {}, EXIT_USAGE

    # ---- 落库回读校验（不信「提交了」，只信「读到了」）----
    persisted: Dict[str, Any]
    try:
        async with session_scope() as session:
            persisted = await verify_event_persisted(session, outcome)
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时也要给出一份可读报告
        # ⚠️ 这里必须把「为什么读不到」说清楚：
        #   命令看起来是成功的（引擎与新闻都做了），但库里没有记录 ——
        #   若不解释，操作者会以为是脚本没写，实际是数据库连不上。
        #   同时给出**上一步发生了什么**：落库走的是 run_db_task（熔断保护），
        #   数据库不可用时它会在 2s 内静默返回 —— 日志里能看到那条“已暂停相关任务”。
        persisted = {
            "channel_events": 0,
            "news": 0,
            "ok": False,
            "reason": (
                f"回读校验无法执行（数据库不可达：{type(exc).__name__}: {exc}）—— "
                "落库走的是熔断保护路径（run_db_task），这种情况下它**会被静默跳过**，"
                "请查看日志里 label='event.persist' 的条目，并确认 DATABASE_URL 与数据库是否在线"
            ),
        }

    outcome_dict: Dict[str, Any] = {
        "ok": True,
        "event_type": outcome.event_type,
        "label": outcome.label,
        "symbols": list(outcome.symbols),
        "magnitude": float(outcome.magnitude),
        "directions": dict(outcome.directions),
        "news": [
            {
                "content": item.get("content"),
                "symbol": item.get("symbol"),
                "source": item.get("source"),
                "kind": item.get("kind"),
                "direction": item.get("direction"),
                "sentiment": item.get("sentiment"),
            }
            for item in outcome.news
        ],
        "ts": int(outcome.ts),
    }
    broadcast = {
        "connections_before": int(stats_before.get("connections", 0)),
        "online_users": int(stats_before.get("online_users", 0)),
        "event_delivered": int(outcome.delivered_events),
        "news_delivered": int(outcome.delivered_news),
    }

    notes: List[str] = []
    if int(stats_before.get("connections", 0)) == 0:
        notes.append(
            "本进程没有任何 WebSocket 连接，所以**前端不会弹窗** —— "
            "连接与价格引擎都在「正在运行的服务」进程里（内存），"
            "要真广播请用 `--via-api`"
        )
    if manual.magnitude is not None and manual.magnitude < 0:
        notes.append("传入的幅度是负数，但符号被忽略：方向由引擎逐品种随机决定（设计文档 7.3）")

    report = build_report(
        mode="in-process", outcome=outcome_dict, persisted=persisted, broadcast=broadcast, notes=notes
    )
    # 退出码：落库没通过也算失败（否则脚本会在“什么都没写进库”的情况下报成功）
    return report, (EXIT_OK if persisted.get("ok") else EXIT_FAILED)


# ===========================================================================
# 模式二：打到正在运行的服务（★ 推荐）
# ===========================================================================
def resolve_base_url(explicit: Optional[str]) -> Optional[str]:
    """确定服务地址：参数 > TRIGGER_BASE_URL > RAILWAY_PUBLIC_DOMAIN > localhost。"""
    if explicit:
        return explicit.rstrip("/")
    env_url = os.getenv("TRIGGER_BASE_URL")
    if env_url:
        return env_url.rstrip("/")
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    if domain:
        return domain if domain.startswith("http") else f"https://{domain}"
    return "http://127.0.0.1:8000"


def run_via_api(
    manual: ManualTrigger,
    *,
    base_url: str,
    username: str,
    password: str,
    timeout: float,
) -> Tuple[Dict[str, Any], int]:
    """通过 HTTP 调用 `POST /api/admin/events/trigger`（在服务进程内触发）。

    ★ 这就是「让前端真的弹窗」的唯一正确姿势：触发发生在**持有 WS 连接**的进程里。
    """
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx 是后端依赖，理论上必装
        print("\n❌ 缺少 httpx（后端依赖）：无法使用 --via-api\n", file=sys.stderr)
        return {}, EXIT_USAGE

    settings = get_settings()
    api_prefix = settings.API_PREFIX.rstrip("/")

    # ---- 1) 登录拿令牌 ----
    # 走真实登录接口，不直接读库：这样连“超管密码是否正确”一起验证了
    # （否则密码错了会在第 2 步报 401/403，多一轮猜测）
    try:
        with httpx.Client(base_url=base_url, timeout=timeout) as client:
            login = client.post(
                f"{api_prefix}/auth/login",
                json={"username": username, "password": password},
            )
            if login.status_code != 200:
                print(
                    f"\n❌ 超管登录失败：HTTP {login.status_code} —— {login.text[:300]}\n"
                    f"   地址：{base_url}{api_prefix}/auth/login\n"
                    "   请确认 SUPER_DIRECTOR_USERNAME / SUPER_DIRECTOR_PASSWORD，"
                    "以及该超管账号已用 `python -m scripts.seed_data` 创建\n",
                    file=sys.stderr,
                )
                return {}, EXIT_USAGE
            token = login.json().get("access_token")
            if not token:
                print("\n❌ 登录响应里没有 access_token\n", file=sys.stderr)
                return {}, EXIT_USAGE

            # ---- 2) 触发 ----
            payload: Dict[str, Any] = {"event_type": manual.event_type}
            if manual.symbols:
                payload["symbols"] = manual.symbols
            if manual.magnitude is not None:
                payload["magnitude"] = manual.magnitude

            resp = client.post(
                f"{api_prefix}/admin/events/trigger",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        print(
            f"\n❌ 连不上服务：{base_url}（{type(exc).__name__}: {exc}）\n"
            "   请检查 --url / TRIGGER_BASE_URL，或确认服务已启动\n",
            file=sys.stderr,
        )
        return {}, EXIT_USAGE

    if resp.status_code == 400:
        # 后端把“参数错在哪、可选什么”写在 message 里了 —— 原样透出，别吞
        detail = ""
        try:
            body = resp.json()
            detail = body.get("message") or body.get("detail") or ""
        except Exception:  # noqa: BLE001
            detail = resp.text[:300]
        print(f"\n❌ 事件参数非法：{detail}\n", file=sys.stderr)
        return {}, EXIT_USAGE
    if resp.status_code in (401, 403):
        print(
            f"\n❌ 权限不足：HTTP {resp.status_code} —— 该接口只给超级导演\n"
            f"   {resp.text[:300]}\n",
            file=sys.stderr,
        )
        return {}, EXIT_USAGE
    if resp.status_code != 200:
        print(
            f"\n❌ 触发失败：HTTP {resp.status_code} —— {resp.text[:500]}\n",
            file=sys.stderr,
        )
        return {}, EXIT_FAILED

    body = resp.json()
    outcome_dict = {
        "ok": bool(body.get("ok")),
        "event_type": body.get("event_type"),
        "label": body.get("label"),
        "symbols": list(body.get("symbols") or []),
        "magnitude": float(body.get("magnitude") or 0.0),
        "directions": body.get("directions") or {},
        "news": list(body.get("news") or []),
        "ts": body.get("ts"),
    }
    notes = [body["note"]] if body.get("note") else []
    report = build_report(
        mode="api",
        outcome=outcome_dict,
        persisted=body.get("persisted"),
        broadcast=body.get("broadcast"),
        notes=notes,
    )
    ok = bool(report["ok"]) and bool((report["persisted"] or {}).get("ok"))
    return report, (EXIT_OK if ok else EXIT_FAILED)


# ===========================================================================
# 主流程
# ===========================================================================
def print_plan(manual: ManualTrigger, mode: str, base_url: Optional[str]) -> None:
    """`--dry-run`：打印将要做什么（不触发任何东西）。"""
    symbols = manual.symbols
    pool = symbols if symbols else get_all_symbols()
    print("（dry-run）将要触发的事件：")
    print(f"  执行模式 : {mode}" + (f"（{base_url}）" if base_url else ""))
    print(f"  事件类型 : {manual.event_type}（{EVENT_LABELS.get(manual.event_type, '未知')}）")
    print(f"  候选池   : {len(pool)} 个 → {'、'.join(pool)}")
    print(f"  抽样规则 : {SYMBOL_COUNT_RULES.get(manual.event_type, '—')}")
    if manual.magnitude is None:
        print("  幅度     : 按概率分布随机（不指定）")
    else:
        print(
            f"  幅度     : {abs(float(manual.magnitude)) * 100:.2f}%"
            f"（⚠️ 符号被忽略，方向逐品种随机）"
        )
    print("  链路     : 引擎 → 发布行情 → 生成新闻 → 落库(channel_events+news) → WS 广播")
    print("✅ 参数校验通过（未触发）")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    manual = ManualTrigger(
        event_type=args.event.strip(),
        symbols=parse_symbols(args.symbols),
        magnitude=args.magnitude,
    )

    # ---- 参数校验：**复用生产同一份规则**（ManualTrigger.validate），不另写一套 ----
    try:
        manual.validate()
    except ValueError as exc:
        print(f"\n❌ 参数错误：{exc}\n", file=sys.stderr)
        # 事件类型不再重复列出（上面的 ValueError 里已经有了）；
        # 这里只补“同一类参数的可选值”，省得操作者去翻文档。
        print(
            f"   科目可选：{'、'.join(get_all_symbols())}\n"
            f"   幅度范围：(0, {MAX_MANUAL_MAGNITUDE}]（0.03 = 3%）\n",
            file=sys.stderr,
        )
        return EXIT_USAGE

    mode = "api" if args.via_api else "in-process"
    base_url = resolve_base_url(args.url) if args.via_api else None

    if args.dry_run:
        print_plan(manual, mode, base_url)
        return EXIT_OK

    # ---- 执行 ----
    if args.via_api:
        settings = get_settings()
        username = (args.username or settings.SUPER_DIRECTOR_USERNAME or "").strip()
        password = args.password or settings.SUPER_DIRECTOR_PASSWORD or ""
        if not username or not password:
            print(
                "\n❌ --via-api 需要超级导演账号：请设置 --username/--password，"
                "或在环境变量里配置 SUPER_DIRECTOR_USERNAME / SUPER_DIRECTOR_PASSWORD\n",
                file=sys.stderr,
            )
            return EXIT_USAGE
        assert base_url is not None
        report, code = run_via_api(
            manual,
            base_url=base_url,
            username=username,
            password=password,
            timeout=args.timeout,
        )
    else:
        report, code = run_async(run_in_process(manual))

    if not report:
        return code

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print()
        print(render_text(report))

    return code


if __name__ == "__main__":
    raise SystemExit(main())
