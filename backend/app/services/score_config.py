# 文件路径: backend/app/services/score_config.py
# 用途: **配置桥接层** —— 把 `core/config` 里的分数上限参数注入到引擎包。
#
# ★★ 为什么需要这么一个“多余”的模块（这是本轮最容易看漏的一处设计）
# ------------------------------------------------------------------
#   本项目有一条**引擎包依赖纪律**：`app/services/engine/**` **只允许依赖标准库**
#   （外加同包内的模块）。目的：引擎可以脱离整个应用被单独实例化与单测
#   （`ModeAEngine(seed=1)` 不需要数据库、不需要 Redis、不需要 .env）。
#
#   而分数上限的四个参数来自环境变量（`core/config.Settings`）。
#   若直接在 `engine/score_limits.py` 里 `from app.core.config import get_settings`：
#     · 引擎包会依赖应用配置 → 破坏上面那条纪律；
#     · 更实际的后果：任何只想用引擎的脚本/测试都得先把 `.env` 读全，
#       而且“缺一个环境变量就 ImportError”这类失败会出现在导入期。
#
#   所以分两层：
#     engine/score_limits.py   —— 只定义纯算法 + 可注入的参数（默认值 = 已拍板值）
#     本文件（包外）           —— 读 settings、校验、调用 configure_score_limits()
#
# ★★ 调用时机
# ------------------------------------------------------------------
#   · 生产：`app/main.py` 的启动流程里调一次（`apply_score_settings()`）
#   · 脚本：`scripts/clamp_scores.py` 里调一次（它也要按同样的上限工作）
#   · 测试：可随时 `apply_score_settings()` 或直接 `configure_score_limits(...)`
#   本函数**幂等且廉价**（只写四个模块级 Decimal），重复调用无副作用。

from __future__ import annotations

import logging
from typing import Optional

from app.services.engine.score_limits import (
    ScoreLimitParams,
    configure_score_limits,
    current_params,
)
# ★ 2026-10-16：按品种的软化起点定义**住在品种表里**（单真源），
#   桥接层把它读出来注入引擎包 —— 与「上限表写在 symbols.py」同一套路（A237）。
from app.services.engine.symbols import soft_ceiling_overrides as symbol_soft_ceiling_overrides

logger = logging.getLogger(__name__)

__all__ = ["apply_score_settings", "describe_score_settings"]

#: 记录是否已经注入过（仅用于日志去重，不影响正确性）
_applied = False


def apply_score_settings(settings: Optional[object] = None) -> ScoreLimitParams:
    """从应用配置读入分数上限参数并注入引擎包。

    :param settings: 可选，传入自定义 Settings（测试用）；None = 用全局单例
    :return: 生效后的参数
    :raises ValueError: 任一枚值越界（宁可启动失败，也不要静默用错参数）
    """
    global _applied

    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()

    params = configure_score_limits(
        soft_ceiling_ratio=getattr(settings, "SCORE_SOFT_CEILING_RATIO", None),
        hard_ceiling_drop_min=getattr(settings, "SCORE_HARD_CEILING_DROP_MIN", None),
        hard_ceiling_drop_max=getattr(settings, "SCORE_HARD_CEILING_DROP_MAX", None),
        regression_rate=getattr(settings, "SCORE_REGRESSION_RATE", None),
        regression_min_step=getattr(settings, "SCORE_REGRESSION_MIN_STEP", None),
        # ★ 2026-10-16：均值回归强度。用 getattr 而非直接属性访问，
        #   这样即使调用方传入的是一个不含该字段的自定义 settings（测试桩），
        #   也不会 AttributeError —— 缺省时引擎会用默认值 0.01。
        mean_reversion_rate=getattr(settings, "SCORE_MEAN_REVERSION_RATE", None),
        # ★ 2026-10-16：**按品种**的软化起点（班级 + 体育 = 0.99）来自品种表，
        #   不走环境变量 —— 它是与“资产类型”绑定的设计决策，不是部署参数。
        #   公开传入而不依赖 ScoreLimitParams 的 default_factory，是为了让
        #   “谁给引擎喂了这份覆盖”在调用点看得见（可读性 + 好写测试/日志）。
        soft_ceiling_overrides=symbol_soft_ceiling_overrides(),
    )

    # ★ 只在第一次注入时打一条 info：本函数在 main 与脚本里都会被调用，
    #   每次都打日志会在反复调用时刷屏（脚本内还有别的输出）。
    if not _applied:
        _applied = True
        logger.info("分数上限保护参数已生效：%s", describe_score_settings())
    return params


def describe_score_settings() -> str:
    """把当前参数拼成一行人类可读的文案（日志/交付说明里用）。"""
    params = current_params()
    # 转成百分比更好读（0.90 → 90%），并与 .env 里的写法对应
    return (
        f"软化起点={float(params.soft_ceiling_ratio) * 100:.1f}%（各科）"
        f" / 按品种覆盖={{{', '.join(f'{code}:{float(r) * 100:.0f}%' for code, r in sorted(params.soft_ceiling_overrides.items()))}}}"
        f" / 到顶回落={float(params.hard_ceiling_drop_min) * 100:.1f}%~"
        f"{float(params.hard_ceiling_drop_max) * 100:.1f}%"
        f" / 每tick回归={float(params.regression_rate) * 100:.1f}%（最小步长{params.regression_min_step}分）"
        f" / 事件均值回归={float(params.mean_reversion_rate) * 100:.2f}%（朝初始分）"
        " / 体育不软化（到顶才回落 0.5%~1.0%）"
    )
