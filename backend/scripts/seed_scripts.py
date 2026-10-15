# 文件路径: backend/scripts/seed_scripts.py
# 用途: 往频道里灌入**预置剧本**（拍摄常用剧情），可反复运行（幂等）。
#
# 为什么需要预置
# ------------------------------------------------------------------
#   拍摄时要反复复现同一段剧情。让导演每次现拼 JSON 太慢，而且容易写错。
#   预置几个最常用的，需要时一键就能跑。
#
# 幂等策略（与 scripts/seed_data.py 同一套做法）
# ------------------------------------------------------------------
#   · 已存在同名剧本 → **默认跳过**（不覆盖导演改过的版本）；
#   · 加 `--force` 才覆盖；
#   · `--dry-run` 只打印将要写入的内容。
#
# ★ 为什么默认不覆盖（而不是“总是覆盖”）：
#   导演很可能拿预置剧本当模板、改出自己的一版（改名或原地改）。
#   每次重启都把它覆盖回原样，会让“我明明改过”变成一桩无头案。
#   要更新预置就用 --force，是**显式**动作。
#
# 用法
# ------------------------------------------------------------------
#   cd backend
#   ..\.venv\Scripts\python.exe -m scripts.seed_scripts --dry-run
#   ..\.venv\Scripts\python.exe -m scripts.seed_scripts
#   ..\.venv\Scripts\python.exe -m scripts.seed_scripts --channel-id 3 --force
#
#   Railway 上：
#     railway run python -m scripts.seed_scripts
#
# ⚠️ 预置剧本里的「被强平的人」一律用 `auto`（自动选浮亏最大的玩家），
#    不写死用户名 —— 用户名是**环境相关**的（本地/Railway 不同）。

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# 让 `python scripts/seed_scripts.py`（不只是 -m）也能跑 —— 与其它脚本同一策略
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

try:  # Windows 控制台默认 GBK
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

from sqlalchemy import select  # noqa: E402

from app.core.database import session_scope  # noqa: E402
from app.models.channel import Channel  # noqa: E402
from app.services import director_script  # noqa: E402

__all__ = ["PRESET_SCRIPTS", "main"]


#: 预置剧本（结构就是 `DirectorScriptSaveRequest` 的 body）
#:
#: ★ 每个剧本都写成「能演出来的一段戏」，而不是“压力测试”：
#:   有起因（考试/插针）、有等待（让行情传播）、有结果（爆仓/新闻）。
PRESET_SCRIPTS: List[Dict[str, Any]] = [
    {
        "name": "朋友爆仓转学",
        "description": "超难月考砸盘 → 浮亏最大的人被强平（朋友转学那条线）",
        "steps": [
            # 数学 + 物理一起砸（一场“难到爆表”的月考）
            {
                "delay_s": 0,
                "action": "trigger_event",
                "event_type": "monthly",
                "symbols": ["MAT", "PHY"],
                "magnitude": -0.15,
            },
            # 让行情传播、让玩家看清自己开始亏（拍摄需要这几秒的“沉默”）
            {"delay_s": 3, "action": "broadcast_news", "content": "据传本次数学月考难度爆表，均分大幅下滑"},
            # 强平浮亏最大的人（auto：不写死用户名，任何环境都能复现）
            {"delay_s": 2, "action": "force_liquidate", "username": "auto"},
            {"delay_s": 1, "action": "broadcast_news", "content": "有同学已经离场——行情不留情面"},
        ],
    },
    {
        "name": "主角做空被逼仓",
        "description": "期末均分大涨 → 做空的人被逼到墙角",
        "steps": [
            {
                "delay_s": 0,
                "action": "trigger_event",
                "event_type": "final",
                "symbols": ["MAT", "ENG"],
                "magnitude": 0.25,
            },
            {"delay_s": 3, "action": "broadcast_news", "content": "期末均分大涨，做空的人正在被逼仓"},
            # 若这个人被套得最狠，强平会把他请出去；没人亏就是空操作（剧本照常跑完）
            {"delay_s": 2, "action": "force_liquidate", "username": "auto"},
        ],
    },
    {
        "name": "温和大盘波动",
        "description": "连续三次小测，±2% 来回震荡（用来拍“平时的行情”）",
        "steps": [
            {"delay_s": 0, "action": "trigger_event", "event_type": "quiz", "magnitude": 0.02},
            {"delay_s": 4, "action": "trigger_event", "event_type": "quiz", "magnitude": -0.02},
            {"delay_s": 4, "action": "trigger_event", "event_type": "quiz", "magnitude": 0.02},
        ],
    },
]


async def _pick_channel(session, channel_id: Optional[int]) -> Optional[Channel]:
    """选目标频道：显式指定优先；否则取「最早创建的 Mode B/C 频道」。

    ★ 为什么默认不取 Mode A（没有频道）：剧本是**频道级**的东西
      （存在 `channels.scripts` 里）——大厅没有剧本库这个概念。
      取不到可用的 B/C 频道时打印提示而不是报错（seed 脚本应可安全重复运行）。
    """
    if channel_id is not None:
        return await session.get(Channel, int(channel_id))
    rows = (
        await session.execute(select(Channel).order_by(Channel.id))
    ).scalars().all()
    return rows[0] if rows else None


async def main() -> int:
    parser = argparse.ArgumentParser(description="灌入预置剧本（幂等）")
    parser.add_argument("--channel-id", type=int, default=None, help="目标频道 ID（默认取最早的频道）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的同名剧本")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    args = parser.parse_args()

    print("=" * 74)
    print("预置剧本灌入")
    print("=" * 74)

    async with session_scope() as session:
        channel = await _pick_channel(session, args.channel_id)
        if channel is None:
            print("⚠️ 没有可用频道 —— 请先创建一个 Mode B/C 频道（导演控制台 → 创建频道）")
            print("   （剧本存在 channels.scripts 里，大厅没有剧本库）")
            return 0

        print(f"  目标频道: #{channel.id} {channel.name!r}（模式 {getattr(channel.mode, 'value', channel.mode)}）")
        print()

        existing = {item.get("name") for item in director_script.list_scripts(channel)}
        written = skipped = 0

        for preset in PRESET_SCRIPTS:
            name = preset["name"]
            if name in existing and not args.force:
                print(f"  ⏭ 跳过（已存在）：{name}")
                skipped += 1
                continue

            action = "覆盖" if name in existing else "新增"
            steps = preset["steps"]
            total = sum(float(s.get("delay_s") or 0) for s in steps)
            print(f"  {'📝' if args.dry_run else '✅'} {action}：{name}（{len(steps)} 步，约 {total:.0f} 秒）")
            print(f"       {preset['description']}")
            for i, step in enumerate(steps, 1):
                print(f"         {i}. +{float(step.get('delay_s') or 0):>4.0f}s  {step['action']}")

            if not args.dry_run:
                # ★ 走与接口同一个函数（校验 + 归一化 + 写库，只有一处实现）
                director_script.save_script(
                    channel,
                    name=name,
                    description=preset["description"],
                    steps=steps,
                )
                written += 1

        if args.dry_run:
            print()
            print("✅ dry-run：未写库。")
            return 0

        print()
        print(f"  写入 {written} 个，跳过 {skipped} 个")
        library = director_script.list_scripts(channel)
        print(f"  频道 #{channel.id} 现有剧本 {len(library)} 个：")
        for item in library:
            print(f"    · {item.get('name')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
