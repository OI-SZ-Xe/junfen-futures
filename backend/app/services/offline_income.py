# 文件路径: backend/app/services/offline_income.py
# 用途: 挂机惩罚 —— 判断「玩家此刻是否离线超过阈值」，并给出该笔收益的倍数。
#
# 规则（用户 2026-10-12 拍板）
# ------------------------------------------------------------------
#   · 离线定义：**WS 断线超过 60 秒**（OFFLINE_INCOME_THRESHOLD_S）
#   · 影响范围：持仓分红（素养/平行/差班/体育）与欠款利息
#   · 算法：分红/计息**那一刻**判断在线——
#       在线 → 全额；离线 → ×0.1（OFFLINE_INCOME_MULTIPLIER）
#   · **不追溯**：不按「过去 N 分钟里在线多久」分摊。简单粗暴，但能拦住完全挂机。
#
# 【为什么单独一个模块，而不是在分红任务里写两行 if】
#   下面这个判定要被**多个调用点**共用（当前：分红；将来：贷款计息），
#   而「同一个量两套口径」是本项目的高发事故（docs/09 S8）：
#   一旦某个调用点自己写 `if not manager.is_online(uid): amount *= 0.1`，
#   而另一个写成 `is_offline_longer_than(uid, 30)`（阈值抄成 frozen 的 30 秒），
#   两个数字会在界面上互相矛盾，而且**两边都不报错**。
#   因此「离线怎么算、打几折」只在这里定义一次，别处一律调本模块。
#
# 【★★ 用什么判断「离线」：is_offline_longer_than，不是 not is_online】
#   两个方法对「本进程没见过这个人」的返回值不同，而这个差异决定了**失败方向**：
#
#     | 情形                                  | is_online | is_offline_longer_than |
#     |:--|:--|:--|
#     | 有连接（在线）                        | True      | False |
#     | 断线 < 阈值                           | False     | False |
#     | 断线 ≥ 阈值                           | False     | **True** |
#     | 本进程从没见过（**重启后** / 从没连过）| False     | **False** |
#
#   最后一行是分水岭：
#     · 若写成 `not is_online(...)` → **每次后端重启** `_presence` 都是空的，
#       **全体玩家**都会被判成离线 → 全员 ×0.1（一次部署就是一场事故，
#       而且它在本地开发时几乎不会被发现：本地重启完马上就有人连着）。
#     · 若写成 `is_offline_longer_than(..., 阈值)` → 那些「不知道」的人
#       **按在线处理**，代价只是「刚重启后的一小段窗口里，挂机者能拿全额分红」。
#
#   本项目选择后者，即**失败方向 = 放行（fail-open）**：
#   宁可偶尔漏罚，也不能因为重启而误罚全体玩家。
#   ⚠️ 这条取舍必须记住：任何「把未知当成离线」的改法都是**反方向**的。
#
# 【⚠️ 前提：本判定只在「WS 与调度器同一个进程」时有效】
#   `_presence` 是**进程内存**（见 ws/manager.py 的 _Presence），不看数据库。
#   本项目部署是 `uvicorn app.main:app`（**单 worker**，见 backend/Dockerfile），
#   调度器与 WS 在同一进程，因此成立。
#   若将来改多 worker（`--workers 2`），WS 可能落在 A 进程、分红任务落在 B 进程 →
#   `_presence` 互相看不见 → 本判定**静默失效**（永远返回 False，等于这个功能没开，
#   而且**不会报任何错**）。届时必须改成 Redis 共享在线状态
#   （同类教训见 docs/09 A9：「能否自愈依赖进程内存时，重启就是一次永久性损伤」）。
#
# 【为什么不在服务层直接 import ws.manager】
#   本模块被 services/dividend.py 引用，而后者被 tasks / api 引用；
#   ws 层则在导入期就构造了连接管理器。改**延迟导入**（函数内 import）后：
#     · 彻底排除导入环的可能（不依赖两个包的相对导入顺序）；
#     · 让分红服务可以在**不开 WS** 的场景下被使用（测试、脚本）。
#   代价只是每次调用一次 sys.modules 查表，可忽略。

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict

from app.core.config import get_settings
from app.services.position import money

logger = logging.getLogger(__name__)

__all__ = [
    "OFFLINE_FACTOR_ONLINE",
    "is_offline_penalized",
    "offline_income_factor",
    "apply_offline_factor",
    "offline_penalty_rule",
]


#: 在线（不打折）时的倍数。写成常量而不是散落的 1 —— 便于搜索，
#: 也让「哪些地方在做乘法」一眼可见。
OFFLINE_FACTOR_ONLINE: Decimal = Decimal("1")


def is_offline_penalized(user_id: int) -> bool:
    """该用户此刻是否「离线超过阈值」—— 即收益是否应当打折。

    :param user_id: 真实用户 ID（匿名连接不在 _presence 里，不会走到这里）
    :return: True = 应打折；False = 全额（含「本进程不了解这个人」的 fail-open 情形）

    ★ 完整取舍见本文件头「用什么判断离线」。一句话：
      用 `is_offline_longer_than(阈值)`，**不用** `not is_online()`。
    """
    threshold = float(get_settings().OFFLINE_INCOME_THRESHOLD_S)

    from app.ws.manager import manager  # 延迟导入：见文件头说明

    return bool(manager.is_offline_longer_than(int(user_id), threshold))


def offline_income_factor(user_id: int) -> Decimal:
    """该用户此刻的收益倍数：在线 → 1（Decimal("1")）；离线 → 配置的倍数（默认 0.1）。

    ★ 返回 Decimal 而不是 float：
      金额在项目里一律走 Decimal（`money()` 量化为 4 位小数），
      中间插一个 float 会引入二进制尾巴（0.1 * 0.1 = 0.010000000000000002）。
      配置项是 float，因此**经 str() 转 Decimal**（与 services/dividend 的
      `_configured_rules()` 同一做法），避免出现那种尾巴。
    """
    if not is_offline_penalized(user_id):
        return OFFLINE_FACTOR_ONLINE
    return Decimal(str(get_settings().OFFLINE_INCOME_MULTIPLIER))


def apply_offline_factor(amount: Any, factor: Any) -> Decimal:
    """把倍数作用到一笔金额上（量化到 4 位小数，与全项目金额口径一致）。

    抽成函数的目的：让「打折」这件事只有一个写法，
    并且可以被纯函数级测试覆盖（不需要 WS、不需要数据库）。

    :param amount: 原始金额（Decimal / int / float / str）
    :param factor: 倍数（1 = 不变）
    :return: 打折后的金额（Decimal，4 位小数）
    """
    return money(money(amount) * money(factor))


def offline_penalty_rule() -> Dict[str, Any]:
    """当前生效的挂机惩罚规则（供接口下发与日志使用）。

    ★ 为什么要下发到前端：这是一个**玩家看不见就会吃亏**的机制
      （离线时收益默默变成十分之一）。若只在后端生效而不在界面上说明，
      玩家看到一个「比预期少 90%」的数字时只会认为系统算错了。
      规则文案由后端生成（单一真源），前端**只展示不拼装** ——
      否则 60 与 0.1 这两个数字就会在前端再写一遍（docs/09 S8 的老毛病）。

    :return: {"threshold_s", "multiplier", "enabled", "description"}
    """
    settings = get_settings()
    threshold = int(settings.OFFLINE_INCOME_THRESHOLD_S)
    multiplier = float(settings.OFFLINE_INCOME_MULTIPLIER)
    enabled = multiplier < 1.0

    if not enabled:
        description = "挂机惩罚已关闭（离线期间收益与在线一致）"
    else:
        # 显示成「1/10」比「0.1 倍」更容易被玩家一次读懂；
        # multiplier 是 0.1 / 0.25 这类值时取分数形式，其它值退回小数形式。
        fraction = int(round(1 / multiplier)) if multiplier > 0 else 0
        pretty = f"1/{fraction}" if fraction > 0 and abs(1 / multiplier - fraction) < 1e-9 else f"{multiplier:g}"
        description = (
            f"离线（断线超过 {threshold} 秒）期间的分红按 {pretty} 发放；"
            "重新连上后恢复正常"
        )

    return {
        "threshold_s": threshold,
        "multiplier": multiplier,
        "enabled": enabled,
        "description": description,
    }
