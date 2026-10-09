# 文件路径: backend/app/services/engine/news.py
# 用途: 新闻生成逻辑 —— 把「事件/插针」翻译成人话，喂给前端新闻滚动条。
#
# 设计说明（文字版 5.3 事件触发 / 设计文档 7.7 新闻生成）
# ------------------------------------------------------------------
# 三条硬性要求（全部由本文件在导入时机械校验，不靠人自觉）：
#   1) **不暴露具体数字** —— 新闻正文里不得出现任何阿拉伯数字。
#      原因：涨跌幅度是导演的暗牌，一旦新闻写「数学暴跌 8%」，
#      玩家就能算出该不该加仓，市场博弈就没了。
#   2) **带来源** —— 据传 / 消息人士称 / 市场传闻 / 知情人士透露 / 教务处内部消息
#   3) **带情绪词** —— 恐慌 / 涌入 / 观望 / 抛售 / 抄底 / 疯狂 / 理性
#      情绪词是给玩家的「方向暗示」，但只说方向不说幅度。
#
# 【与设计文档 7.7 的两处差异】
#   1) 文档的模板里把事件名写死了（如「据传本次{subject}月考难度较大」），
#      但同一个函数也被小测/期末复用时文案就错了。本实现把考试名参数化为 {exam}，
#      传入当前事件的中文名（小测/月考/期末/适应性考试/黑天鹅）。
#   2) 文档的 generate_news 每影响一个品种就生成一条新闻，
#      而文字版 5.3 明确写「事件触发时，系统还会生成一到三条新闻」。
#      本实现按后者：条数落在 1~3 条（events.NEWS_COUNT_RANGE），
#      从受影响品种中随机抽取（品种数不足则按实际条数上限）。
#      ⚠️ 待确认：若你要的是「每个受影响品种都必须有一条新闻」，说一声即可改。

from __future__ import annotations

import random
import re
from typing import Any, Dict, List, Optional

from app.services.engine.events import EVENT_LABELS, NEWS_COUNT_RANGE
from app.services.engine.symbols import SYMBOLS, get_name

__all__ = [
    "NEWS_SOURCES",
    "SENTIMENT_WORDS",
    "SIGNAL_EVENT_TYPES",
    "FLAVOR_EVENT_TYPES",
    "news_kind",
    "generate_news",
    "generate_pin_news",
    "render_template",
    "assert_templates_clean",
]


# ===========================================================================
# 信号分级（kind）
# ---------------------------------------------------------------------------
# 【为什么要分级】
#   并不是每一条新闻都值得打断玩家。影响判断的消息（事件/插针/公告）
#   必须让玩家看到 —— 否则他会在毫不知情的情况下继续持仓；
#   而“食堂菜价”“门卫室煎饼摊”这类纯氛围内容只要滚过去就行。
#   把两者混在一起要么“弹窗满天飞”，要么“重要事件被淹没在花边里”。
#
# 【关键取向：未知一律当 signal】
#   下方的 news_kind() 对**任何不认识的 event_type 都返回 signal**。
#   因为两种误判的代价不对称：
#     · 把信号当氛围 → 玩家没看到事件，弹窗没了，**不知情地持仓**（危险）
#     · 把氛围当信号 → 多看一个 Toast（只是烦，不影响判断）
#   所以默认值选安全的那一侧（与 models/news.py 的 server_default 一致）。
#
# 【当前实际取值】
#   引擎生成的新闻全部来自事件/插针 → 目前**全是 signal**。
#   flavor 留给“环境新闻”（现由前端本地循环生成，不经过后端）。
#   保留 FLAVOR_EVENT_TYPES 而不是直接返回常量，是为了：
#     · 让“以后导演可以发一条氛围新闻”有一个明确的接入点；
#     · 让测试可以断言“未知 type → signal”这个取舍本身。
# ===========================================================================

#: 这些事件类型的新闻属于「信号」：影响判断，前端必须弹出来
SIGNAL_EVENT_TYPES: frozenset = frozenset(
    {"quiz", "monthly", "final", "adaptive", "black_swan", "pin", "dividend"}
)

#: 这些事件类型的新闻属于「氛围」：只需滚动播报
FLAVOR_EVENT_TYPES: frozenset = frozenset({"flavor", "ambient"})


def news_kind(event_type: Optional[str]) -> str:
    """把事件类型映射为新闻分级（signal / flavor）。

    ★ **未知或缺失的 event_type 一律返回 'signal'** —— 见上方【关键取向】。
      不要改成“未知则 flavor”：那会让后端将来新增一种事件时，
      玩家默认看不到它，而且**不会报任何错**。

    :param event_type: 事件类型（quiz / monthly / final / adaptive / black_swan /
                       pin / dividend / flavor …），可为 None
    :return: 'signal' 或 'flavor'
    """
    if event_type is not None and event_type in FLAVOR_EVENT_TYPES:
        return "flavor"
    return "signal"

# ===========================================================================
# 来源词库（文字版 5.3 明确点名的五个）
# ===========================================================================
NEWS_SOURCES: List[str] = [
    "据传",
    "消息人士称",
    "市场传闻",
    "知情人士透露",
    "教务处内部消息",
]

# ===========================================================================
# 情绪词库（文字版 5.3 点名的：恐慌、涌入、观望，另补若干同向词）
# ===========================================================================
SENTIMENT_WORDS: List[str] = [
    "恐慌",
    "涌入",
    "观望",
    "抛售",
    "抄底",
    "疯狂",
    "理性",
    "绝望",
    "亢奋",
]

# ===========================================================================
# 新闻模板
# ---------------------------------------------------------------------------
# 占位符只有两个：{subject} 品种中文名，{exam} 事件中文名（小测/月考/期末/…）
# ⚠️ 严禁出现任何数字，包括「三个点」「一半」这类量词一律不用。
#    导入时由 assert_templates_clean() 逐条校验，违反即抛异常。
# ===========================================================================

# 看涨（利好方向）
NEWS_TEMPLATES_BULLISH: List[str] = [
    "{subject}资金大量涌入，买盘情绪高涨",
    "市场传闻{subject}本次{exam}将超常发挥，多头信心十足",
    "消息人士称{subject}教研组状态极佳，资金提前布局",
    "知情人士透露{subject}命题范围收窄，市场普遍看好",
    "据传{subject}本次{exam}难度偏低，考生士气大振",
    "{subject}资金持续流入，观望资金开始入场抄底",
    "多校联考传出{subject}利好，市场一片亢奋",
    "教务处内部消息称{subject}评分标准或将放宽，资金涌入",
    "{subject}教研组长换帅，市场情绪转向乐观",
    "{subject}买盘疯狂涌入，空头开始夺路而逃",
]

# 看跌（利空方向）
NEWS_TEMPLATES_BEARISH: List[str] = [
    "据传本次{subject}{exam}难度较大，市场恐慌情绪蔓延",
    "教务处消息人士称{subject}均分可能下滑",
    "市场恐慌：{subject}资金大量流出",
    "命题组变动，{subject}风格或改变，市场观望情绪浓厚",
    "多校联考泄题传闻，{subject}波动加剧",
    "教育局新政策，{subject}评分标准或收紧",
    "{subject}教研组长换人，市场情绪转向悲观",
    "据传{subject}本次{exam}平均分创新低，多头开始抛售",
    "{subject}考场突发状况，考生心态受影响",
    "{subject}资金夺路而逃，恐慌情绪蔓延至全场",
]

# 中性（方向未知或不该暗示方向时使用）
NEWS_TEMPLATES_NEUTRAL: List[str] = [
    "{subject}审题风向有变，市场观望情绪浓厚",
    "消息人士称{subject}本次{exam}存在变数，多空分歧加大",
    "{subject}成交量明显放大，市场情绪趋于理性",
    "据传{subject}考务安排调整，市场等待进一步消息",
    "{subject}教研活动频繁，市场人士称需谨慎观望",
]


# ===========================================================================
# 模板渲染
# ===========================================================================
def render_template(
    template: str,
    symbol: str,
    event_type: Optional[str] = None,
    source: Optional[str] = None,
) -> str:
    """渲染一条模板。

    :param template:   含 {subject} / {exam} 占位符的模板
    :param symbol:     品种代码
    :param event_type: 事件类型，用于 {exam}；None 时用「考试」兜底
    :param source:     可选来源前缀。给了就直接拼在句首（如「据传：…」）

    注意：模板里的 {exam} 统一替换为事件中文名；黑天鹅等非考试事件
    用「波动」兜底更通顺，因此对 black_swan 特判。
    """
    subject = get_name(symbol) if symbol in SYMBOLS else symbol

    if event_type == "black_swan":
        exam = "波动"
    elif event_type:
        exam = EVENT_LABELS.get(event_type, "考试")
    else:
        exam = "考试"

    content = template.format(subject=subject, exam=exam)

    # 来源作为前缀拼上（模板本身不含来源，避免同一来源重复出现两次）
    if source:
        content = f"{source}：{content}"

    return content


# ===========================================================================
# 新闻生成
# ===========================================================================
def generate_news(
    symbols: List[str],
    event_type: str,
    directions: Optional[Dict[str, int]] = None,
    count: Optional[int] = None,
    ts: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """为一次事件生成 1~3 条新闻（文字版 5.3 / 设计文档 7.7）。

    :param symbols:    受影响的品种代码列表
    :param event_type: 事件类型（quiz / monthly / final / adaptive / black_swan）
    :param directions: 品种 → 方向（+1 涨 / -1 跌）。传了则按方向挑模板，
                       不传则该条新闻用中性模板（不暗示方向）。
    :param count:      本次生成条数；None 表示在 1~3 之间随机
    :param ts:         时间戳（epoch 毫秒），由调用方传入并落库；None 则不写该字段
    :return: 新闻字典列表，键为 content / symbol / source / event_type / direction / sentiment
             （ts 不为 None 时附带 ts）——可直接写入 models.news 或经 WebSocket 广播。

    每一行都遵循「不暴露数字」：正文不含阿拉伯数字，只有方向与情绪。
    """
    if not symbols:
        return []

    # 条数：默认 1~3 条（events.NEWS_COUNT_RANGE），且不超过受影响品种数
    low, high = NEWS_COUNT_RANGE
    n = count if count is not None else random.randint(low, high)
    n = max(1, min(n, len(symbols)))

    # 从受影响品种里随机挑 n 个（不重复，保持随机顺序）
    chosen = random.sample(symbols, n)

    news_list: List[Dict[str, Any]] = []
    for symbol in chosen:
        direction = (directions or {}).get(symbol)

        if direction is not None and direction > 0:
            template = random.choice(NEWS_TEMPLATES_BULLISH)
        elif direction is not None and direction < 0:
            template = random.choice(NEWS_TEMPLATES_BEARISH)
        else:
            # 无方向信息 → 中性模板，绝不猜测涨跌
            template = random.choice(NEWS_TEMPLATES_NEUTRAL)

        source = random.choice(NEWS_SOURCES)
        content = render_template(template, symbol, event_type=event_type, source=source)

        item: Dict[str, Any] = {
            "content": content,
            "symbol": symbol,
            "source": source,
            "event_type": event_type,
            # 信号分级：由事件类型决定（见 news_kind 的说明）
            "kind": news_kind(event_type),
            # 方向用字符串表达，避免前端把它当数字渲染
            "direction": "up" if (direction or 0) > 0 else ("down" if (direction or 0) < 0 else "neutral"),
            # 情绪词：从正文中命中的情绪词里取一个，前端可据此上色
            "sentiment": _detect_sentiment(content),
        }
        if ts is not None:
            item["ts"] = ts

        news_list.append(item)

    return news_list


def generate_pin_news(
    symbol: str,
    direction: int,
    ts: Optional[int] = None,
    source: Optional[str] = None,
) -> Dict[str, Any]:
    """为「导演手动插针」生成一条新闻（文字版 5.5：插针后系统会广播一条新闻，
    是否广播由导演决定 —— 所以本函数只负责生成，是否发送由调用方决定）。

    :param symbol:    被插针的品种
    :param direction: +1 向上插针 / -1 向下插针
    :param ts:        时间戳（epoch 毫秒）
    :param source:    指定来源；None 则随机
    :return: 单条新闻字典，结构同 generate_news
    """
    if symbol not in SYMBOLS:
        raise KeyError(f"未知品种 {symbol!r}")

    if direction > 0:
        template = random.choice(NEWS_TEMPLATES_BULLISH)
    elif direction < 0:
        template = random.choice(NEWS_TEMPLATES_BEARISH)
    else:
        template = random.choice(NEWS_TEMPLATES_NEUTRAL)

    used_source = source or random.choice(NEWS_SOURCES)
    content = render_template(template, symbol, event_type=None, source=used_source)

    item: Dict[str, Any] = {
        "content": content,
        "symbol": symbol,
        "source": used_source,
        "event_type": "pin",
        # 插针是导演手动干预，玩家必须知道 → 固定为 signal
        "kind": news_kind("pin"),
        "direction": "up" if direction > 0 else ("down" if direction < 0 else "neutral"),
        "sentiment": _detect_sentiment(content),
    }
    if ts is not None:
        item["ts"] = ts
    return item


# ===========================================================================
# 内部工具
# ===========================================================================
def _detect_sentiment(content: str) -> str:
    """从正文中挑一个情绪词返回；没有命中则返回「平静」。

    只做命中检测，不做语义分析 —— 模板是我们自己写的，
    情绪词一定出现在列表里，不需要引入 NLP。
    """
    for word in SENTIMENT_WORDS:
        if word in content:
            return word
    return "平静"


# ===========================================================================
# 导入自检：模板不得含数字，且占位符必须正确
# ===========================================================================
_DIGIT_PATTERN = re.compile(r"\d")


def assert_templates_clean() -> None:
    """校验全部新闻模板。

    检查三条：
      1) 正文**不含任何阿拉伯数字**（文字版 5.3：新闻不暴露具体数字）
      2) 占位符只能是 {subject} 和 {exam}，其余一律非法
      3) 用最小参数集渲染不报错（防止 .format 现场炸掉）

    模块导入时自动执行。这样只要有人加了一句带百分比数字的模板，
    服务会在启动瞬间失败，而不是把暗牌明文播给玩家。
    """
    groups = {
        "bullish": NEWS_TEMPLATES_BULLISH,
        "bearish": NEWS_TEMPLATES_BEARISH,
        "neutral": NEWS_TEMPLATES_NEUTRAL,
    }
    allowed_placeholders = {"subject", "exam"}

    for group_name, templates in groups.items():
        if not templates:
            raise ValueError(f"新闻模板组 {group_name} 为空")
        for template in templates:
            # 1) 不得含阿拉伯数字
            if _DIGIT_PATTERN.search(template):
                raise ValueError(f"新闻模板含数字，违反「不暴露具体数字」：{template!r}")

            # 2) 占位符白名单
            placeholders = set(re.findall(r"\{(\w+)\}", template))
            illegal = placeholders - allowed_placeholders
            if illegal:
                raise ValueError(f"新闻模板含非法占位符 {illegal}：{template!r}")

            # 3) 必须含 {subject}，否则一条新闻可能完全不提品种
            if "subject" not in placeholders:
                raise ValueError(f"新闻模板缺少 {{subject}} 占位符：{template!r}")

            # 4) 试渲染，确保 format 不会抛异常
            rendered = template.format(subject="测试", exam="测试")
            if _DIGIT_PATTERN.search(rendered):  # pragma: no cover - 防御性
                raise ValueError(f"新闻模板渲染后含数字：{rendered!r}")


assert_templates_clean()
