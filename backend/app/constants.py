# 文件路径: backend/app/constants.py
# 用途: 全局常量 —— 成就定义（配置数据）、成就代号、类别、种子版本。
#
# 为什么需要这个文件
# ------------------------------------------------------------------
#   achievements 表是**配置表**：它不参与业务计算，只是「成就定义」的落库副本。
#   数据源是设计文档 5.3.2 的 `INSERT INTO achievements ...`（原 42 条），
#   另有 2026-10-18 A303 新增的 12 条 AI 量化成就（共 54 条）。
#   以及文字版 10.1~10.9 的分类说明。
#
#   把这些定义放在 app/constants.py（而不是塞进 seed_data.py）的理由：
#     · models/achievement.py 的注释里已明确约定「这些取值属于配置数据，
#       只在 app/constants.py 里维护常量集合」；
#     · 业务代码（未来的 services/achievement.py）与种子脚本都要用同一份定义，
#       放在脚本里会导致「判定逻辑」与「种子数据」两份清单各自漂移；
#     · 常量可被测试直接断言，不必连库。
#
# 【品种数据为什么不在这个文件里】
#   8 科 + 3 班级的价格与 sigma 是**价格引擎的内存常量**
#   （app/services/engine/symbols.py 的 SYMBOLS / SUBJECT_AVERAGES / CLASS_TOTALS）。
#   它们需要每 500ms 被引擎读写，落库毫无收益，因此**没有 symbols 表**，
#   seed_data.py 也就无需灌品种（这一点已与需求方确认）。
#
# 【trigger 的 type 取值】
#   共 42 个 = 原 34 个（设计文档 5.3.2）+ 8 个 AI 量化 type（A303）。
#   ⚠️ 清单见 models/achievement.py 的注释；**真源**是下方 ACHIEVEMENT_TRIGGER_TYPES，
#      导入期会与判定实现 / 事件映射 / 条件文案三张表做一致性自检。
#   不加数据库枚举：成就定义会持续扩充，做成 ENUM 后每加一个成就都要写迁移。

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Final, List, Tuple

__all__ = [
    "AchievementCategory",
    "AchievementSpec",
    "ACHIEVEMENTS",
    "ACHIEVEMENT_BY_CODE",
    "ACHIEVEMENT_CODES",
    "ACHIEVEMENT_TRIGGER_TYPES",
    "EXPECTED_ACHIEVEMENT_COUNT",
    "HIDDEN_ACHIEVEMENT_CODES",
    "HIDDEN_ACHIEVEMENT_COUNT",
    "SEED_VERSION",
    "SUPER_DIRECTOR_DISPLAY_NAME",
    "achievement_by_code",
    "achievements_by_category",
    "validate_definitions",
]


# ===========================================================================
# 类别（文字版 10.1：成就分八类）
# ===========================================================================
class AchievementCategory:
    """成就类别标识（用于前端分组展示，不入库）。

    入库只有 code / name / description / trigger / hidden 五列，
    类别是「展示用的分组」，因此**不写进数据库**，前端按 code 前缀或本常量的
    映射关系自己分组即可（若将来需要在接口里返回，再按需加列）。
    """

    ROOKIE: Final[str] = "rookie"                 # 新手村系列
    CAPITAL: Final[str] = "capital"               # 资金系列
    STREAK: Final[str] = "streak"                 # 连续系列
    BUJI_ROOFTOP: Final[str] = "buji_rooftop"     # 布吉天台系列
    LEVERAGE: Final[str] = "leverage"             # 杠杆系列
    LOAN: Final[str] = "loan"                     # 贷款系列
    HIDDEN: Final[str] = "hidden"                 # 隐藏成就（按文档分类）
    EASTER_EGG: Final[str] = "easter_egg"         # 拍摄彩蛋成就
    #: AI 量化系列（2026-10-18，A303）。第 9 类 —— 已有的 8 类都是按
    #: 「玩家与行情/贷款的关系」分的，而这一批全部关于「玩家与 AI 的关系」，
    #: 塞进任何一个旧类别都会让那个类别的语义变得不准确。
    AI_QUANT: Final[str] = "ai_quant"

    LABELS: Final[Dict[str, str]] = {
        ROOKIE: "新手村系列",
        CAPITAL: "资金系列",
        STREAK: "连续系列",
        BUJI_ROOFTOP: "布吉天台系列",
        LEVERAGE: "杠杆系列",
        LOAN: "贷款系列",
        HIDDEN: "隐藏成就",
        EASTER_EGG: "拍摄彩蛋成就",
        AI_QUANT: "赛博量化系列",
    }

    ALL: Final[Tuple[str, ...]] = (
        ROOKIE,
        CAPITAL,
        STREAK,
        BUJI_ROOFTOP,
        LEVERAGE,
        LOAN,
        HIDDEN,
        EASTER_EGG,
        AI_QUANT,
    )


# ===========================================================================
# 成就定义
# ===========================================================================
@dataclass(frozen=True)
class AchievementSpec:
    """一条成就定义（与 achievements 表的列一一对应）。

    :param code:        成就代号（唯一，业务代码用它判断，不要用可变的 name）
    :param name:        展示名称
    :param description: 描述文案
    :param trigger:     触发条件（入库为 JSONB）
    :param category:    类别（仅用于展示分组，不入库）
    :param hidden:      是否隐藏（未解锁前不在列表展示）
    """

    code: str
    name: str
    description: str
    trigger: Dict[str, Any] = field(default_factory=dict)
    category: str = AchievementCategory.ROOKIE
    hidden: bool = False


# ---------------------------------------------------------------------------
# 原设计文档 5.3.2 的 42 条成就（严格照搬 INSERT 顺序与文案）
# ⚠️ 当前总数已不是 42：另有下方 A303 新增的 12 条 → 真源是 EXPECTED_ACHIEVEMENT_COUNT。
#
# ⚠️ 一处文档内部不一致，这里以**设计文档 5.3.2 的 SQL** 为准（它是数据定义）：
#    文字版 10.8 把 8 条列为「隐藏成就」，但 5.3.2 的 SQL 里它们的 hidden = FALSE；
#    只有 10.9 的 5 条拍摄彩蛋成就才是 hidden = TRUE。
#    因此本文件保持：hidden 仅 5 条为 True（与 SQL 一致）。
#    若希望 10.8 那 8 条也不在列表展示，把它们的 hidden 改成 True 即可 —— 已登记待确认。
# ---------------------------------------------------------------------------
ACHIEVEMENTS: Final[Tuple[AchievementSpec, ...]] = (
    # ---------------- 新手村系列（5 条，10.2）----------------
    AchievementSpec(
        code="first_liquidation",
        name="第一滴血",
        description="你终于知道什么叫“胃痛”了。",
        trigger={"type": "liquidation", "count": 1},
        category=AchievementCategory.ROOKIE,
    ),
    AchievementSpec(
        code="first_loan",
        name="花呗少年",
        description="借的时候很爽，还的时候……",
        trigger={"type": "loan", "count": 1},
        category=AchievementCategory.ROOKIE,
    ),
    AchievementSpec(
        code="first_negative",
        name="负翁",
        description="恭喜你，资产为负，人生为正。",
        trigger={"type": "negative", "count": 1},
        category=AchievementCategory.ROOKIE,
    ),
    AchievementSpec(
        code="first_rooftop",
        name="天台见",
        description="鹏城实验的天台，风景独好。",
        trigger={"type": "rooftop", "count": 1},
        category=AchievementCategory.ROOKIE,
    ),
    AchievementSpec(
        code="first_big_loss",
        name="韭菜的自我修养",
        description="割肉不疼，疼的是没割。",
        trigger={"type": "loss_pct", "value": 0.5},
        category=AchievementCategory.ROOKIE,
    ),
    # ---------------- 资金系列（6 条，10.3）----------------
    AchievementSpec(
        code="double",
        name="双倍快乐",
        description="翻倍一时爽，一直翻倍一直爽。",
        trigger={"type": "balance_double"},
        category=AchievementCategory.CAPITAL,
    ),
    AchievementSpec(
        code="overnight_rich",
        name="一夜暴富",
        description="这次是真的，不是梦。",
        trigger={"type": "profit_pct", "value": 1.0},
        category=AchievementCategory.CAPITAL,
    ),
    AchievementSpec(
        code="overnight_poor",
        name="一夜暴负",
        description="梦里什么都有，除了钱。",
        trigger={"type": "loss_pct", "value": 1.0},
        category=AchievementCategory.CAPITAL,
    ),
    AchievementSpec(
        code="back_to_zero",
        name="从零开始的异世界生活",
        description="恭喜你，回到了最初的起点。",
        trigger={"type": "balance_zero"},
        category=AchievementCategory.CAPITAL,
    ),
    AchievementSpec(
        code="on_wind",
        name="站在风口上",
        description="猪都能飞，何况是你。",
        trigger={"type": "daily_profit_pct", "value": 5.0},
        category=AchievementCategory.CAPITAL,
    ),
    AchievementSpec(
        code="big_victim",
        name="大冤种",
        description="你就是那个大冤种。",
        trigger={"type": "daily_loss_pct", "value": 5.0},
        category=AchievementCategory.CAPITAL,
    ),
    # ---------------- 连续系列（5 条，10.4）----------------
    AchievementSpec(
        code="ten_wins",
        name="十连胜",
        description="你是庄家派来的卧底吧？",
        trigger={"type": "win_streak", "count": 10},
        category=AchievementCategory.STREAK,
    ),
    AchievementSpec(
        code="ten_losses",
        name="十连跪",
        description="反向操作，别墅靠海。",
        trigger={"type": "loss_streak", "count": 10},
        category=AchievementCategory.STREAK,
    ),
    AchievementSpec(
        code="twenty_losses",
        name="蚌埠住了",
        description="真的蚌埠住了。",
        trigger={"type": "loss_streak", "count": 20},
        category=AchievementCategory.STREAK,
    ),
    AchievementSpec(
        code="broken",
        name="破防了",
        description="破防了，但没完全破。",
        trigger={"type": "loss_pct_continue", "value": 0.5},
        category=AchievementCategory.STREAK,
    ),
    AchievementSpec(
        code="thank_you",
        name="我真的会谢",
        description="谢谢你，庄家。",
        trigger={"type": "reopen_within", "seconds": 60},
        category=AchievementCategory.STREAK,
    ),
    # ---------------- 布吉天台系列（3 条，10.5）----------------
    AchievementSpec(
        code="spring_forever",
        name="实验之路春常在",
        description="实验的春天，永远在你心中。",
        trigger={"type": "reset_3_no_buji_no_rooftop"},
        category=AchievementCategory.BUJI_ROOFTOP,
    ),
    AchievementSpec(
        code="buji_person",
        name="我早就是布吉人了",
        description="布吉中学，你的第二故乡。",
        trigger={"type": "reset_3_all_buji"},
        category=AchievementCategory.BUJI_ROOFTOP,
    ),
    AchievementSpec(
        code="fuck_dealer",
        name="欸庄家我操你妈",
        description="庄家：关我什么事？",
        trigger={"type": "reset_3_all_rooftop"},
        category=AchievementCategory.BUJI_ROOFTOP,
    ),
    # ---------------- 杠杆系列（5 条，10.6）----------------
    AchievementSpec(
        code="small_gamble",
        name="小赌怡情",
        description="小赌怡情，大赌伤身。",
        trigger={"type": "leverage", "value": 10},
        category=AchievementCategory.LEVERAGE,
    ),
    AchievementSpec(
        code="big_gamble",
        name="大赌伤身",
        description="你已进入危险区。",
        trigger={"type": "leverage", "value": 100},
        category=AchievementCategory.LEVERAGE,
    ),
    AchievementSpec(
        code="all_in",
        name="梭哈是一种智慧",
        description="梭哈，是一种智慧。",
        trigger={"type": "leverage", "value": 1000},
        category=AchievementCategory.LEVERAGE,
    ),
    AchievementSpec(
        code="leverage_win",
        name="杠杆拉满，人生圆满",
        description="你就是天选之子。",
        trigger={"type": "leverage_win", "value": 1000},
        category=AchievementCategory.LEVERAGE,
    ),
    AchievementSpec(
        code="leverage_lose",
        name="杠杆拉满，人生完蛋",
        description="天选之子，选错了天。",
        trigger={"type": "leverage_loss", "value": 1000},
        category=AchievementCategory.LEVERAGE,
    ),
    # ---------------- 贷款系列（5 条，10.7）----------------
    AchievementSpec(
        code="loan_advanced",
        name="花呗少年（进阶）",
        description="花呗少年，长大了。",
        trigger={"type": "loan", "value": 100000},
        category=AchievementCategory.LOAN,
    ),
    AchievementSpec(
        code="one_hour_limit",
        name="1 小时极限",
        description="极限操作，你是高手。",
        trigger={"type": "loan_repay_within", "value": 3600},
        category=AchievementCategory.LOAN,
    ),
    AchievementSpec(
        code="interest_snowball",
        name="利息滚雪球",
        description="雪球越滚越大，你越跑越慢。",
        trigger={"type": "interest_over_principal"},
        category=AchievementCategory.LOAN,
    ),
    AchievementSpec(
        code="rooftop_advanced",
        name="上天台（进阶）",
        description="天台风大，记得多穿点。",
        trigger={"type": "rooftop", "count": 5},
        category=AchievementCategory.LOAN,
    ),
    AchievementSpec(
        code="sorry_family",
        name="事到如今，最对不起的就是家人",
        description="你终于明白了久留美的心情。",
        # 与 loan_advanced 同为 loan/value=100000：一条是「额度突破」的里程碑，
        # 一条是「负债压顶」的叙事成就，触发条件相同但语义不同，故两条都保留。
        trigger={"type": "loan", "value": 100000},
        category=AchievementCategory.LOAN,
    ),
    # ---------------- 隐藏成就（8 条，10.8）----------------
    AchievementSpec(
        code="thank_you_market",
        name="我听我说谢谢你",
        description="谢谢你，为市场提供流动性。",
        trigger={"type": "sell_lowest_3"},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="reverse_indicator",
        name="反向指标",
        description="你就是市场的反向指标。",
        trigger={"type": "buy_highest_3"},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="stable_loss",
        name="稳定亏损",
        description="稳定亏损，也是一种稳定。",
        trigger={"type": "stable_loss_10"},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="zen_trade",
        name="佛系交易",
        description="佛系交易，心如止水。",
        trigger={"type": "no_trade_1h"},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="liver_king",
        name="肝帝",
        description="肝帝，你的肝还好吗？",
        trigger={"type": "trade_4h"},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="night_owl",
        name="夜猫子",
        description="夜猫子，你的头发还好吗？",
        trigger={"type": "trade_2_5am"},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="reinstall",
        name="卸载又装",
        description="卸载又装，装了又卸。",
        trigger={"type": "reset", "count": 5},
        category=AchievementCategory.HIDDEN,
    ),
    AchievementSpec(
        code="not_convinced",
        name="就是不服",
        description="就是不服，再来一次。",
        trigger={"type": "liquidation_within", "seconds": 600},
        category=AchievementCategory.HIDDEN,
    ),
    # ---------------- 拍摄彩蛋成就（5 条，10.9；hidden=True）----------------
    AchievementSpec(
        code="director_son",
        name="导演亲儿子",
        description="导演：这是为你好。",
        trigger={"type": "director_liquidate", "count": 3},
        category=AchievementCategory.EASTER_EGG,
        hidden=True,
    ),
    AchievementSpec(
        code="director_abandoned",
        name="导演弃子",
        description="导演：放弃你了。",
        trigger={"type": "director_liquidate", "count": 10},
        category=AchievementCategory.EASTER_EGG,
        hidden=True,
    ),
    AchievementSpec(
        code="insert_victim",
        name="插针受害者",
        description="那一针，扎心了。",
        trigger={"type": "insert_liquidation"},
        category=AchievementCategory.EASTER_EGG,
        hidden=True,
    ),
    AchievementSpec(
        code="news_victim",
        name="新闻受害者",
        description="新闻说涨，你买了，跌了。",
        trigger={"type": "news_loss"},
        category=AchievementCategory.EASTER_EGG,
        hidden=True,
    ),
    AchievementSpec(
        code="reverse_news",
        name="反向新闻",
        description="你比新闻还懂市场。",
        trigger={"type": "news_reverse_win"},
        category=AchievementCategory.EASTER_EGG,
        hidden=True,
    ),

    # ---------------- 赛博量化系列（12 条，2026-10-18，A303）----------------
    #
    # ⚠️ 这一批的文案是我写的（需求只给了成就名与触发条件，没给描述文案）。
    #    风格对齐已有成就：一两句、带戏谑、**不剧透具体数值**
    #    （数值条件由 achievement_condition.py 统一翻译成 condition_text 下发）。
    #
    # ⚠️ 分类归属：按拍板，只有「人工智障」与「赛博久留美」进 buji_rooftop
    #    （它们是“主账户结局”叙事的一部分），其余 10 条进新类 ai_quant。
    #    ★ 注意：隐藏成就的 category 也是 ai_quant 而不是 hidden ——
    #      category 仅用于**后端分组统计**（不入库、不下发前端，见类 docstring），
    #      而 hidden 是**独立的过滤开关**，两者互不影响。

    # ---- 账单类（看 AI 到底帮你赚了还是亏了）----
    AchievementSpec(
        code="cyber_worker",
        name="赛博包身工",
        description="AI 烧掉了一万多点算力，还倒欠一笔。你不是在炒股，你是在给它发工资。",
        # 单策略口径：cost > 10000 且 pnl < 0
        trigger={"type": "strategy_ai_cost_vs_pnl", "mode": "negative", "min_cost": 10000},
        category=AchievementCategory.AI_QUANT,
        hidden=True,
    ),
    AchievementSpec(
        code="reverse_money_printer",
        name="反向印钞机",
        description="算力花得比赚得多。它在认真地、稳定地、持续地帮你亏钱。",
        # 单策略口径：cost > pnl 且 cost > 5000
        trigger={"type": "strategy_ai_cost_vs_pnl", "mode": "cost_over_pnl", "min_cost": 5000},
        category=AchievementCategory.AI_QUANT,
    ),
    AchievementSpec(
        code="cyber_traitor",
        name="赛博叛徒",
        description="花钱请 AI 炒股，它一分没亏也没赚 —— 只是把你的钱原样递回来，还顺走了五千点算力。",
        # 单策略口径：|pnl| < 100 且 cost > 5000（拍板 Q3：绝对值）
        trigger={
            "type": "strategy_ai_cost_vs_pnl",
            "mode": "small_loss",
            "min_cost": 5000,
            "max_abs_pnl": 100,
        },
        category=AchievementCategory.AI_QUANT,
        hidden=True,
    ),

    # ---- 状态 / 风控类 ----
    AchievementSpec(
        code="artificial_idiot",
        name="人工智障",
        description="策略仓爆了。它一路扛单扛到保证金见底，全程没有一次回头。",
        trigger={"type": "strategy_status", "status": "liquidated"},
        category=AchievementCategory.BUJI_ROOFTOP,
    ),
    AchievementSpec(
        code="passive_income",
        name="全自动睡后收入",
        description="让 AI 连轴转了 24 小时。你是不是也希望自己也能这么努力。",
        trigger={"type": "strategy_running_hours", "hours": 24},
        category=AchievementCategory.AI_QUANT,
    ),
    AchievementSpec(
        code="firepower_anxiety",
        name="火力不足恐惧症",
        description="单次给策略池灌了一百万点。它烧的是算力，你烧的是安全感。",
        trigger={"type": "strategy_deposit_large", "min_amount": 1000000},
        category=AchievementCategory.AI_QUANT,
    ),
    AchievementSpec(
        code="cyber_pawn",
        name="赛博卒子",
        description="池子只剩不到一百点，AI 被迫停工。它连最后一顿饭都没吃上。",
        trigger={"type": "strategy_status", "status": "insufficient_funds", "max_pool": 100},
        category=AchievementCategory.AI_QUANT,
    ),
    AchievementSpec(
        code="full_stack_leek",
        name="全栈韭菜",
        description="T1、T2、T3 三种引擎你都试过了，每种都真切地跑过一遍。韭菜的自我修养：先把工具全买齐。",
        trigger={"type": "strategy_all_tiers", "tiers": ["T1", "T2", "T3"], "min_seconds": 60},
        category=AchievementCategory.AI_QUANT,
    ),

    # ---- 剧情彩蛋类 ----
    AchievementSpec(
        code="cyber_kurumi",
        name="赛博久留美",
        description="主账户还有十万以上，你的策略却在里面爆了仓。人没事，AI 先走一步。",
        trigger={"type": "strategy_status", "status": "liquidated", "min_balance": 100000},
        category=AchievementCategory.BUJI_ROOFTOP,
    ),
    AchievementSpec(
        code="flesh_buji_cyber_shenzhen",
        name="肉身布吉，赛博深圳",
        description="人已经离开鹏城实验了，AI 还在里面替你赚钱 —— 而且真的在赚。这就是赛博分身。",
        trigger={"type": "strategy_profit_after_ruin", "outcomes": ["buji", "rooftop"]},
        category=AchievementCategory.AI_QUANT,
        hidden=True,
    ),
    AchievementSpec(
        code="top_hedge",
        name="顶级对冲",
        description="手动单和策略仓方向相反，两边同时亏。你不是在对冲，你是在双向下注。",
        trigger={"type": "strategy_hedge_both_losing"},
        category=AchievementCategory.AI_QUANT,
        hidden=True,
    ),
    AchievementSpec(
        code="foreseen",
        name="我早有预料",
        description="黑天鹅落地前 60 秒，你把策略按停了。你知道点什么。",
        trigger={"type": "strategy_pause_before_black_swan", "seconds": 60},
        category=AchievementCategory.AI_QUANT,
        hidden=True,
    ),
)


# ===========================================================================
# 派生常量
# ===========================================================================
#: code → 定义，便于业务代码按代号取定义
ACHIEVEMENT_BY_CODE: Final[Dict[str, AchievementSpec]] = {
    spec.code: spec for spec in ACHIEVEMENTS
}

#: 全部成就代号集合（校验用：确认没有重复 code）
ACHIEVEMENT_CODES: Final[frozenset[str]] = frozenset(ACHIEVEMENT_BY_CODE)

#: 需要隐藏的成就数量（未解锁前不在列表展示）
HIDDEN_ACHIEVEMENT_COUNT: Final[int] = sum(1 for spec in ACHIEVEMENTS if spec.hidden)

#: trigger.type 的全部合法取值（原 34 + A303 新增 8 = 42 个）。
#: ⚠️ 数量不要写进断言：一律用 `len(ACHIEVEMENT_TRIGGER_TYPES)` 派生（S33）。
#: 来源：models/achievement.py 注释里的清单；成就模块做触发判定时用它做白名单校验，
#: 避免出现「库里配了一个代码里不认识的 type，玩家永远解锁不了」这种静默故障。
#:
#: ⚠️ 这个集合必须与下列三处**一一对应**（导入期会自检，不同步直接报错）：
#:   · services/achievement.py 的 TRIGGER_HANDLERS（判定实现）
#:   · services/achievement.py 的 TRIGGER_EVENTS  （事件映射）
#:   · services/achievement_condition.py 的 _DESCRIBERS（中文条件文案）
ACHIEVEMENT_TRIGGER_TYPES: Final[frozenset[str]] = frozenset(
    {
        "liquidation",
        "loan",
        "negative",
        "rooftop",
        "loss_pct",
        "balance_double",
        "profit_pct",
        "balance_zero",
        "daily_profit_pct",
        "daily_loss_pct",
        "win_streak",
        "loss_streak",
        "loss_pct_continue",
        "reopen_within",
        "reset_3_no_buji_no_rooftop",
        "reset_3_all_buji",
        "reset_3_all_rooftop",
        "leverage",
        "leverage_win",
        "leverage_loss",
        "loan_repay_within",
        "interest_over_principal",
        "sell_lowest_3",
        "buy_highest_3",
        "stable_loss_10",
        "no_trade_1h",
        "trade_4h",
        "trade_2_5am",
        "reset",
        "liquidation_within",
        "director_liquidate",
        "insert_liquidation",
        "news_loss",
        "news_reverse_win",

        # ---- 赛博量化系列（2026-10-18，A303）----
        #
        # ★ 为什么 12 个成就只加了 8 个 type（而不是 12 个）：
        #   三组成就本质是**同一个谓词的不同阀值**，拆开写会变成
        #   8 份复制粘贴的 handler，且以后改一处忘了另两处就是 S8。
        #     ① #1/#2/#3 → 全是 (cumulative_ai_cost, cumulative_pnl) 的函数
        #     ② #4/#7/#9 → 全是 (status, 可选 pool / balance) 的函数
        #   剩下的 6 个各自独立（时长 / 三引擎 / 入金 / 主账户结局 / 反向单 / 黑天鹅）。
        "strategy_ai_cost_vs_pnl",          # ① 账单类：#1 赛博包身工 / #2 反向印钞机 / #3 赛博叛徒
        "strategy_status",                  # ② 状态类：#4 人工智障 / #7 赛博卒子 / #9 赛博久留美
        "strategy_running_hours",           # #5 全自动睡后收入
        "strategy_all_tiers",               # #8 全栈韭菜
        "strategy_deposit_large",           # #6 火力不足恐惧症
        "strategy_profit_after_ruin",       # #10 肉身布吉，赛博深圳
        "strategy_hedge_both_losing",       # #11 顶级对冲
        "strategy_pause_before_black_swan", # #12 我早有预料
    }
)

# ---------------------------------------------------------------------------
# 成就总数的**单一真源**（2026-10-18，A303）
# ---------------------------------------------------------------------------
# ★★ 为什么必须有这个常量（而不是让测试各自写 `== 54`）：
#   加这 12 条之前，「42」这个数字在代码与测试里被硬编码了 **30 处**
#   （test_seed_data.py 22 处、test_achievement.py 3 处、
#     verify_achievement_condition.py 4 处、以及 constants 自身）。
#   每加一批成就就要改 30 个地方，而且**总有几个会漏** —— 漏掉的那处一旦
#   是断言，测试就变成“过期但绿的”；一旦是循环上限，新成就就静默漏测。
#   这就是 docs/09 S33 说的：「不需要想、只是跟着改」的数字，必须派生。
#
# ★ 为什么这个数字本身不能“自动算出来”：
#   它代表“设计上应该有多少条”，是一份**独立的第二意见**。
#   若写成 `len(ACHIEVEMENTS)`，就变成 A == A 的恒等式，永远绿、等于没测。
#   ⇒ 所以这里保留一处人工数字，其余全部引用它。
#   新增成就时：只改这一个数字 + 下面加一条 spec。
EXPECTED_ACHIEVEMENT_COUNT: Final[int] = 54

# ---------------------------------------------------------------------------
# 隐藏成就的**代号清单**（而不是只存一个数量）
# ---------------------------------------------------------------------------
# ★ 为什么从「数量 == 5」改成「清单」：
#   数量只能告诉你“多了/少了 1 条”，但**说不出是哪一条**。而隐藏成就是
#   最容易出错的一类（改 hidden 标记就静默改变游戏浓度，不报错）。
#   存清单后，报错能直接指向具体代号。
#   ★ 这也是 S33 的正确用法：清单需要**想**（“这条该不该隐藏？”）
#     → 硬编码；数量只需要跟着变 → 派生（= len(清单)）。
HIDDEN_ACHIEVEMENT_CODES: Final[frozenset[str]] = frozenset(
    {
        # 原拍摄彩蛋成就（10.9）5 条
        "director_son",
        "director_abandoned",
        "insert_victim",
        "news_victim",
        "reverse_news",
        # 赛博量化系列（A303）5 条
        "cyber_worker",
        "cyber_traitor",
        "flesh_buji_cyber_shenzhen",
        "top_hedge",
        "foreseen",
    }
)

#: 种子数据版本。改动 ACHIEVEMENTS 后应递增，
#: 便于排查「线上库里的成就定义是哪个版本的种子灌进去的」。
#:
#: 1.1.0（2026-10-18，A303）：新增 12 条赛博量化成就（42 → 54 条）。
#: ⚠️ **只改这里的常量不会让线上多出成就** —— 必须重跑 `python -m scripts.seed_data`
#:    （那会把新定义 upsert 进 achievements 表）。否则：
#:    · 代码里有定义、库里没行 → _load_achievement_ids 告警一次，新成就永远解不开；
#:    · 而玩家界面看不出任何异常（列表接口只读库）。
SEED_VERSION: Final[str] = "1.1.0"

#: 种子脚本不会改动超管账号的余额；这里只用于展示/日志。
SUPER_DIRECTOR_DISPLAY_NAME: Final[str] = "超级导演（系统账号）"

#: 辅助函数（语义化取值，避免各处硬编码字符串）
def achievement_by_code(code: str) -> AchievementSpec | None:
    """按代号取成就定义；不存在返回 None。"""
    return ACHIEVEMENT_BY_CODE.get(code)


def achievements_by_category(category: str) -> List[AchievementSpec]:
    """按类别列出成就（顺序与 ACHIEVEMENTS 一致）。"""
    return [spec for spec in ACHIEVEMENTS if spec.category == category]


def validate_definitions() -> None:
    """自检：确保定义本身没有低级错误。

    被 seed_data.py 与测试共同调用。检查项：
      · code 不重复
      · 名称/描述非空
      · trigger 必须是 dict 且其 type 在白名单内
      · 类别必须在九类之内
      · 总数等于 EXPECTED_ACHIEVEMENT_COUNT（单一真源）
      · 隐藏成就集合等于 HIDDEN_ACHIEVEMENT_CODES（清单，不是数量）
    """
    if len(ACHIEVEMENTS) != len(ACHIEVEMENT_BY_CODE):
        duplicates = [
            spec.code for spec in ACHIEVEMENTS if [s.code for s in ACHIEVEMENTS].count(spec.code) > 1
        ]
        raise ValueError(f"成就 code 有重复：{sorted(set(duplicates))}")

    for spec in ACHIEVEMENTS:
        if not spec.name.strip():
            raise ValueError(f"成就 {spec.code} 缺少名称")
        if not spec.description.strip():
            raise ValueError(f"成就 {spec.code} 缺少描述")
        if not isinstance(spec.trigger, dict):
            raise ValueError(f"成就 {spec.code} 的 trigger 必须是 dict")
        trigger_type = spec.trigger.get("type")
        if trigger_type not in ACHIEVEMENT_TRIGGER_TYPES:
            raise ValueError(f"成就 {spec.code} 的 trigger.type 非法：{trigger_type!r}")
        if spec.category not in AchievementCategory.ALL:
            raise ValueError(f"成就 {spec.code} 的类别非法：{spec.category!r}")

    # ---- 总数：与单一真源对比（不是 len(ACHIEVEMENTS) 自比，那是恒等式）----
    if len(ACHIEVEMENTS) != EXPECTED_ACHIEVEMENT_COUNT:
        raise ValueError(
            f"成就总数应为 {EXPECTED_ACHIEVEMENT_COUNT} 条，实际 {len(ACHIEVEMENTS)} 条。"
            "新增/删除成就时请同步修改 constants.EXPECTED_ACHIEVEMENT_COUNT。"
        )

    # ---- 隐藏成就：比**清单**而不是数量 ----
    # ★ 为什么报错里要给出“差集”：只说“应为 10 条实际 11 条”的话，
    #   维护者还得自己去一页页找是哪个 spec 的 hidden 标记写错了。
    actual_hidden = frozenset(spec.code for spec in ACHIEVEMENTS if spec.hidden)
    if actual_hidden != HIDDEN_ACHIEVEMENT_CODES:
        raise ValueError(
            "隐藏成就集合与 HIDDEN_ACHIEVEMENT_CODES 不一致：\n"
            f"  实际隐藏但清单里没有: {sorted(actual_hidden - HIDDEN_ACHIEVEMENT_CODES)}\n"
            f"  清单里有但实际未隐藏: {sorted(HIDDEN_ACHIEVEMENT_CODES - actual_hidden)}"
        )

    # ---- 清单里的代号必须真实存在（防拼写错误）----
    unknown = HIDDEN_ACHIEVEMENT_CODES - ACHIEVEMENT_CODES
    if unknown:
        raise ValueError(f"HIDDEN_ACHIEVEMENT_CODES 里有不存在的成就代号：{sorted(unknown)}")
