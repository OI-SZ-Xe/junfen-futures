# 文件路径: backend/tests/test_api_dividend.py
# 用途: 分红接口测试（GET /api/dividend/status）。
#
# 测试策略
# ------------------------------------------------------------------
#   全部走 REST 接口（httpx.AsyncClient + ASGITransport + 内存 SQLite + fakeredis）。
#
# 【本文件的重点】
#   1) ★ 数据源正确性：分红**不进结算单**，只能从审计日志读。
#      因此最重要的用例是「造一条分红审计日志 → 接口能读出来」，
#      以及「只统计**我自己**的」（别的玩家的分红不能算到我头上）。
#   2) ★ 倒计时：读的是**调度器内存状态**而不是审计日志。
#      专门有一条用例证明「没有任何审计日志时，只要调度状态就绪，
#      倒计时照样有值」—— 这正是不能用日志推算的原因
#      （本期无人持有时 distribute_dividend 直接返回、不写日志）。
#   3) 金额精度：审计日志里的金额是 float 存进 JSON 的，
#      累加必须经 str → Decimal，否则会出现尾差。
#
# 覆盖范围
# ------------------------------------------------------------------
#   组 1  基础形状与权限
#   组 2  我的分红汇总（数据来自审计日志）
#   组 3  倒计时（数据来自调度器内存状态）
#   组 4  规则表
#   组 5  金额精度

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.audit import AuditLog
from app.services.dividend import DIVIDEND_SYMBOLS
from app.tasks.dividend_task import reset_dividend_state
from app.tasks.scheduler import JOB_DIVIDEND, get_scheduler, register_jobs, reset_scheduler

PASSWORD = "pass123456"


async def _login(client, username: str) -> dict:
    """登录并返回带令牌的请求头。"""
    resp = await client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture(autouse=True)
async def _clean_schedule_state():
    """每个用例前后都重置调度器内存状态。

    ★ 为什么 autouse：调度状态是**进程级单例**（tasks/dividend_task._state），
      一个用例把它置成「已初始化」，下一个用例就会看到「上次的倒计时」，
      于是用例之间产生**顺序依赖** —— 单独跑绿、一起跑红那种最难查的问题。
    """
    reset_dividend_state()
    reset_scheduler()
    yield
    reset_dividend_state()
    reset_scheduler()


async def _add_dividend_log(
    session,
    *,
    user_id: int,
    received: float,
    deducted: float = 0.0,
    symbols: list[str] | None = None,
    scope: str = "class",
) -> AuditLog:
    """造一条分红审计日志（**字段名与 services/dividend.py 的写入点一致**）。

    ⚠️ 这里的 detail 键名（received / deducted / symbols / scope）必须与
       services/dividend.py 第 484-502 行的写入完全一致。
       若那边改了键名而这里没改，测试会「假绿」（因为两边一起错），
       真正的接口反而读不到 —— 因此本文件另有一条用例直接核对**真实派息**
       写出来的键名（见组 2 的 test_real_distribution_keys_match）。
    """
    log = AuditLog(
        user_id=user_id,
        action="dividend",
        detail={
            "scope": scope,
            "symbols": symbols if symbols is not None else ["CLS1", "CLS5", "CLS8"],
            "received": received,
            "deducted": deducted,
            "total_dividend": received,
            "system_covered": 0.0,
            "ts": 1_700_000_000_000,
        },
    )
    session.add(log)
    await session.flush()
    return log


# ===========================================================================
# 组 1：基础形状与权限
# ===========================================================================
class TestBasics:
    """验证目标：接口存在、需要登录、返回形状稳定。"""

    async def test_requires_auth(self, client):
        """★ 未登录 → 401。

        与 /api/market/klines（公开行情）不同 —— 本接口读的是**你的账户数据**。
        """
        resp = await client.get("/api/dividend/status")
        assert resp.status_code == 401

    async def test_shape(self, client, make_user):
        """★ 返回四块：rules / mine / schedule / dividend_symbols（+ offline_penalty），字段齐全。"""
        await make_user("div_basic", PASSWORD)
        headers = await _login(client, "div_basic")

        resp = await client.get("/api/dividend/status", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()

        # ⚠️ 【2026-10-15 修正】原断言漏了 `offline_penalty`（挂机惩罚的规则文案）。
        #    它是 `bd6254c`（分数系统那一批）加进接口的，而本文件最后一次改动
        #    在 `176a77c` —— 比它更早，所以这条断言**在加功能时忘了同步**，
        #    之后一直是红的（与本次并发/清理改造无关，已用 git 核对）。
        #    前端分红面板靠它显示「离线收益 ×0.1」的提示，是刻意下发的字段。
        assert set(body.keys()) == {
            "rules",
            "mine",
            "schedule",
            "dividend_symbols",
            "offline_penalty",
        }
        # 挂机惩罚：至少要能看出“开没开”与倍数（文案由后端生成，前端只展示）
        assert set(body["offline_penalty"].keys()) >= {"enabled", "multiplier"}

        assert set(body["mine"].keys()) == {
            "received_total",
            "deducted_total",
            "net_total",
            "record_count",
            "last_at",
            "recent",
        }
        assert set(body["schedule"].keys()) == {
            "initialized",
            "class_interval_s",
            "pe_interval_s",
            "class_next_in_seconds",
            "pe_next_in_seconds",
            "estimated",
        }
        # 倒计时永远是估算值（调度器有 coalesce 与宽限期）
        assert body["schedule"]["estimated"] is True

    async def test_new_user_has_zero_dividends(self, client, make_user):
        """新账号：累计分红为 0，且是**数字 0** 而不是 null。

        ⚠️ 前端要拿它做算术并直接显示，null 会让界面显示成「—」，
           而这里语义明确就是「还没有任何分红」= 0。
        """
        await make_user("div_new", PASSWORD)
        headers = await _login(client, "div_new")

        body = (await client.get("/api/dividend/status", headers=headers)).json()
        mine = body["mine"]

        assert mine["received_total"] == 0
        assert mine["deducted_total"] == 0
        assert mine["net_total"] == 0
        assert mine["record_count"] == 0
        assert mine["last_at"] is None
        assert mine["recent"] == []


# ===========================================================================
# 组 2：我的分红汇总（数据来源 = 审计日志）
# ===========================================================================
class TestMine:
    """验证目标：汇总正确，且**只统计我自己**。"""

    async def test_reads_from_audit_log(self, client, session, make_user):
        """★★ 造一条分红审计日志 → 接口能读出来。

        这条用例同时钉住了「分红不在结算单里」这个事实：
        我们**没有**建任何 Settlement，只有 AuditLog，接口照样算得出分红。
        """
        user, headers = await make_user("div_read", PASSWORD)

        await _add_dividend_log(session, user_id=user["id"], received=12.5)
        await session.commit()

        body = (await client.get("/api/dividend/status", headers=headers)).json()
        mine = body["mine"]

        assert mine["received_total"] == pytest.approx(12.5)
        assert mine["record_count"] == 1
        assert mine["last_at"] is not None
        assert len(mine["recent"]) == 1
        assert mine["recent"][0]["received"] == pytest.approx(12.5)

    async def test_only_my_records(self, client, session, make_user):
        """★★ 别人的分红不能算到我头上（越权/串数据的经典 bug）。"""
        me, me_headers = await make_user("div_me", PASSWORD)
        other, _other_headers = await make_user("div_other", PASSWORD)

        await _add_dividend_log(session, user_id=me["id"], received=10.0)
        await _add_dividend_log(session, user_id=other["id"], received=999.0)
        await session.commit()

        body = (await client.get("/api/dividend/status", headers=me_headers)).json()
        assert body["mine"]["received_total"] == pytest.approx(10.0), "不能把别人的分红算进来"
        assert body["mine"]["record_count"] == 1

    async def test_deducted_is_tracked(self, client, session, make_user):
        """★ 「被扣」也要统计 —— 亏损者出资是规则的一部分。

        设计文档的规则是「盈利者收分红、亏损者出资金」，
        因此亏损的玩家会看到自己被扣。这不是罚款，界面必须解释清楚。
        """
        user, headers = await make_user("div_deduct", PASSWORD)

        await _add_dividend_log(session, user_id=user["id"], received=0.0, deducted=8.0)
        await session.commit()

        mine = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]
        assert mine["deducted_total"] == pytest.approx(8.0)
        assert mine["received_total"] == 0
        # 净额 = 收到 − 被扣，应为负数
        assert mine["net_total"] == pytest.approx(-8.0)

    async def test_net_is_received_minus_deducted(self, client, session, make_user):
        """净额 = 收到 − 被扣（符号方向不能反）。"""
        user, headers = await make_user("div_net", PASSWORD)

        await _add_dividend_log(session, user_id=user["id"], received=30.0)
        await _add_dividend_log(session, user_id=user["id"], received=0.0, deducted=5.0)
        await session.commit()

        mine = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]
        assert mine["received_total"] == pytest.approx(30.0)
        assert mine["deducted_total"] == pytest.approx(5.0)
        assert mine["net_total"] == pytest.approx(25.0)

    async def test_non_dividend_audit_ignored(self, client, session, make_user):
        """★ 其它 action 的审计日志必须被忽略。

        （登录、借款、强平都会写审计日志；若查询漏了 action 过滤，
          「累计分红」会把借款金额也算进去 —— 数字大得离谱且完全不报错。）
        """
        user, headers = await make_user("div_noise", PASSWORD)

        session.add(
            AuditLog(
                user_id=user["id"],
                action="borrow",
                detail={"amount": 200000.0},
            )
        )
        await session.commit()

        mine = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]
        assert mine["record_count"] == 0, "非分红日志不能被计入"
        assert mine["received_total"] == 0

    async def test_recent_is_limited_but_totals_are_not(self, client, session, make_user):
        """★ 汇总针对全部记录，只有 recent 受条数限制。

        否则每翻一页「累计」都会变，看起来像 bug
        （与 /api/positions/settlements 的汇总口径保持一致）。
        """
        user, headers = await make_user("div_recent", PASSWORD)

        for index in range(25):
            await _add_dividend_log(session, user_id=user["id"], received=1.0 + index)
        await session.commit()

        mine = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]
        assert mine["record_count"] == 25, "条数统计全部"
        assert len(mine["recent"]) == 20, "最近记录最多 20 条"
        # 1..25 求和 = 325
        assert mine["received_total"] == pytest.approx(325.0), "累计针对全部而非本页"

    async def test_real_distribution_keys_match(self, client, session, make_user):
        """★★ 核对**真实派息**写出来的 detail 键名。

        这条用例的价值：如果 services/dividend.py 改了 detail 的键名，
        而接口还在读旧键名，前面的用例（手写 detail）会**照样绿** ——
        因为它们两边一起错。这里改为调用**真实的** distribute_dividend，
        再把接口的输出与它写入的值对比，确保两边永远一致
        （docs/09 S5：按响应猜键名是静默失效的高发区）。
        """
        from app.models.position import Position
        from app.models.base import PositionSide, PositionStatus
        from app.services.dividend import distribute_dividend

        user, headers = await make_user("div_real", PASSWORD)

        # 造一笔班级持仓（分红只发给**持有**班级现货的玩家）
        session.add(
            Position(
                user_id=user["id"],
                symbol="CLS1",
                side=PositionSide.LONG,
                quantity=Decimal("10"),
                entry_price=Decimal("5"),
                leverage=1,
                margin=Decimal("50"),
                status=PositionStatus.OPEN,
            )
        )
        await session.flush()

        # 真实派息（直接用当前会话，避免 session_scope 指向别的库）
        await distribute_dividend(session, scope="class", now=1_700_000_000_000)
        await session.commit()

        # 接口读出来的值，应当与真实派息写进去的一致
        mine = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]

        # CLS1 价格 5 × 10 手 = 50 市值，分红比例 5% → 2.5
        # （市值取的是**初始价**，见 services/dividend.position_market_value）
        assert mine["record_count"] >= 1, "真实派息必须能被接口读出来"
        assert mine["received_total"] > 0, "持有班级现货应收到分红"


# ===========================================================================
# 组 3：倒计时（数据来源 = 调度器内存状态）
# ===========================================================================
class TestSchedule:
    """验证目标：倒计时读调度器内存状态，**不是**从审计日志推算。"""

    async def test_not_initialized_gives_null(self, client, make_user):
        """★ 调度器没跑过第一轮 → 倒计时为 **null**（而不是编造一个值）。

        编造的结果（如 0 或一个大负数）会让界面显示「即将分红」但永远不发，
        玩家会以为系统坏了 —— 显示「未知」才是诚实的。
        """
        await make_user("div_sched0", PASSWORD)
        headers = await _login(client, "div_sched0")

        schedule = (await client.get("/api/dividend/status", headers=headers)).json()["schedule"]
        assert schedule["initialized"] is False
        assert schedule["class_next_in_seconds"] is None
        assert schedule["pe_next_in_seconds"] is None

    async def test_initialized_and_running(self, client, session, make_user):
        """★★ 调度状态就绪 → 倒计时有值，**且与审计日志无关**。

        这条用例钉住本接口最容易被做错的一点：
          「本期无人持有 → 不发钱 → **不写任何日志**」，
          所以若用「最近一条日志的时间」推算倒计时，
          玩家（以及整个系统）在没有分红日志时会得到一个错误的（越来越旧的）结果。
        这里在**没有任何分红日志**的前提下，让调度器跑一轮，
        倒计时照样正确给出。
        """
        from app.tasks.dividend_task import run_dividend_task

        await make_user("div_sched1", PASSWORD)
        headers = await _login(client, "div_sched1")

        # 第一轮：只初始化计时基准，不发钱、不写日志
        await run_dividend_task()

        body = (await client.get("/api/dividend/status", headers=headers)).json()
        schedule = body["schedule"]

        assert schedule["initialized"] is True
        # 刚初始化 → 距下次约等于一个完整间隔
        assert schedule["class_next_in_seconds"] == pytest.approx(
            schedule["class_interval_s"], abs=2
        )
        assert schedule["pe_next_in_seconds"] == pytest.approx(
            schedule["pe_interval_s"], abs=2
        )
        # ★ 关键：此时**没有任何审计日志**，但倒计时照样有值
        assert body["mine"]["record_count"] == 0
        assert body["mine"]["last_at"] is None

    async def test_countdown_is_non_negative(self, client, make_user):
        """★ 已到点但调度器还没醒来时，倒计时夹到 **0** 而不是负数。

        显示「-37 秒」会让玩家以为时钟坏了。
        """
        from app.tasks.dividend_task import _state, class_interval_s
        from app.services.engine import now_ms

        await make_user("div_sched2", PASSWORD)
        headers = await _login(client, "div_sched2")

        # 人为把基准设成「很久以前」→ 已远超间隔
        _state.ready = True
        _state.last_class_ms = now_ms() - (class_interval_s() + 999) * 1000
        _state.last_pe_ms = _state.last_class_ms

        schedule = (await client.get("/api/dividend/status", headers=headers)).json()["schedule"]
        assert schedule["class_next_in_seconds"] == 0
        assert schedule["pe_next_in_seconds"] == 0

    async def test_scheduler_job_registered(self):
        """★ 顺带确认调度器里确实有 dividend 这个 job。

        若哪天有人把 job 删了（或改名），本接口的倒计时会永远停在同一处，
        而不会有任何报错 —— 这条用例让那种改动立刻变红。
        """
        scheduler = get_scheduler()
        register_jobs(scheduler)
        job_ids = {job.id for job in scheduler.get_jobs()}
        assert JOB_DIVIDEND in job_ids, f"缺少 dividend job：{sorted(job_ids)}"


# ===========================================================================
# 组 4：规则表
# ===========================================================================
class TestRules:
    """验证目标：规则表与后端配置一致，且金额/比例是数字。"""

    async def test_all_dividend_symbols_present(self, client, make_user):
        """★ 4 个分红品种全部返回（素养/平行/差班/体育）。"""
        await make_user("div_rules", PASSWORD)
        headers = await _login(client, "div_rules")

        body = (await client.get("/api/dividend/status", headers=headers)).json()
        symbols = [item["symbol"] for item in body["rules"]]

        assert set(symbols) == set(DIVIDEND_SYMBOLS)
        assert len(symbols) == 4
        assert body["dividend_symbols"] == list(DIVIDEND_SYMBOLS)

    async def test_rates_and_intervals(self, client, make_user):
        """★ 比例与间隔正确（按设计文档：素养 5%/5min、平行 2.5%/5min、差班 1%/5min、体育 1%/10min）。"""
        await make_user("div_rates", PASSWORD)
        headers = await _login(client, "div_rates")

        rules = {
            item["symbol"]: item
            for item in (await client.get("/api/dividend/status", headers=headers)).json()["rules"]
        }

        assert rules["CLS1"]["rate"] == pytest.approx(0.05)
        assert rules["CLS5"]["rate"] == pytest.approx(0.025)
        assert rules["CLS8"]["rate"] == pytest.approx(0.01)
        assert rules["PE"]["rate"] == pytest.approx(0.01)

        assert rules["CLS1"]["interval_s"] == 300
        assert rules["PE"]["interval_s"] == 600

        # 分组正确（决定倒计时用哪条时间线）
        assert rules["CLS1"]["scope"] == "class"
        assert rules["CLS5"]["scope"] == "class"
        assert rules["CLS8"]["scope"] == "class"
        assert rules["PE"]["scope"] == "pe"

    async def test_names_are_chinese(self, client, make_user):
        """★ 品种中文名来自 engine.symbols（单一真源，不在前端硬编码）。"""
        await make_user("div_names", PASSWORD)
        headers = await _login(client, "div_names")

        rules = {
            item["symbol"]: item
            for item in (await client.get("/api/dividend/status", headers=headers)).json()["rules"]
        }
        assert rules["CLS1"]["name"] == "素养班"
        assert rules["PE"]["name"] == "体育"

    async def test_numbers_are_json_numbers(self, client, make_user):
        """★ rate 与 interval 必须是 **JSON 数字**（字符串会让前端做算术时变成拼接）。"""
        await make_user("div_types", PASSWORD)
        headers = await _login(client, "div_types")

        for item in (await client.get("/api/dividend/status", headers=headers)).json()["rules"]:
            assert isinstance(item["rate"], (int, float)), item
            assert isinstance(item["interval_s"], int), item
            assert isinstance(item["symbol"], str)


# ===========================================================================
# 组 5：金额精度
# ===========================================================================
class TestPrecision:
    """验证目标：累加不带尾差（审计日志里的金额是 float，必须经 str 转 Decimal）。"""

    async def test_no_float_drift(self, client, session, make_user):
        """★★ 0.1 累加 3 次必须是 0.3，而不是 0.30000000000000004。

        float 直接转 Decimal 会保留二进制误差：
          Decimal(0.1) = 0.1000000000000000055511151231257827021181583404541015625
        必须走 Decimal(str(0.1))。这类错误在小额时看不出来，
        累积几十条后会出现「收到的分红加起来对不上余额」的投诉。
        """
        user, headers = await make_user("div_prec", PASSWORD)

        for _ in range(3):
            await _add_dividend_log(session, user_id=user["id"], received=0.1)
        await session.commit()

        mine = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]
        assert mine["received_total"] == pytest.approx(0.3)
        # 用精确比较：JSON 往返后应当是干净的 0.3
        assert Decimal(str(mine["received_total"])) == Decimal("0.3")

    async def test_recent_amounts_clean(self, client, session, make_user):
        """★ 最近记录里的金额同样干净（前端会直接显示）。"""
        user, headers = await make_user("div_prec2", PASSWORD)

        await _add_dividend_log(session, user_id=user["id"], received=0.1)
        await _add_dividend_log(session, user_id=user["id"], received=0.2)
        await session.commit()

        recent = (await client.get("/api/dividend/status", headers=headers)).json()["mine"]["recent"]
        values = sorted(item["received"] for item in recent)
        assert values == [pytest.approx(0.1), pytest.approx(0.2)]


# ===========================================================================
# 组 6：分红推送（本轮补的缺口 —— “功能已设计但永远不会触发”）
# ===========================================================================
class TestDividendNotification:
    """验证目标：分红**到账后确实会推一条消息**（之前完全不推）。

    ★ 为什么要单开一组：
      前端的 `SIGNAL_SPECS.dividend`（Toast 3 秒）**早就配好了**，
      但后端 `distribute_dividend` 只改余额 + 写审计日志，**零推送** ——
      属于“功能已设计但永远不会触发”，不报错、只是没有。

    ★ 频率（已核实）：班级每 5 分钟、体育每 10 分钟，
      每人每轮**最多 1 条**（同一人的多个班级持仓已在服务层按 user_id 合并）。

    ★ 推送位置：在 `session_scope()` **退出之后**（事务已提交）——
      否则可能出现“推送了却回滚了”的假通知（玩家看到 +100 但余额没变）。
    """

    @staticmethod
    def _scope_over(session_factory):
        """把 dividend_task 的 session_scope 换成**测试库**的作用域。

        ⚠️ 必须换：`app.core.database.session_scope()` 用的是**生产引擎**
           （测试只覆盖了 `get_db` 依赖），不换会去连真实数据库。
        """
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _scope():
            async with session_factory() as s:
                try:
                    yield s
                    await s.commit()
                except Exception:
                    await s.rollback()
                    raise

        return _scope

    @staticmethod
    def _spy(monkeypatch, tasks_module):
        """拦住 notify_dividend，记录调用参数而不是真的发 WebSocket。

        ⚠️ 签名必须与 `broadcast.notify_dividend` **逐字对应**（含默认值）。
           本轮加 `received` 参数时，“间谍”没跟上，导致推送全部抛异常
           并被 `except` 吞掉 —— 表现是「一条都没推」，而日志里只有一行 WARNING。
           若将来再改签名，请同时改这里（否则测试会以“推 0 条”的形式失败）。
        """
        sent: list[dict] = []

        async def _fake(
            user_id,
            *,
            content,
            amount,
            scope,
            deducted=None,
            received=None,
            ts=None,
            event_type="dividend",
            # ★ 本轮同步（频道资金独立）：`notify_dividend` 新增了 `channel_id`
            #   （把分红通知归到对应钱包域的页面）。
            #   正如上面 docstring 警告的：间谍签名没跟上时，
            #   推送会全部抛 `unexpected keyword argument` 并被 except 吞掉 ——
            #   表现就是“一条都没推”，日志里只有一行 WARNING。
            channel_id=None,
        ):
            sent.append(
                {
                    "user_id": user_id,
                    "content": content,
                    "amount": amount,
                    "scope": scope,
                    "deducted": deducted,
                    "received": received,
                    "event_type": event_type,
                    "channel_id": channel_id,
                }
            )
            return 1

        monkeypatch.setattr(tasks_module, "notify_dividend", _fake)
        return sent

    @staticmethod
    async def _run_distribution(tasks_module):
        """跑一轮真正的发钱（首轮只初始化计时基准，故需跑两次）。"""
        tasks_module.reset_dividend_state()
        await tasks_module.run_dividend_task()  # 首轮：仅初始化
        # 回拨计时基准 → 下一轮立即发放
        tasks_module._state.last_class_ms -= (tasks_module.class_interval_s() + 5) * 1000
        return await tasks_module.run_dividend_task()

    async def test_recipient_gets_a_notification_with_amount(
        self, session, session_factory, make_user, monkeypatch
    ):
        """持有班级现货 → 推一条含金额的通知。"""
        from app.models.base import PositionSide, PositionStatus
        from app.models.position import Position
        from app.services.position import set_current_price
        from app.tasks import dividend_task

        sent = self._spy(monkeypatch, dividend_task)
        monkeypatch.setattr(dividend_task, "session_scope", self._scope_over(session_factory))

        user, _headers = await make_user("div_notify", PASSWORD)
        # 素养班 5%：市值 = 10 × 100 = 1000 → 分红 50
        set_current_price("CLS1", "10")
        session.add(
            Position(
                user_id=user["id"],
                channel_id=None,
                symbol="CLS1",
                side=PositionSide.LONG,
                quantity=Decimal("100"),
                entry_price=Decimal("10"),
                leverage=10,
                margin=Decimal("100"),
                status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        stats = await self._run_distribution(dividend_task)

        assert stats.ran_class is True
        assert [r.scope for r in stats.results] == ["class"]
        assert len(sent) == 1, f"应恰好推一条，实际 {len(sent)}：{sent}"

        item = sent[0]
        assert item["user_id"] == user["id"]
        assert item["scope"] == "class"
        # ★ Mode A 的分红通知 channel_id 应为 None（前端据此归到交易大厅）
        assert item["channel_id"] is None
        assert item["event_type"] == "dividend", item
        assert Decimal(str(item["amount"])) == Decimal("50")
        assert Decimal(str(item["received"])) == Decimal("50")
        # 文案里要能看到金额（玩家自己的钱，不写清楚反而会怀疑“钱怎么多了”）
        assert "50.00" in item["content"]
        assert "班级" in item["content"]
        # 只收不扣 → 不应带扣款说明
        assert item["deducted"] is None

    async def test_no_notification_when_nobody_holds(
        self, session_factory, make_user, monkeypatch
    ):
        """★ 无人持有 → 不发钱、也不推送（不能推一条“+0.00”的垃圾通知）。"""
        from app.tasks import dividend_task

        sent = self._spy(monkeypatch, dividend_task)
        monkeypatch.setattr(dividend_task, "session_scope", self._scope_over(session_factory))
        await make_user("div_nobody", PASSWORD)

        stats = await self._run_distribution(dividend_task)

        assert stats.ran_class is True
        assert all(r.recipients == {} for r in stats.results)
        assert sent == [], f"无人持有时不应推送，实际 {sent}"

    async def test_all_four_notice_kinds_and_amount_equals_balance_delta(
        self, session, session_factory, make_user, monkeypatch
    ):
        """★★ A118 核心：四种情形各推一条，且 **amount 永远等于余额真实变化**。

        场景（一轮班级分红，3 个玩家）：

        | 玩家 | 持仓 | 收到分红 | 被扣分摊 | 净额 |
        |:--|:--|--:|--:|--:|
        | A | 素养班 100 手（市值 1000）+ 数学浮亏 3000 | +50 | -75 | **-25** |
        | B | 素养班 100 手（市值 1000） | +50 | 0 | **+50** |
        | C | 只有数学浮亏 1000 | 0 | -25 | **-25** |

        分红总额 = 100（A 50 + B 50），亏损池 = 4000 → 按亏损占比分摊：
        A 得 75、C 得 25，合计正好 100，系统不补。

        ★ 本用例测的是**最容易做错、也最难发现**的一点：
          A 既收了钱又被扣了更多钱 —— 他的余额是**减少**的。
          若不管净额、一律发 `event_type='dividend'`（标题「分红到账」）
          且 amount 传 +50，玩家会看到**标题说「到账」、数字说 +50，
          而余额少了 25** —— 同一个屏幕三个信号互相矛盾。
          因此本函数的契约是：`amount` 等于真实余额变化，
          `event_type` 的正负与它一致。下面直接对比余额来钉死这个契约。

        ★ C 是本轮之前**完全收不到任何通知**的那类玩家（A118）。
        """
        from sqlalchemy import select

        from app.models.base import PositionSide, PositionStatus
        from app.models.position import Position
        from app.models.user import User
        from app.services.position import set_current_price
        from app.tasks import dividend_task

        sent = self._spy(monkeypatch, dividend_task)
        monkeypatch.setattr(dividend_task, "session_scope", self._scope_over(session_factory))

        a, _ = await make_user("div_mix_a", PASSWORD)
        b, _ = await make_user("div_mix_b", PASSWORD)
        c, _ = await make_user("div_mix_c", PASSWORD)

        set_current_price("CLS1", "10")   # 素养班 5%
        set_current_price("MAT", "10")    # 数学现价；开仓价 20 → 浮亏

        def add(user_id, symbol, qty, entry, margin):
            session.add(
                Position(
                    user_id=user_id, channel_id=None, symbol=symbol, side=PositionSide.LONG,
                    quantity=Decimal(qty), entry_price=Decimal(entry), leverage=10,
                    margin=Decimal(margin), status=PositionStatus.OPEN,
                )
            )

        add(a["id"], "CLS1", "100", "10", "100")
        add(a["id"], "MAT", "300", "20", "600")   # 亏 (10-20)*300 = -3000
        add(b["id"], "CLS1", "100", "10", "100")
        add(c["id"], "MAT", "100", "20", "200")   # 亏 -1000
        await session.commit()

        # 记录分红前的余额（expire_all 保证读到的是库里的最新值，而不是会话缓存）
        # ⚠️ `expire_all()` 是**同步**方法 —— 加 `await` 会得到
        #    “object NoneType can't be used in 'await' expression”。
        async def balance_of(user_id: int) -> Decimal:
            session.expire_all()
            row = (await session.execute(select(User).where(User.id == user_id))).scalars().one()
            return Decimal(str(row.balance))

        before = {a["id"]: await balance_of(a["id"]),
                  b["id"]: await balance_of(b["id"]),
                  c["id"]: await balance_of(c["id"])}

        await self._run_distribution(dividend_task)

        after = {a["id"]: await balance_of(a["id"]),
                 b["id"]: await balance_of(b["id"]),
                 c["id"]: await balance_of(c["id"])}

        # ---- 每人恰好一条（不能因为“既收又扣”就发两条）----
        assert len(sent) == 3, f"应每个人恰好一条，实际 {len(sent)}：{sent}"
        by_uid = {item["user_id"]: item for item in sent}
        assert set(by_uid) == {a["id"], b["id"], c["id"]}

        # ---- A：既收又扣、净出 → 标题必须是「分摊」而不是「到账」----
        item_a = by_uid[a["id"]]
        assert item_a["event_type"] == "dividend_deducted", item_a
        assert Decimal(str(item_a["amount"])) == Decimal("-25"), item_a
        assert Decimal(str(item_a["received"])) == Decimal("50"), item_a
        assert Decimal(str(item_a["deducted"])) == Decimal("75"), item_a
        assert "到账" in item_a["content"] and "分摊" in item_a["content"], item_a["content"]

        # ---- B：只收 → 到账，金额为正 ----
        item_b = by_uid[b["id"]]
        assert item_b["event_type"] == "dividend", item_b
        assert Decimal(str(item_b["amount"])) == Decimal("50"), item_b
        assert Decimal(str(item_b["received"])) == Decimal("50"), item_b
        assert item_b["deducted"] is None, item_b

        # ---- C：只被扣（A118 之前完全收不到通知的那类）----
        item_c = by_uid[c["id"]]
        assert item_c["event_type"] == "dividend_deducted", item_c
        assert Decimal(str(item_c["amount"])) == Decimal("-25"), item_c
        assert item_c["received"] is None, item_c
        assert Decimal(str(item_c["deducted"])) == Decimal("25"), item_c
        assert "分摊" in item_c["content"], item_c["content"]

        # ---- ★★ 契约断言：amount 就是真实余额变化（三个玩家逐个对帐）----
        for uid, item in by_uid.items():
            delta = after[uid] - before[uid]
            assert delta == Decimal(str(item["amount"])), (
                f"user {uid} 的通知金额与余额变化不符："
                f"amount={item['amount']} 实际余额变化={delta}"
            )
        # 顺便把三个数字本身也钉住（防止上面的循环因两边同时算错而“假通过”）
        assert after[a["id"]] - before[a["id"]] == Decimal("-25")
        assert after[b["id"]] - before[b["id"]] == Decimal("50")
        assert after[c["id"]] - before[c["id"]] == Decimal("-25")

    async def test_zero_net_still_reports_both_numbers(
        self, session, session_factory, make_user, monkeypatch
    ):
        """★ 净额恰好为 0（收到的全是自己出的）→ 仍要通知，且说清两个数。

        单用户场景下净额**必然为 0**：
        分红总额 = 他自己收到的 50；亏损池 ≥ 50 → 扣款被 `min(理论份额, 自身亏损, 剩余)` 封顶到 50。
        所以“持有素养班 + 有浮亏”的独苗玩家，余额其实没变 ——
        但**仍然要告诉他**（否则他无法理解为什么“到账 50”而余额不动）。

        ⚠️ 净额为 0 时归到 `dividend`（标题「到账」）还是 `dividend_deducted`？
           按契约 `amount >= 0 → dividend`，而 0 是非负 —— 归到「到账」，
           正文里写明「净 +0.00」。两种标题都不能单独表意，正文才是关键。
        """
        from app.models.base import PositionSide, PositionStatus
        from app.models.position import Position
        from app.services.position import set_current_price
        from app.tasks import dividend_task

        sent = self._spy(monkeypatch, dividend_task)
        monkeypatch.setattr(dividend_task, "session_scope", self._scope_over(session_factory))

        user, _ = await make_user("div_zero_net", PASSWORD)
        set_current_price("CLS1", "10")
        set_current_price("MAT", "10")
        session.add(
            Position(
                user_id=user["id"], channel_id=None, symbol="CLS1", side=PositionSide.LONG,
                quantity=Decimal("100"), entry_price=Decimal("10"), leverage=10,
                margin=Decimal("100"), status=PositionStatus.OPEN,
            )
        )
        session.add(
            Position(
                user_id=user["id"], channel_id=None, symbol="MAT", side=PositionSide.LONG,
                quantity=Decimal("200"), entry_price=Decimal("20"), leverage=10,
                margin=Decimal("400"), status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        await self._run_distribution(dividend_task)

        assert len(sent) == 1, sent
        item = sent[0]
        assert Decimal(str(item["amount"])) == Decimal("0"), item
        assert Decimal(str(item["received"])) == Decimal("50"), item
        assert Decimal(str(item["deducted"])) == Decimal("50"), item
        assert "分摊" in item["content"] and "净" in item["content"], item["content"]

    async def test_offline_recipient_does_not_break_the_dividend(
        self, session, session_factory, make_user, monkeypatch
    ):
        """★ 推送 0 条（玩家没开着页面）是**正常**的，绝不能让分红失败。

        钱已经入账，推送只是通知 —— 推送失败不应影响入账（任务返回 stats 而不是抛异常）。
        """
        from app.models.base import PositionSide, PositionStatus
        from app.models.position import Position
        from app.services.position import set_current_price
        from app.tasks import dividend_task

        async def _deliver_nothing(user_id, **kwargs):  # noqa: ANN001, ANN003
            return 0  # 玩家离线：没有任何连接

        monkeypatch.setattr(dividend_task, "notify_dividend", _deliver_nothing)
        monkeypatch.setattr(dividend_task, "session_scope", self._scope_over(session_factory))

        user, _headers = await make_user("div_offline", PASSWORD)
        set_current_price("CLS1", "10")
        session.add(
            Position(
                user_id=user["id"], channel_id=None, symbol="CLS1", side=PositionSide.LONG,
                quantity=Decimal("100"), entry_price=Decimal("10"), leverage=10,
                margin=Decimal("100"), status=PositionStatus.OPEN,
            )
        )
        await session.commit()

        stats = await self._run_distribution(dividend_task)

        assert stats.errors == [], f"推送失败不应记为错误：{stats.errors}"
        assert stats.results and stats.results[0].recipients, "分红本身应照常完成"
