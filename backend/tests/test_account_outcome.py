# 文件路径: backend/tests/test_account_outcome.py
# 用途: 「本轮结局」的测试 —— 覆盖三处：
#   1) 纯函数判定树 decide_outcome_code（buji / stay / rooftop）
#   2) 只读预览接口 GET /api/account/outcome
#   3) 重置响应里的 outcome_* 字段（POST /api/account/reset）
#
# 为什么值得单独一个文件
# ------------------------------------------------------------------
#   结局判定是**三段代码共用一个规则**的地方：
#     · 爆仓后去向（services/liquidation.handle_after_liquidation）
#     · 重置时的「本轮结局」（services/account.reset_account）
#     · 前端结局画面（只展示，不计算）
#   规则一旦分叉，症状是「爆仓时说去布吉、重置时说留在实验」——
#   不报错、不崩溃，只是前后矛盾，属于 docs/09 记的那类静默失效。
#   因此这里把判定树逐个边界钉死，并**专门验证重置前才判定**这件事。
#
# ★ 本文件最重要的一条：test_outcome_reflects_pre_reset_state
#   结局必须在**修改余额之前**判定。若有人图省事把判定挪到
#   `user.balance = INITIAL_BALANCE` 之后，读到的就是
#   「10 万余额 + 0 欠款」→ 结局恒为 stay，且**没有任何报错**。
#   该用例用资不抵债账号（重置后必然变成「有钱无债」）来区分这两种实现。

from __future__ import annotations

from decimal import Decimal

import pytest

ENDPOINT_OUTCOME = "/api/account/outcome"
ENDPOINT_RESET = "/api/account/reset"
ENDPOINT_BORROW = "/api/loan/borrow"

INITIAL_BALANCE = Decimal("100000")


async def set_balance(session, username: str, to: str):
    """直接在 DB 里改余额（走真实爆仓路径属于 liquidation 的测试范围）。"""
    from sqlalchemy import select

    from app.models.user import User

    user = (
        await session.execute(select(User).where(User.username == username))
    ).scalars().first()
    assert user is not None, f"账号 {username} 不存在"
    user.balance = Decimal(to)
    await session.commit()
    return user


async def borrow(client, headers, amount: str) -> None:
    """通过接口借一笔钱（贷款是「欠款」的唯一来源）。"""
    resp = await client.post(ENDPOINT_BORROW, headers=headers, json={"amount": amount})
    assert resp.status_code in (200, 201), resp.text


# ===========================================================================
# 组 1：纯函数判定树（无数据库，纯逻辑）
# ===========================================================================
class TestDecideOutcomeCode:
    """`decide_outcome_code(total_assets, total_debt)` 的逐条边界。

    判定树（**2026-10-15 用户拍板**）：
        1) assets < 0        → rooftop（★★ 穿仓优先，不看欠款）
        2) 无欠款:  assets == 0 → buji ; assets > 0 → stay
        3) 有欠款:  assets ≥ debt → 还完归零 ? buji : stay
                    assets < debt → rooftop

    ⚠️ 本类里的 `test_no_debt_negative_assets_is_rooftop` 以前断言的是 **buji**
       （旧口径把“资产<0”也归入布吉），已于 2026-10-15 随 bug 修复翻转。
    """

    def test_no_debt_zero_assets_is_buji(self):
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("0"), Decimal("0")) == "buji"

    def test_no_debt_negative_assets_is_rooftop(self):
        """★★ 穿仓（资产 < 0）且无欠款 → **上天台**。

        这是 2026-10-15 修的那个 bug 的**回归用例**：
          旧实现写的是 `return "buji" if total_assets <= 0 else "stay"`，
          把「资产＝0」与「资产＜0」混成一个条件，于是穿仓被判成布吉。
          现场：总资产 -2,440,000,000,000.00、总欠款 0.00 → 系统说「离开鹏城实验」。
        ⚠️ 写成 `<= 0` 就会立刻变红 —— 这正是它存在的意义。
        """
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("-1"), Decimal("0")) == "rooftop"

    def test_no_debt_positive_assets_is_stay(self):
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("0.01"), Decimal("0")) == "stay"

    def test_repay_exactly_zero_is_buji(self):
        """还完欠款**正好归零** → 布吉（差一分钱都不算）。"""
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("200"), Decimal("200")) == "buji"

    def test_repay_leaves_one_cent_is_stay(self):
        """还完还剩一分 → 留在实验。这是 buji / stay 的临界点。"""
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("200.01"), Decimal("200")) == "stay"

    def test_one_cent_short_is_rooftop(self):
        """差一分钱还不清 → 上天台。这是 stay / rooftop 的临界点。"""
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("199.99"), Decimal("200")) == "rooftop"

    def test_deeply_insolvent_is_rooftop(self):
        """穿仓（余额为负且欠着钱）→ 上天台。"""
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("-200000"), Decimal("200000")) == "rooftop"

    def test_zero_assets_with_debt_is_rooftop(self):
        """余额归零但还欠着钱 → 还不上 → 上天台（不是布吉）。"""
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal("0"), Decimal("1")) == "rooftop"

    # -------------------------------------------------------------------
    # ★ 2026-10-15 按用户给的 8 条边界逐条补齐（正是这个 bug 的完整回归面）
    # -------------------------------------------------------------------
    @pytest.mark.parametrize(
        "assets,debt,expected,desc",
        [
            ("-1", "0", "rooftop", "★ 资产<0、欠款=0 → 上天台（本次 bug 场景）"),
            ("-1", "100", "rooftop", "资产<0、欠款>0 → 上天台"),
            ("0", "0", "buji", "资产=0、欠款=0 → 布吉"),
            ("0", "1", "rooftop", "资产=0、欠款>0 → 上天台"),
            ("100", "0", "stay", "资产>0、欠款=0 → 留在实验"),
            ("100", "100", "buji", "资产=欠款>0 → 布吉（正好还清）"),
            ("200", "100", "stay", "资产>欠款>0 → 留在实验"),
            ("50", "100", "rooftop", "资产<欠款 → 上天台"),
            # 额外：穿仓的极端值（截图里那种 -2.44e12）
            ("-2440000000000", "0", "rooftop", "★ 截图场景：巨额穿仓 + 无欠款 → 上天台"),
        ],
    )
    def test_outcome_boundary_table(self, assets, debt, expected, desc):
        from app.services.liquidation import decide_outcome_code

        assert decide_outcome_code(Decimal(assets), Decimal(debt)) == expected, desc

    def test_negative_assets_ignores_debt(self):
        """★ 穿仓与欠款**无关**：有无欠款都应上天台。

        为什么值得单独一条：新口径把“穿仓”放在第一支、不看欠款 ——
        若将来有人把它合进“有欠款”那一支，这条会立刻变红。
        """
        from app.services.liquidation import decide_outcome_code

        for debt in ("0", "1", "100000", "999999999"):
            assert decide_outcome_code(Decimal("-0.01"), Decimal(debt)) == "rooftop", debt

    def test_rooftop_iff_insolvent_invariant(self):
        """★ 不变量：`code == "rooftop"` 与 `assets < debt` **恒等价**。

        这条守护的是 `handle_after_liquidation` 里的 `is_insolvent=total_assets < total_debt`：
        若两者不等价，就会出现「判了上天台、但 is_insolvent=false」这种自相矛盾的响应，
        而前端弹窗要靠 is_insolvent 决定是否展示天台叙事。
        """
        from app.services.liquidation import decide_outcome_code

        cases = [
            ("-1", "0"), ("-1", "100"), ("0", "0"), ("0", "1"),
            ("100", "0"), ("100", "100"), ("200", "100"), ("50", "100"),
        ]
        for assets, debt in cases:
            a, d = Decimal(assets), Decimal(debt)
            code = decide_outcome_code(a, d)
            assert (code == "rooftop") == (a < d), f"assets={a} debt={d} code={code}"

    def test_all_codes_are_known(self):
        """返回值必须落在三个已知 code 里（防止新增分支时漏改文案表）。"""
        from app.services.liquidation import AFTER_LIQUIDATION_LABELS, decide_outcome_code

        for assets, debt in [
            ("0", "0"),
            ("100", "0"),
            ("-100", "0"),  # ★ 新增：穿仓支也要落在这三个 code 里
            ("100", "200"),
            ("100", "100"),
        ]:
            code = decide_outcome_code(Decimal(assets), Decimal(debt))
            assert code in AFTER_LIQUIDATION_LABELS, code


# ===========================================================================
# 组 2：只读预览接口 GET /api/account/outcome
# ===========================================================================
class TestOutcomePreviewEndpoint:
    async def test_requires_auth(self, client):
        """未登录 → 401（结局读的是「你的账户」，不是公共数据）。"""
        resp = await client.get(ENDPOINT_OUTCOME)
        assert resp.status_code == 401

    async def test_route_registered(self):
        from app.main import app

        paths = app.openapi().get("paths", {})
        assert ENDPOINT_OUTCOME in paths, sorted(paths.keys())
        assert "get" in paths[ENDPOINT_OUTCOME]

    async def test_fresh_account_is_stay(self, client, make_user):
        """新账号（10 万、无欠款）→ 留在实验。"""
        _, headers = await make_user("outcome_fresh")
        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()

        assert body["code"] == "stay"
        assert body["total_debt"] == pytest.approx(0)
        assert body["total_assets"] == pytest.approx(100000)
        assert body["is_insolvent"] is False
        assert body["can_reset"] is True

    async def test_zero_balance_is_buji(self, client, session, make_user):
        """余额归零、无欠款 → 去布吉。"""
        _, headers = await make_user("outcome_buji")
        await set_balance(session, "outcome_buji", "0")

        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        assert body["code"] == "buji"
        assert body["net_after_repay"] == pytest.approx(0)

    async def test_negative_balance_without_debt_is_rooftop(self, client, session, make_user):
        """★★ 余额为负（穿仓）**且无欠款** → rooftop（**不是 buji**）。

        ⚠️ 本用例于 2026-10-15 **翻转**（旧断言是 buji）：
          旧口径把「资产<0」与「资产=0」混为一个条件（`assets <= 0`），
          于是穿仓被判成“归零出局” —— 现场症状就是本次的 bug：
            总资产 -2,440,000,000,000.00、总欠款 0.00 → 系统说「离开鹏城实验」。
          用户拍板的口径：布吉 = 资产**归零**且无欠款；穿仓（资产<0）= 上天台。
        ★ 不需要借款：穿仓本身就意味着“还不上”（负数 < 任何非负欠款）。
        """
        _, headers = await make_user("outcome_neg_nodebt")
        await set_balance(session, "outcome_neg_nodebt", "-5000")

        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        assert body["code"] == "rooftop", body
        assert body["total_debt"] == pytest.approx(0)
        assert body["is_insolvent"] is True

    async def test_insolvent_with_debt_is_rooftop(self, client, session, make_user):
        """★ 余额 < 欠款（真的还不上）→ 上天台。

        构造方式：借 20 万（余额 → 30 万，欠款 20 万），
        再把余额压到 10 万 → 资产 10 万 < 欠款 20 万 → 还不清 → rooftop。

        ⚠️ 不要与上一条混淆：上一条是「资产<0（穿仓）」→ 也是 rooftop，
           但**理由不同**（穿仓无需欠款）。这条是「资产为正但不够还」。
        """
        _, headers = await make_user("outcome_roof")
        await borrow(client, headers, "200000")
        await set_balance(session, "outcome_roof", "100000")

        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        assert body["code"] == "rooftop", body
        assert body["is_insolvent"] is True
        assert body["net_after_repay"] < 0  # 还完还是负的

    async def test_debt_covered_is_stay(self, client, session, make_user):
        """借款后余额仍盖得住欠款 → 留在实验，且 net_after_repay 为正。"""
        _, headers = await make_user("outcome_debt_ok")
        await borrow(client, headers, "50000")  # 余额 150000，欠款 50000

        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        assert body["code"] == "stay"
        assert body["total_debt"] == pytest.approx(50000)
        assert body["net_after_repay"] == pytest.approx(100000)

    async def test_debt_exactly_eaten_is_buji(self, client, session, make_user):
        """把余额压到刚好等于欠款 → 正好还清 → 布吉。"""
        _, headers = await make_user("outcome_exact")
        await borrow(client, headers, "50000")
        # 余额压到 50000，正好等于欠款本金（利息按秒计，测试内通常还是 0）
        await set_balance(session, "outcome_exact", "50000")

        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        # 利息可能已累积一点点 → 允许 stay，但绝不允许 rooftop
        assert body["code"] in ("buji", "stay"), body
        assert body["is_insolvent"] is False

    async def test_banned_cannot_reset_but_still_sees_outcome(self, client, session, make_user):
        """被封禁：can_reset=False，但结局仍可查看（只读不受封禁影响）。"""
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("outcome_banned")
        user = (
            await session.execute(select(User).where(User.username == "outcome_banned"))
        ).scalars().first()
        user.banned = True
        await session.commit()

        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        assert body["can_reset"] is False
        assert body["code"] == "stay"

    async def test_is_read_only(self, client, session, make_user):
        """★ 反复调用不改变任何状态（余额 / 重置次数都不动）。"""
        from sqlalchemy import select

        from app.models.user import User

        _, headers = await make_user("outcome_ro")
        await set_balance(session, "outcome_ro", "-777")

        for _ in range(3):
            resp = await client.get(ENDPOINT_OUTCOME, headers=headers)
            assert resp.status_code == 200

        user = (
            await session.execute(select(User).where(User.username == "outcome_ro"))
        ).scalars().first()
        # 余额没被「顺手重置」，重置次数也没被动
        assert user.balance == Decimal("-777")
        assert (user.reset_count or 0) == 0

    async def test_numbers_are_json_numbers(self, client, make_user):
        """金额必须是 JSON 数字（不是字符串）—— 前端 num-mono 直接展示。"""
        _, headers = await make_user("outcome_num")
        body = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()

        for key in ("total_assets", "total_debt", "balance", "net_after_repay"):
            assert isinstance(body[key], (int, float)), f"{key}={body[key]!r}"
        assert isinstance(body["is_insolvent"], bool)
        assert isinstance(body["can_reset"], bool)

    async def test_schema_exposed(self):
        from app.main import app

        schemas = app.openapi().get("components", {}).get("schemas", {})
        assert "AccountOutcomeResponse" in schemas


# ===========================================================================
# 组 3：重置响应里的 outcome_* 字段
# ===========================================================================
class TestResetResponseOutcome:
    """★ 本组是全文最重要的部分：结局必须反映**重置前**的状态。"""

    async def test_outcome_reflects_pre_reset_state(self, client, session, make_user):
        """★★ 资不抵债账号重置：outcome 必须是 rooftop，**不是** stay。

        这是「判定必须放在改余额之前」的判别用例：
          · 正确实现（判定在前）：读到「资产 10 万 < 欠款 20 万」→ rooftop
          · 错误实现（判定挪到重置后）：读到「10 万 + 欠款已免」→ stay
        两种实现都不会报错，只有这条断言能把它们区分开。

        ⚠️ 为什么要先借款：这里模拟的是「有欠款且还不完」这一支；
           注意“穿仓（资产<0）”本身就已足以判 rooftop（2026-10-15 起），
           本用例用“资产为正但小于欠款”把它与那一支**刻意区分开**。
        """
        _, headers = await make_user("outcome_pre")
        await borrow(client, headers, "200000")
        await set_balance(session, "outcome_pre", "100000")  # 资产 < 欠款

        body = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        assert body["outcome_code"] == "rooftop", (
            f"结局判定似乎发生在重置之后（读到的是重置后的余额）：{body}"
        )
        # 判定时的资产与欠款应是**重置前**的值
        assert body["outcome_assets"] == pytest.approx(100000)
        assert body["outcome_debt"] == pytest.approx(200000)
        assert body["outcome_insolvent"] is True
        # 而余额确实已经重置了
        assert body["balance_after"] == pytest.approx(float(INITIAL_BALANCE))
        # 欠款也确实被免了（与 outcome_debt 是两回事：一个是判定时、一个是实免）
        assert body["waived_debt"] == pytest.approx(200000)

    async def test_fresh_account_reset_is_stay(self, client, make_user):
        """正常账号（10 万无欠款）重置 → 留在实验。"""
        _, headers = await make_user("outcome_fresh_reset")
        body = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        assert body["outcome_code"] == "stay"
        assert body["outcome_assets"] == pytest.approx(100000)
        assert body["outcome_debt"] == pytest.approx(0)
        assert body["outcome_insolvent"] is False

    async def test_zero_balance_reset_is_buji(self, client, session, make_user):
        """余额归零后重置 → 布吉。"""
        _, headers = await make_user("outcome_zero_reset")
        await set_balance(session, "outcome_zero_reset", "0")

        body = (await client.post(ENDPOINT_RESET, headers=headers)).json()
        assert body["outcome_code"] == "buji"

    async def test_outcome_label_is_button_text(self, client, session, make_user):
        """outcome_label 与强平弹窗用的是同一套文案表。"""
        from app.services.liquidation import AFTER_LIQUIDATION_LABELS

        _, headers = await make_user("outcome_label")
        await borrow(client, headers, "200000")
        await set_balance(session, "outcome_label", "100000")
        body = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        assert body["outcome_label"] == AFTER_LIQUIDATION_LABELS["rooftop"]

    async def test_outcome_fields_all_present(self, client, make_user):
        """响应字段齐全（前端 EndingModal 依赖它们）。"""
        _, headers = await make_user("outcome_fields")
        body = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        for key in (
            "outcome_code",
            "outcome_label",
            "outcome_assets",
            "outcome_debt",
            "outcome_insolvent",
        ):
            assert key in body, f"缺少字段 {key}：{sorted(body.keys())}"
        assert body["outcome_code"] in ("buji", "stay", "rooftop")

    async def test_outcome_assets_are_json_numbers(self, client, session, make_user):
        """金额是 JSON 数字而不是字符串。"""
        _, headers = await make_user("outcome_jsonnum")
        await set_balance(session, "outcome_jsonnum", "-1234.56")
        body = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        assert isinstance(body["outcome_assets"], (int, float))
        assert isinstance(body["outcome_debt"], (int, float))


# ===========================================================================
# 组 4:两个接口的结局必须一致（防止规则分叉）
# ===========================================================================
class TestPreviewMatchesReset:
    """预览接口与重置接口必须给出**同一个**结局。"""

    async def test_preview_equals_reset(self, client, session, make_user):
        """先看结局、再重置 —— 两次的 code 必须相同。

        ★ 为什么这条重要：前端结局画面的流程是「预览 → 玩家确认 → 重置」。
          若两个接口判定不一致，玩家会看到「弹窗说去布吉，重置后记账说上天台」，
          而两边的代码看起来都「没问题」。这条把两者钉在一起。
        """
        _, headers = await make_user("outcome_consist")
        await set_balance(session, "outcome_consist", "-3000")

        preview = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        reset = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        assert preview["code"] == reset["outcome_code"], (preview, reset)

    async def test_preview_equals_reset_for_debt_holder(self, client, session, make_user):
        """有贷款在身的账号也要一致（走的是不同分支：要减欠款）。"""
        _, headers = await make_user("outcome_consist2")
        await borrow(client, headers, "60000")

        preview = (await client.get(ENDPOINT_OUTCOME, headers=headers)).json()
        reset = (await client.post(ENDPOINT_RESET, headers=headers)).json()

        assert preview["code"] == reset["outcome_code"], (preview, reset)
        # 欠款金额两边也应一致
        assert preview["total_debt"] == pytest.approx(reset["outcome_debt"])
