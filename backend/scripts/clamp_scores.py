# 文件路径: backend/scripts/clamp_scores.py
# 用途: **一次性数据修正** —— 把 Redis 里超限的均分/总分 clamp 到上限（Q4 方案 B）。
#
# 背景
# ------------------------------------------------------------------
#   分数系统改造只做了「锦定」，没做上限，于是数据库/Redis 里已经出现超限分数：
#       · 政治均分 54.4（满分 50）
#       · 素养班总分 731.1（上限 630）
#       · 平行班总分 602.2（Q3 把班级上限提到 630 后**已不再超限**，故现在不需修正）
#       · 平行班总分 602.2（上限 545）
#   本脚本把这批存量数据**修正到上限**，**不动未超限的**，也不重置玩家浮盈亏
#   （浮盈亏是报价算出来的，修正分数后它会自然反映 —— 即用户说的“跳跃”）。
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\\.venv\\Scripts\\python.exe -m scripts.clamp_scores --dry-run   # 只预览
#   ..\\.venv\\Scripts\\python.exe -m scripts.clamp_scores             # 真执行
#
# ⚠️⚠️ 最重要的一条：**请先停掉后端，再跑本脚本，然后再启后端。**
# ------------------------------------------------------------------
#   原因：分数有两份 —— Redis 一份、**运行中的后端进程内存里还有一份**。
#   本脚本只能改 Redis（它是另一个进程，进不了后端的内存）。若后端正在跑：
#     · 它的每 tick 都会 `set_quantities_local(engine.snapshot_...())`，
#       用**内存里的旧值**覆盖内存镜像 → 接口/广播仍然返回旧（超限）值；
#     · 于是你会看到“脚本说改完了，但页面上还是 731.1”，而且**不报任何错**。
#   （这正是 docs/09 S2 那一类“数据改了、出口没改”的典型。）
#   本脚本在结尾会把这个提醒打印出来。
#
# ★ 为什么脚本**不**直接 hset Redis，而是复用 `market.sync_quantities`
#   —— 因为那是生产代码写分数的**唯一入口**（含“没变就不写”的缓存判断、
#      熔断保护、两类键分开写）。自己拼 hset 就是第二套口径（docs/09 S8），
#      将来 Redis 键名/结构一变，脚本会静默地写到一个没人读的地方。

from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from app.services import market  # noqa: E402
from app.services.engine.score_limits import clamp_score  # noqa: E402
from app.services.engine.symbols import (  # noqa: E402
    CLASS_CODES,
    SUBJECT_CODES,
    get_max_score,
    get_name,
)


# ===========================================================================
# 核心逻辑（**抽成纯函数**，便于测试直接调用，不必起 Redis）
# ===========================================================================
def plan_clamps(
    averages: Dict[str, Decimal],
    class_totals: Dict[str, Decimal],
) -> Tuple[Dict[str, Decimal], Dict[str, Decimal], List[Tuple[str, Decimal, Decimal, Decimal]]]:
    """算出「哪些需要夹紧」以及「夹紧后的两个字典」。

    :return: `(新的 averages, 新的 class_totals, 变更明细)`
             变更明细里每项是 `(品种代码, 旧值, 新值, 上限)` —— 只包含**真的超限**的项。

    ★★ 为什么“只动超限的”要写成显式判断（而不是无脑全走 clamp_score）：
      两个原因，都可观察：
        · **日志噪声**：无脑全夹会把 11 个品种全部列成“变更”，
          真正要看的那 3 条会被淡化到看不见（脚本的价值就在这份清单上）；
        · **误伤风险**：clamp_score 同时会做“不低于 MIN_SCORE”的兜底 ——
          而市场里“分数为 0”本来是被上游忽略的（README 已知的“正确的异常”），
          无脑全夹会把它悄悄改成 0.0001。虽然影响极小，但属于“没被要求的改动”。
    """
    changes: List[Tuple[str, Decimal, Decimal, Decimal]] = []

    def _clamp_map(source: Dict[str, Decimal]) -> Dict[str, Decimal]:
        out: Dict[str, Decimal] = {}
        for symbol, value in source.items():
            limit = get_max_score(symbol)
            if value > limit:
                clamped = clamp_score(value, limit)
                out[symbol] = clamped
                changes.append((symbol, value, clamped, limit))
            else:
                # ★ 未超限：**原样保留**（一个字节都不改）
                out[symbol] = value
        return out

    new_averages = _clamp_map(averages)
    new_totals = _clamp_map(class_totals)
    # 明细按“超出幅度”从大到小排，让人先看到最严重的
    changes.sort(key=lambda item: (item[1] - item[3]), reverse=True)
    return new_averages, new_totals, changes


# ===========================================================================
# 主流程
# ===========================================================================
async def run(dry_run: bool) -> int:
    print("分数上限修正（Q4 方案 B：只把超限的 clamp 到上限）")
    print(f"项目根：{BACKEND_ROOT.parent}")
    print(f"模式：{'预览（--dry-run，不写任何东西）' if dry_run else '执行'}")
    print()

    # ---- 1. 让上限参数与 .env 一致（否则夹紧用的上限可能不是这一版配的值）----
    from app.services.score_config import apply_score_settings, describe_score_settings

    apply_score_settings()
    print(f"上限参数：{describe_score_settings()}")
    print()

    # ---- 2. 从 Redis 拉当前分数（与生产同一条路径）----
    refreshed = await market.refresh_quantities_from_redis()
    print(f"已从 Redis 读到 {refreshed} 个分数")

    # ---- ★ “读到 0 个”有两种含义，而处置完全不同 —— 必须先分开 ----
    #   ① Redis 不可用（连不上/熔断）：本次输出**没有参考价值**（读到的是初始值），
    #      而且真执行时也写不进去（sync_quantities 会拒绝）。
    #   ② Redis 可用但没有分数键：说明还没考过试（正常）——
    #      此时回退到初始分数是**正确**的，可以放心说“无需修正”。
    #   ⚠️ 不区分这两者的后果：Redis 挂掉时脚本会打印“无需修正”，
    #      让人以为数据本来就没问题（而实际是根本没读到）—— 属于最坏的一类误报。
    from app.core.redis_guard import redis_available_now

    redis_ok = redis_available_now()
    if refreshed == 0 and not redis_ok:
        print()
        print("❌ Redis 不可用（连接失败或处于熔断）——**本次结果没有参考价值**：")
        print("   下面列出的“当前值”是代码内置的**初始分数**，不是真实数据。")
        print("   请先确认 REDIS_URL 可连，再重跑本脚本。")
        return 1

    averages = {code: market.get_average(code) for code in SUBJECT_CODES}
    totals = {code: market.get_class_total(code) for code in CLASS_CODES}

    if refreshed == 0:
        print()
        print("ℹ️ Redis 可用，但里面**没有分数键** —— 通常是**还没跑过任何考试**。")
        print("   此时接口与广播回退到初始分数是正确行为；下面按初始值列出作参考。")

    print()
    print("=" * 78)
    print("逐项对照（上限 / 当前值 / 是否超限）")
    print("=" * 78)
    for code in list(SUBJECT_CODES) + list(CLASS_CODES):
        limit = get_max_score(code)
        current = averages[code] if code in averages else totals[code]
        flag = "  ⚠️ 超限" if current > limit else ""
        print(
            f"  {code:5} {get_name(code):4}  上限 {float(limit):>8.2f}"
            f"  当前 {float(current):>10.4f}{flag}"
        )

    new_averages, new_totals, changes = plan_clamps(averages, totals)

    print()
    print("=" * 78)
    print(f"需要修正的项：{len(changes)} 个")
    print("=" * 78)
    if not changes:
        print("  （没有超限的分数 —— 无需修正）")
    for symbol, before, after, limit in changes:
        print(
            f"  {symbol:5} {get_name(symbol):4}  {float(before):>10.4f}"
            f"  →  {float(after):>8.2f}   （上限 {float(limit):.2f}，"
            f"超出 {float(before - limit):+.4f}）"
        )

    if dry_run:
        print()
        print("（预览模式：未写任何数据。去掉 --dry-run 才会真的修正。）")
        return 0

    if not changes:
        print()
        print("✅ 无需修正，未写 Redis。")
        return 0

    # ---- 3. 写回（走生产同一条写入路径）----
    wrote = await market.sync_quantities(new_averages, new_totals)
    if not wrote:
        print()
        print("❌ 写 Redis 失败（Redis 不可用或处于熔断）。**没有改动任何数据**。")
        print("   请确认 REDIS_URL 后重试。")
        return 1

    print()
    print(f"✅ 已修正 {len(changes)} 项并写入 Redis。")
    print()
    print("=" * 78)
    print("⚠️⚠️ 请现在**重启后端**（或确认它本来就是停着的）")
    print("=" * 78)
    print("  为什么：分数有两份 —— Redis 一份、后端进程内存里还有一份。")
    print("  本脚本只能改 Redis。若后端正在运行，它的内存里仍是旧（超限）值，")
    print("  每 tick 都会用旧值覆盖内存镜像 → 接口与广播**仍然返回旧分数**，")
    print("  而界面看起来就像“脚本没生效”（且不报任何错）。")
    print()
    print("  ✅ 正确顺序：停后端 → 跑本脚本 → 启后端")
    print("     （后端启动时会 refresh_quantities_from_redis 把修正后的值读进内存）")
    print()
    print("  ⚠️ 价格会跳变：分数被夹紧后，持仓浮盈亏会**立即**体现 —— 这是 Q4 预期的。")
    print("     以素养班为例（上限 630、初始总分 600，价格 = 50.00 × 总分 ÷ 600）：")
    print("       夹紧前：50.00 × 731.1 ÷ 600 ≈ 60.93")
    print("       夹紧后：50.00 × 630.0 ÷ 600 = 52.50")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="把超限的均分/总分 clamp 到上限（只动超限项）"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只预览将要修改的项，不写 Redis",
    )
    args = parser.parse_args()
    return asyncio.run(run(dry_run=args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
