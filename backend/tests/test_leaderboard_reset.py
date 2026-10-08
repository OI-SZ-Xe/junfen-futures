# 文件路径: backend/tests/test_leaderboard_reset.py
# 用途: 「重置账号 = 清空排行榜」的测试 —— users.stats_reset_at 的统计起点机制。
#
# 为什么单独一个文件
# ------------------------------------------------------------------
#   这是本轮**唯一改变排行榜口径**的改动，而且改错了**不会报错**：
#   只是榜单上的数字不对。它值得一组边界清晰的测试：
#     组 1  重置前 / 重置后（核心需求：500 → 0）
#     组 2  ★ 按用户隔离（基准是**每个人自己的** stats_reset_at）
#     组 3  边界与回归（NULL、时间边界、多次重置、结算单保留）
#
# ★★ 最关键的一件事：基准必须逐用户生效
#   过滤条件是 `settlements.settled_at > COALESCE(users.stats_reset_at, 1970-01-01)`。
#   若写成「全局最后一次重置的时间」，只重置了 A 就会把 B 的历史盈亏一起抹掉 ——
#   那种 bug 不会让任何测试变红（除非专门为它写一条），
#   因此组 2 的 test_only_reset_user_affected 是本文件的核心。
#
# 【时间口径说明（写测试时必须遵守）】
#   本项目所有 `DateTime` 列都是 **naive UTC**（见 services/position.now_utc 的说明：
#   PostgreSQL 的 TIMESTAMP WITHOUT TIME ZONE 不存时区）。
#   因此测试里**不能**用 `datetime.now()`（那是本地时间）——
#   在 UTC+8 的机器上它会比真实时间早 8 小时，
#   于是「重置后的结算单」在比较时反而小于 stats_reset_at，测试会因为时区而假失败。
#   本文件统一用 `now_utc()`。

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.settlement import Settlement
from app.models.user import User
from app.services.position import now_utc

LEADERBOARD_BALANCE = "/api/leaderboard/balance"
LEADERBOARD_PROFIT = "/api/leaderboard/profit"
RESET = "/api/account/reset"
SETTLEMENTS = "/api/position/settlements"


# ===========================================================================
# 工具
# ===========================================================================
async def _user_id(session, username: str) -> int:
    """按用户名取 user_id。"""
    row = (
        await session.execute(select(User).where(User.username == username))
    ).scalars().first()
    assert row is not None, f"账号 {username} 不存在"
    return row.id


async def add_settlement(
    session,
    user_id: int,
    *,
    pnl: str,
    fee: str = "0",
    when=None,  # noqa: ANN001 - datetime | None
    symbol: str = "MAT",
) -> Settlement:
    """直接写一条结算单。

    为什么直接写库而不是走真实交易：
      本文件测的是**排行榜的过滤口径**，不是交易引擎。
      真实交易算出 500 这种整数需要精确构造价格，既脆弱又难读；
      直接写结算单能把「重置前 500 → 重置后 0」这个数字**精确固定**下来。
      （交易链路本身已有 test_api_trade / test_trade 覆盖。）

    :param when: settled_at；默认「1 小时前」，保证早于随后发生的重置
    """
    from app.models.base import PositionSide, SettlementReason

    row = Settlement(
        user_id=user_id,
        position_id=None,
        channel_id=None,
        symbol=symbol,
        side=PositionSide.LONG,
        open_price=Decimal("8.0000"),
        close_price=Decimal("8.0000"),
        quantity=Decimal("1000"),
        pnl=Decimal(pnl),
        fee=Decimal(fee),
        reason=SettlementReason.MANUAL,
        settled_at=when or (now_utc() - timedelta(hours=1)),
    )
    session.add(row)
    await session.flush()
    await session.commit()
    return row


async def profit_of(client, username: str) -> float:
    """取盈利榜上某人的数值（不在榜上则抛断言）。"""
    body = (await client.get(LEADERBOARD_PROFIT)).json()
    for item in body["items"]:
        if item["display_name"] == username:
            return float(item["value"])
    raise AssertionError(f"{username} 不在盈利榜上；当前榜单={[i['display_name'] for i in body['items']]}")


async def set_stats_reset_at(session, username: str, when) -> None:  # noqa: ANN001
    """直接设置统计起点（用于精确构造时间边界）。"""
    user = (
        await session.execute(select(User).where(User.username == username))
    ).scalars().first()
    assert user is not None
    user.stats_reset_at = when
    await session.commit()


# ===========================================================================
# 组 1：核心需求 —— 重置前 500，重置后 0
# ===========================================================================
class TestResetClearsProfit:
    """验证目标：**重置后盈利榜归零**（用户需求「重置会清空排行榜」）。"""

    async def test_profit_before_reset(self, client, session, make_user):
        """重置前：结算单净盈亏合计 500 → 盈利榜显示 500。"""
        await make_user("profiteer")
        uid = await _user_id(session, "profiteer")

        # +600 的盈亏，扣 100 手续费 → 净 500
        await add_settlement(session, uid, pnl="600", fee="100")

        assert await profit_of(client, "profiteer") == pytest.approx(500.0)

    async def test_profit_zero_after_reset(self, client, session, make_user):
        """★★ 核心用例：重置后盈利榜显示 **0**（而结算单仍在库里）。"""
        await make_user("profiteer")
        uid = await _user_id(session, "profiteer")
        await add_settlement(session, uid, pnl="600", fee="100")
        assert await profit_of(client, "profiteer") == pytest.approx(500.0)

        # 重置（规则：随时可重置，仅封禁例外）
        resp = await client.post(RESET, headers=await _headers(client, "profiteer"))
        assert resp.status_code == 200, resp.text

        assert await profit_of(client, "profiteer") == pytest.approx(0.0)

    async def test_still_on_leaderboard_after_reset(self, client, session, make_user):
        """重置后**仍在榜上**，只是分数为 0。

        「清空排行榜」指的是**分数归零**，不是「把人踢下去」——
        玩家重置后应该能看到自己重新站在起跑线上，而不是从榜上消失
        （那会让人以为账号出问题了）。
        """
        await make_user("still_here")
        uid = await _user_id(session, "still_here")
        await add_settlement(session, uid, pnl="500")

        await client.post(RESET, headers=await _headers(client, "still_here"))

        body = (await client.get(LEADERBOARD_PROFIT)).json()
        names = [item["display_name"] for item in body["items"]]
        assert "still_here" in names

    async def test_me_value_zero_after_reset(self, client, session, make_user):
        """★ 我的名次（me）也必须归零 —— 否则会出现「榜上 0、我的名次 500」。"""
        await make_user("me_zero")
        uid = await _user_id(session, "me_zero")
        await add_settlement(session, uid, pnl="500")

        headers = await _headers(client, "me_zero")
        before = (await client.get(LEADERBOARD_PROFIT, headers=headers)).json()
        assert before["me"]["value"] == pytest.approx(500.0)

        await client.post(RESET, headers=headers)

        after = (await client.get(LEADERBOARD_PROFIT, headers=headers)).json()
        assert after["me"] is not None, "重置后仍应在榜上（只是分数归零）"
        assert after["me"]["value"] == pytest.approx(0.0)
        assert after["me"]["rank"] >= 1

    async def test_balance_leaderboard_after_reset(self, client, session, make_user):
        """重置后余额回到初始资金 → 资金榜也反映这一点（本来是好的，防回归）。"""
        await make_user("bal_after")
        uid = await _user_id(session, "bal_after")
        await add_settlement(session, uid, pnl="500")

        # 先把余额改掉，证明重置真的会把它拉回初始值
        user = (await session.execute(select(User).where(User.id == uid))).scalars().first()
        user.balance = Decimal("123456")
        await session.commit()

        await client.post(RESET, headers=await _headers(client, "bal_after"))

        body = (await client.get(LEADERBOARD_BALANCE)).json()
        mine = next(i for i in body["items"] if i["display_name"] == "bal_after")
        assert mine["value"] == pytest.approx(100000.0)


# ===========================================================================
# 组 2：★ 按用户隔离（基准必须是「每个人自己的」统计起点）
# ===========================================================================
class TestPerUserIsolation:
    """验证目标：重置 A **绝不能**影响 B 的盈利。"""

    async def test_only_reset_user_affected(self, client, session, make_user):
        """★★★ 本文件最重要的一条。

        若把过滤写成「全局统一用一个时间点」，只重置 A 会把 B 的历史盈亏一起抹掉。
        那种 bug 不会让别的测试变红，只会让榜单悄悄错掉。
        """
        await make_user("alice")
        await make_user("bob")
        alice_id = await _user_id(session, "alice")
        bob_id = await _user_id(session, "bob")

        await add_settlement(session, alice_id, pnl="300")
        await add_settlement(session, bob_id, pnl="700")

        assert await profit_of(client, "alice") == pytest.approx(300.0)
        assert await profit_of(client, "bob") == pytest.approx(700.0)

        # 只重置 alice
        await client.post(RESET, headers=await _headers(client, "alice"))

        assert await profit_of(client, "alice") == pytest.approx(0.0)
        assert await profit_of(client, "bob") == pytest.approx(700.0), "bob 的盈利不得被牵连"

    async def test_each_user_has_own_cutoff(self, client, session, make_user):
        """两个用户的统计起点不同 → 各自按自己的基准过滤。

        构造：
          alice 的结算单在 T-2h；alice 的重置在 T-1h → alice 归零
          bob   的结算单在 T-2h；bob 从未重置       → bob 全额保留
        """
        await make_user("alice")
        await make_user("bob")
        alice_id = await _user_id(session, "alice")
        bob_id = await _user_id(session, "bob")

        await add_settlement(session, alice_id, pnl="100", when=now_utc() - timedelta(hours=2))
        await add_settlement(session, bob_id, pnl="200", when=now_utc() - timedelta(hours=2))

        # 只给 alice 设统计起点（比她的结算单更晚）
        await set_stats_reset_at(session, "alice", now_utc() - timedelta(hours=1))

        assert await profit_of(client, "alice") == pytest.approx(0.0)
        assert await profit_of(client, "bob") == pytest.approx(200.0)


# ===========================================================================
# 组 3：边界与回归
# ===========================================================================
class TestCutoffBoundary:
    """验证目标：时间边界、NULL 语义、多次重置、结算单保留。"""

    async def test_null_cutoff_counts_everything(self, client, session, make_user):
        """★ 从未重置（stats_reset_at 为 NULL）→ 全部结算单都计入。

        这条钉住 COALESCE(..., 1970-01-01) 的语义。
        若漏了 COALESCE，NULL 比较在 SQL 里恒为 NULL（非真）→
        **所有新玩家的盈利都会变成 0**，而榜单不会报任何错。
        """
        await make_user("fresh")
        uid = await _user_id(session, "fresh")
        await add_settlement(session, uid, pnl="888")

        user = (await session.execute(select(User).where(User.id == uid))).scalars().first()
        assert user.stats_reset_at is None, "新账号不应有统计起点"

        assert await profit_of(client, "fresh") == pytest.approx(888.0)

    async def test_only_settlements_after_cutoff_count(self, client, session, make_user):
        """★ 精确边界：只有**晚于**统计起点的结算单计入。

        构造：
          s1 在 T-2h（+1000）→ 不应计入
          s2 在 T-30min（+120）→ 应计入
          统计起点设成 T-1h
        期望：盈利 = 120（而不是 1120）
        """
        await make_user("boundary")
        uid = await _user_id(session, "boundary")

        await add_settlement(session, uid, pnl="1000", when=now_utc() - timedelta(hours=2))
        await add_settlement(session, uid, pnl="120", when=now_utc() - timedelta(minutes=30))
        await set_stats_reset_at(session, "boundary", now_utc() - timedelta(hours=1))

        assert await profit_of(client, "boundary") == pytest.approx(120.0)

    async def test_reset_twice_moves_cutoff(self, client, session, make_user):
        """连续两次重置：第二次的起点更晚 → 仍然归零。"""
        await make_user("twice")
        uid = await _user_id(session, "twice")
        await add_settlement(session, uid, pnl="400")

        headers = await _headers(client, "twice")
        await client.post(RESET, headers=headers)
        assert await profit_of(client, "twice") == pytest.approx(0.0)

        await client.post(RESET, headers=headers)

        user = (await session.execute(select(User).where(User.id == uid))).scalars().first()
        assert user.reset_count == 2
        assert await profit_of(client, "twice") == pytest.approx(0.0)

    async def test_stats_reset_at_written_on_reset(self, client, session, make_user):
        """重置会把 stats_reset_at 真的写进库（不是只改了响应）。"""
        await make_user("writer")
        uid = await _user_id(session, "writer")

        before = now_utc()
        assert (await client.post(RESET, headers=await _headers(client, "writer"))).status_code == 200

        user = (await session.execute(select(User).where(User.id == uid))).scalars().first()
        assert user.stats_reset_at is not None, "重置必须写入统计起点"
        # 允许秒级误差（now_utc 与数据库/应用时钟的微小差异）
        assert abs((user.stats_reset_at - before).total_seconds()) < 60

    async def test_settlements_preserved(self, client, session, make_user):
        """★ 结算单**必须保留** —— 成就统计与「结算记录」页面都依赖它。

        这是整个方案的关键：用「统计起点」而不是「删数据」来清零，
        所以历史战绩不丢。若这条失败，说明有人图省事去删结算单了。
        """
        await make_user("keeper")
        uid = await _user_id(session, "keeper")
        await add_settlement(session, uid, pnl="600", fee="100")

        headers = await _headers(client, "keeper")
        before = (await client.get(SETTLEMENTS, headers=headers)).json()
        assert before["count"] == 1

        await client.post(RESET, headers=headers)

        after = (await client.get(SETTLEMENTS, headers=headers)).json()
        assert after["count"] == 1, "重置不得删除结算单"
        assert after["items"][0]["pnl"] == pytest.approx(600.0)
        # 战绩汇总同样是全量的（未受统计起点影响）——
        # 这是刻意的：「我的战绩」看全部历史，「排行榜」看本轮。
        assert after["total_pnl"] == pytest.approx(600.0)

    async def test_net_pnl_includes_fee(self, client, session, make_user):
        """口径回归：盈利 = Σ(pnl − fee)，手续费必须扣掉。"""
        await make_user("fee_user")
        uid = await _user_id(session, "fee_user")
        # 两笔：+200-10 与 -50-5 → 净 135
        await add_settlement(session, uid, pnl="200", fee="10")
        await add_settlement(session, uid, pnl="-50", fee="5")

        assert await profit_of(client, "fee_user") == pytest.approx(135.0)

    async def test_user_without_settlements_is_zero(self, client, make_user):
        """没有结算记录的用户盈利为 0，但**仍在榜上**（新注册玩家不该消失）。"""
        await make_user("no_trades")

        assert await profit_of(client, "no_trades") == pytest.approx(0.0)

    async def test_negative_profit_preserved_after_cutoff(self, client, session, make_user):
        """统计起点之后的亏损要如实显示为负数（不能因为「归零」而抹成正数）。"""
        await make_user("loser")
        uid = await _user_id(session, "loser")
        # 起点之后的一笔亏损
        await add_settlement(session, uid, pnl="-250", when=now_utc() - timedelta(minutes=10))
        await set_stats_reset_at(session, "loser", now_utc() - timedelta(hours=1))

        assert await profit_of(client, "loser") == pytest.approx(-250.0)

    async def test_banned_user_cannot_reset_so_profit_kept(self, client, session, make_user):
        """封禁账号不能重置 → 统计起点不变 → 盈利保留。

        与 A54（封禁是唯一例外）呼应：若能靠重置刷掉榜单数据，
        封禁就变成「按下重启键」的通行证了。
        """
        await make_user("banned_user")
        uid = await _user_id(session, "banned_user")
        await add_settlement(session, uid, pnl="777")

        user = (await session.execute(select(User).where(User.id == uid))).scalars().first()
        user.banned = True
        await session.commit()

        resp = await client.post(RESET, headers=await _headers(client, "banned_user"))
        assert resp.status_code == 400, resp.text

        assert await profit_of(client, "banned_user") == pytest.approx(777.0)


# ===========================================================================
# 辅助：取登录令牌（本文件只用到用户名，不需要夹具之外的额外状态）
# ===========================================================================
async def _headers(client, username: str, password: str = "pass123456") -> dict:
    """登录并返回请求头（与 conftest.make_user 的注册密码一致）。"""
    resp = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, f"登录失败: {resp.status_code} {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}
