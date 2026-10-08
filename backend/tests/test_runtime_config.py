# 文件路径: backend/tests/test_runtime_config.py
# 用途: 运行时参数配置测试（P10）—— 事件间隔与分红接入 config.py 的正确性。
#
# 测试策略
# ------------------------------------------------------------------
#   全部是纯单元测试（不碰数据库、不起服务器）：
#   被测对象是「配置 → 玩法参数」这条链路，本身与 DB/Redis 无关。
#
# 【本文件的三组重点】
#   组 1  默认值必须与设计文档的规则一字不差
#         配置化的最大风险是「改着改着把规则值改错了」。这一组把
#         文字版 5.3 / 5.7 / 9.2 的每个数字钉死。
#
#   组 2  配置真的能改变行为（而不是「看起来能配」）
#         这是 P10 的核心验收点。特别注意 **A29 那个坑**：
#         dividend_task 的间隔原本在**模块导入时**求值，
#         即使配置改了也不会生效 —— 因此必须断言
#         「改配置 → 任务真的按新间隔跑」，而不只是断言「读到了配置」。
#
#   组 3  结构一致性守卫
#         配置项与引擎/规则表的**键集**必须同步；三份 .env.example
#         必须把已接入的参数都写上（避免「加了配置却没人知道」）。
#
# ★★ 为什么本文件**不用** monkeypatch.setenv + reset_settings_cache ★★
#   （这一条踩过坑，务必先读）
#   get_settings() 是 lru_cache 单例，而 app/core/config.py 在**导入时**就
#   创建了模块级单例 `settings`。既有的 tests/test_seed_data.py 等用例是这样
#   改配置的：`monkeypatch.setattr(settings, "SUPER_DIRECTOR_USERNAME", ...)`
#   —— 它们直接改**那个导入期对象**的属性，而 seed 脚本内部调 get_settings()
#   拿到的正是同一个对象，因此补丁可见。
#
#   一旦某个用例调了 reset_settings_cache()，缓存被清空，之后任何一次
#   get_settings() 都会**新建另一个 Settings 实例**并被缓存下来。
#   此时那个后建的实例与 `settings` 不再是同一对象 ——
#   于是 test_seed_data 的补丁全部失效（实测：4 个用例失败），
#   而失败信息完全看不出与「配置缓存」有关。
#
#   因此本文件改用**直接构造 + 定向替换 get_settings 绑定**的方式：
#     Settings(QUIZ_INTERVAL_S=42)  →  monkeypatch.setattr(模块, "get_settings", ...)
#   它把测试范围精确限制在被测模块内，不触碰全局缓存，
#   既测到了「配置 → 行为」的接线，也不会污染其它用例。
#   （pydantic-settings 的优先级：init kwargs > 环境变量 > .env 文件默认值，
#     所以构造时传的值一定生效。）
#
#   另：本文件不修改 conftest —— 曾试过加一个「每个用例前后清配置缓存」的
#   autouse 夹具，正是它把上面那 4 个用例搞挂的。教训已写在 docs/08 的 A31。

from __future__ import annotations

import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.core.config import Settings, get_settings

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent

#: 三份 .env 示例文件（都要与实际配置同步；本地 .env 不在版本控制内，故不检查）
ENV_EXAMPLE_FILES = (
    PROJECT_ROOT / ".env.example",
    PROJECT_ROOT / "backend.env.example",
    PROJECT_ROOT / "backend" / ".env.example",
)

#: 本轮接入 config.py 的全部环境变量名（P10）
WIRED_ENV_NAMES = (
    "QUIZ_INTERVAL_S",
    "MONTHLY_INTERVAL_S",
    "FINAL_INTERVAL_S",
    "ADAPTIVE_INTERVAL_S",
    "BLACKSWAN_CHECK_INTERVAL_S",
    "BLACKSWAN_PROB",
    "BLACKSWAN_COOLDOWN_S",
    "DIVIDEND_CLASS_ELITE_PCT",
    "DIVIDEND_CLASS_ELITE_INTERVAL_S",
    "DIVIDEND_CLASS_NORMAL_PCT",
    "DIVIDEND_CLASS_NORMAL_INTERVAL_S",
    "DIVIDEND_CLASS_POOR_PCT",
    "DIVIDEND_CLASS_POOR_INTERVAL_S",
    "DIVIDEND_PE_PCT",
    "DIVIDEND_PE_INTERVAL_S",
)


# ===========================================================================
# 工具
# ===========================================================================
def _patch_settings(monkeypatch, module: Any, **overrides: Any) -> Settings:
    """让 `module` 内的 get_settings() 返回一个带覆盖值的新配置对象。

    只替换**该模块**里的 `get_settings` 名字绑定（模块内是
    `from app.core.config import get_settings` 得到的独立引用），
    因此不会影响其它模块，也不动全局缓存（原因见文件头）。

    :return: 构造出的 Settings，便于用例直接断言字段
    """
    fresh = Settings(**overrides)
    monkeypatch.setattr(module, "get_settings", lambda: fresh)
    return fresh


# ===========================================================================
# 夹具
# ===========================================================================
@pytest.fixture(autouse=True)
def _fresh_event_state():
    """清空事件调度的一次性告警与计时状态（进程级）。"""
    from app.tasks.event_task import reset_event_state

    reset_event_state()
    yield
    reset_event_state()


# ===========================================================================
# 组 1：默认值与设计文档一致
# ===========================================================================
class TestDefaultsMatchDesignDoc:
    """验证目标：配置默认值就是设计文档里的规则值，一个不差。"""

    def test_event_intervals(self):
        """文字版 5.3：小测 150s / 月考 450s / 期末 900s / 适应性 1800s。"""
        settings = get_settings()
        assert settings.QUIZ_INTERVAL_S == 150
        assert settings.MONTHLY_INTERVAL_S == 450
        assert settings.FINAL_INTERVAL_S == 900
        assert settings.ADAPTIVE_INTERVAL_S == 1800

    def test_black_swan(self):
        """文字版 5.3：每 600s 掷骰、1% 概率、每小时最多一次（冷却 3600s）。"""
        settings = get_settings()
        assert settings.BLACKSWAN_CHECK_INTERVAL_S == 600
        assert settings.BLACKSWAN_PROB == pytest.approx(0.01)
        assert settings.BLACKSWAN_COOLDOWN_S == 3600

    def test_dividend_rules(self):
        """文字版 5.7 / 9.2：素养 5%/5min、平行 2.5%/5min、差班 1%/5min、体育 1%/10min。"""
        settings = get_settings()
        assert settings.DIVIDEND_CLASS_ELITE_PCT == pytest.approx(0.05)
        assert settings.DIVIDEND_CLASS_ELITE_INTERVAL_S == 300
        assert settings.DIVIDEND_CLASS_NORMAL_PCT == pytest.approx(0.025)
        assert settings.DIVIDEND_CLASS_NORMAL_INTERVAL_S == 300
        assert settings.DIVIDEND_CLASS_POOR_PCT == pytest.approx(0.01)
        assert settings.DIVIDEND_CLASS_POOR_INTERVAL_S == 300
        assert settings.DIVIDEND_PE_PCT == pytest.approx(0.01)
        assert settings.DIVIDEND_PE_INTERVAL_S == 600

    def test_defaults_agree_with_engine_and_rules_table(self):
        """三处默认值必须一致：config / 引擎常量 / 分红规则表。

        为什么会不一致：引擎包刻意不读配置（见 A25），
        所以它的默认值是**独立写死**的。一旦两边漂移，
        「不传参时用引擎默认」与「传了 app 配置」会得到两套规则。
        """
        from app.services.dividend import DIVIDEND_RULES
        from app.services.engine import (
            BLACK_SWAN_CHECK_INTERVAL_S,
            BLACK_SWAN_COOLDOWN_S,
            BLACK_SWAN_PROB,
            EVENT_INTERVALS_S,
        )

        settings = get_settings()

        assert EVENT_INTERVALS_S == {
            "quiz": settings.QUIZ_INTERVAL_S,
            "monthly": settings.MONTHLY_INTERVAL_S,
            "final": settings.FINAL_INTERVAL_S,
            "adaptive": settings.ADAPTIVE_INTERVAL_S,
        }
        assert BLACK_SWAN_CHECK_INTERVAL_S == settings.BLACKSWAN_CHECK_INTERVAL_S
        assert BLACK_SWAN_PROB == pytest.approx(settings.BLACKSWAN_PROB)
        assert BLACK_SWAN_COOLDOWN_S == settings.BLACKSWAN_COOLDOWN_S

        # 分红规则表的**数值**也应与配置默认值一致（避免两处漂移）
        assert DIVIDEND_RULES["CLS1"][0] == Decimal(str(settings.DIVIDEND_CLASS_ELITE_PCT))
        assert DIVIDEND_RULES["CLS1"][1] == settings.DIVIDEND_CLASS_ELITE_INTERVAL_S
        assert DIVIDEND_RULES["CLS5"][0] == Decimal(str(settings.DIVIDEND_CLASS_NORMAL_PCT))
        assert DIVIDEND_RULES["CLS5"][1] == settings.DIVIDEND_CLASS_NORMAL_INTERVAL_S
        assert DIVIDEND_RULES["CLS8"][0] == Decimal(str(settings.DIVIDEND_CLASS_POOR_PCT))
        assert DIVIDEND_RULES["CLS8"][1] == settings.DIVIDEND_CLASS_POOR_INTERVAL_S
        assert DIVIDEND_RULES["PE"][0] == Decimal(str(settings.DIVIDEND_PE_PCT))
        assert DIVIDEND_RULES["PE"][1] == settings.DIVIDEND_PE_INTERVAL_S


# ===========================================================================
# 组 2：配置真的能改变行为
# ===========================================================================
class TestConfigChangesBehavior:
    """验证目标：改配置后，玩法计算真的按新值走。"""

    def test_interval_follows_config(self, monkeypatch):
        """改 QUIZ_INTERVAL_S 后，_configured_intervals 立即反映新值。"""
        from app.tasks import event_task

        assert event_task._configured_intervals()["quiz"] == 150

        _patch_settings(monkeypatch, event_task, QUIZ_INTERVAL_S=42)
        assert event_task._configured_intervals()["quiz"] == 42

    def test_due_event_uses_configured_interval(self, monkeypatch):
        """到点判定按配置走：间隔调大后，同一时刻不再到点。"""
        from app.tasks import event_task

        now = 1_000_000_000
        # 让 quiz 在 200 秒前触发过
        event_task._state.ready = True
        event_task._state.last_fire = {"quiz": now - 200_000}
        event_task._state.last_black_swan_check = now  # 不让黑天鹅插进来

        # 默认 150s → 已经到点
        due, _check_at, _trigger = event_task._collect_due_events(now)
        assert "quiz" in due

        # 把间隔调成 9999s → 不再到点
        _patch_settings(monkeypatch, event_task, QUIZ_INTERVAL_S=9999)
        due2, _c2, _t2 = event_task._collect_due_events(now)
        assert "quiz" not in due2

    def test_black_swan_prob_follows_config(self, monkeypatch):
        """黑天鹅概率/冷却按配置注入（100% 概率必定触发）。"""
        from app.tasks import event_task

        now = 2_000_000_000
        event_task._state.ready = True
        event_task._state.last_fire = {}
        # 上次检查在 700s 前（默认 600s 检查周期 → 该掷骰子了）
        event_task._state.last_black_swan_check = now - 700_000
        event_task._state.last_black_swan_trigger = None

        _patch_settings(
            monkeypatch, event_task, BLACKSWAN_PROB=1.0, BLACKSWAN_COOLDOWN_S=1
        )

        due, _check_at, trigger = event_task._collect_due_events(now)
        assert "black_swan" in due
        assert trigger == now

    def test_black_swan_check_interval_follows_config(self, monkeypatch):
        """检查周期调大后，同一时刻不该再掷骰子。"""
        from app.tasks import event_task

        now = 2_000_000_000
        event_task._state.ready = True
        event_task._state.last_fire = {}
        event_task._state.last_black_swan_check = now - 700_000

        # 周期调成 10000s → 还没到掷骰时间
        _patch_settings(
            monkeypatch,
            event_task,
            BLACKSWAN_CHECK_INTERVAL_S=10_000,
            BLACKSWAN_PROB=1.0,
            BLACKSWAN_COOLDOWN_S=1,
        )
        due, _check_at, trigger = event_task._collect_due_events(now)
        assert "black_swan" not in due
        assert trigger is None

    def test_dividend_rate_follows_config(self, monkeypatch):
        """分红比例与间隔来自配置（不再是写死的规则表数值）。"""
        from app.services import dividend

        assert dividend.dividend_rate("CLS1") == Decimal("0.05")
        assert dividend.dividend_interval_s("PE") == 600

        _patch_settings(
            monkeypatch,
            dividend,
            DIVIDEND_CLASS_ELITE_PCT=0.20,
            DIVIDEND_PE_INTERVAL_S=60,
        )

        assert dividend.dividend_rate("CLS1") == Decimal("0.20")
        assert dividend.dividend_interval_s("PE") == 60

    def test_configured_pct_has_no_float_tail(self, monkeypatch):
        """0.025 这类值经 float 中转后不得出现二进制尾巴。

        用 Decimal(str(x)) 而不是 Decimal(x)：后者会把 0.025 变成
        0.025000000000000001387778780781445675529539585113525390625，
        乘到市值上就会在结算单里留下这样的尾巴。
        """
        from app.services import dividend

        _patch_settings(monkeypatch, dividend, DIVIDEND_CLASS_NORMAL_PCT=0.025)

        rate = dividend.dividend_rate("CLS5")
        assert rate == Decimal("0.025")
        assert str(rate) == "0.025", f"出现了浮点尾巴: {rate}"

    def test_dividend_task_intervals_are_runtime_not_import_time(self, monkeypatch):
        """**A29 的核心回归**：dividend_task 的间隔必须是运行期求值。

        这条用例专门防住那个坑：模块级常量在**导入时**求值，
        配置改了也不生效，而且日志里还显示旧值 —— 最难查的一类 bug。
        因此这里断言两件事：
          1) 改配置后，class_interval_s() / pe_interval_s() 返回新值
          2) 模块级常量 CLASS_INTERVAL_S / PE_INTERVAL_S **不会**跟着变
             （它是「导入时刻的快照」，本来就该是死的；调度逻辑不得使用它）
        """
        from app.services import dividend
        from app.tasks import dividend_task

        assert dividend_task.class_interval_s() == 300
        assert dividend_task.pe_interval_s() == 600

        _patch_settings(
            monkeypatch,
            dividend,
            DIVIDEND_CLASS_ELITE_INTERVAL_S=7,
            DIVIDEND_CLASS_NORMAL_INTERVAL_S=7,
            DIVIDEND_CLASS_POOR_INTERVAL_S=7,
            DIVIDEND_PE_INTERVAL_S=9,
        )

        assert dividend_task.class_interval_s() == 7
        assert dividend_task.pe_interval_s() == 9

        # 快照常量不随配置变化 —— 正因如此，调度逻辑必须用函数而不是它
        assert dividend_task.CLASS_INTERVAL_S == 300
        assert dividend_task.PE_INTERVAL_S == 600

    async def test_dividend_task_honours_configured_interval(self, monkeypatch):
        """改配置后，分红任务真的按新间隔跑（而不是只「读到了」配置）。

        做法：把班级间隔改成 60s，并把上次班级分红时间拨到 61 秒前，
        然后断言本轮确实触发了班级分红。
        （DB 写入被 monkeypatch 掉：本用例验的是调度节流，不是分红算法。）
        """
        from app.services import dividend
        from app.tasks import dividend_task

        async def _no_db(*_args: Any, **_kwargs: Any) -> None:
            """替掉 run_db_task：本用例不关心落库，只关心「有没有触发」。

            返回 None 恰好等于 run_db_task 在「DB 不可用」时的返回值，
            因此任务会把它记为 db_skipped —— 这正是我们要的「触发了但没落库」。
            """
            return None

        monkeypatch.setattr(dividend_task, "run_db_task", _no_db)
        _patch_settings(
            monkeypatch,
            dividend,
            DIVIDEND_CLASS_ELITE_INTERVAL_S=60,
            DIVIDEND_CLASS_NORMAL_INTERVAL_S=60,
            DIVIDEND_CLASS_POOR_INTERVAL_S=60,
        )

        # 先跑一轮让状态初始化（首次运行只对齐计时基准，不分红）
        first = await dividend_task.run_dividend_task()
        assert first.ran_class is False
        assert first.ran_pe is False

        # 把班级基准拨到 61 秒前：按 60s 配置，本轮应当触发
        dividend_task._state.last_class_ms = dividend_task._state.last_class_ms - 61_000
        second = await dividend_task.run_dividend_task()
        assert second.ran_class is True, "配置的 60s 间隔没有生效"
        # 体育仍是 600s，不该触发
        assert second.ran_pe is False

    async def test_dividend_task_does_not_trigger_when_interval_large(self, monkeypatch):
        """对照组：间隔调大后不应触发（证明上一条不是「总是 True」）。"""
        from app.services import dividend
        from app.tasks import dividend_task

        async def _no_db(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(dividend_task, "run_db_task", _no_db)
        _patch_settings(
            monkeypatch,
            dividend,
            DIVIDEND_CLASS_ELITE_INTERVAL_S=100_000,
            DIVIDEND_CLASS_NORMAL_INTERVAL_S=100_000,
            DIVIDEND_CLASS_POOR_INTERVAL_S=100_000,
        )

        await dividend_task.run_dividend_task()
        dividend_task._state.last_class_ms -= 61_000
        stats = await dividend_task.run_dividend_task()
        assert stats.ran_class is False


# ===========================================================================
# 组 3：非法配置必须被挡住
# ===========================================================================
class TestValidation:
    """验证目标：非法值在构造 Settings 时就报错，而不是运行时出怪结果。"""

    @pytest.mark.parametrize(
        "name,value",
        [
            ("QUIZ_INTERVAL_S", 0),
            ("QUIZ_INTERVAL_S", -5),
            ("MONTHLY_INTERVAL_S", 0),
            ("FINAL_INTERVAL_S", 0),
            ("ADAPTIVE_INTERVAL_S", -1),
            ("BLACKSWAN_CHECK_INTERVAL_S", 0),
            ("BLACKSWAN_COOLDOWN_S", 0),
            ("DIVIDEND_PE_INTERVAL_S", 0),
            ("DIVIDEND_CLASS_ELITE_INTERVAL_S", -100),
        ],
    )
    def test_non_positive_intervals_rejected(self, name, value):
        """间隔必须为正数（gt=0）。"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            Settings(**{name: value})

    @pytest.mark.parametrize(
        "name,value",
        [
            ("BLACKSWAN_PROB", 1.5),
            ("BLACKSWAN_PROB", -0.1),
            ("DIVIDEND_CLASS_ELITE_PCT", 2),
            ("DIVIDEND_PE_PCT", -1),
        ],
    )
    def test_out_of_range_ratios_rejected(self, name, value):
        """比例必须落在 0~1（ge=0, le=1）。"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            Settings(**{name: value})

    def test_boundary_values_accepted(self):
        """边界值合法：比例 0 与 1 都允许，间隔 1 秒允许。"""
        settings = Settings(
            BLACKSWAN_PROB=0,
            DIVIDEND_CLASS_ELITE_PCT=1,
            QUIZ_INTERVAL_S=1,
        )
        assert settings.BLACKSWAN_PROB == 0
        assert settings.DIVIDEND_CLASS_ELITE_PCT == 1
        assert settings.QUIZ_INTERVAL_S == 1

    def test_string_env_style_values_are_coerced(self):
        """从环境变量进来的是字符串，必须能被正确转换（0.05 → float）。"""
        settings = Settings(DIVIDEND_CLASS_ELITE_PCT="0.05", QUIZ_INTERVAL_S="150")
        assert settings.DIVIDEND_CLASS_ELITE_PCT == pytest.approx(0.05)
        assert settings.QUIZ_INTERVAL_S == 150


# ===========================================================================
# 组 4：结构一致性守卫
# ===========================================================================
class TestStructureGuards:
    """验证目标：配置、引擎、规则表、文档四者不会各自漂移。"""

    def test_configured_keys_match_engine_keys(self):
        """配置组装出的键集必须与引擎声明的键集完全一致。

        若以后在引擎里加了新事件类型却忘记加配置项，
        `_configured_intervals()` 会直接抛 RuntimeError —— 这里把它钉住。
        """
        from app.services.engine import EVENT_INTERVALS_S
        from app.tasks.event_task import _configured_intervals

        assert set(_configured_intervals()) == set(EVENT_INTERVALS_S)

    def test_dividend_keys_match_rules_table(self):
        """分红配置项与规则表的键集必须一致。"""
        from app.services.dividend import DIVIDEND_RULES, dividend_interval_s, dividend_rate

        expected = {"CLS1", "CLS5", "CLS8", "PE"}
        assert set(DIVIDEND_RULES) == expected
        # 每个品种都能取到配置值（取不到会 KeyError）
        for symbol in expected:
            assert dividend_rate(symbol) >= 0
            assert dividend_interval_s(symbol) > 0

    def test_dividend_unknown_symbol_raises(self):
        """不派分红的品种仍应抛 KeyError（语义未变）。"""
        from app.services.dividend import dividend_interval_s, dividend_rate

        with pytest.raises(KeyError):
            dividend_rate("MAT")
        with pytest.raises(KeyError):
            dividend_interval_s("MAT")

    def test_dividend_reports_mismatch_instead_of_silent_skip(self, monkeypatch):
        """规则表与配置不同步时，必须报错而不是静默漏算一个品种。"""
        from app.services import dividend

        # 伪造一个多出来的品种：配置里没有它 → 应该报错
        monkeypatch.setitem(dividend.DIVIDEND_RULES, "GHOST", (Decimal("0.01"), 300))

        with pytest.raises(RuntimeError, match="不同步"):
            dividend.dividend_rate("CLS1")

    @pytest.mark.parametrize("env_file", ENV_EXAMPLE_FILES, ids=lambda p: p.name)
    def test_env_examples_document_all_wired_params(self, env_file):
        """三份 .env.example 都必须写上已接入的参数。

        为什么值得测：把参数接进 config.py 却忘了写进 .env.example，
        运维就永远不知道哪些能调 —— 这个功能等于没做。
        """
        assert env_file.exists(), f"缺少 {env_file}"
        content = env_file.read_text(encoding="utf-8")

        missing = [name for name in WIRED_ENV_NAMES if f"{name}=" not in content]
        assert not missing, f"{env_file.name} 缺少参数: {missing}"

    @pytest.mark.parametrize("env_file", ENV_EXAMPLE_FILES, ids=lambda p: p.name)
    def test_env_examples_do_not_claim_wired_params_are_reserved(self, env_file):
        """已接入的参数不能还挂在「预留参数」标题下面。

        否则读者会以为「写了也不生效」，从而不敢调 —— 与上一条同等重要。
        """
        content = env_file.read_text(encoding="utf-8")
        assert "事件与分红" in content, f"{env_file.name} 没有「事件与分红」说明段"

        # 找到「预留」标题的位置，断言已接入参数不出现在它之后
        reserved_index = content.find("其余预留参数")
        if reserved_index < 0:
            reserved_index = content.find("预留参数")
        assert reserved_index > 0, f"{env_file.name} 缺少预留参数说明"

        tail = content[reserved_index:]
        leaked = [name for name in WIRED_ENV_NAMES if f"{name}=" in tail]
        assert not leaked, f"{env_file.name} 把已接入参数仍列在预留区: {leaked}"


    @pytest.mark.parametrize("env_file", ENV_EXAMPLE_FILES, ids=lambda p: p.name)
    def test_env_examples_do_not_advertise_ws_prefix(self, env_file):
        """**不得把 `WS_PREFIX` 当成可配项写进 .env.example**（它不接入路由）。

        背景（本轮核对结论）：
          · `API_PREFIX` 是**真接入**的 —— main.py 用 `include_router(prefix=settings.API_PREFIX)`
            拼到所有 REST 路由上，改它就能整体换前缀 → 应当在文档里 advertise。
          · `WS_PREFIX` **不接入路由** —— 三个 WS 端点路径是硬编码字面量
            （ws/game.py 的 `@router.websocket("/ws/game")`），main.py 对 ws 路由不加 prefix。
            它只被用来拼启动日志的展示文本，因此改成 `/socket` 会让**日志说谎**
            （端点实际仍在 /ws/game），比不改还糟。
        这就是典型的「假配置」：写了、看着能配、改了不生效（甚至误导）。
        所以把它从三份示例文件里移除，并用这条用例钉住，防止以后又被加回来。
        """
        content = env_file.read_text(encoding="utf-8")

        assert "WS_PREFIX=" not in content, (
            f"{env_file.name} 又把 WS_PREFIX 当成可配项了 —— 它不参与路由注册，"
            "改了只会让启动日志与实际端点不一致（详见 config.py 的说明）"
        )
        assert "前缀由 WS_PREFIX 控制" not in content, (
            f"{env_file.name} 残留了「前缀由 WS_PREFIX 控制」这类错误说明"
        )
        # 反向确认：真接入的 API_PREFIX 必须保留在文档里
        assert "API_PREFIX=" in content, f"{env_file.name} 缺少真接入的 API_PREFIX"


# ===========================================================================
# 组 5：引擎侧「依赖注入」的契约
# ===========================================================================
class TestEngineInjection:
    """验证目标：引擎通过可选入参接受配置，且默认行为不变。

    这一组同时守护「引擎只依赖标准库」这条不变量：
    engine 包不得 import config，因此配置只能靠入参传进去。
    """

    def test_engine_package_does_not_import_config(self):
        """**架构不变量**：engine 包（含子模块）不得 import app.core.config。

        这条不能用「运行时没报错」来验证 —— pydantic 装着就能 import 成功，
        但引擎会因此失去「纯计算单元」的性质（行为依赖进程环境、
        且失去脱离应用做单测的能力）。所以在源码层面做静态检查。

        ⚠️ 必须用 **AST** 而不是子串匹配：
           源码注释里就写着「这里不能 import app.core.config」这句话，
           子串匹配会把它当成真的导入而误报（实测踩到）。
           只有真正的 import 语句 / 标识符引用才算违规。
        """
        import ast

        engine_dir = BACKEND_ROOT / "app" / "services" / "engine"
        offenders: List[str] = []

        for path in sorted(engine_dir.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "app.core.config" or alias.name.startswith(
                            "app.core.config."
                        ):
                            offenders.append(f"{path.name}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    if module == "app.core.config" or module.startswith("app.core.config."):
                        offenders.append(f"{path.name}: from {module} import ...")
                elif isinstance(node, ast.Name) and node.id == "get_settings":
                    offenders.append(f"{path.name}: 引用了 get_settings")

        assert not offenders, (
            f"engine 包不得依赖配置模块（应改为可选入参注入，见 docs/08 的 A25）：{offenders}"
        )

    def test_rolling_black_swan_default_matches_module_constant(self):
        """不传参时用模块默认值（既有调用方行为不变）。"""
        from unittest.mock import patch

        from app.services.engine import events as events_module

        with patch.object(events_module.random, "random", return_value=0.005):
            # 0.005 < 0.01 → 触发
            assert events_module.roll_black_swan(None, 1_000_000) is True

        with patch.object(events_module.random, "random", return_value=0.5):
            # 0.5 > 0.01 → 不触发
            assert events_module.roll_black_swan(None, 1_000_000) is False

    def test_rolling_black_swan_accepts_injected_prob(self):
        """注入概率生效：prob=1.0 必触发，prob=0.0 必不触发。"""
        from app.services.engine import roll_black_swan

        assert roll_black_swan(None, 1_000_000, prob=1.0) is True
        assert roll_black_swan(None, 1_000_000, prob=0.0) is False

    def test_rolling_black_swan_accepts_injected_cooldown(self):
        """注入冷却生效：距上次 100s，冷却 50s → 放行；冷却 500s → 否决。"""
        from app.services.engine import roll_black_swan

        now = 1_000_000_000
        last = now - 100_000  # 100 秒前

        assert roll_black_swan(last, now, prob=1.0, cooldown_s=50) is True
        assert roll_black_swan(last, now, prob=1.0, cooldown_s=500) is False

    def test_positional_call_still_works(self):
        """两个位置参数的老调用方式必须继续可用（兼容性）。"""
        from unittest.mock import patch

        from app.services.engine import events as events_module

        with patch.object(events_module.random, "random", return_value=0.0):
            assert events_module.roll_black_swan(None, 1_000_000) is True


# ===========================================================================
# 组 6：配置偏小时的告警
# ===========================================================================
class TestSmallIntervalWarning:
    """验证目标：间隔配得比调度唤醒周期还小时，必须醒目提示（且只提示一次）。"""

    def test_warns_when_interval_smaller_than_wake_cycle(self, monkeypatch, caplog):
        """最小间隔 < 唤醒周期 → 打一条 WARNING。"""
        from app.tasks import event_task

        _patch_settings(monkeypatch, event_task, QUIZ_INTERVAL_S=5)

        with caplog.at_level(logging.WARNING, logger="app.tasks.event_task"):
            event_task._configured_intervals()

        assert any("事件间隔配置偏小" in r.getMessage() for r in caplog.records), (
            "间隔小于唤醒周期时必须告警，否则事件会静默晚触发"
        )

    def test_warning_fires_only_once(self, monkeypatch, caplog):
        """重复调用只告警一次（避免每 60 秒刷一行把真问题洗掉）。"""
        from app.tasks import event_task

        _patch_settings(monkeypatch, event_task, QUIZ_INTERVAL_S=5)

        with caplog.at_level(logging.WARNING, logger="app.tasks.event_task"):
            event_task._configured_intervals()
            event_task._configured_intervals()
            event_task._configured_intervals()

        hits = [r for r in caplog.records if "事件间隔配置偏小" in r.getMessage()]
        assert len(hits) == 1, f"应只告警一次，实际 {len(hits)} 次"

    def test_no_warning_for_normal_intervals(self, caplog):
        """默认配置（最小 150s > 60s）不应告警。"""
        from app.tasks import event_task

        with caplog.at_level(logging.WARNING, logger="app.tasks.event_task"):
            event_task._configured_intervals()

        assert not [r for r in caplog.records if "事件间隔配置偏小" in r.getMessage()]

    def test_reset_rearms_the_warning(self, monkeypatch, caplog):
        """reset_event_state() 后告警标记复位（否则后续用例收不到告警）。"""
        from app.tasks import event_task

        _patch_settings(monkeypatch, event_task, QUIZ_INTERVAL_S=5)

        with caplog.at_level(logging.WARNING, logger="app.tasks.event_task"):
            event_task._configured_intervals()
        assert len([r for r in caplog.records if "事件间隔配置偏小" in r.getMessage()]) == 1

        event_task.reset_event_state()
        caplog.clear()

        with caplog.at_level(logging.WARNING, logger="app.tasks.event_task"):
            event_task._configured_intervals()
        assert len([r for r in caplog.records if "事件间隔配置偏小" in r.getMessage()]) == 1, (
            "重置后应能再次告警"
        )


# ===========================================================================
# 组 7：初始化与异常吞并
# ===========================================================================
class TestFirstRunAndErrorHandling:
    """验证目标：初始化按配置键集建基准；配置异常不得打挂调度器。"""

    async def test_first_run_uses_configured_keys(self):
        """首次运行后，state.last_fire 的键集等于配置键集。

        若初始化用引擎默认键集、而到点判定用配置键集，两者一旦不同
        （例如以后新增事件类型），就会出现「某些事件永远不到点」——
        表现为事件静默消失，极难排查。
        """
        from app.tasks import event_task

        result = await event_task.run_event_check()
        assert result is None, "首次运行只对齐基准，不应触发事件"
        assert set(event_task._state.last_fire) == set(event_task._configured_intervals())
        assert event_task._state.ready is True

    async def test_event_check_never_raises_on_bad_sync(self, monkeypatch):
        """配置与引擎键集不同步时，不应把异常抛给调度器。

        `_configured_intervals()` 会主动报错（设计意图：宁可炸也不要错算），
        但 `run_event_check` 必须捕获它 —— 否则调度器每 60 秒记一次 ERROR 堆栈。
        """
        from app.tasks import event_task

        def _boom() -> Dict[str, int]:
            raise RuntimeError("模拟配置与引擎不同步")

        monkeypatch.setattr(event_task, "_configured_intervals", _boom)

        result = await event_task.run_event_check()
        assert result is None, "异常应被吞掉并记录，而不是抛给调度器"

    def test_configured_intervals_raises_on_key_mismatch(self, monkeypatch):
        """键集不同步时，_configured_intervals 必须抛 RuntimeError。"""
        from app.tasks import event_task

        monkeypatch.setattr(event_task, "EVENT_INTERVALS_S", {"quiz": 150, "ghost": 1})

        with pytest.raises(RuntimeError, match="不同步"):
            event_task._configured_intervals()


# ===========================================================================
# 组 8：调度器唤醒周期与配置的衔接
# ===========================================================================
class TestSchedulerLink:
    """验证目标：event_task 能拿到调度器唤醒周期，且不引入循环导入。"""

    def test_wake_interval_is_readable(self):
        """能读到调度器唤醒周期。"""
        from app.tasks.event_task import _scheduler_wake_interval_s
        from app.tasks.scheduler import EVENT_CHECK_INTERVAL_S

        assert _scheduler_wake_interval_s() == EVENT_CHECK_INTERVAL_S

    def test_no_circular_import(self):
        """event_task 不得在**模块顶层** import scheduler（否则循环导入）。

        为什么专门测：本模块曾把 `from app.tasks.scheduler import ...` 写在
        event_task 顶层，而 scheduler 顶层又 import event_task ——
        形成循环导入。它的恶劣之处是「看运气」：先导入 scheduler 时恰好能过，
        先导入 event_task 就会炸。

        ⚠️ 不用「pop sys.modules 再重新 import」来测：那会造出**新的模块对象**，
           而其它模块仍持有旧对象的引用（调度器的作业注册表等进程级状态
           会因此分裂），给后续用例埋下随机失败。改为对源码做 AST 检查——
           只看 tree.body（模块顶层语句），函数体内的延迟导入不算违规。
        """
        import ast

        path = BACKEND_ROOT / "app" / "tasks" / "event_task.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and (node.module or "") == "app.tasks.scheduler":
                pytest.fail(
                    "event_task 在顶层 import scheduler 会形成循环导入"
                    "（scheduler 顶层 import event_task），应改为函数内延迟导入"
                )
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "app.tasks.scheduler":
                        pytest.fail("event_task 在顶层 import scheduler 会形成循环导入")

        # 同时确认延迟导入仍然存在（别把它删了就当成「修好了」）
        source = path.read_text(encoding="utf-8")
        assert "from app.tasks.scheduler import EVENT_CHECK_INTERVAL_S" in source, (
            "延迟导入不见了：唤醒周期又变成了硬编码数字"
        )
