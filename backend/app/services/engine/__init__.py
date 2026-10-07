# 文件路径: backend/app/services/engine/__init__.py
# 用途: 价格引擎包出口。集中导出三种模式引擎与品种表查询函数，
#       让调用方可以一句 `from app.services.engine import ModeAEngine` 拿到东西。
#
# 设计说明
# ------------------------------------------------------------------
# 三种引擎共用同一接口（见 base.PriceEngine）：
#     tick()                                  推进一帧
#     trigger_event(event_type, symbols, mag)  施加事件冲击
#
# 模式选择建议（配合渠道 channels.mode 字段）：
#     "A" → ModeAEngine   纯随机沙盒，无需导演
#     "B" → ModeBEngine   导演拖目标路径 + 随机扰动
#     "C" → ModeCEngine   导演全手动改价
#
# ⚠️ 本包（含子模块）**只依赖 Python 标准库** —— 不 import FastAPI、SQLAlchemy、Redis。
#    这是刻意的：价格引擎是纯计算单元，保持无外部依赖才能：
#      1) 被单元测试直接实例化，不必起数据库
#      2) 被调度任务、WebSocket、脚本复用而不引发循环导入
#    因此这里导出的都是「纯引擎」相关符号，与 Redis/DB 的桥接放在 services/market.py。

from __future__ import annotations

# ---- 抽象基类与公用工具 ----
from app.services.engine.base import (
    MAX_PRICE,
    MIN_PRICE,
    PRICE_QUANT,
    PriceEngine,
    PriceMap,
    clamp_price,
    now_ms,
    quantize_price,
    to_decimal,
)
from app.services.engine.events import (
    BLACK_SWAN_CHECK_INTERVAL_S,
    BLACK_SWAN_COOLDOWN_S,
    BLACK_SWAN_PROB,
    EVENT_INTERVALS_S,
    EVENT_LABELS,
    EVENT_PRIORITY,
    EVENT_TYPES,
    NEWS_COUNT_RANGE,
    GeneratedEvent,
    event_symbol_count,
    generate_event,
    pick_event_symbols,
    random_magnitude,
    resolve_conflicts,
    roll_black_swan,
)

# ---- 新闻生成 ----
from app.services.engine.news import generate_news, generate_pin_news

# ---- 品种表（决策 #7 指定导出这 4 个） ----
from app.services.engine.symbols import (
    SYMBOLS,
    get_all_symbols,
    get_initial,
    get_sigma,
)

# ---- 三种模式引擎（决策 #7 指定导出这 3 个） ----
from app.services.engine.mode_a import ModeAEngine
from app.services.engine.mode_b import (
    DEFAULT_MEAN_REVERSION,
    MAX_MEAN_REVERSION,
    MIN_MEAN_REVERSION,
    ModeBEngine,
)
from app.services.engine.mode_c import ModeCEngine

__all__ = [
    # 基类与工具
    "PriceEngine",
    "PriceMap",
    "now_ms",
    "to_decimal",
    "quantize_price",
    "clamp_price",
    "PRICE_QUANT",
    "MIN_PRICE",
    "MAX_PRICE",
    # 品种表
    "SYMBOLS",
    "get_sigma",
    "get_initial",
    "get_all_symbols",
    # 三种模式
    "ModeAEngine",
    "ModeBEngine",
    "ModeCEngine",
    "DEFAULT_MEAN_REVERSION",
    "MIN_MEAN_REVERSION",
    "MAX_MEAN_REVERSION",
    # 事件
    "EVENT_TYPES",
    "EVENT_LABELS",
    "EVENT_PRIORITY",
    "EVENT_INTERVALS_S",
    "BLACK_SWAN_PROB",
    "BLACK_SWAN_COOLDOWN_S",
    "BLACK_SWAN_CHECK_INTERVAL_S",
    "NEWS_COUNT_RANGE",
    "GeneratedEvent",
    "generate_event",
    "random_magnitude",
    "event_symbol_count",
    "pick_event_symbols",
    "resolve_conflicts",
    "roll_black_swan",
    # 新闻
    "generate_news",
    "generate_pin_news",
]
