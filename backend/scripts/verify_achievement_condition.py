# 文件路径: backend/scripts/verify_achievement_condition.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验「成就解锁条件中文翻译」这一模块。
#
# 为什么是独立脚本而不是 pytest 用例
# ------------------------------------------------------------------
#   本项目当前的约定：这一轮**不跑 pytest**（用户明确要求），
#   改用「独立脚本 + 静态/AST 校验 + 真实构建 + 产物级校验」。
#   因此这里把该模块要验的东西全部塞进一个可直接运行的脚本里，
#   并且**退出码即为结论**（0 = 全过，1 = 有失败），可以被任何 CI 直接消费。
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_achievement_condition.py
#   # 或
#   python -m scripts.verify_achievement_condition
#
# 验什么（六段）
# ------------------------------------------------------------------
#   A 覆盖度：constants 的 34 个 trigger.type ↔ 翻译表**一一对应**（多/少都算错）
#   B 42 条成就：逐条给出**期望文案**并比对（任何一条走兜底都会变红）
#   C 34 个 type：用合成 trigger 逐条验（含参数缺失时的默认值口径）
#   D 兜底：未知 type / 畸形 trigger → 「达成特定条件」，**一律不抛异常**
#   E 隐藏 × 解锁 四种组合：condition_text_for 的规则
#   F 源码接线：schema / api / 前端类型 / 前端组件真的用上了这个字段（AST + 剥注释文本）
#
# 【为什么 F 段要做「接线」校验】
#   这个项目反复踩过「数据在写、只缺出口」（docs/09 S2）：后端算好了、
#   接口也返回了，但前端从来没人读 —— 界面上什么都看不到，也没有任何报错。
#   因此「后端有这个字段」必须与「前端真的在用它」一起被钉住。

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 让 `python scripts/verify_achievement_condition.py` 与 `python -m scripts.xxx` 都能跑。
BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    try:
        has_app = (_candidate / "app").is_dir()
    except OSError:  # pragma: no cover - 极端路径权限问题
        has_app = False
    if has_app and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

try:
    from app.constants import (
        ACHIEVEMENTS,
        ACHIEVEMENT_TRIGGER_TYPES,
        HIDDEN_ACHIEVEMENT_CODES,
        HIDDEN_ACHIEVEMENT_COUNT,
    )
    from app.services.achievement_condition import (
        CONDITION_FALLBACK_TEXT,
        _DESCRIBERS,
        condition_text_for,
        describe_condition,
    )
except ModuleNotFoundError as exc:  # pragma: no cover - 只在跑错目录时触发
    print(
        "\n❌ 找不到 app 包（请在 backend/ 目录下执行，或用 "
        "`python -m scripts.verify_achievement_condition`）\n"
        f"   当前工作目录：{Path.cwd()}\n"
        f"   脚本位置    ：{Path(__file__).resolve()}\n"
        f"   原始错误    ：{exc}\n",
        file=sys.stderr,
    )
    raise SystemExit(2)

PROJECT_ROOT = BACKEND_ROOT.parent

# ===========================================================================
# 控制台编码：强制 UTF-8
# ---------------------------------------------------------------------------
# ★ Windows 默认代码页是 GBK，而本脚本的输出全是中文（还有 ↔ 这种 GBK 里没有的字符）。
#   不强制的话会直接 `UnicodeEncodeError: 'gbk' codec can't encode character '\u2194'`
#   —— 脚本挂在“打印标题”那一步，一条断言都没跑，看起来像“测试崩了”。
#   这与前端 run-all-tests.mjs 里强制 PYTHONIOENCODING 是同一个理由
#   （那边的原话：乱码会把失败变成好消息）。
# ===========================================================================
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):  # pragma: no cover - 极老解释器 / 非文本流
        pass

# ===========================================================================
# 检查框架
# ===========================================================================
CHECKS: List[Tuple[bool, str, str]] = []


def check(ok: bool, label: str, extra: str = "") -> bool:
    CHECKS.append((bool(ok), label, extra))
    print(f"  {'✅' if ok else '❌'} {label}" + (f" — {extra}" if extra else ""))
    return bool(ok)


def section(title: str) -> None:
    print()
    print("=" * 88)
    print(title)
    print("=" * 88)


# ===========================================================================
# B 段的基准：42 条成就 → 期望文案
# ---------------------------------------------------------------------------
# ★ 这张表是**手写**的期望值（不是从被测代码里推出来的）。
#   如果直接拿 describe_condition 的输出当期望，那这条用例永远绿 —— 典型的假证。
# ===========================================================================
EXPECTED_BY_CODE: Dict[str, str] = {
    # ---------- 新手村 ----------
    "first_liquidation": "第一次爆仓时解锁",
    "first_loan": "第一次借款时解锁",
    "first_negative": "资产第一次变为负数时解锁",
    "first_rooftop": "第一次上天台时解锁",
    "first_big_loss": "单笔亏损达到 50%时解锁",
    # ---------- 资金 ----------
    "double": "资产翻倍时解锁",
    "overnight_rich": "单笔盈利达到 100%时解锁",
    "overnight_poor": "单笔亏损达到 100%时解锁",
    "back_to_zero": "资产归零时解锁",
    "on_wind": "单日盈利达到 500%时解锁",
    "big_victim": "单日亏损达到 500%时解锁",
    # ---------- 连续 ----------
    "ten_wins": "连续盈利 10 次时解锁",
    "ten_losses": "连续亏损 10 次时解锁",
    "twenty_losses": "连续亏损 20 次时解锁",
    "broken": "单笔亏损达到 50%后继续交易时解锁",
    "thank_you": "爆仓后 1 分钟内再次开仓时解锁",
    # ---------- 布吉天台 ----------
    "spring_forever": "连续三次重置后都选择留在深圳实验时解锁",
    "buji_person": "连续三次重置后都前往布吉中学时解锁",
    "fuck_dealer": "连续三次重置后都上天台时解锁",
    # ---------- 杠杆 ----------
    "small_gamble": "使用 10 倍杠杆时解锁",
    "big_gamble": "使用 100 倍杠杆时解锁",
    "all_in": "使用 1000 倍杠杆时解锁",
    "leverage_win": "使用 1000 倍杠杆且盈利时解锁",
    "leverage_lose": "使用 1000 倍杠杆且亏损时解锁",
    # ---------- 贷款 ----------
    "loan_advanced": "单笔贷款超过 10 万时解锁",
    "one_hour_limit": "借款后 1 小时内还清时解锁",
    "interest_snowball": "利息超过本金时解锁",
    "rooftop_advanced": "第 5 次上天台时解锁",
    "sorry_family": "单笔贷款超过 10 万时解锁",
    # ---------- 隐藏 ----------
    "thank_you_market": "连续 3 次卖在最低点时解锁",
    "reverse_indicator": "连续 3 次买在最高点时解锁",
    "stable_loss": "连续 10 次金额相近的亏损时解锁",
    "zen_trade": "连续 1 小时不交易时解锁",
    "liver_king": "连续交易 4 小时时解锁",
    "night_owl": "在凌晨 2~5 点交易时解锁",
    "reinstall": "重置账号 5 次时解锁",
    "not_convinced": "爆仓后 10 分钟内再次爆仓时解锁",
    # ---------- 拍摄彩蛋 ----------
    "director_son": "被导演强平 3 次时解锁",
    "director_abandoned": "被导演强平 10 次时解锁",
    "insert_victim": "被导演插针导致爆仓时解锁",
    "news_victim": "根据新闻交易后亏损时解锁",
    "reverse_news": "根据新闻反向交易后盈利时解锁",
    # ---------- 赛博量化（A303，12 条）----------
    # ★ 这 12 条是**手写**的期望值（同一口径：不从被测代码反推）
    "cyber_worker": "单个策略消耗算力超过 10000 点且累计亏损时解锁",
    "reverse_money_printer": "单个策略消耗算力超过 5000 点且算力花得比赚得多时解锁",
    "cyber_traitor": "单个策略消耗算力超过 5000 点、但累计盈亏几乎为 0（不赔不赚）时解锁",
    "artificial_idiot": "策略仓爆仓时解锁",
    "cyber_pawn": "策略因算力不足而停工，此时池子余额不足 100 点时解锁",
    "cyber_kurumi": "策略仓爆仓时，且主账户余额不低于 10 万时解锁",
    "passive_income": "单个策略连续运行超过 24 小时时解锁",
    "full_stack_leek": "T1、T2、T3 引擎都创建过策略且各自运行超过 1 分钟时解锁",
    "firepower_anxiety": "单次给策略池入金超过 100 万点时解锁",
    "flesh_buji_cyber_shenzhen": (
        "主账户离开鹏城实验（布吉）或上天台时，仍有策略在运行且盈利解锁"
    ),
    "top_hedge": "手动仓与策略仓方向相反、且两边同时亏损时解锁",
    "foreseen": "黑天鹅事件触发前 1 分钟内手动暂停策略时解锁",
}

# ===========================================================================
# C 段的基准：34 个 type → 合成 trigger → 期望文案
# ---------------------------------------------------------------------------
# 与 `services/achievement.py` 的 TRIGGER_EVENTS 键**一一对应**（34 个）。
# ===========================================================================
EXPECTED_BY_TYPE: Dict[str, Tuple[Dict[str, Any], str]] = {
    "liquidation": ({"type": "liquidation", "count": 1}, "第一次爆仓时解锁"),
    "rooftop": ({"type": "rooftop", "count": 1}, "第一次上天台时解锁"),
    "liquidation_within": (
        {"type": "liquidation_within", "seconds": 600},
        "爆仓后 10 分钟内再次爆仓时解锁",
    ),
    "director_liquidate": (
        {"type": "director_liquidate", "count": 3},
        "被导演强平 3 次时解锁",
    ),
    "insert_liquidation": ({"type": "insert_liquidation"}, "被导演插针导致爆仓时解锁"),
    "loan": ({"type": "loan", "value": 100000}, "单笔贷款超过 10 万时解锁"),
    "loan_repay_within": (
        {"type": "loan_repay_within", "value": 3600},
        "借款后 1 小时内还清时解锁",
    ),
    "interest_over_principal": ({"type": "interest_over_principal"}, "利息超过本金时解锁"),
    "negative": ({"type": "negative", "count": 1}, "资产第一次变为负数时解锁"),
    "balance_double": ({"type": "balance_double"}, "资产翻倍时解锁"),
    "balance_zero": ({"type": "balance_zero"}, "资产归零时解锁"),
    "profit_pct": ({"type": "profit_pct", "value": 1.0}, "单笔盈利达到 100%时解锁"),
    "loss_pct": ({"type": "loss_pct", "value": 0.5}, "单笔亏损达到 50%时解锁"),
    "daily_profit_pct": (
        {"type": "daily_profit_pct", "value": 5.0},
        "单日盈利达到 500%时解锁",
    ),
    "daily_loss_pct": ({"type": "daily_loss_pct", "value": 5.0}, "单日亏损达到 500%时解锁"),
    "win_streak": ({"type": "win_streak", "count": 10}, "连续盈利 10 次时解锁"),
    "loss_streak": ({"type": "loss_streak", "count": 20}, "连续亏损 20 次时解锁"),
    "loss_pct_continue": (
        {"type": "loss_pct_continue", "value": 0.5},
        "单笔亏损达到 50%后继续交易时解锁",
    ),
    "reopen_within": (
        {"type": "reopen_within", "seconds": 60},
        "爆仓后 1 分钟内再次开仓时解锁",
    ),
    "reset": ({"type": "reset", "count": 5}, "重置账号 5 次时解锁"),
    "reset_3_no_buji_no_rooftop": (
        {"type": "reset_3_no_buji_no_rooftop"},
        "连续三次重置后都选择留在深圳实验时解锁",
    ),
    "reset_3_all_buji": (
        {"type": "reset_3_all_buji"},
        "连续三次重置后都前往布吉中学时解锁",
    ),
    "reset_3_all_rooftop": (
        {"type": "reset_3_all_rooftop"},
        "连续三次重置后都上天台时解锁",
    ),
    "leverage": ({"type": "leverage", "value": 1000}, "使用 1000 倍杠杆时解锁"),
    "leverage_win": (
        {"type": "leverage_win", "value": 1000},
        "使用 1000 倍杠杆且盈利时解锁",
    ),
    "leverage_loss": (
        {"type": "leverage_loss", "value": 1000},
        "使用 1000 倍杠杆且亏损时解锁",
    ),
    "sell_lowest_3": ({"type": "sell_lowest_3"}, "连续 3 次卖在最低点时解锁"),
    "buy_highest_3": ({"type": "buy_highest_3"}, "连续 3 次买在最高点时解锁"),
    "stable_loss_10": ({"type": "stable_loss_10"}, "连续 10 次金额相近的亏损时解锁"),
    "no_trade_1h": ({"type": "no_trade_1h"}, "连续 1 小时不交易时解锁"),
    "trade_4h": ({"type": "trade_4h"}, "连续交易 4 小时时解锁"),
    "trade_2_5am": ({"type": "trade_2_5am"}, "在凌晨 2~5 点交易时解锁"),
    "news_loss": ({"type": "news_loss"}, "根据新闻交易后亏损时解锁"),
    "news_reverse_win": ({"type": "news_reverse_win"}, "根据新闻反向交易后盈利时解锁"),
    # ---- AI 量化（A303）----
    # ★ 注意 #1/#2/#3 只占一条（它们共用 `strategy_ai_cost_vs_pnl`）：
    #   这张表的键是 **type**，所以这里必须与白名单严格一一对应（8 条）。
    #   三条不同 mode 的文案由 B 段（逐成就）覆盖。
    "strategy_ai_cost_vs_pnl": (
        {"type": "strategy_ai_cost_vs_pnl", "mode": "negative", "min_cost": 10000},
        "单个策略消耗算力超过 10000 点且累计亏损时解锁",
    ),
    "strategy_status": (
        {"type": "strategy_status", "status": "liquidated"},
        "策略仓爆仓时解锁",
    ),
    "strategy_running_hours": (
        {"type": "strategy_running_hours", "hours": 24},
        "单个策略连续运行超过 24 小时时解锁",
    ),
    "strategy_all_tiers": (
        {"type": "strategy_all_tiers", "tiers": ["T1", "T2", "T3"], "min_seconds": 60},
        "T1、T2、T3 引擎都创建过策略且各自运行超过 1 分钟时解锁",
    ),
    "strategy_deposit_large": (
        {"type": "strategy_deposit_large", "min_amount": 1000000},
        "单次给策略池入金超过 100 万点时解锁",
    ),
    "strategy_profit_after_ruin": (
        {"type": "strategy_profit_after_ruin", "outcomes": ["buji", "rooftop"]},
        "主账户离开鹏城实验（布吉）或上天台时，仍有策略在运行且盈利解锁",
    ),
    "strategy_hedge_both_losing": (
        {"type": "strategy_hedge_both_losing"},
        "手动仓与策略仓方向相反、且两边同时亏损时解锁",
    ),
    "strategy_pause_before_black_swan": (
        {"type": "strategy_pause_before_black_swan", "seconds": 60},
        "黑天鹅事件触发前 1 分钟内手动暂停策略时解锁",
    ),
}


# ===========================================================================
# 工具
# ===========================================================================
def _strip_comments(source: str) -> str:
    """剥掉 Python 注释与字符串（用于「源码里有没有 X」的文本断言）。

    ★★ 必须剥：本项目多次踩到「断言命中的是解释这段代码的注释」——
      改了代码之后断言仍然绿（假证）。这里用 tokenize 精确剥离，
      比正则可靠（正则会把 URL 里的 `//`、字符串里的 `#` 一起吃掉）。
    """
    import io
    import tokenize

    out: List[str] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            out.append(tok.string)
    except (tokenize.TokenError, IndentationError):  # pragma: no cover
        return source
    return " ".join(out)


def _read(relpath: str) -> str:
    return (PROJECT_ROOT / relpath).read_text(encoding="utf-8")


def _classes_with_field(tree: ast.AST, field_name: str) -> List[str]:
    """AST：找出哪些类**声明**了名为 field_name 的注解字段。

    ★ 为什么必须用 AST、而不是 `'condition_text' in source`：
      后者会被注释与文档字符串命中（本项目的 schema 文件头就讨论了这个字段），
      于是「字段被删掉」也测不出来。
    """
    owners: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == field_name
            ):
                owners.append(node.name)
                break
    return owners


def _keyword_call_count(tree: ast.AST, keyword: str) -> int:
    """AST：统计「以关键字参数 keyword 调用的次数」。

    ★ 为什么不用字符串断言：`condition_text=value` 在源码里可能写成
      换行 / 带空格等多种形式，而 tokenize 拼接后一律变成
      `condition_text = value` —— 按字面拼字符串的断言极容易写错（第一版就踩了）。
      AST 直接看「这个调用有没有这个关键字」，与排版完全无关。
    """
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and any(kw.arg == keyword for kw in node.keywords):
            count += 1
    return count


# ===========================================================================
def main() -> int:
    print("成就解锁条件（中文翻译）· 独立验证脚本")
    print(f"后端根目录：{BACKEND_ROOT}")
    print(f"项目根目录：{PROJECT_ROOT}")

    # =====================================================================
    section("A 段 · 覆盖度：全部 trigger.type ↔ 翻译表一一对应")

    # ★ A1/A4/A6 不再写死 34 / 34 / 5（2026-10-18，A303 / S33）：
    #   加 8 个策略 type + 5 条隐藏成就时，这三个数字会同时漂移。
    #   而“数量本身对不对”没有独立价值 —— 真正的判据是下面几条**集合相等/**
    #   **与真源对比**的断言。保留一个写死数字只会让维护者习惯性地跟着改。
    #
    #   但这里**不能**改成自比（A1 若写成 `len(X) == len(X)` 就是恒等式）：
    #   所以 A1 改成断言“白名单非空且类型都是 str”，
    #   真正的覆盖度交给 A2/A3/A4（集合双向比对）。
    check(
        len(ACHIEVEMENT_TRIGGER_TYPES) > 0
        and all(isinstance(t, str) and t for t in ACHIEVEMENT_TRIGGER_TYPES),
        "A1 constants 里的 trigger.type 集合非空且均为非空字符串",
        f"实际 {len(ACHIEVEMENT_TRIGGER_TYPES)} 个",
    )
    missing = sorted(ACHIEVEMENT_TRIGGER_TYPES - set(_DESCRIBERS))
    extra = sorted(set(_DESCRIBERS) - ACHIEVEMENT_TRIGGER_TYPES)
    check(not missing, "A2 翻译表**没有遗漏**任何 type", f"缺：{missing}" if missing else "")
    check(not extra, "A3 翻译表**没有多余**的 type", f"多：{extra}" if extra else "")
    check(
        set(EXPECTED_BY_TYPE) == set(ACHIEVEMENT_TRIGGER_TYPES),
        "A4 本脚本的期望表也覆盖全部 type（防止脚本自己漏测）",
        f"脚本表 {len(EXPECTED_BY_TYPE)} 项 / 白名单 {len(ACHIEVEMENT_TRIGGER_TYPES)} 项",
    )
    check(
        len(EXPECTED_BY_CODE) == len(ACHIEVEMENTS),
        "A5 期望表覆盖全部成就定义（防止「脚本只测了一部分」）",
        f"期望 {len(EXPECTED_BY_CODE)} / 定义 {len(ACHIEVEMENTS)}",
    )
    # ★ A6 从“数量 == 5”改成“数量与清单一致”：
    #   数量只能告诉你“多了/少了”，清单能指到具体代号。
    check(
        HIDDEN_ACHIEVEMENT_COUNT == len(HIDDEN_ACHIEVEMENT_CODES),
        "A6 隐藏成就数量与清单一致（本轮新增了 5 条量化隐藏成就）",
        f"实际 {HIDDEN_ACHIEVEMENT_COUNT} / 清单 {len(HIDDEN_ACHIEVEMENT_CODES)}",
    )

    # =====================================================================
    section("B 段 · 全部成就逐条翻译（任何一条走兜底都会变红）")

    bad: List[str] = []
    fallback_hits: List[str] = []
    for spec in ACHIEVEMENTS:
        actual = describe_condition(spec.trigger)
        expected: Optional[str] = EXPECTED_BY_CODE.get(spec.code)
        if expected is None:
            bad.append(f"{spec.code}：脚本缺期望值")
            continue
        if actual == CONDITION_FALLBACK_TEXT and expected != CONDITION_FALLBACK_TEXT:
            fallback_hits.append(spec.code)
        if actual != expected:
            bad.append(f"{spec.code}：期望「{expected}」实际「{actual}」")

    check(not bad, "B1 ★★ 全部成就的文案都与期望一致", "；".join(bad[:6]))
    check(
        not fallback_hits,
        "B2 ★ 没有任何一条成就落到「达成特定条件」兜底",
        "；".join(fallback_hits),
    )
    # 文案的基本形态：都不为空、都以「解锁」结尾（本轮统一的句式）
    shapes = [s.code for s in ACHIEVEMENTS if not describe_condition(s.trigger).endswith("解锁")]
    check(not shapes, "B3 全部文案以「解锁」结尾（句式统一）", "；".join(shapes))
    # 长度：过短的文案基本等于没信息。
    # 真源里最短的两条是「资产翻倍时解锁」「资产归零时解锁」，都是 7 字 —— 下限就取 7。
    short = [s.code for s in ACHIEVEMENTS if len(describe_condition(s.trigger)) < 7]
    check(not short, "B4 没有过短的文案（<7 字视为信息量不足）", "；".join(short))

    # =====================================================================
    section("C 段 · 全部 type 用合成 trigger 逐条验（含参数缺失时的默认值）")

    type_bad: List[str] = []
    for trigger_type, (trigger, expected) in EXPECTED_BY_TYPE.items():
        actual = describe_condition(trigger)
        if actual != expected:
            type_bad.append(f"{trigger_type}：期望「{expected}」实际「{actual}」")
    check(not type_bad, "C1 ★ 全部 type 翻译正确", "；".join(type_bad[:6]))

    # ---- 参数缺失的默认口径必须与判定 handler 一致 ----
    defaults: List[Tuple[Dict[str, Any], str, str]] = [
        # trigger 里没写参数时，handler 的默认值与文案默认值必须一致
        ({"type": "liquidation"}, "第一次爆仓时解锁", "liquidation 缺 count → 默认 1"),
        ({"type": "rooftop"}, "第一次上天台时解锁", "rooftop 缺 count → 默认 1"),
        (
            {"type": "reopen_within"},
            "爆仓后 1 分钟内再次开仓时解锁",
            "reopen_within 缺 seconds → 默认 60",
        ),
        (
            {"type": "liquidation_within"},
            "爆仓后 10 分钟内再次爆仓时解锁",
            "liquidation_within 缺 seconds → 默认 600",
        ),
        (
            {"type": "loan_repay_within"},
            "借款后 1 小时内还清时解锁",
            "loan_repay_within 缺 value → 默认 3600",
        ),
        (
            {"type": "director_liquidate"},
            "被导演强平 1 次时解锁",
            "director_liquidate 缺 count → 默认 1",
        ),
    ]
    bad_defaults = [
        f"{label}：实际「{describe_condition(trig)}」"
        for trig, expected, label in defaults
        if describe_condition(trig) != expected
    ]
    check(not bad_defaults, "C2 参数缺失时用与判定一致的默认值", "；".join(bad_defaults))

    # ---- 贷款：count 优先于 value（必须与 handler 的优先级一致）----
    both = {"type": "loan", "count": 1, "value": 100000}
    check(
        describe_condition(both) == "第一次借款时解锁",
        "C3 ★ loan 同时带 count 与 value 时按 count 优先（与 handler 同优先级）",
        describe_condition(both),
    )

    # ---- 数字形态：int / float / str 都要排版成整数 ----
    forms = [
        {"type": "leverage", "value": 1000},
        {"type": "leverage", "value": 1000.0},
        {"type": "leverage", "value": "1000"},
    ]
    texts = [describe_condition(f) for f in forms]
    check(
        texts == ["使用 1000 倍杠杆时解锁"] * 3,
        "C4 ★ int / float / 字符串三种数字形态文案一致（不会出现 1000.0）",
        " / ".join(texts),
    )

    # ---- 中文时长换算 ----
    durations: List[Tuple[int, str]] = [
        (60, "1 分钟"),
        (600, "10 分钟"),
        (3600, "1 小时"),
        (7200, "2 小时"),
        (90, "90 秒"),
    ]
    dur_bad = [
        f"{s}→「{describe_condition({'type': 'reopen_within', 'seconds': s})}」"
        for s, expected in durations
        if f"爆仓后 {expected}内再次开仓时解锁"
        != describe_condition({"type": "reopen_within", "seconds": s})
    ]
    check(not dur_bad, "C5 秒数换算成中文时长（分钟 / 小时 / 秒）", "；".join(dur_bad))

    # ---- 金额「万」口径 ----
    money_cases: List[Tuple[int, str]] = [
        (100000, "单笔贷款超过 10 万时解锁"),
        (200000, "单笔贷款超过 20 万时解锁"),
    ]
    money_bad = [
        f"{v}→「{describe_condition({'type': 'loan', 'value': v})}」"
        for v, expected in money_cases
        if describe_condition({"type": "loan", "value": v}) != expected
    ]
    check(not money_bad, "C6 金额按「N 万」排版（≥1 万且整除）", "；".join(money_bad))

    # =====================================================================
    section("D 段 · 兜底：未知 / 畸形 trigger 一律不抛异常")

    weird: List[Any] = [
        None,
        {},
        {"type": None},
        {"type": ""},
        {"type": "unknown_type_xyz"},
        {"type": "liquidation", "count": "abc"},  # 参数无法解析
        {"type": "leverage"},  # 缺 value
        {"type": "leverage", "value": None},
        {"type": "leverage", "value": True},  # bool 必须被拦掉
        {"type": "profit_pct", "value": "x"},
        {"not_a_type": 1},
        [],  # 不是 Mapping
        "liquidation",  # 不是 Mapping
    ]
    crashed: List[str] = []
    wrong: List[str] = []
    for trigger in weird:
        try:
            text = describe_condition(trigger)
        except Exception as exc:  # noqa: BLE001 - 这正是要验的「不许抛」
            crashed.append(f"{trigger!r} → {type(exc).__name__}: {exc}")
            continue
        if not isinstance(text, str) or not text:
            wrong.append(f"{trigger!r} → 空文案")
        if "None" in text or "nan" in text.lower():
            wrong.append(f"{trigger!r} → 含 None/nan：{text!r}")

    check(not crashed, "D1 ★★ 任何畸形 trigger 都**不抛异常**", "；".join(crashed))
    check(not wrong, "D2 任何畸形 trigger 都返回非空、不含 None/nan 的文案", "；".join(wrong))

    unknown = describe_condition({"type": "story_mode_v2"})
    check(unknown == CONDITION_FALLBACK_TEXT, "D3 ★ 未知 type 兜底为「达成特定条件」", unknown)
    check(
        CONDITION_FALLBACK_TEXT == "达成特定条件",
        "D4 兜底文案正是需求指定的那句",
        CONDITION_FALLBACK_TEXT,
    )
    # 未知 type 也**不该**因为参数不同而变样（它是兜底，不是猜）
    check(
        describe_condition({"type": "unknown", "count": 3}) == CONDITION_FALLBACK_TEXT,
        "D5 未知 type 带参数时同样是兜底文案（不猜）",
    )

    # =====================================================================
    section("E 段 · 隐藏 × 解锁 四种组合（condition_text_for 的规则）")

    trigger = {"type": "liquidation", "count": 1}
    text = "第一次爆仓时解锁"

    cases = [
        # (hidden, unlocked, 期望, 说明)
        (False, False, text, "未解锁的**普通**成就 → 显示完整条件"),
        (False, True, text, "已解锁的普通成就 → 显示完整条件"),
        (True, True, text, "已解锁的**隐藏**成就 → 显示完整条件"),
        (True, False, None, "未解锁的隐藏成就 → None（前端显示 ???）"),
    ]
    combo_bad = []
    for hidden, unlocked, expected, label in cases:
        actual = condition_text_for(trigger, hidden=hidden, unlocked=unlocked)
        if actual != expected:
            combo_bad.append(f"{label}：期望 {expected!r} 实际 {actual!r}")
    check(not combo_bad, "E1 ★★ hidden × unlocked 四种组合全部符合规则", "；".join(combo_bad))

    check(
        condition_text_for(None, hidden=False, unlocked=True) == CONDITION_FALLBACK_TEXT,
        "E2 已解锁但 trigger 缺失 → 兜底文案（不是 None）",
    )
    check(
        condition_text_for(None, hidden=True, unlocked=False) is None,
        "E3 未解锁隐藏成就即便 trigger 是 None 也返回 None",
    )

    # 真实定义上的交叉验证：5 条隐藏成就里，未解锁的全部 None、已解锁的全部有文案
    hidden_specs = [s for s in ACHIEVEMENTS if s.hidden]
    # ★ 不再写 `== 5`：数量从清单派生（S33）。
    #   这里断言“定义里 marked hidden 的数量 == 清单长度”，
    #   两边都是**独立产物**（一个是 spec.hidden 标记，一个是手写清单），
    #   所以不是恒等式。
    check(
        len(hidden_specs) == HIDDEN_ACHIEVEMENT_COUNT,
        "E4 定义里 hidden=True 的数量与 HIDDEN_ACHIEVEMENT_COUNT 一致",
        str(len(hidden_specs)),
    )
    locked_hidden_none = all(
        condition_text_for(s.trigger, hidden=True, unlocked=False) is None for s in hidden_specs
    )
    unlocked_hidden_text = all(
        condition_text_for(s.trigger, hidden=True, unlocked=True)
        not in (None, CONDITION_FALLBACK_TEXT)
        for s in hidden_specs
    )
    check(locked_hidden_none, "E5 ★ 全部隐藏成就未解锁时全部为 None")
    check(unlocked_hidden_text, "E6 ★ 全部隐藏成就解锁后都有具体文案（不是兜底）")

    # =====================================================================
    section("F 段 · 源码接线（AST + 剥注释文本：防止「数据在写、只缺出口」）")

    # ---- F1~F6：后端接线 ----
    schema_src = _read("backend/app/schemas/achievement.py")
    schema_tree = ast.parse(schema_src)
    field_owners = _classes_with_field(schema_tree, "condition_text")
    check(
        field_owners == ["AchievementOut", "UnlockedAchievementOut"],
        "F1 ★ AST 确认两个响应模型都**真的**声明了 condition_text",
        " / ".join(field_owners) or "（无）",
    )
    trigger_owners = _classes_with_field(schema_tree, "trigger")
    check(
        trigger_owners == [],
        "F2 ★ 响应模型里**没有** trigger 字段（原始 trigger 仍然不下发）",
        " / ".join(trigger_owners) or "（无）",
    )

    api_src = _read("backend/app/api/achievement.py")
    api_stripped = _strip_comments(api_src)
    api_tree = ast.parse(api_src)
    kw_count = _keyword_call_count(api_tree, "condition_text")
    check(
        kw_count >= 2,
        "F3 ★ AST 确认两个接口都真的把 condition_text 当关键字参数传了（≥2 处）",
        f"实际 {kw_count} 处",
    )
    check(
        "condition_text_for" in api_stripped,
        "F4 列表接口调用 condition_text_for（隐藏成就规则生效）",
    )
    check("describe_condition" in api_stripped, "F5 已解锁接口调用 describe_condition")

    cond_src = _read("backend/app/services/achievement_condition.py")
    cond_stripped = _strip_comments(cond_src)
    check(
        "ACHIEVEMENT_TRIGGER_TYPES" in cond_stripped,
        "F6 翻译模块以 ACHIEVEMENT_TRIGGER_TYPES 为准做导入期自检（不是自己另抄一份清单）",
    )

    # ---- F7~F9：前端接线 ----
    model_src = _read("frontend/src/types/model.ts")
    check(
        re.search(r"condition_text\??:\s*string\s*\|\s*null", model_src) is not None,
        "F7 前端 Achievement 类型已声明 condition_text?: string | null",
    )
    list_src = _read("frontend/src/components/Achievement/AchievementList.vue")
    list_stripped = re.sub(r"<!--[\s\S]*?-->", "", list_src)
    list_stripped = re.sub(r"/\*[\s\S]*?\*/", "", list_stripped)
    list_stripped = re.sub(r"^\s*//.*$", "", list_stripped, flags=re.MULTILINE)
    check(
        "condition_text" in list_stripped,
        "F8 ★ 成就组件**真的读了** condition_text（不是只加了类型）",
    )
    check("解锁条件" in list_stripped, "F9 成就组件渲染「解锁条件：」文案")

    # ---- F10~F11：手机端「返回交易大厅」置顶项 ----
    nav_src = _read("frontend/src/utils/navItems.ts")
    check(
        "MOBILE_HOME_ITEM" in nav_src and "返回交易大厅" in nav_src,
        "F10 navItems.ts 定义了手机端置顶项 MOBILE_HOME_ITEM（返回交易大厅）",
    )
    sheet_src = _read("frontend/src/components/Mobile/MobileMenuSheet.vue")
    check(
        "MOBILE_HOME_ITEM" in sheet_src,
        "F11 ★ MobileMenuSheet 真的消费了该置顶项（防止「定义了没人用」）",
    )

    # =====================================================================
    print()
    print("=" * 88)
    failed = [c for c in CHECKS if not c[0]]
    print(f"结论：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    for _, label, extra in failed:
        print(f"  ❌ {label}" + (f" — {extra}" if extra else ""))
    print("=" * 88)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
