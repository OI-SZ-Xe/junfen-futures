# 文件路径: backend/scripts/verify_outcome_decision.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验「结算判定：穿仓必须触发上天台」的修复。
#
# 背景（用户现场发现的 bug）
# ------------------------------------------------------------------
#   总资产 -2,440,000,000,000.00（明确穿仓）、总欠款 0.00
#   → 系统判定「离开鹏城实验（布吉）」；预期**上天台**。
#
#   根因：`decide_outcome_code` 的「无欠款」那一支写的是
#         `return "buji" if total_assets <= 0 else "stay"`
#         —— 把「资产 < 0」（穿仓）与「资产 == 0」（归零）混成一个条件，
#         于是穿仓被判成“归零出局”。
#   修法：**穿仓优先** —— `assets < 0 → rooftop`（不看欠款），放在所有分支之前。
#
# 验什么（三段）
# ------------------------------------------------------------------
#   A 纯函数：用户给的 8 条边界 + 截图场景 + 不变量（rooftop ⟺ assets < debt）
#     ★ 含**反证**：把旧实现抄一份，证明它在「穿仓无欠款」时确实返回 buji
#       （即：这套断言真的能区分对错，不是永远绿）
#   B 端到端：真实 app + 真实 HTTP（内存 SQLite + 假 Redis）
#     · GET  /api/account/outcome（结局预览）
#     · POST /api/account/reset  （重置响应里的 outcome_code）
#     两条路径都必须给出同一个结论，且穿仓 → rooftop
#   C 源码接线：判定只有一处实现；决策体里不应再出现 `<= 0` 那种写法；
#     测试/文档里的旧口径已被翻转（防止「代码改了、文档还写着反的」）
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_outcome_decision.py
#
# ⚠️ 需在 docker/本地 PostgreSQL 之外运行；本脚本用**内存 SQLite**，不连任何真实依赖。

from __future__ import annotations

import asyncio
import inspect
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from app.core.database import Base  # noqa: E402
from app.models.base import UserRole  # noqa: E402
from app.models.loan import Loan  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.liquidation import (  # noqa: E402
    AFTER_LIQUIDATION_LABELS,
    decide_outcome_code,
)

PROJECT_ROOT = BACKEND_ROOT.parent

PASSWORD = "outcome_e2e_pass"


# ===========================================================================
# 迷你测试运行器（与其它 verify_*.py 同一风格）
# ===========================================================================
class Runner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: List[Tuple[str, str]] = []

    def check(self, label: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"  ✅ {label}")
        else:
            self.failed.append((label, detail))
            print(f"  ❌ {label}" + (f"  ← {detail}" if detail else ""))
        return bool(condition)

    def eq(self, label: str, actual: Any, expected: Any) -> bool:
        return self.check(label, actual == expected, f"实际 {actual!r} ≠ 期望 {expected!r}")

    def section(self, title: str) -> None:
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")

    def summary(self) -> int:
        total = self.passed + len(self.failed)
        print(f"\n{'=' * 78}")
        if self.failed:
            print(f"❌ 结论：{self.passed}/{total} 项通过（{len(self.failed)} 项失败）")
            for label, detail in self.failed:
                print(f"   · {label}" + (f"  ← {detail}" if detail else ""))
            return 1
        print(f"✅ 结论：{total}/{total} 项全部通过")
        return 0


R = Runner()


# ===========================================================================
# A · 纯函数：逐条边界 + 反证
# ===========================================================================
#: 用户给出的 8 条边界 + 截图里那种巨额穿仓
CASES: List[Tuple[str, str, str, str]] = [
    ("-1", "0", "rooftop", "★ 资产<0、欠款=0 → 上天台（本次 bug 场景）"),
    ("-1", "100", "rooftop", "资产<0、欠款>0 → 上天台"),
    ("0", "0", "buji", "资产=0、欠款=0 → 布吉"),
    ("0", "1", "rooftop", "资产=0、欠款>0 → 上天台"),
    ("100", "0", "stay", "资产>0、欠款=0 → 留在实验"),
    ("100", "100", "buji", "资产=欠款>0 → 布吉（正好还清）"),
    ("200", "100", "stay", "资产>欠款>0 → 留在实验"),
    ("50", "100", "rooftop", "资产<欠款 → 上天台"),
    ("-2440000000000", "0", "rooftop", "★ 截图场景：巨额穿仓 + 无欠款 → 上天台"),
]


def old_implementation(total_assets: Decimal, total_debt: Decimal) -> str:
    """**修复前**的实现（照抄），只用于反证。

    ★ 为什么要把旧代码抄进来：
      光断言「新实现返回 rooftop」不能证明这套断言**能区分对错** ——
      万一它恒真，测试就是假绿。把旧实现抄一份、断言它在同一输入下返回 buji，
      才说明这个场景真的能区分「修好」与「没修」。
      （项目教训：并发那轮的「反证」就写错过一次，见 docs/09 S23。）
    """
    if total_debt <= 0:
        return "buji" if total_assets <= 0 else "stay"
    if total_assets >= total_debt:
        return "buji" if (total_assets - total_debt) <= 0 else "stay"
    return "rooftop"


def section_a() -> None:
    R.section("A · 纯函数 decide_outcome_code：逐条边界 + 反证")

    for assets, debt, expected, desc in CASES:
        code = decide_outcome_code(Decimal(assets), Decimal(debt))
        R.eq(f"A {desc}（assets={assets} debt={debt}）", code, expected)

    # ---- 不变量：rooftop ⟺ assets < debt ----
    invariant_ok = True
    for assets, debt, _expected, _desc in CASES:
        a, d = Decimal(assets), Decimal(debt)
        code = decide_outcome_code(a, d)
        if (code == "rooftop") != (a < d):
            invariant_ok = False
            print(f"     [violation] assets={a} debt={d} code={code}")
    R.check(
        "A9 ★ 不变量：code=='rooftop' ⟺ assets < debt（is_insolvent 无需改动）",
        invariant_ok,
    )

    # ---- 穿仓与欠款无关（覆盖多种欠款值）----
    debts = ["0", "0.01", "1", "100000", "999999999"]
    all_roof = all(
        decide_outcome_code(Decimal("-0.01"), Decimal(d)) == "rooftop" for d in debts
    )
    R.check(
        "A10 ★ 穿仓（assets<0）在**任意欠款**下都是 rooftop（不依赖欠款）",
        all_roof,
    )

    # ---- 反证：旧实现确实会错 ----
    R.eq(
        "A11 ★★ 反证：旧实现(-1, 0) 返回 buji —— 证明这套断言能区分对错",
        old_implementation(Decimal("-1"), Decimal("0")),
        "buji",
    )
    R.eq(
        "A12 反证：旧实现(-2440000000000, 0) 也返回 buji（截图那个场景）",
        old_implementation(Decimal("-2440000000000"), Decimal("0")),
        "buji",
    )
    # 新实现在同一输入下必须是 rooftop（与 A11/A12 形成对照）
    R.eq(
        "A13 对照：新实现(-1, 0) 返回 rooftop",
        decide_outcome_code(Decimal("-1"), Decimal("0")),
        "rooftop",
    )
    # 旧实现“对”的那些场景，新实现也必须仍然对（没有改坏别的分支）
    unchanged = [c for c in CASES if c[0] not in ("-1", "-2440000000000")]
    R.check(
        "A14 旧实现本来正确的分支，新实现结果不变（没有改坏别的口径）",
        all(old_implementation(Decimal(a), Decimal(d)) == want for a, d, want, _ in unchanged),
    )

    # ---- 归一化：极小值不会落到奇怪的分支 ----
    R.eq(
        "A15 入参过 money() 归一化：0.00001 视作 0 → buji（而非 stay）",
        decide_outcome_code(Decimal("0.00001"), Decimal("0")),
        "buji",
    )
    R.eq(
        "A16 极小负值 -0.0001 → rooftop（穿仓，哪怕只有 0.0001）",
        decide_outcome_code(Decimal("-0.0001"), Decimal("0")),
        "rooftop",
    )

    # ---- 文案表完整 ----
    R.check(
        "A17 三种去向的文案表完整（rooftop → 上天台）",
        set(AFTER_LIQUIDATION_LABELS) == {"buji", "stay", "rooftop"}
        and AFTER_LIQUIDATION_LABELS["rooftop"] == "上天台",
        f"实际 {AFTER_LIQUIDATION_LABELS}",
    )


# ===========================================================================
# B · 端到端（真实 app + 真实 HTTP）
# ===========================================================================
async def _make_env():
    """真实应用 + 内存 SQLite + 假 Redis（与 verify_admin_user_ops.py 同款）。"""
    import fakeredis.aioredis as fake_aioredis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.api.deps import get_db
    from app.core import redis as redis_mod
    from app.core.sqlite_compat import register_sqlite_type_hooks
    from app.main import app
    from app.services import market

    register_sqlite_type_hooks()

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async def _override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    fake = fake_aioredis.FakeRedis(decode_responses=True)
    original_redis_client = redis_mod._redis_client
    original_market_get = market.get_redis_client
    redis_mod._redis_client = fake
    market.get_redis_client = lambda: fake  # type: ignore[assignment]

    return {
        "engine": engine,
        "maker": maker,
        "app": app,
        "restore": lambda: (
            setattr(redis_mod, "_redis_client", original_redis_client),
            setattr(market, "get_redis_client", original_market_get),
            app.dependency_overrides.pop(get_db, None),
        ),
    }


async def _seed_user(maker, username: str, balance: str, debt: Optional[str] = None) -> int:
    """造一个玩家；debt 非 None 时再挂一笔活跃贷款（**欠款**的唯一来源）。

    ★ 走 ORM（与生产同一条路径），不手写 SQL。
    """
    from app.core.security import hash_password

    async with maker() as session:
        user = User(
            username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.PLAYER,
            balance=Decimal(balance),
        )
        session.add(user)
        await session.flush()
        if debt is not None:
            session.add(
                Loan(
                    user_id=user.id,
                    principal=Decimal(debt),
                    remaining=Decimal(debt),
                    interest=Decimal("0"),
                    status=__import__("app.models.base", fromlist=["LoanStatus"]).LoanStatus.ACTIVE,
                )
            )
            await session.flush()
        await session.commit()
        return int(user.id)


async def _login(client, username: str) -> Dict[str, str]:
    resp = await client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def section_b() -> None:
    R.section("B · 端到端：结局预览 + 重置响应（真实 app）")

    from httpx import ASGITransport, AsyncClient

    env = await _make_env()
    try:
        # (username, balance, debt, expected_code, desc)
        plan = [
            ("e2e_roof_nodebt", "-5000", None, "rooftop", "★ 穿仓无欠款（本次 bug 场景）"),
            ("e2e_roof_big", "-2440000000000", None, "rooftop", "★ 截图场景（巨额穿仓）"),
            ("e2e_zero", "0", None, "buji", "归零无欠款"),
            ("e2e_rich", "100000", None, "stay", "有钱无欠款"),
            ("e2e_short", "50", "100", "rooftop", "有欠款且还不清"),
            ("e2e_exact", "100", "100", "buji", "有欠款且正好还清"),
            ("e2e_covers", "200", "100", "stay", "有欠款且还完有剩余"),
        ]

        transport = ASGITransport(app=env["app"])
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            for index, (name, balance, debt, expected, desc) in enumerate(plan, start=1):
                await _seed_user(env["maker"], name, balance, debt)
                headers = await _login(client, name)

                # ---- 预览接口 ----
                preview = await client.get("/api/account/outcome", headers=headers)
                R.eq(f"B{index}a {desc}：预览 HTTP 200", preview.status_code, 200)
                body = preview.json()
                R.eq(f"B{index}b {desc}：预览 code = {expected}", body.get("code"), expected)

                # ---- 重置接口（判定必须发生在**改余额之前**）----
                reset = await client.post("/api/account/reset", headers=headers)
                R.eq(f"B{index}c {desc}：重置 HTTP 200", reset.status_code, 200)
                rbody = reset.json()
                R.eq(
                    f"B{index}d {desc}：重置响应的 outcome_code = {expected}",
                    rbody.get("outcome_code"),
                    expected,
                )
                # 两个接口必须一致（防止规则分叉）
                R.eq(
                    f"B{index}e {desc}：预览与重置一致",
                    body.get("code"),
                    rbody.get("outcome_code"),
                )
                print(
                    f"     [info] assets={body.get('total_assets')} "
                    f"debt={body.get('total_debt')} "
                    f"is_insolvent={body.get('is_insolvent')} "
                    f"label={body.get('label')}"
                )

        # ---- 最关键的一条：截图场景的完整对照 ----
        R.section("B · ★ 截图场景（−2.44e12 / 欠款 0）的完整对照")
        await _seed_user(env["maker"], "e2e_screenshot", "-2440000000000", None)
        async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as c:
            headers = await _login(c, "e2e_screenshot")
            body = (await c.get("/api/account/outcome", headers=headers)).json()
        R.eq("B20 截图场景的 code", body.get("code"), "rooftop")
        R.eq("B21 截图场景的按钮文案", body.get("label"), "上天台")
        R.eq("B22 截图场景的欠款确为 0", float(body.get("total_debt") or 0), 0.0)
        R.eq("B23 截图场景的总资产确为负", body.get("total_assets") < 0, True)
        R.eq("B24 is_insolvent 为真", body.get("is_insolvent"), True)
    finally:
        env["restore"]()


# ===========================================================================
# C · 源码接线与文档一致性
# ===========================================================================
def _strip_comments_and_docstrings(source: str) -> str:
    """剥掉注释与三引号字符串（项目纪律：源码存在性断言必须先剥）。

    ★ 为什么必须做：决策体的 docstring 里为了说明 bug 也写了
      `total_assets <= 0` —— 不剥掉的话，断言「代码里没有 `<= 0`」会被
      **自己的文档**满足（这正是本项目反复踩过的假绿族）。
    """
    text = re.sub(r'"""(?:.|\n)*?"""', ' "" ', source)
    text = re.sub(r"'''(?:.|\n)*?'''", " '' ", text)
    text = re.sub(r"(?m)^\s*#.*$", "", text)
    return text


def section_c() -> None:
    R.section("C · 源码接线与文档一致性")

    decision_src = inspect.getsource(decide_outcome_code)
    body = _strip_comments_and_docstrings(decision_src)

    R.check("C1 判定里出现 `assets < 0`（穿仓优先那一支）", "assets < 0" in body)
    R.check(
        "C2 ★ 判定里**不再**出现 `assets <= 0`（就是它在混淆穿仓与归零）",
        "assets <= 0" not in body and "total_assets <= 0" not in body,
        "剥注释后仍在源码里找到 `<= 0`",
    )
    R.check(
        "C3 ★ 穿仓判定位于无欠款分支**之前**（顺序即正确性）",
        body.find("assets < 0") < body.find("debt <= 0"),
        "顺序反了：穿仓会被后面的分支抢走",
    )

    # ---- 判定只有一处实现 ----
    liquidation_src = (BACKEND_ROOT / "app" / "services" / "liquidation.py").read_text(
        encoding="utf-8"
    )
    # ⚠️ 必须先剥注释/文档串 —— 本文件的 docstring 里**引用**了旧实现
    #    （`return "buji" if total_assets <= 0 else "stay"`）作为反面教材，
    #    不剥的话计数会多出 1（我第一版就是这么写错的：期望 2、实际 3）。
    code_only = _strip_comments_and_docstrings(liquidation_src)
    buji_branches = re.findall(r'return "buji" if', code_only)
    R.eq(
        "C4 剥注释后全文件恰好 2 处 `return \"buji\" if`（= 判定的两个 buji 出口）",
        len(buji_branches),
        2,
    )
    # 而且它们必须都在 decide_outcome_code 里（不在别的函数里另开一套）
    decision_body = _strip_comments_and_docstrings(inspect.getsource(decide_outcome_code))
    R.eq(
        "C4b 两处都位于 decide_outcome_code 内（无第二套口径）",
        len(re.findall(r'return "buji" if', decision_body)),
        2,
    )
    # 其它模块也不应自己算去向（前端/服务层）
    account_svc = (BACKEND_ROOT / "app" / "services" / "account.py").read_text(encoding="utf-8")
    R.check(
        "C4c services/account.py 不自己判去向（调 evaluate_run_outcome 而不是重写判定）",
        'return "buji"' not in _strip_comments_and_docstrings(account_svc),
    )

    # ---- 测试与文档已随修复翻转 ----
    test_outcome = (BACKEND_ROOT / "tests" / "test_account_outcome.py").read_text(
        encoding="utf-8"
    )
    test_trade = (BACKEND_ROOT / "tests" / "test_trade.py").read_text(encoding="utf-8")
    R.check(
        "C5 测试已翻转：test_account_outcome 有“负资产 → rooftop”的回归用例",
        "test_no_debt_negative_assets_is_rooftop" in test_outcome,
    )
    R.check(
        "C6 测试已翻转：test_account_outcome 不再有“负资产 → buji”的用例",
        "test_no_debt_negative_assets_is_buji" not in test_outcome,
    )
    R.check(
        "C7 测试已翻转：test_trade 参数表里负数对应 rooftop",
        '("-5000", None, "rooftop"' in test_trade,
    )
    R.check(
        "C8 ★ 帮助页文案已同步（不再告诉玩家“负余额不是上天台”）",
        "「余额是负数」本身不等于上天台" not in (
            PROJECT_ROOT / "frontend" / "src" / "views" / "Help" / "HelpView.vue"
        ).read_text(encoding="utf-8"),
    )
    R.check(
        "C9 ★ RooftopScreen 注释已同步（不再写“负余额无欠款 → buji”）",
        "余额为负但**没有欠款**时，结局是 buji" not in (
            PROJECT_ROOT / "frontend" / "src" / "components" / "Rooftop" / "RooftopScreen.vue"
        ).read_text(encoding="utf-8"),
    )
    docs08 = (PROJECT_ROOT / "docs" / "08-规则决策记录.md").read_text(encoding="utf-8")
    R.check(
        "C10 docs/08 的 T4 已标注推翻（不再写“以 9.2 为准”）",
        "已于 2026-10-15 推翻" in docs08
        and "### T4 的最终判定表（以 9.2 为准）" not in docs08,
    )


# ===========================================================================
# 主流程
# ===========================================================================
async def main() -> int:
    # ★ 抑制依赖库的 DEBUG 日志：本脚本会真实建表/登录/重置，
    #   aiosqlite 的 DEBUG 输出有上千行，会把断言刷得看不见
    #   （同其它 verify_*.py：只看结论）。
    import logging

    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy").setLevel(logging.WARNING)

    print("结算判定验证：穿仓（资产为负）必须触发「上天台」")
    print("（独立脚本，不依赖 pytest；纯函数 + 真实 app 端到端 + 源码/文档一致性）")

    section_a()
    await section_b()
    section_c()
    return R.summary()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
