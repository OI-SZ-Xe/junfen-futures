# 文件路径: backend/app/schemas/news.py
# 用途: 新闻响应模型（GET /api/channel/{id}/news）。
#
# 【为什么这个文件现在才有内容】
#   本文件此前是 0 字节的空脚手架。查询新闻的接口一直**不存在**：
#   全仓搜索后确认，新闻只有**写入方**（导演公告 / 插针 / 事件任务写 News 表）
#   与**推送方**（services.broadcast.broadcast_news 走 WebSocket），
#   但没有任何 HTTP 读取出口。
#
#   后果与之前几处缺口同一类型：前端「频道新闻」页面无法实现 ——
#   只能显示连接后新推送的新闻，一刷新（或刚进页面）就是空白，
#   而库里明明躺着完整的历史。本文件与 api/channel.list_news 一起补上这一层。
#
# 【时间字段的约定】
#   News 模型用的是 `ts`（epoch **毫秒**，设计文档 5.2.10），
#   与全系统的 tick / WS 信封一致（决策 W1：统一毫秒）。
#   ⚠️ 曾写作「决策 D1」（与 docs/08 第十章的 D1 撞号），已于 2026-10-08 改为 W1。
#   注意与本项目唯一的「秒边界」区分：K 线的 time 字段是秒（轻量图表要求），
#   新闻是毫秒。前端不要混用。
#
# 【source 是自由文本】
#   模型注释写的是「system（系统生成）/ event（事件触发）/ director（导演公告）等，自由文本」。
#   因此**不做枚举校验** —— 后端本来就可能写入新的来源值，
#   用 Literal 会把「数据写进去了但读不出来」变成 422。

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import Field

from app.schemas.common import OrmModel

__all__ = ["NewsKind", "NewsOut", "NewsListResponse"]

#: 新闻分级（与后端 models.news.NEWS_KINDS、前端 `NewsKind` 一致）
#: ⚠️ 用 Literal：这是**封闭集合**（目前只有两种），写错应在文档里就暴露，
#:    而不是让前端默默走到一个不存在的分支。
#:    注意与 source（自由文本）区分：source 故意不校验，因为它会持续增加。
NewsKind = Literal["signal", "flavor"]


class NewsOut(OrmModel):
    """一条新闻。"""

    id: int
    channel_id: Optional[int] = Field(
        default=None,
        description="所属频道；null 表示 Mode A 全局新闻",
    )
    content: str = Field(description="新闻内容")
    symbol: Optional[str] = Field(
        default=None, description="关联品种代码（公告类可为 null）"
    )
    source: Optional[str] = Field(
        default=None,
        description="来源：system / event / director 等（自由文本，前端按需着色）",
    )
    kind: NewsKind = Field(
        default="signal",
        description=(
            "分级：signal（影响判断 → 弹窗/Toast）/ flavor（纯氛围 → 滚动条）。"
            "⚠️ 缺省与未知值一律按 signal 处理（安全侧，见 models/news.py 说明）"
        ),
    )
    ts: int = Field(description="时间戳（epoch **毫秒**）")


class NewsListResponse(OrmModel):
    """新闻列表（按时间倒序）。"""

    items: List[NewsOut] = Field(default_factory=list, description="新闻（最新在前）")
    count: int = Field(description="本次返回条数")
    channel_id: int = Field(description="频道 ID")
    total: Optional[int] = Field(
        default=None,
        description="该频道的新闻总数（不受 limit 影响；用于「仅显示最近 N 条」提示）",
    )
