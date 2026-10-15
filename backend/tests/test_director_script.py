# 文件路径: backend/tests/test_director_script.py
# 用途: 导演剧本库（一键加载剧情）的测试。
#
# 覆盖（对应用户任务的 3.5）
# ------------------------------------------------------------------
#   A 存储：保存 / 列出 / 读取 / 删除 / 同名覆盖 / 幂等
#   B 校验：动作白名单、参数、上限（这些错了会在**拍摄现场**才炸，必须保存时就拦住）
#   C 执行：步骤按顺序执行、delay 生效、单步失败不中断、可中止
#   D 并发保护：同一频道同时只允许一个剧本在跑
#   E 与导演端点**共用同一份强平实现**（防止两套口径，docs/09 S8）
#   F 预置剧本：能通过校验（否则 seed 时才炸）
#   G API 层：四个接口的权限与形状

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Dict, List, Optional

import pytest
import pytest_asyncio

from app.core.exceptions import AppException
from app.models.channel import Channel
from app.services import director_script
from app.services.director_script import (
    MAX_SCRIPT_STEPS,
    MAX_STEP_DELAY_S,
    SCRIPT_ACTIONS,
    ScriptRunState,
    ScriptValidationError,
    delete_script,
    get_script,
    list_scripts,
    normalize_steps,
    read_library,
    reset_run_states,
    run_script,
    save_script,
    start_script_run,
)


# ===========================================================================
# 夹具与工具
# ===========================================================================
@pytest_asyncio.fixture(autouse=True)
def _clean_runs():
    """每个用例前后清空运行状态（它是进程级全局字典）。"""
    reset_run_states()
    yield
    reset_run_states()


@pytest_asyncio.fixture()
async def channel(session):
    """一个 Mode B 频道（剧本挂在 channels.scripts 上，与模式无关）。"""
    from app.models.base import ChannelMode

    row = Channel(
        name="剧本测试频道",
        mode=ChannelMode.B,
        invite_code="SCRIPT",
        initial_fund=Decimal("100000"),
    )
    session.add(row)
    await session.flush()
    return row


def simple_script(name: str = "测试剧本", steps: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {
        "name": name,
        "steps": steps
        or [
            {"delay_s": 0, "action": "broadcast_news", "content": "第一句"},
            {"delay_s": 0, "action": "broadcast_news", "content": "第二句"},
        ],
    }


class FakeSessionFactory:
    """给执行器用的假会话工厂。

    ★ 为什么不用真数据库：执行器的职责是**时序与容错**（顺序、等待、中止、
      单步失败不中断）。用假工厂可以把这些行为与数据库解耦，
      让断言直接落在“哪几步跑了、传进去的 step 是什么”上。
      真的落库/落新闻由 API 层的集成测试覆盖（见 test_api_director 的剧本部分）。
    """

    def __init__(self) -> None:
        self.sessions = 0

    def __call__(self) -> Any:
        self.sessions += 1

        @asynccontextmanager
        async def _scope():
            yield object()

        return _scope()


def recording_handlers(
    log: List[Dict[str, Any]],
    *,
    fail_on: Optional[str] = None,
) -> Dict[str, director_script.ActionHandler]:
    """构造「记录调用」的 handler 表。

    :param fail_on: 命中的 action 抛异常（用于验证“单步失败不中断”）
    """

    def _make(action: str) -> director_script.ActionHandler:
        async def _handler(session: Any, index: int, step: Dict[str, Any]) -> Dict[str, Any]:
            if fail_on == action:
                raise RuntimeError(f"模拟 {action} 失败")
            log.append({"index": index, "action": action, "step": dict(step)})
            return {"ok_action": action, "index": index}

        return _handler

    return {action: _make(action) for action in SCRIPT_ACTIONS}


async def instant_sleep(_seconds: float) -> None:
    """立刻返回的假 sleep —— 让剧本在测试里瞬间跑完。

    ★ 为什么必须注入而不是真的等：一个剧本光等待就有 6~8 秒，
      几十个用例跑下来是几分钟。而且我们想验的是“**有没有正确等待**”，
      那可以通过记录 sleep 的参数来断言，不需要真的花时间。
    """
    return None


def spy_sleep(record: List[float]):
    async def _sleep(seconds: float) -> None:
        record.append(seconds)

    return _sleep


# ===========================================================================
# A · 存储
# ===========================================================================
class TestStorage:
    def test_save_and_get(self, channel):
        entry = save_script(
            channel, name="朋友爆仓转学", description="描述", steps=[{"delay_s": 0, "action": "broadcast_news", "content": "x"}]
        )
        assert entry["name"] == "朋友爆仓转学"
        assert len(entry["steps"]) == 1
        fetched = get_script(channel, "朋友爆仓转学")
        assert fetched is not None and fetched["name"] == entry["name"]

    def test_saved_steps_are_normalized(self, channel):
        """★ 存库的是**规范化后**的步骤（不是原样透传）。

        否则历史剧本里会留下各种“当时没校验”的写法，
        执行时才暴露 —— 而那时是在拍摄现场。
        """
        save_script(
            channel,
            name="归一化",
            description="",
            steps=[{"delay_s": "2", "action": "set_price", "symbol": "mat", "value": "6.5"}],
        )
        item = get_script(channel, "归一化")
        step = item["steps"][0]
        assert step["delay_s"] == 2.0, "字符串 delay 应被归一化为 float"
        assert step["symbol"] == "MAT", "品种应被大写归一"
        assert step["value"] == "6.5", "价格归一化为字符串（避免 float 尾巴）"

    def test_list_is_sorted_by_name(self, channel):
        for name in ("C剧本", "A剧本", "B剧本"):
            save_script(channel, name=name, description="", steps=[{"delay_s": 0, "action": "broadcast_news", "content": "x"}])
        names = [item["name"] for item in list_scripts(channel)]
        assert names == sorted(names), "列表顺序必须稳定（按名字升序）"

    def test_same_name_overwrites(self, channel):
        save_script(channel, name="同名", description="v1", steps=[{"delay_s": 0, "action": "broadcast_news", "content": "v1"}])
        first = get_script(channel, "同名")
        save_script(channel, name="同名", description="v2", steps=[{"delay_s": 0, "action": "broadcast_news", "content": "v2"}])
        second = get_script(channel, "同名")

        assert len(list_scripts(channel)) == 1, "同名必须覆盖，不能变成两个"
        assert second["description"] == "v2"
        assert second["steps"][0]["content"] == "v2"
        # created_at 保留（覆盖不该让它看起来是“新剧本”）
        assert second["created_at"] == first["created_at"]
        assert second["updated_at"] >= first["updated_at"]

    def test_delete(self, channel):
        save_script(channel, name="待删", description="", steps=[{"delay_s": 0, "action": "broadcast_news", "content": "x"}])
        assert delete_script(channel, "待删") is True
        assert get_script(channel, "待删") is None
        assert list_scripts(channel) == []

    def test_delete_missing_is_not_an_error(self, channel):
        """★ 删除不存在的剧本返回 False（幂等），**不抛异常**。

        两个标签页同时按删除是正常操作，第二次报错只会让人困惑。
        """
        assert delete_script(channel, "从来没存过") is False

    def test_read_library_tolerates_garbage(self, channel):
        """★ 库里的脏数据不能让整个导演控制台打不开。

        场景：有人手工改过 JSON、或旧版本写过别的结构。
        正确反应是“忽略坏的部分、能显示多少显示多少”。
        """
        channel.scripts = "这不是一个字典"
        assert read_library(channel)["items"] == []
        channel.scripts = {"version": 1, "items": ["坏条目", {"no_name": True}, {"name": "好的"}]}
        assert [i["name"] for i in read_library(channel)["items"]] == ["好的"]
        channel.scripts = {"items": None}
        assert read_library(channel)["items"] == []


# ===========================================================================
# B · 校验
# ===========================================================================
class TestValidation:
    def test_supported_actions_only(self):
        assert set(SCRIPT_ACTIONS) == {"set_price", "trigger_event", "broadcast_news", "force_liquidate"}
        with pytest.raises(ScriptValidationError) as exc:
            normalize_steps([{"delay_s": 0, "action": "drop_database"}])
        assert "不受支持" in str(exc.value)

    def test_empty_steps_rejected(self):
        for bad in ([], None, "不是数组"):
            with pytest.raises(ScriptValidationError):
                normalize_steps(bad)

    def test_unknown_symbol_rejected(self):
        with pytest.raises(ScriptValidationError) as exc:
            normalize_steps([{"delay_s": 0, "action": "set_price", "symbol": "NOPE", "value": 1}])
        assert "不存在" in str(exc.value)

    def test_non_positive_price_rejected(self):
        for bad in (0, -1):
            with pytest.raises(ScriptValidationError):
                normalize_steps([{"delay_s": 0, "action": "set_price", "symbol": "MAT", "value": bad}])

    def test_unknown_event_rejected(self):
        with pytest.raises(ScriptValidationError) as exc:
            normalize_steps([{"delay_s": 0, "action": "trigger_event", "event_type": "乱来"}])
        assert "事件类型" in str(exc.value)

    def test_event_magnitude_bounded(self):
        """幅度必须 ≤ 100% —— 否则乘数为负，价格会变负。"""
        with pytest.raises(ScriptValidationError):
            normalize_steps(
                [{"delay_s": 0, "action": "trigger_event", "event_type": "quiz", "magnitude": -1.5}]
            )
        # 边界值允许
        step = normalize_steps(
            [{"delay_s": 0, "action": "trigger_event", "event_type": "quiz", "magnitude": 1}]
        )[0]
        assert step["magnitude"] == 1.0

    def test_symbols_null_means_all(self):
        step = normalize_steps([{"delay_s": 0, "action": "trigger_event", "event_type": "quiz"}])[0]
        assert step["symbols"] is None, "不指定品种 = 全部（与导演接口同一约定）"
        step = normalize_steps(
            [{"delay_s": 0, "action": "trigger_event", "event_type": "quiz", "symbols": []}]
        )[0]
        assert step["symbols"] is None

    def test_symbols_unknown_rejected(self):
        with pytest.raises(ScriptValidationError):
            normalize_steps(
                [{"delay_s": 0, "action": "trigger_event", "event_type": "quiz", "symbols": ["MAT", "XXX"]}]
            )

    def test_news_content_required(self):
        with pytest.raises(ScriptValidationError):
            normalize_steps([{"delay_s": 0, "action": "broadcast_news", "content": "   "}])
        with pytest.raises(ScriptValidationError):
            normalize_steps([{"delay_s": 0, "action": "broadcast_news"}])

    def test_delay_bounds(self):
        with pytest.raises(ScriptValidationError):
            normalize_steps([{"delay_s": -1, "action": "broadcast_news", "content": "x"}])
        with pytest.raises(ScriptValidationError):
            normalize_steps(
                [{"delay_s": MAX_STEP_DELAY_S + 1, "action": "broadcast_news", "content": "x"}]
            )

    def test_step_count_capped(self):
        steps = [{"delay_s": 0, "action": "broadcast_news", "content": "x"}] * (MAX_SCRIPT_STEPS + 1)
        with pytest.raises(ScriptValidationError) as exc:
            normalize_steps(steps)
        assert "最多" in str(exc.value)

    def test_total_duration_capped(self):
        """总时长上限：否则一个剧本能把后台占满很久（而且是拍不出来的长度）。"""
        steps = [
            {"delay_s": MAX_STEP_DELAY_S, "action": "broadcast_news", "content": "x"}
            for _ in range(5)
        ]
        with pytest.raises(ScriptValidationError) as exc:
            normalize_steps(steps)
        assert "总时长" in str(exc.value)

    def test_script_name_is_sanitized(self):
        """★ 剧本名会进 URL 路径（DELETE /script/{name}）——不许含 `/` 或 `..`。"""
        for bad in ("a/b", "../etc/passwd", ""):
            with pytest.raises(ScriptValidationError):
                save_script(self_dummy_channel(), name=bad, description="", steps=[{"delay_s": 0, "action": "broadcast_news", "content": "x"}])

    def test_force_liquidate_defaults_to_auto(self):
        step = normalize_steps([{"delay_s": 0, "action": "force_liquidate"}])[0]
        assert step["username"] == "auto", "不写用户名 = auto（环境无关，剧本才能通用）"


def self_dummy_channel() -> Channel:
    """只用于「名称校验」的裸对象（save_script 在校验名称时就抛，不会读库）。"""
    return Channel(name="占位", mode=None, invite_code="X", initial_fund=Decimal("1"))


# ===========================================================================
# C · 执行
# ===========================================================================
class TestRun:
    @pytest.mark.asyncio
    async def test_steps_execute_in_order(self):
        log: List[Dict[str, Any]] = []
        state = await run_script(
            1,
            simple_script(),
            handlers=recording_handlers(log),
            session_factory=FakeSessionFactory(),
            sleep=instant_sleep,
        )
        assert [item["index"] for item in log] == [1, 2], "必须按顺序"
        assert state.status == "finished"
        assert state.done_steps == 2
        assert state.total_steps == 2
        assert all(r["ok"] for r in state.results)

    @pytest.mark.asyncio
    async def test_delay_is_awaited_before_step(self):
        """★ delay_s 的语义：**本步执行前的等待**（用 spy 验证真的等了）。"""
        waited: List[float] = []
        log: List[Dict[str, Any]] = []
        steps = [
            {"delay_s": 0, "action": "broadcast_news", "content": "立刻"},
            {"delay_s": 3, "action": "broadcast_news", "content": "等 3 秒"},
        ]
        await run_script(
            1,
            simple_script(steps=steps),
            handlers=recording_handlers(log),
            session_factory=FakeSessionFactory(),
            sleep=spy_sleep(waited),
        )
        # 分段等待（每段 ≤0.5s，便于中止及时生效）→ 3 秒会被切成 6 段
        assert sum(waited) == pytest.approx(3.0), f"应等待 3 秒，实际 {waited}"
        assert len(waited) > 1, "应分段等待（中止才能在 0.5 秒内生效）"

    @pytest.mark.asyncio
    async def test_step_failure_does_not_stop_the_rest(self):
        """★ 单步失败不中断：后面的步骤照常跑，失败记进 results。

        为什么这么设计：剧本是“剧情的近似复述”。某一步失败
        （目标玩家不在线、引擎还没就绪）不该让整段剧情停住 ——
        导演需要的是“跑完 + 知道哪步没生效”，而不是一个半截的状态。
        """
        log: List[Dict[str, Any]] = []
        steps = [
            {"delay_s": 0, "action": "broadcast_news", "content": "第一步"},
            {"delay_s": 0, "action": "set_price", "symbol": "MAT", "value": "1"},
            {"delay_s": 0, "action": "broadcast_news", "content": "第三步"},
        ]
        state = await run_script(
            1,
            simple_script(steps=steps),
            handlers=recording_handlers(log, fail_on="set_price"),
            session_factory=FakeSessionFactory(),
            sleep=instant_sleep,
        )
        assert [item["index"] for item in log] == [1, 3], "失败的那一步跳过，但后续继续"
        failed = [r for r in state.results if not r["ok"]]
        assert len(failed) == 1
        assert failed[0]["step"] == 2
        assert "模拟 set_price 失败" in failed[0]["detail"]
        assert state.status == "finished", "单步失败不影响整体状态"

    @pytest.mark.asyncio
    async def test_missing_handler_is_recorded_not_crash(self):
        """handler 没接线 = 后端配置问题。记失败并继续，不抛异常。"""
        state = await run_script(
            1,
            simple_script(steps=[{"delay_s": 0, "action": "set_price", "symbol": "MAT", "value": "1"}]),
            handlers={},  # 空表
            session_factory=FakeSessionFactory(),
            sleep=instant_sleep,
        )
        assert state.results[0]["ok"] is False
        assert "未接线" in state.results[0]["detail"]
        assert state.status == "finished"

    @pytest.mark.asyncio
    async def test_abort_stops_before_next_step(self):
        """★ 中止：每步之间检查标记 —— 中止后不再执行后续步骤。"""
        log: List[Dict[str, Any]] = []
        state = ScriptRunState(channel_id=1, script_name="中止测试", total_steps=3)

        async def abort_during_sleep(_seconds: float) -> None:
            # 模拟“等待期间导演点了中止”
            state.abort_requested = True

        steps = [
            {"delay_s": 0, "action": "broadcast_news", "content": "第一步"},
            {"delay_s": 2, "action": "broadcast_news", "content": "第二步"},
            {"delay_s": 2, "action": "broadcast_news", "content": "第三步"},
        ]
        result = await run_script(
            1,
            simple_script(steps=steps),
            handlers=recording_handlers(log),
            session_factory=FakeSessionFactory(),
            sleep=abort_during_sleep,
            state=state,
        )
        assert result.status == "aborted"
        assert [item["index"] for item in log] == [1], "第一步跑了，后面都不该跑"
        assert result.done_steps == 1

    @pytest.mark.asyncio
    async def test_state_is_written_before_await(self):
        """★ `current_step` 必须在执行前更新。

        否则界面看到的是“卡在第 0 步 / 共 3 步”，
        导演无法分辨“正在等”与“死掉了”。
        """
        seen: List[int] = []
        state = ScriptRunState(channel_id=1, script_name="进度", total_steps=1)

        async def _handler(session: Any, index: int, step: Dict[str, Any]) -> Dict[str, Any]:
            seen.append(state.current_step)  # 在 handler 里读状态
            return {}

        await run_script(
            1,
            simple_script(steps=[{"delay_s": 0, "action": "set_price", "symbol": "MAT", "value": "1"}]),
            handlers={"set_price": _handler},
            session_factory=FakeSessionFactory(),
            sleep=instant_sleep,
            state=state,
        )
        assert seen == [1], "handler 执行时 current_step 应已经指向本步"

    @pytest.mark.asyncio
    async def test_each_step_gets_a_fresh_session(self):
        """★ 每步一个独立事务 —— 一步失败不会把整段回滚掉。"""
        factory = FakeSessionFactory()
        log: List[Dict[str, Any]] = []
        steps = [{"delay_s": 0, "action": "broadcast_news", "content": f"第{i}步"} for i in range(3)]
        await run_script(
            1,
            simple_script(steps=steps),
            handlers=recording_handlers(log),
            session_factory=factory,
            sleep=instant_sleep,
        )
        assert factory.sessions == 3, f"应开 3 个会话，实际 {factory.sessions}"


# ===========================================================================
# D · 并发保护
# ===========================================================================
class TestSingleRunPerChannel:
    @pytest.mark.asyncio
    async def test_second_run_rejected_while_running(self):
        """★ 同一频道同时只允许一个剧本在跑。"""
        log: List[Dict[str, Any]] = []

        # 第一个剧本：有 5 秒等待（= 会处于“运行中”）
        state = start_script_run(
            7,
            simple_script(steps=[{"delay_s": 5, "action": "broadcast_news", "content": "x"}]),
            handlers=recording_handlers(log),
            session_factory=FakeSessionFactory(),
        )
        assert state.is_running, "刚启动应是 running"

        try:
            with pytest.raises(ScriptValidationError) as exc:
                start_script_run(
                    7,
                    simple_script(
                        name="第二个",
                        steps=[{"delay_s": 0, "action": "broadcast_news", "content": "y"}],
                    ),
                    handlers=recording_handlers(log),
                    session_factory=FakeSessionFactory(),
                )
            assert "正在运行剧本" in str(exc.value)
        finally:
            # ★ 收尾：中止那个后台任务，否则它会带着 5 秒的 sleep 悬在事件循环里
            #   （pytest 会在结束时警告 “Task was destroyed but it is pending”）。
            state.abort_requested = True
            for _ in range(50):
                await asyncio.sleep(0)
                if not state.is_running:
                    break

    @pytest.mark.asyncio
    async def test_can_start_again_after_finish(self):
        """跑完之后可以再启动（状态不是“永久占位”）。"""
        log: List[Dict[str, Any]] = []
        state = start_script_run(
            8,
            simple_script(steps=[{"delay_s": 0, "action": "broadcast_news", "content": "x"}]),
            handlers=recording_handlers(log),
            session_factory=FakeSessionFactory(),
        )
        for _ in range(50):
            await asyncio.sleep(0)
            if not state.is_running:
                break
        assert not state.is_running
        # 再启动一次不该报错
        state2 = start_script_run(
            8,
            simple_script(steps=[{"delay_s": 0, "action": "broadcast_news", "content": "y"}]),
            handlers=recording_handlers(log),
            session_factory=FakeSessionFactory(),
        )
        assert state2.channel_id == 8


# ===========================================================================
# E · 与导演端点共用强平实现（防两套口径）
# ===========================================================================
class TestSharesLiquidationImplementation:
    def test_script_handler_calls_shared_function(self):
        """★ 剧本的 force_liquidate 步骤必须调 `apply_force_liquidation`。

        这是 docs/09 S8（同一个动作两套实现）的直接防线：
        若有人图省事在剧本 handler 里自己写一遍强平，
        以后改强平口径（手续费/去向/广播字段）就会漏掉一条路径，
        而**两条路径都不报错**，只是行为不同。
        """
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1] / "app" / "api" / "director.py"
        ).read_text(encoding="utf-8")
        # handler 里必须调用共享函数
        handler_start = src.find("async def _h_force_liquidate(")
        assert handler_start > 0
        handler_body = src[handler_start : src.find("return {\n        \"set_price\"", handler_start)]
        assert "apply_force_liquidation(" in handler_body

    def test_endpoint_also_calls_shared_function(self):
        """导演强平端点也必须调同一个函数（两边一致）。"""
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1] / "app" / "api" / "director.py"
        ).read_text(encoding="utf-8")
        # 端点里应只有一次「真正的强平调用」（在共享函数内部）
        assert src.count("await liquidate(") == 1, (
            "强平调用应该只出现一次（在 apply_force_liquidation 里）——"
            "出现两次说明有人又写了一遍"
        )
        assert src.count("async def apply_force_liquidation(") == 1

    def test_shared_function_forces_and_scopes(self):
        """共享实现里 `force=True` 与 `channel_id` 都必须传（两个真实缺陷的修复）。

        ★★ 为什么会写成“剥掉注释与文档字符串再匹配”（这里又被坑了一次）：
          第一版直接断言 `"force=True" in body`，而**注入把 force=True 改成 force=False 时
          它仍然绿** —— 因为 `apply_force_liquidation` 的 docstring 里为了说明原因
          也写了“force=True”。子串匹配被自己的文档满足了。
          这与项目里反复踩到的「源码存在性断言必须先剥注释」是同一族。
          ⇒ 剥掉注释/文档串后再看**代码本身**怎么说。
        """
        import re
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1] / "app" / "api" / "director.py"
        ).read_text(encoding="utf-8")
        start = src.find("async def apply_force_liquidation(")
        body = src[start : src.find("async def force_liquidate(", start)]

        # 剥掉三引号文档串与行注释
        code = re.sub(r'"""[\s\S]*?"""', ' "" ', body)
        code = re.sub(r"'''[\s\S]*?'''", " '' ", code)
        code = re.sub(r"(?m)^\s*#.*$", "", code)

        assert "channel_id=channel.id" in code, "强平必须带 channel_id（否则用大厅钱平频道仓）"
        assert "force=True" in code, "强平必须 force=True（否则健康账号会“平 0 笔”）"
        assert "force=False" not in code, "不应存在 force=False"


# ===========================================================================
# F · 预置剧本
# ===========================================================================
class TestPresetScripts:
    def test_presets_pass_validation(self):
        """★ 预置剧本必须能通过服务层校验 —— 否则是「seed 时才炸」。"""
        from scripts.seed_scripts import PRESET_SCRIPTS

        assert len(PRESET_SCRIPTS) >= 3
        names = [s["name"] for s in PRESET_SCRIPTS]
        assert len(names) == len(set(names)), "剧本名不能重复"
        for preset in PRESET_SCRIPTS:
            steps = normalize_steps(preset["steps"])
            assert steps, f"{preset['name']} 没有有效步骤"
            # 剧本里不该写死用户名（环境相关）—— 只能 auto
            for step in steps:
                if step["action"] == "force_liquidate":
                    assert step["username"] == "auto", "预置剧本不许写死用户名"

    def test_presets_cover_the_documented_stories(self):
        from scripts.seed_scripts import PRESET_SCRIPTS

        names = {s["name"] for s in PRESET_SCRIPTS}
        assert "朋友爆仓转学" in names
        assert "主角做空被逼仓" in names
        assert "温和大盘波动" in names
