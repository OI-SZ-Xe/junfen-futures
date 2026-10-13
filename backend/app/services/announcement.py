# 文件路径: backend/app/services/announcement.py
# 用途: 导演公告的**唯一发布入口** —— 广播给频道内连接 + 落库（news 表）。
#
# ★★ 为什么需要这个模块（P1-5 的根因与修法）
# ------------------------------------------------------------------
#   修复前：`POST /api/director/announce` 只调 `broadcast_announcement()`，
#   **从不写 news 表**（该端点的 docstring 甚至写着「无副作用」）。
#   后果（彩排实测）：
#     · 接口返回 200 + `delivered=1`（广播确实成功了）
#     · 但 `GET /api/channel/{id}/news` **不含**这条公告
#     · 玩家端刷新/重进频道后，`stores/channel.ts:fetchNews()` 会用接口数据
#       **整体替换**本地新闻列表 → 那条公告就**消失**了
#   也就是说：公告“发出去过”，但**没有留下任何痕迹** ——
#   连导演自己事后查日志以外的任何地方都找不到它。
#
#   对比：同一个文件里的「插针」「事件触发」都会写 News（见 api/director.py）。
#   公告作为**最需要被留档**的一类（导演对全体玩家的正式通知）反而没落库，
#   属于 docs/09 S2「数据在写、只缺出口」的镜像形态：**出口在播，但数据没写**。
#
# ★ 为什么要抽成一个函数（而不是在两个地方各写一遍）
#   本项目的公告有**两条发送路径**：
#     1) REST `POST /api/director/announce`（前端导演控制台用的就是它）
#     2) WS `{"type":"announce","data":{"content":...}}`（ws/director.py）
#   如果只在其中一条里加上落库，就会出现「同一条公告，走 WS 发就不留档」的
#   两套口径（docs/09 S8）。收敛到本模块后，两条路径的行为必然一致。

from __future__ import annotations

import logging
from typing import Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.news import NEWS_KIND_SIGNAL, News
from app.services.broadcast import broadcast_announcement
from app.services.engine import now_ms

logger = logging.getLogger(__name__)

__all__ = ["ANNOUNCEMENT_SOURCE", "publish_announcement"]

#: 公告在 `news.source` 里的取值（该列是自由文本）。
#: ★ 与前端 `stores/channel.ts` 收到 `announcement` 后
#:   `pushNews({ source: 'director' })` **必须是同一个字符串** ——
#:   否则同一条公告在“WS 实时推的”和“接口重拉回来的”两个版本里来源不一致，
#:   前端若按 source 分组/筛选就会显示成两条不同的东西。
ANNOUNCEMENT_SOURCE: str = "director"


async def publish_announcement(
    session: AsyncSession,
    *,
    channel_id: int,
    content: str,
) -> Tuple[int, int]:
    """发布一条导演公告：广播 + 落库。

    :param session: 数据库会话（本函数只 `flush`，**提交由调用方负责**）
    :param channel_id: 目标频道
    :param content: 公告正文
    :return: `(delivered, ts)` —— 入队的连接数、这条公告的时间戳（epoch 毫秒）

    ★ 为什么只 flush 不 commit：
      两条调用路径的提交时机不同 ——
        · REST 端点本身在末尾 `await session.commit()`（还要写审计日志，同一次提交）
        · WS 循环必须**显式** commit：`ws_db()` 依赖只在异常时回滚、**从不提交**
          （见 ws/deps.py 与 manager.thaw_on_connect 的说明，那里踩过同一个坑：
           “日志说写成功了、库里什么都没有”）
      把它们强行统一成在服务层 commit，会让 REST 端点的审计日志与公告
      分成两次提交 —— 中间失败就会出现「公告发了、日志没有」。

    ★ ts 只取一次：
      同时传给广播与入库，保证**玩家收到的那条消息的时间戳**
      与**库里存的那一行**完全一致。分别取两次 `now_ms()` 会出现
      毫秒级偏差，前端按 ts 排序时可能把公告排到它自己后面。
    """
    ts = now_ms()
    delivered = await broadcast_announcement(channel_id, content, ts=ts)
    session.add(
        News(
            channel_id=channel_id,
            content=content,
            # 公告不针对某个品种（与前端 pushNews 的 symbol: null 一致）
            symbol=None,
            source=ANNOUNCEMENT_SOURCE,
            # signal = 必须被看到（弹窗/Toast）。见 models/news.py 的【kind】一节：
            # 未知/重要消息的误判方向必须选**安全的那一侧**，
            # 把「导演公告」当氛围消息滚过去，玩家会在不知情的状态下继续持仓。
            kind=NEWS_KIND_SIGNAL,
            ts=ts,
        )
    )
    await session.flush()
    return delivered, ts
