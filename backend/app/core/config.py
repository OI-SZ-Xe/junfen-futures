# 文件路径: backend/app/core/config.py
# 用途: 全局配置唯一入口。所有敏感信息与业务参数一律从环境变量读取，禁止硬编码密钥。
# 依赖: pydantic>=2.5, pydantic-settings>=2.2
# 用法: from app.core.config import get_settings; settings = get_settings()
#
# 配置项的组织约定
# ------------------------------------------------------------------
# 每项都写明「对应哪条已确认规则」，以及**取值边界**（用 Field 的 gt/ge/le 表达）：
# 将非法值挡在进程启动阶段，而不是等某次调度跑出奇怪结果再回头排查。
#
# ⚠️ 引擎包（app/services/engine/）**不读本模块** —— 它只依赖标准库。
#    因此这里的玩法参数由 app 层（tasks/ 等）在调用引擎时**作为入参传进去**，
#    详见 docs/08 的 A25。

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, List

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ---------------------------------------------------------------------------
# pydantic-settings >= 2.2 提供 NoDecode：
# 让复杂类型字段跳过内置的 JSON 解码，改由 field_validator 处理
# "http://a:5173,http://b:5173" 这种逗号分隔写法（更符合 .env 书写习惯）。
# ---------------------------------------------------------------------------
try:
    from pydantic_settings import NoDecode

    CorsOriginList = Annotated[List[str], NoDecode]
except ImportError:  # pragma: no cover - 兼容 pydantic-settings < 2.2
    # 旧版本下 CORS_ORIGINS 必须以 JSON 数组形式写入环境变量
    CorsOriginList = List[str]  # type: ignore[misc,assignment]

# 默认占位密钥：仅供本地开发，生产环境必须在 .env 中覆盖
DEFAULT_JWT_SECRET = "change_me_in_env"

# ★★ 软化起点的**代码默认值**（2026-10-16 拍板）。
#
# 它只用于「**未被 per-symbol 覆盖**的品种」= 8 个科目；
# 三个班级与体育的软化起点（0.99）**写在品种表里**（services/engine/symbols.py），
# 因为它们是与「资产类型」绑定的**设计决策**，不是部署参数。
#
# ★ 为什么不把这个字段直接改名成 SCORE_SOFT_CEILING_RATIO_DEFAULT：
#   Settings 的 model_config 是 `extra="ignore"`（见下），
#   改字段名会让**已存在 .env 里的旧名字静默失效** —— 那正是 docs/09 S1
#   “配置项不接入，但那行日志会说谎”那一族事故。
#   因此保留字段名 `SCORE_SOFT_CEILING_RATIO`（旧 .env 继续生效），
#   只把它的**默认值**提取成本常量，供代码引用与日志说明。
SCORE_SOFT_CEILING_RATIO_DEFAULT = 0.90

# 视为生产环境的环境标识
PRODUCTION_ENVS = {"production", "prod"}


class Settings(BaseSettings):
    """应用配置对象。字段名即环境变量名（大小写不敏感）。"""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),  # 同时支持 backend/.env 与仓库根目录 .env
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # 忽略未声明的变量（例如前端 VITE_* 与部署用变量）
    )

    # ==================== 应用基础 ====================
    APP_NAME: str = "均分期货模拟交易系统"
    APP_ENV: str = "development"
    DEBUG: bool = True
    # ---- 路由前缀 ----
    # API_PREFIX 会**真正**拼到所有 REST 路由上（main.py 的 include_router(prefix=...)），
    # 且会在根路径响应里回显。改它就能把 /api 整体换成 /v2 之类。
    API_PREFIX: str = "/api"

    # ⚠️ WS_PREFIX **不参与路由注册**，请勿把它当成可配项（已从三份 .env.example 移除）。
    # 真相：三个 WebSocket 端点的路径是**硬编码字面量**
    #   （ws/game.py 的 @router.websocket("/ws/game")，与设计文档 15.1 逐字一致），
    #   main.py 对 ws 路由**不加 prefix**。
    # 本字段目前的唯一用途：拼出启动日志里那行「WebSocket 端点 ...」的展示文本
    #   （main.py → ws.get_router_paths(settings.WS_PREFIX)）。
    # 后果：把它改成 /socket，端点实际仍挂在 /ws/game —— 日志会说谎，比不改还糟。
    # 保留本字段（而不删）是因为日志函数在用它；若将来真要让 WS 前缀可配，
    # 必须同时把三个 ws 模块里的字面量改成拼 prefix，并同步设计文档 15.1。
    WS_PREFIX: str = "/ws"

    # 是否启用后台调度器（tick / 事件 / 分红 / 计息）
    #   true  → 单实例部署（含本地开发）的默认值，行情会自动推进
    #   false → 用于：① 单元测试（不让后台任务偷改数据库）
    #                    ② 多副本部署（只让其中一个副本跑行情，避免价格被重复推进）
    #   这是本轮接入 main.py lifespan 时新增的开关，不改变任何业务规则。
    ENABLE_SCHEDULER: bool = True

    # 是否允许后台任务访问数据库
    #   true  → 正常：tick 会撮合限价单、巡检爆仓、采样落库；事件/分红/计息照常
    #   false → **主动**跳过全部 DB 任务：价格引擎照常跑、照常写 Redis/K线，
    #           但撮合、巡检、计息、分红全部不做。
    #   适用场景：本地/演示环境没起 PostgreSQL，只想看行情跳动。
    #   与下面的「自动熔断」不同：这是人为关闭，不影响健康检查的状态判断。
    ENABLE_DB_TASKS: bool = True

    # ==================== DB 快速失败与熔断（专治 tick 被卡死） ====================
    # 单个 DB 任务的硬超时（秒）。
    #   背景：无 PostgreSQL 时，asyncpg 连一个「丢包不回 RST」的地址默认要等 21s（实测），
    #   而 tick 间隔只有 500ms，会造成任务堆积 + APScheduler 刷屏 skip 日志。
    #   2s 足够完成任何正常的撮合/巡检（数据量很小），又不至于卡住 tick 节奏。
    DB_TASK_TIMEOUT_S: float = Field(default=2.0, gt=0, le=60)
    # 熔断冷却期（秒）：DB 判定不可用后，多久才放行一次「探针」重试。
    # 这才真正解决「每个 tick 都卡 2 秒」—— 首次失败后，后续 tick 全部零开销跳过。
    DB_RETRY_COOLDOWN_S: float = Field(default=30.0, gt=0, le=3600)
    # 探针专用短超时（秒）：探针只问「你回来了吗」，不必等完整业务超时。
    # 若探针也等 2s，则探针时刻仍会把 tick 卡住（真实复现中的 186 次 skip 刷屏即此）。
    DB_PROBE_TIMEOUT_S: float = Field(default=0.5, gt=0, le=10)
    # asyncpg 的连接超时（秒）。
    #   实测：默认配置连丢包地址要 21s 才报错；设为 2 后 2s 即失败。
    #   比靠外部 wait_for 取消更干净：不打断协程、连接池状态更可预期。
    DB_CONNECT_TIMEOUT_S: float = Field(default=2.0, gt=0, le=60)
    # 从连接池取连接的等待上限（秒）。默认 30s 对 500ms 的 tick 太长，
    # 池耗尽时会拖死任务；5s 后直接报错，交由熔断接管。
    DB_POOL_TIMEOUT_S: float = Field(default=5.0, gt=0, le=300)

    # ==================== 基础设施：PostgreSQL ====================
    DATABASE_URL: str = (
        "postgresql+asyncpg://jf:jf_dev_password@localhost:5432/jf_market"
    )
    DB_ECHO: bool = False  # 是否打印 SQL（开发排查用）
    DB_POOL_SIZE: int = Field(default=10, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=20, ge=0)
    DB_POOL_RECYCLE: int = Field(default=1800, ge=-1)  # 秒，防止连接被中间件掐断

    # ==================== 基础设施：Redis ====================
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_MAX_CONNECTIONS: int = Field(default=50, ge=1)
    # ---- Redis 快速失败（与 DB 同构；实测默认每次操作要 4.1s）----
    # 连接超时（秒）：redis-py 默认无限等
    REDIS_CONNECT_TIMEOUT_S: float = Field(default=2.0, gt=0, le=60)
    # 读写命令超时（秒）：略大于连接超时，避免误伤正常但稍慢的批量读
    REDIS_SOCKET_TIMEOUT_S: float = Field(default=3.0, gt=0, le=60)
    # 单个 Redis 操作在任务层的硬超时（秒）
    REDIS_TASK_TIMEOUT_S: float = Field(default=2.0, gt=0, le=60)
    # 熔断冷却期（秒）：Redis 不可用后多久放行一次探针
    REDIS_RETRY_COOLDOWN_S: float = Field(default=30.0, gt=0, le=3600)
    # 探针专用短超时（秒），同 DB_PROBE_TIMEOUT_S
    REDIS_PROBE_TIMEOUT_S: float = Field(default=0.5, gt=0, le=10)

    # 恢复检测探针的调度间隔（秒）。
    #   为什么需要专门一个任务：一旦熔断，热路径（tick）就**不再**发起任何连接，
    #   因此必须有人主动去问「你回来了吗」。否则依赖恢复了系统也不知道，
    #   会一直停留在降级状态。它只在熔断开启时才真的做 IO，平时零开销。
    HEALTH_PROBE_INTERVAL_S: int = Field(default=30, gt=0, le=3600)

    # ==================== WebSocket ====================
    # 每个连接的发送队列长度。
    #   为什么要队列：tick 每 500ms 广播一次，若直接 await ws.send_json()，
    #   一个慢客户端（手机弱网、页面卡顿）就会把整个 tick 循环拖住，
    #   连带影响行情推进与爆仓巡检 —— 与之前 DB/Redis 卡死同一类问题。
    #   改成「入队即返回 + 独立发送任务」后，慢客户端只影响自己。
    WS_QUEUE_MAXSIZE: int = Field(default=64, ge=8, le=4096)
    # 发送单条消息的超时（秒）：超过则认为该连接已不可用，主动断开
    WS_SEND_TIMEOUT_S: float = Field(default=5.0, gt=0, le=60)
    # 心跳：客户端多久没发任何消息就认为需要提醒（前端据此发 ping）
    WS_HEARTBEAT_INTERVAL_S: int = Field(default=30, gt=0, le=600)
    # 断线冻结资金（设计文档 11.6：断线超 30 秒冻结资金、禁止交易）
    WS_OFFLINE_FREEZE_S: int = Field(default=30, gt=0, le=3600)
    # 在线状态巡检间隔（扫描断线超时用户并冻结其资金）
    WS_PRESENCE_SWEEP_INTERVAL_S: int = Field(default=15, gt=0, le=3600)

    # ==================== 挂机惩罚（离线收益打折） ====================
    # 规则：分红/计息的**那一刻**判断玩家是否在线（断线超过阈值秒数）；
    #       离线 → 该笔收益 × OFFLINE_INCOME_MULTIPLIER。不追溯（不按过去在线时长分摊）。
    #
    # 【为什么不复用 WS_OFFLINE_FREEZE_S（30 秒）—— 三个理由，缺一都不行】
    #   ① **数值不同**：规则要求 60 秒，而 frozen 的门槛是 30 秒；
    #   ② **写入时机不同**：frozen 由 15 秒一轮的巡检**滞后**落库
    #      （断线 30 秒后才轮到巡检，最坏再等 15 秒），而分红判定需要「此刻」的状态；
    #   ③ **语义不同**：frozen 是**会话/展示状态**（重连即清，A122 起不再拦交易），
    #      拿它当「这段时间有没有人」用，等于把「掉线了」和「挂机了」混成一件事
    #      （A18/A122 费力把它们拆开，不该在这里又合并回去）。
    # 阈值：断线超过多少秒算「离线」（挂机惩罚生效）
    OFFLINE_INCOME_THRESHOLD_S: int = Field(default=60, gt=0, le=86400)
    # 倍数：离线时的收益倍数（0.1 = 十分之一）。填 1.0 等于**关闭**这个惩罚。
    OFFLINE_INCOME_MULTIPLIER: float = Field(default=0.1, ge=0, le=1)

    # ==================== 认证与令牌 ====================
    JWT_SECRET: str = DEFAULT_JWT_SECRET
    JWT_ALGORITHM: str = "HS256"
    # access token：默认 7 天
    JWT_EXPIRE_MINUTES: int = Field(default=7 * 24 * 60, gt=0)
    # refresh token：默认 30 天
    JWT_REFRESH_EXPIRE_MINUTES: int = Field(default=30 * 24 * 60, gt=0)

    # ==================== 超级导演（仅此一个，硬编码于环境变量） ====================
    SUPER_DIRECTOR_USERNAME: str = "superdirector"
    SUPER_DIRECTOR_PASSWORD: str = ""

    # ==================== 跨域 ====================
    # 逗号分隔或 JSON 数组，例如 http://localhost:5173,https://xxx.vercel.app
    CORS_ORIGINS: CorsOriginList = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
    )

    # ==================== 业务参数（已确认规则） ====================
    # ---- 价格引擎 ----
    # tick 间隔 500ms
    TICK_INTERVAL_MS: int = Field(default=500, ge=50, le=5 * 60 * 1000)

    # ---- 交易 ----
    # 手续费 0.01%，按成交金额，开平各收一次
    FEE_RATE: float = Field(default=0.0001, ge=0, le=0.1)
    # 初始资金 100000 虚拟币
    INITIAL_BALANCE: float = Field(default=100000, gt=0)

    # ==================== 维持保证金率（爆仓线）分级 ====================
    # 【为什么不再是一个固定值】
    #   0.5% 是**为高杠杆设计的**门槛：它衡量的是「剩余资金能覆盖保证金的多少倍」。
    #   固定 0.5% 对低杠杆过于苛刻 —— 1 倍杠杆下玩家花掉 99.5% 的钱，
    #   只剩 0.5% 现金，价格微跌 0.5% 就爆仓（而 1 倍杠杆本身并不激进）。
    #   因此按**开仓时的杠杆**分档：杠杆越低，要求留出的缓冲越小（门槛越低）。
    #
    # 【★ 方向必须搞清楚（本项目曾差一点做反）】
    #   强平条件是 `ratio ≤ 门槛`，而 ratio = (可用资金 + 浮盈) ÷ 占用保证金。
    #   所以**门槛越低 → 触发越晚 → 越宽松**。用户拍板「方案 A：低杠杆更宽松」，
    #   因此低杠杆档的值要比高杠杆档**小**：
    #     1~10 倍   → 0.10%   （1 倍最多可占用 99.8999% 的资金）
    #     11~100 倍 → 0.25%
    #     101~1000 倍 → 0.50%（与旧口径一致，高杠杆不变）
    #   ⚠️ 反向（低杠杆给 1.00%）会把低杠杆变得**比现在更严** —— 那是方案 B，已被否。
    #
    # 【三个值分别是什么】
    #   · MAINTENANCE_MARGIN      → **高杠杆档（101~1000 倍）** 的门槛，
    #     同时也是「改制前的旧持仓」沿用的旧规则值（见 position.position_maintenance_margin）。
    #     ⚠️ 保留这个名字是因为 /api/trade/rules 与多个旧测试都在用它，
    #        语义已写进注释；不要为了“改名更清晰”而改掉它（会连带改契约）。
    #   · MAINTENANCE_MARGIN_MID  → 中杠杆档（11~100 倍）
    #   · MAINTENANCE_MARGIN_LOW  → 低杠杆档（1~10 倍，0 归一到 1）
    #   ⚠️ 三个值的**大小关系必须是 LOW ≤ MID ≤ 高杠杆值**：
    #      门槛越低 → 触发越晚（强平判定是 ratio ≤ 门槛）。
    #      services.position.maintenance_margin_for_leverage() 有断言检查这一条。
    MAINTENANCE_MARGIN: float = Field(default=0.005, ge=0, le=1)
    MAINTENANCE_MARGIN_MID: float = Field(default=0.0025, ge=0, le=1)
    MAINTENANCE_MARGIN_LOW: float = Field(default=0.001, ge=0, le=1)
    # 分档边界（含边界自身）：
    #   杠杆 1~MAINTENANCE_MARGIN_LOW_MAX_LEVERAGE  → 低杠杆档
    #   杠杆 (低, MAINTENANCE_MARGIN_MID_MAX_LEVERAGE] → 中杠杆档
    #   杠杆 以上                                    → 高杠杆档
    # ★ 边界归属（用户明确确认）：杠杆 = 10 用 0.10%（低档）；杠杆 = 11 用 0.25%（中档）。
    #   即：边界**含端点**，且“低杠杆档”覆盖 [1, 10]。
    MAINTENANCE_MARGIN_LOW_MAX_LEVERAGE: int = Field(default=10, ge=1, le=1000)
    MAINTENANCE_MARGIN_MID_MAX_LEVERAGE: int = Field(default=100, ge=1, le=1000)

    # ---- 贷款 ----
    # 最高借款 200000
    LOAN_MAX: float = Field(default=200000, ge=0)
    # 每期 5% 单利
    LOAN_INTEREST_RATE: float = Field(default=0.05, ge=0, le=1)
    # 计息周期 30 秒
    LOAN_INTEREST_INTERVAL_S: int = Field(default=30, gt=0)
    # 大额借款阈值：超过该金额必须限时还清
    LOAN_DUE_THRESHOLD: float = Field(default=100000, ge=0)
    # 大额借款必须 1 小时内还清
    LOAN_DUE_SECONDS: int = Field(default=3600, gt=0)

    # ==================== 事件间隔（P10 接入） ====================
    # 对应文字版 5.3（小测 / 月考 / 期末 / 适应性考试 / 黑天鹅）。
    #
    # 【为什么是「间隔」而不是「调度周期」】
    #   这些是**玩法规则**：决定小测多久来一次。而 tasks/scheduler.py 里的
    #   EVENT_CHECK_INTERVAL_S（60s）是**调度器唤醒周期**，只决定「最晚晚多久发现该触发了」，
    #   两者不同。把间隔配得比唤醒周期还小，事件不会漏，但会晚触发 —— 见 event_task 的告警。
    #
    # 小测：间隔 150s
    QUIZ_INTERVAL_S: int = Field(default=150, gt=0)
    # 月考：间隔 450s
    MONTHLY_INTERVAL_S: int = Field(default=450, gt=0)
    # 期末：间隔 900s
    # （.env.example 原来只预留了它的幅度倍率 FINAL_MULTIPLIER，漏了间隔，此处补上）
    FINAL_INTERVAL_S: int = Field(default=900, gt=0)
    # 适应性考试：间隔 1800s
    ADAPTIVE_INTERVAL_S: int = Field(default=1800, gt=0)

    # ---- 黑天鹅 ----
    # 每 600s 掷一次骰子
    BLACKSWAN_CHECK_INTERVAL_S: int = Field(default=600, gt=0)
    # 1% 概率触发
    BLACKSWAN_PROB: float = Field(default=0.01, ge=0, le=1)
    # 每小时最多触发一次（冷却 3600s）
    BLACKSWAN_COOLDOWN_S: int = Field(default=3600, gt=0)

    # ==================== 分数上限保护（弹性天花板，2026-10-13） ====================
    # 背景：分数系统改造只做了「锦定」（价格 = 均分÷10），**没做上限** ——
    #       实测已出现政治均分 54.4（满分 50）、素养班总分 731.1（上限 600）。
    #       分数没天花板 ⇒ 价格也没天花板，而“均分超过满分”语义上不成立。
    #
    # ⚠️ 这四项由 app/services/score_config.py **注入**到引擎包
    #   （`services/engine/score_limits.py`）—— 引擎包只依赖标准库，
    #    不直接 import 本模块。改这里就能生效，不需要改引擎代码。
    #
    # 涨幅软化起点（0.90 = 分数到上限的 90% 开始衰减涨幅）。
    # ratio=0.90 系数 1.0（全额）；ratio→1.0 系数→ 0（几乎不给涨）。
    # 单位是**比例**，必须在 (0,1) 开区间。
    # ⚠️★ 2026-10-16：这个值只作用于**未被 per-symbol 覆盖**的品种（= 8 个科目）。
    #   三个班级（CLS1/CLS5/CLS8）与体育（PE）用 **0.99**，
    #   写在 services/engine/symbols.py 的品种表里（单真源，不可用环境变量改）。
    #   参数名保持不变（改名会让旧 .env 静默失效，见文件头 SCORE_SOFT_CEILING_RATIO_DEFAULT）。
    SCORE_SOFT_CEILING_RATIO: float = Field(default=SCORE_SOFT_CEILING_RATIO_DEFAULT, gt=0, lt=1)
    # 已到顶（ratio ≥ 1）时，正向考试不再是涨幅而是**强制回落**：
    #   回落量 = -上限 × uniform(min, max)，默认 -0.5% ~ -2%（占满分）。
    # 为什么回落而不是“到顶就停”：需求明确「不是到顶就停」，
    #   而是“达到/超过上限 → 施加回归力，缓和跌下来”。
    SCORE_HARD_CEILING_DROP_MIN: float = Field(default=0.005, gt=0, le=1)
    SCORE_HARD_CEILING_DROP_MAX: float = Field(default=0.02, gt=0, le=1)
    # 每个 tick 拉回「超限部分」的比例（0.05 = 每次拉回超限量的 5%）。
    # ★ 收敛速度：超限量按 0.95^n 衰减，半衰期 ≈ 13.5 个 tick ≈ 6.8 秒（tick=500ms）。
    # 为什么不用“直接夹到上限”：价格 = 分数÷10，瞬间夹紧 = 价格瞬间跳变
    #   = 持仓浮盈亏瞬间变一大截（可能直接被强平）；温和拉回把这笔冲击摊到 ~7 秒。
    SCORE_REGRESSION_RATE: float = Field(default=0.05, gt=0, le=1)
    # ★ 每 tick 回归的**最小步长**（Q1+Q2，2026-10-13 拍板）—— 单位是「分」，不是比例。
    #
    # 为什么需要它（修的是一个真实缺陷）：分数保留 4 位小数，
    #   当超限量很小时（如 0.001），按比例算出的拉回量 0.00005 会被四舍五入掉，
    #   于是分数会**停在上限 + 0.0010 再也不动**（实测 200 tick 与 400 tick 完全相同）。
    # 加了最小步长后每次至少降 0.01（= 量化步长的 100 倍），必然跨过量化台阶。
    #
    # ⚠️ 它与 Q1（触发条件改成 `>=`）是配套的：恰好在上限时 excess = 0，
    #    只有靠最小步长才能实现“涨到 100% → 下一个 tick 开始回落”。
    # 置 0 则关掉最小步长（回归="改回去"，不推荐）。
    SCORE_REGRESSION_MIN_STEP: float = Field(default=0.01, ge=0, le=100)

    # ★★ 2026-10-16 新增（方案 2 · 均值回归）：**每次事件之后**朝初始分回归的强度 λ。
    # 公式：分数 += λ × (初始分 − 分数)
    #   0    = 关闭回归（只剩加法冲击的效果）
    #   0.07 = **默认（2026-10-16 拍板）**
    # 为什么默认是 0.07（而不是 0.01 / 0.05）：
    #   4a+2 上线后复测，**班级**仍有残留下漂。根因不是软化起点，而是「**单边天花板**」：
    #   上行被削（软天花板/硬上限/到顶强制回落）、下行自由，
    #   偏差大小 ∝ 「上限离初始值的距离 ÷ σ」。素养班只剩 30 分余量而 σ≈23。
    #   实测（36h 蒙特卡洛，每次 400 次；已修可复现性）：
    #     λ=0.01 → 素养班 −26.4 / 平行班 −10.8 / 体育 −3.3   ❌
    #     λ=0.05 → 素养班  −7.09 / 平行班  +1.36 / 体育 −0.81  ❌（素养班差 2.09）
    #     λ=0.07 → 素养班  −4.49 / 平行班  +1.01 / 体育 −0.59  ✅ 全部达标
    #     λ=0.10 → 素养班  −2.58 / 平行班  +0.65 / 体育 −0.40  ✅（“太拴死”，不选）
    #   ★ 拍板理由（用户原话）：“0.07 全部达标；与 0.05 的随机性差异肉眼几乎看不出；
    #     拍摄需要可预测的起点” —— 即取「达标」与「保留随机性」的折中。
    #   ⚠️ 0.05 为什么不够：素养班 −7.09 超过 5 分阀值（虽然肉眼看不出来，但会累积成“开局价平移”）。
    # 为什么需要它：只把“乘性”改成“加法”（方案 4a）能消掉**确定性**漂移，
    #   但随机游走的**方差**仍随时间累积（36h 标准差约 ±19 分），极端低分会被永久保留。
    #   回归项把过程从“随机游走”变成“围绕初始分的平稳分布”，方差不再累积。
    # 必须是 [0,1)：≥1 会把分数直接过冲到初始分另一侧甚至变成负数。
    # ⚠️ 只作用于**事件路径**（tick 不改分数，保持“平时分数不动”的设计）。
    SCORE_MEAN_REVERSION_RATE: float = Field(default=0.07, ge=0, lt=1)

    # ==================== 行情熔断（单品种波动过大，2026-10-13） ====================
    # 背景：项目缺「单品种熔断」—— 某科目/班级波动过大时应暂停该品种的**新开仓**，
    #       给玩家冷静时间（灵感《FX 战士久留美》里交易所临时停牌那种）。
    # ★ 不破坏久留美精神：熔断**不救已开的仓**（该爆的爆），只拦“神动加仓”。
    # ★ 判定口径（Q1 拍板）：**滚动 5 分钟窗口** ——
    #       pct = (当前价 − 窗口内最早价) / 窗口内最早价，`abs(pct) >= 阈值` 则触发。
    #   Q2：锁定期间**必须允许平仓**（只拦开仓）。
    #   Q3：频道模式也生效，且导演可手动解除自己频道的。
    #
    # ⚠️ 与 core/circuit.py（依赖熔断：DB/Redis 快速失败）**完全是两回事**，
    #    见 services/market_circuit.py 文件头的对照表。
    #
    # 触发阈值（0.15 = 窗口内涨跌幅绝对值 ≥ 15%）。含等于（>=），
    #   因为“恰好 15%”在需求里被明确列为**应该**触发。
    CIRCUIT_BREAKER_PCT: float = Field(default=0.15, gt=0, le=1)
    # 滚动窗口长度（秒）。窗口内最早的价作为基准。
    CIRCUIT_BREAKER_WINDOW_S: int = Field(default=300, gt=0)
    # 一次熔断的锁定时长（秒）。期间仍**照常记录价格历史**（解锁后立即能判定重触发）。
    CIRCUIT_BREAKER_LOCK_S: int = Field(default=300, gt=0)

    # ==================== 超管后台：批量清理上限（P25 补） ====================
    # 单次 `POST /api/admin/users/bulk-delete` 最多删除的用户数。
    #
    # ★ 为什么需要它（用户拍板：加上限，默认 200）
    #   这个操作的**规模由一个字符串决定**：`e2e_` 与 `e2e_bulk_` 只差几个字符，
    #   而命中数可能从 4 变成 400。删用户是**硬删且不可逆**（连带清掉持仓/结算单/贷款），
    #   所以即使有预览与逐字确认，也需要一道**与人的注意力无关**的刹车。
    #
    # ★ 为什么是 200（与分页上限 MAX_PAGE_LIMIT 同值，不是巧合）：
    #   用户列表一页最多 200 条 —— 也就是说「一屏内能看全的人数」。
    #   要求一次删的可视化范围不超过他能一眼核对的范围，这个数字最好解释。
    #
    # ⚠️ 它**只限制真删**：预览（只读）不受限，且会在结果里回 `exceeds_limit`，
    #    让界面在用户按下删除**之前**就能提示“请缩小前缀范围”。
    BULK_DELETE_MAX: int = Field(default=200, ge=1, le=10000)

    # ==================== 分红（P10 接入） ====================
    # 对应文字版 5.7 / 9.1 / 9.2。四个品种各自一项比例 + 一项间隔。
    # 比例是「占持有市值的百分比小数」（0.05 = 5%），故边界为 0~1。
    #
    # 素养班：5% / 5 分钟
    DIVIDEND_CLASS_ELITE_PCT: float = Field(default=0.05, ge=0, le=1)
    DIVIDEND_CLASS_ELITE_INTERVAL_S: int = Field(default=300, gt=0)
    # 平行班：2.5% / 5 分钟
    DIVIDEND_CLASS_NORMAL_PCT: float = Field(default=0.025, ge=0, le=1)
    DIVIDEND_CLASS_NORMAL_INTERVAL_S: int = Field(default=300, gt=0)
    # 差班：1% / 5 分钟
    DIVIDEND_CLASS_POOR_PCT: float = Field(default=0.01, ge=0, le=1)
    DIVIDEND_CLASS_POOR_INTERVAL_S: int = Field(default=300, gt=0)
    # 体育：1% / 10 分钟
    DIVIDEND_PE_PCT: float = Field(default=0.01, ge=0, le=1)
    DIVIDEND_PE_INTERVAL_S: int = Field(default=600, gt=0)

    # ==================== ticks 表保留与清理（2026-10-14） ====================
    # 背景：ticks 是**全系统写入最频繁的表**，且**只写不读**（当前无任何读取方，
    #       见下方「为什么要清理」的说明）。不清理的话它会无上限增长。
    #
    # ★★ 实际写入速率（**先算清楚再定数字**，否则容易误判严重程度）：
    #   · 采样落库：`TICK_DB_SAMPLE_EVERY = 10` —— 每 10 个 tick 才写一组，
    #     一组 11 行 → 每 5 秒 11 行 ≈ **2.2 行/秒**（**不是** 22 行/秒）；
    #   · 一天 ≈ 19 万行（不是 130 万）；30 天 ≈ 570 万行（不是 4000 万）；
    #   · 单行约 100 字节（含索引）→ 48 小时保留 ≈ **40 MB**。
    #   ⇒ 即使按“一个月不清理”，也只是几百 MB 量级；但长期不清理仍会挤爆
    #     免费层（5GB）并拖慢备份 —— 所以需要保留期，只是不必过度紧张。
    #
    # ★ 为什么保留期是 48 小时（而不是更短）：
    #   · K 线**不在**这张表里（Redis，见 `services/market.append_tick_to_kline`，
    #     每个品种每周期最多 1500 根 1m ≈ 25 小时）—— 所以 48h **覆盖了 K 线的
    #     全部窗口**，清 ticks 绝不会让任何图表变空；
    #   · 留一点余量给「事后排查」：出问题后至少还有两天原始数据可查。
    #   ⚠️ 将来若把 ticks 作为「长期回放」的数据源接入某个读取方，
    #      就必须保证**读取窗口 < 本保留期**（否则那条功能会静默丢数据）。
    TICK_RETENTION_HOURS: int = Field(default=48, gt=0, le=24 * 365)

    # 单批删除的行数（避免长事务锁表）。
    # ★ 为什么要分批：一次 `DELETE` 删 40 万行会形成长事务 ——
    #   它会长时间持有行锁（阻塞玩家下单/结算的写入）并让 WAL 暴涨。
    #   分批时每批一个独立事务，锁持有时间是毫秒级。
    TICK_CLEANUP_BATCH_SIZE: int = Field(default=10000, ge=100, le=200000)

    # 清理任务的执行间隔（秒）。默认 1 小时 —— 相比 48 小时的保留期，
    # 这个频率意味着单次要删的量很小（约一小时的 7900 行），几乎无感。
    TICK_CLEANUP_INTERVAL_S: int = Field(default=3600, gt=0, le=86400)

    # 一次清理最多执行多少批（防止「保留期配错成 0 天」时把表一次删空、
    # 或在异常数据下陷入无限循环）。默认 200 批 × 1 万行 = 单次最多删 200 万行。
    TICK_CLEANUP_MAX_BATCHES: int = Field(default=200, ge=1, le=100000)

    # ==================== 校验器 ====================
    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> List[str]:
        """把 CORS_ORIGINS 从逗号分隔字符串 / JSON 数组统一解析为 list[str]。"""
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            # 兼容 JSON 数组写法：["http://a", "http://b"]
            if text.startswith("["):
                parsed = json.loads(text)
                if not isinstance(parsed, list):
                    raise ValueError("CORS_ORIGINS 的 JSON 形式必须是数组")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in text.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set, frozenset)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("CORS_ORIGINS 只能是逗号分隔字符串或 JSON 数组")

    @field_validator("JWT_ALGORITHM")
    @classmethod
    def _check_jwt_algorithm(cls, value: str) -> str:
        """仅允许 HMAC 系列算法，避免误配 none / 非对称算法导致验签失效。"""
        allowed = {"HS256", "HS384", "HS512"}
        algorithm = value.strip().upper()
        if algorithm not in allowed:
            raise ValueError(f"JWT_ALGORITHM 仅支持 {sorted(allowed)}，当前为 {value!r}")
        return algorithm

    @model_validator(mode="after")
    def _check_production_safety(self) -> "Settings":
        """生产环境强制安全约束，避免带着开发默认值上线。"""
        if self.is_production:
            if not self.JWT_SECRET or self.JWT_SECRET == DEFAULT_JWT_SECRET:
                raise ValueError("生产环境必须通过 JWT_SECRET 设置独立密钥")
            if len(self.JWT_SECRET) < 32:
                raise ValueError("生产环境的 JWT_SECRET 长度必须不少于 32 个字符")
            if not self.SUPER_DIRECTOR_PASSWORD:
                raise ValueError("生产环境必须设置 SUPER_DIRECTOR_PASSWORD")
            if self.DEBUG:
                raise ValueError("生产环境必须将 DEBUG 置为 false")
        return self

    # ==================== 便捷属性 ====================
    @property
    def is_production(self) -> bool:
        """是否为生产环境。"""
        return self.APP_ENV.strip().lower() in PRODUCTION_ENVS

    @property
    def is_development(self) -> bool:
        """是否为开发环境。"""
        return not self.is_production

    @property
    def jwt_expire_seconds(self) -> int:
        """access token 有效秒数。"""
        return self.JWT_EXPIRE_MINUTES * 60

    @property
    def jwt_refresh_expire_seconds(self) -> int:
        """refresh token 有效秒数。"""
        return self.JWT_REFRESH_EXPIRE_MINUTES * 60

    @property
    def database_url_masked(self) -> str:
        """打码后的数据库连接串，供日志输出，避免泄露密码。"""
        return _mask_url_credentials(self.DATABASE_URL)

    @property
    def redis_url_masked(self) -> str:
        """打码后的 Redis 连接串，供日志输出。"""
        return _mask_url_credentials(self.REDIS_URL)


def _mask_url_credentials(url: str) -> str:
    """把 URL 中的密码替换为 ***，例如 postgresql+asyncpg://jf:***@host:5432/db。"""
    if "//" not in url or "@" not in url:
        return url
    scheme, rest = url.split("//", 1)
    credentials, host = rest.split("@", 1)
    if ":" in credentials:
        user, _password = credentials.split(":", 1)
        credentials = f"{user}:***"
    return f"{scheme}//{credentials}@{host}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内缓存的配置单例。

    测试中修改环境变量后，请调用 reset_settings_cache() 再重新获取。
    """
    return Settings()


def reset_settings_cache() -> None:
    """清空配置缓存（供单元测试使用）。"""
    get_settings.cache_clear()


# 便捷单例：from app.core.config import settings
settings = get_settings()
