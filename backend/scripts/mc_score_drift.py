# 文件路径: backend/scripts/mc_score_drift.py
# 用途: **36 小时蒙特卡洛** —— 验证「加法冲击(方案 4a) + 均值回归(方案 2)」之后
#       各科均分 / 各班级总分**不再长期下漂**，而是围绕初始分形成平稳分布。
#
# 背景（为什么要这个脚本）
# ------------------------------------------------------------------
#   现场观察到「语文初始 80 分，跑 36 小时后跌到 56.5（−29.4%）」。
#   诊断结论（见交付说明/诊断报告）：
#     · 机制上确实不对称（涨有天花板、跌无保护），但它只值 −1~−3 分/36h；
#     · **真正的系统性下漂来自“乘性波动拖累”**：
#           Δ = 当前分 × (mult − 1)  ∝ 当前分
#           E[log(1 ± m)] = ½·log(1 − m²) < 0
#       即使方向严格 50/50，分数也会**必然**下漂（36h ≈ −4%）。
#   修复 = 4a（把乘性换成以**初始分**为基准的加法，使 E[Δ]=0 精确成立）
#        + 2（每次事件后朝初始分轻拉 λ=0.01，把随机游走变成平稳分布）。
#
# ★ 本脚本的设计纪律（避免 docs/09 S26）
# ------------------------------------------------------------------
#   脚本**不重写任何规则**：事件间隔用 events.EVENT_INTERVALS_S、
#   黑天鹅用 events.roll_black_swan（真实概率+冷却）、加分用 ModeAEngine 本体、
#   上限与回归参数用 score_limits/score_config —— 与线上完全同源。
#   唯一“自己写”的是**调度循环**（把间隔变成时间轴），这是它存在的意义。
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe -m scripts.mc_score_drift
#   ..\.venv\Scripts\python.exe -m scripts.mc_score_drift --trials 2000
#   ..\.venv\Scripts\python.exe -m scripts.mc_score_drift --compare   # 同时跑 λ=0 对照
#   ..\.venv\Scripts\python.exe -m scripts.mc_score_drift --no-regression
#
# 退出码：0 = 全部品种通过“均值不漂”判据；1 = 有品种超阈值（便于 CI 挂钩）。

from __future__ import annotations

import argparse
import json
import random
import sys
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from app.services.engine.events import (  # noqa: E402
    BLACK_SWAN_CHECK_INTERVAL_S,
    EVENT_INTERVALS_S,
    pick_event_symbols,
    roll_black_swan,
)
from app.services.engine.mode_a import ModeAEngine  # noqa: E402
from app.services.engine.score_limits import (  # noqa: E402
    configure_score_limits,
    current_params,
    reset_params,
)
from app.services.engine.symbols import (  # noqa: E402
    CLASS_CODES,
    CLASS_TOTALS,
    SUBJECT_AVERAGES,
    SUBJECT_CODES,
    get_name,
)

#: 所有“有分数”的品种 = 8 科 + 3 班
ALL_CODES: List[str] = list(SUBJECT_CODES) + list(CLASS_CODES)

#: 初始分数（科目=均分，班级=平均总分）
INITIAL: Dict[str, Decimal] = {**SUBJECT_AVERAGES, **CLASS_TOTALS}


# ===========================================================================
# 事件调度（唯一“手写”的部分：把间隔展开成时间轴）
# ===========================================================================
def build_plan(hours: float, seed: int) -> List[Tuple[float, str]]:
    """按真实间隔生成 [0, hours] 内的事件时间表，并按时间排序。

    · 四种定期事件：直接用 events.EVENT_INTERVALS_S（= 线上同一张表）
    · 黑天鹅：每 BLACK_SWAN_CHECK_INTERVAL_S 掷一次骰子，用 events.roll_black_swan
      （含真实概率与 1 小时冷却）—— **不在这里重写 0.01 / 3600 这两个数**。

    :param seed: 给黑天鹅掷骰用（让计划可复现；事件幅度与方向仍由引擎自己的 rng 决定）
    """
    rng_state = random.getstate()
    random.seed(seed)
    try:
        horizon = hours * 3600
        plan: List[Tuple[float, str]] = []

        for event_type, interval in EVENT_INTERVALS_S.items():
            t = float(interval)
            while t <= horizon:
                plan.append((t, event_type))
                t += interval

        # 黑天鹅：真实规则（概率 + 冷却）
        last_trigger_ms: Optional[int] = None
        t = float(BLACK_SWAN_CHECK_INTERVAL_S)
        while t <= horizon:
            now_ms_value = int(t * 1000)
            if roll_black_swan(last_trigger_ms, now_ms_value):
                plan.append((t, "black_swan"))
                last_trigger_ms = now_ms_value
            t += BLACK_SWAN_CHECK_INTERVAL_S

        plan.sort(key=lambda item: item[0])
        return plan
    finally:
        random.setstate(rng_state)


def run_trial(seed: int, plan: Sequence[Tuple[float, str]]) -> Dict[str, float]:
    """跑一次完整模拟，返回 {品种: 终值(float)}。

    ★ 用真实引擎 ModeAEngine（与线上同一个类），只是把时间压缩成一个循环。

    ★★ 可复现性（2026-10-16 修）：`pick_event_symbols` 内部用的是**全局** `random`，
       如果不管它，“同一个 --seed”每次进程启动都会因为 Python 的自动播种（OS 熵）
       而得到**不同**的品种选择 —— 于是同一个命令两次跑出两个数，
       无法复现（这正是 docs/09 S25“随机源取在导入期/全局”那一族）。
       所以这里：**用本 trial 的 seed 固定全局 random**，跑完**恢复原状态**
       （既不污染调用方，又让整个脚本对同一 --seed 完全可复现）。
       副产品：--compare 的两组用同一批种子 → 每个 trial 的品种选择相同
       → 变成**配对比较**，离散度更小（同样次数下结论更稳）。
    """
    engine = ModeAEngine(seed=seed)
    state = random.getstate()
    try:
        random.seed(seed)
        for _t, event_type in plan:
            # ⚠️ 受影响品种必须走 pick_event_symbols（小测 1~2 个、期末全部…），
            #    否则“每次都打全部 11 个品种”会把方差放大约 11/1.5 倍，严重失真。
            engine.trigger_event(event_type, pick_event_symbols(event_type))
    finally:
        random.setstate(state)
    return {code: float(engine.averages.get(code, engine.class_totals.get(code))) for code in ALL_CODES}


# ===========================================================================
# 统计
# ===========================================================================
def summarize(values: List[float]) -> Dict[str, float]:
    """均值 / 中位数 / 分位 / 标准差 / 平均绝对偏离。"""
    ordered = sorted(values)
    n = len(ordered)
    mean = sum(ordered) / n
    var = sum((v - mean) ** 2 for v in ordered) / n
    return {
        "mean": mean,
        "median": ordered[n // 2],
        "p05": ordered[int(n * 0.05)],
        "p95": ordered[int(n * 0.95)],
        "sd": var ** 0.5,
    }


def run_group(trials: int, plan: Sequence[Tuple[float, str]], base_seed: int) -> Dict[str, List[float]]:
    """跑 trials 次，返回 {品种: [终值...]}。"""
    out: Dict[str, List[float]] = {code: [] for code in ALL_CODES}
    for i in range(trials):
        finals = run_trial(base_seed + i, plan)
        for code, value in finals.items():
            out[code].append(value)
    return out


def report(title: str, groups: Dict[str, List[float]], hours: float, threshold: float) -> bool:
    """打印一张表，并返回“是否全部通过均值不漂判据”。"""
    print("")
    print("=" * 96)
    print(f"{title}（{hours:g} 小时）")
    print("=" * 96)
    header = f"{'品种':<8}{'名称':<8}{'初始':>9}{'均值':>10}{'中位':>10}{'P5':>9}{'P95':>9}{'标准差':>10}{'偏离':>9}{'判定':>8}"
    print(header)
    print("-" * 96)
    ok_all = True
    for code in ALL_CODES:
        values = groups[code]
        stats = summarize(values)
        initial = float(INITIAL[code])
        deviation = stats["mean"] - initial
        ok = abs(deviation) < threshold
        ok_all = ok_all and ok
        print(
            f"{code:<8}{get_name(code):<8}{initial:>9.2f}{stats['mean']:>10.2f}"
            f"{stats['median']:>10.2f}{stats['p05']:>9.2f}{stats['p95']:>9.2f}"
            f"{stats['sd']:>10.2f}{deviation:>+9.2f}{'✅' if ok else '❌':>8}"
        )
    print("-" * 96)
    print(f"判据：|均值 − 初始| < {threshold:g} 分 → {'全部通过 ✅' if ok_all else '存在不通过 ❌'}")
    return ok_all


# ===========================================================================
# 主流程
# ===========================================================================
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="36 小时蒙特卡洛：验证分数不再长期下漂（加法冲击 + 均值回归）",
    )
    parser.add_argument("--trials", type=int, default=400, help="每种配置的模拟次数（默认 400）")
    parser.add_argument("--hours", type=float, default=36.0, help="模拟时长（小时，默认 36）")
    parser.add_argument("--seed", type=int, default=20261016, help="基准随机种子")
    parser.add_argument(
        "--lambda",
        dest="lambda_rate",
        type=float,
        default=None,
        help="均值回归强度 λ；默认 = 引擎/配置默认值（0.01）",
    )
    parser.add_argument(
        "--no-regression",
        action="store_true",
        help="等价于 --lambda 0：关掉均值回归（只剩方案 4a），用于对照",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="额外跑一组 λ=0 的对照，并打印“回归带来了什么”",
    )
    parser.add_argument("--threshold", type=float, default=2.0, help="均值偏离阈值（分，默认 2.0）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本消费）")
    args = parser.parse_args(argv)

    lambda_rate: Optional[float] = args.lambda_rate
    if args.no_regression:
        lambda_rate = 0.0
    if lambda_rate is None:
        lambda_rate = float(current_params().mean_reversion_rate)

    plan = build_plan(args.hours, args.seed)
    event_count = len(plan)
    per_symbol = max(1, len(ALL_CODES))
    # ⚠️ pick_event_symbols 用全局 random → 这条“参考信息”也要临时固定，
    #    否则同一命令两次跑会显示不同的“平均影响品种数”（统计量本身已可复现，
    #    见 run_trial 的说明）。报出的数正是用户拿去估算“单品种被命中多少次”的。
    _info_state = random.getstate()
    try:
        random.seed(args.seed)
        avg_symbols = (
            sum(len(pick_event_symbols(et)) for _t, et in plan[:200]) / min(200, event_count)
            if event_count
            else 0.0
        )
    finally:
        random.setstate(_info_state)

    if not args.json:
        print("=" * 96)
        print("分数漂移蒙特卡洛（Mode A 真实引擎）")
        print("=" * 96)
        print(f"  时长          : {args.hours:g} 小时")
        print(f"  事件总数      : {event_count}（平均每次影响 {avg_symbols:.2f} 个品种）")
        print(f"  单品种命中数  : 约 {event_count * avg_symbols / per_symbol:.0f} 次")
        print(f"  模拟次数      : {args.trials}")
        print(f"  均值回归 λ    : {lambda_rate:g}（0 = 关闭）")
        print(f"  软化起点      : {float(current_params().soft_ceiling_ratio):.2f}")

    result: Dict[str, object] = {}

    try:
        configure_score_limits(mean_reversion_rate=str(lambda_rate))
        main_group = run_group(args.trials, plan, base_seed=args.seed + 1)

        ok_main = report(
            f"方案 4a + 方案 2（λ={lambda_rate:g}）",
            main_group,
            args.hours,
            args.threshold,
        )
        result["main"] = {
            "lambda": lambda_rate,
            "ok": ok_main,
            "stats": {
                code: {
                    "initial": float(INITIAL[code]),
                    **summarize(values),
                }
                for code, values in main_group.items()
            },
        }

        if args.compare:
            # ★ 对照：关掉回归。注意 λ=0 的**均值**也应接近初始分（4a 已消掉确定性漂移），
            #   它真正暴露的是**散布**：没有回归时随机游走的方差会一路累积。
            configure_score_limits(mean_reversion_rate="0")
            control = run_group(args.trials, plan, base_seed=args.seed + 1)
            report(f"对照组：只保留方案 4a（λ=0）", control, args.hours, args.threshold)
            result["control"] = {
                "lambda": 0.0,
                "stats": {
                    code: {"initial": float(INITIAL[code]), **summarize(values)}
                    for code, values in control.items()
                },
            }

            if not args.json:
                print("")
                print("=" * 96)
                print("回归（方案 2）到底带来了什么：**收窄散布**")
                print("=" * 96)
                print(f"{'品种':<8}{'σ(λ>0)':>12}{'σ(λ=0)':>12}{'σ 缩小':>12}{'P5(λ>0)':>12}{'P5(λ=0)':>12}")
                print("-" * 96)
                for code in ALL_CODES:
                    s_with = summarize(main_group[code])
                    s_without = summarize(control[code])
                    shrink = 1 - s_with["sd"] / s_without["sd"] if s_without["sd"] else 0.0
                    print(
                        f"{code:<8}{s_with['sd']:>12.2f}{s_without['sd']:>12.2f}"
                        f"{shrink * 100:>11.1f}%{s_with['p05']:>12.2f}{s_without['p05']:>12.2f}"
                    )
                print("-" * 96)
                print("读法：σ 明显缩小 = 回归把‘随机游走’变成了‘围绕初始分的平稳分布’，")
                print("      长期不会再出现‘越跑越低’的极端轨迹（P5 抬高最直观）。")

        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))

        return 0 if ok_main else 1
    finally:
        # 恢复默认参数（本进程结束就无所谓，但保持脚本可被同进程重复调用）
        reset_params()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
