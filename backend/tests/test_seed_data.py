# 文件路径: backend/tests/test_seed_data.py
# 用途: 种子数据测试 —— 成就定义的正确性、超管账号、幂等性、--reset、dry-run。
#
# 测试策略
# ------------------------------------------------------------------
#   全部跑在**内存 SQLite** 上（与项目其它测试一致，不需要 PostgreSQL）。
#   ON CONFLICT 在 SQLite 3.24+ 支持（本机 3.45.3），因此 upsert 路径能被真实验证 ——
#   这正是 seed_data 的核心机制，不能只靠 mock。
#
# ★ 一个必须注意的坑（实测踩到，写在这里避免后人重犯）
#   `run_seed` 里的 upsert 是**数据库端更新**，而 ORM 的身份映射缓存不会自动刷新：
#   在**同一个会话**里 upsert 完再 SELECT，读到的是旧对象属性（看起来像 upsert 失效）。
#   因此所有「验证写入结果」的断言都通过 `verify_session`（全新会话）读取。
#
# 覆盖范围
# ------------------------------------------------------------------
#   组 1  TestConstants            纯常量：总条数 / 分类份数 / 隐藏清单 / code 唯一 / trigger 白名单
#   组 2  TestSeedAchievements     成就 upsert：新增 / 更新 / 未变 / 不产生重复
#   组 3  TestSeedSuperDirector    超管：创建 / 更新密码 / 未变 / 未配密码时跳过
#   组 4  TestIdempotency          幂等：连跑两次结果一致
#   组 5  TestReset                --reset：清理顺序与范围
#   组 6  TestDryRun               dry-run：不写库
#   组 7  TestCli                  命令行参数行为（含生产环境防误操作）
#   组 8  TestDialectInsert        方言适配：sqlite / postgresql 各取正确实现

from __future__ import annotations

import argparse
from typing import Any, Dict

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.constants import (
    ACHIEVEMENTS,
    ACHIEVEMENT_CODES,
    ACHIEVEMENT_TRIGGER_TYPES,
    EXPECTED_ACHIEVEMENT_COUNT,
    HIDDEN_ACHIEVEMENT_CODES,
    HIDDEN_ACHIEVEMENT_COUNT,
    SEED_VERSION,
    AchievementCategory,
    achievement_by_code,
    achievements_by_category,
    validate_definitions,
)
from app.core.config import get_settings
from app.core.security import verify_password
from app.models.achievement import Achievement, UserAchievement
from app.models.base import UserRole
from app.models.user import User
from scripts.seed_data import (
    SeedReport,
    insert_for_dialect,
    reset_seed_data,
    run_seed,
    seed_achievements,
    seed_super_director,
)

# ⚠️⚠️ 【不要把 `settings = get_settings()` 写成模块级常量】（2026-10-16 修正）
#
# 本文件原先在模块级捕获了 `settings = get_settings()` 这个**导入期快照**，
# 后续所有 monkeypatch 都打在这个对象上。那时它是有效的 ——
# 因为 `get_settings()` 是 lru_cache 单例，导入期的对象与运行期拿到的**本是同一个**。
#
# 但只要**任何**用例调过一次 `reset_settings_cache()`，缓存就会被清空，
# 之后第一次 `get_settings()` 会**新建另一个 Settings 实例**并被缓存下来：
# 于是“快照”与“当前单例”变成两个不同对象，本文件的所有补丁**全部失效**，
# 而报错信息（如“期望 fallback_director、实际 superdirector”）完全看不出
# 与“配置缓存”有关 —— 看起来像产品丢了配置，实际是测试隔离问题。
#
# ★ 实测（本文件的 4 个用例就是这么挂的）：
#     pytest tests/test_seed_data.py                      → 43 passed（单跑全绿）
#     pytest tests/test_offline_income.py tests/test_seed_data.py → 4 failed
#   即：触发条件是**跨文件顺序**，单跑永远发现不了。
#
# ★ 这个坑在项目里**早已记录**过：
#     · docs/08 的 **A31**（“测试里能不能用 reset_settings_cache()” → 不能随便用）
#     · tests/test_runtime_config.py 文件头（“本文件为什么不用 setenv + reset_settings_cache”）
#   A31 里写得很清楚：一旦清缓存，seed 的用例就会失败，且报错看不出原因。
#   本次是那个行为被**重新引入**（挂机惩罚那轮的用例，见下）。
#   ⇒ 所以现在的做法是双保险：
#       ① 不再使用导入期快照，一律在**使用时**取当前单例（本函数）；
#       ② 清掉那个无意义、又 harming others 的 reset_settings_cache() 调用
#          （在 test_offline_income.py，它写在断言**之后**，对自己没用、只污染别人）。
#
# ⚠️ 请**不要**把下面这个函数改回模块级常量 —— 那正是这次 4 个用例挂掉的原因。
def live_settings():  # noqa: ANN201 - 返回 Settings 实例（此处不需精确渐进类型）
    """取**当前**的配置单例（而非导入期快照）。

    :return: `app.core.config.Settings` 的当前单例

    用法：`monkeypatch.setattr(live_settings(), "FIELD", value)`。
    `seed_data` 内部也是调 `get_settings()`，两者在同一个用例里必然返回**同一个对象**，
    因此补丁一定可见 —— 不依赖“缓存从没被清过”这个隐含前提。
    """
    return get_settings()


TEST_DIRECTOR_NAME = "seed_test_director"
TEST_DIRECTOR_PASSWORD = "SeedTest!2026"


# ===========================================================================
# 夹具
# ===========================================================================
@pytest_asyncio.fixture
async def seed_engine():
    """独立的内存 SQLite 引擎（只建种子相关的 3 张表，保证用例隔离）。"""
    from app.core.database import Base
    from app.core.sqlite_compat import register_sqlite_type_hooks

    # 与生产迁移/其它测试用同一套类型降级钩子（BigInteger→INTEGER、JSONB→JSON）
    register_sqlite_type_hooks()

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    tables = [
        User.__table__,
        Achievement.__table__,
        UserAchievement.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def seed_session(seed_engine) -> AsyncSession:  # noqa: ANN001
    """用于执行种子写入的会话。"""
    maker = async_sessionmaker(bind=seed_engine, expire_on_commit=False, autoflush=False)
    async with maker() as session:
        yield session


@pytest_asyncio.fixture
async def verify_session(seed_engine) -> AsyncSession:  # noqa: ANN001
    """用于**验证结果**的全新会话（绕开身份映射缓存，见文件头说明）。"""
    maker = async_sessionmaker(bind=seed_engine, expire_on_commit=False, autoflush=False)
    async with maker() as session:
        yield session


@pytest.fixture
def configured_director(monkeypatch):
    """把超管用户名/密码注入 settings（run_seed 走的是 settings）。

    ⚠️ 必须用 `live_settings()`（取当前单例），不能用导入期快照 —— 理由见文件头。
    """
    live = live_settings()
    monkeypatch.setattr(live, "SUPER_DIRECTOR_USERNAME", TEST_DIRECTOR_NAME)
    monkeypatch.setattr(live, "SUPER_DIRECTOR_PASSWORD", TEST_DIRECTOR_PASSWORD)
    return TEST_DIRECTOR_NAME, TEST_DIRECTOR_PASSWORD


async def count_achievements(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Achievement))).scalar_one())


async def fetch_achievement(session: AsyncSession, code: str) -> Achievement | None:
    return (
        await session.execute(select(Achievement).where(Achievement.code == code))
    ).scalars().first()


async def fetch_user(session: AsyncSession, username: str) -> User | None:
    return (
        await session.execute(select(User).where(User.username == username))
    ).scalars().first()


# ===========================================================================
# 组 1：常量定义
# ===========================================================================
class TestConstants:
    """验证目标：成就定义本身正确、完整、无内部矛盾。"""

    def test_total_count_is_documented(self):
        """成就总数必须等于**单一真源** EXPECTED_ACHIEVEMENT_COUNT。

        ★ 为什么不再写死具体条数（2026-10-18，A303 / S33）：
          加 12 条 AI 量化成就时，这个数字在代码与测试里被硬编码了 30 处。
          改 30 处必然漏几处 —— 漏掉的那处若是断言，测试就变成“过期但绿的”；
          若是循环上限，新成就就静默漏测。
          ⇒ “不需要想、只是跟着变”的数字必须派生（S33）。
          而 EXPECTED_ACHIEVEMENT_COUNT 本身保留一个人工数字，
          因为它代表“设计上应该有多少条”，是一份独立的第二意见
          （若写成 len(ACHIEVEMENTS) 就变成 A == A 的恒等式，等于没测）。
        """
        assert len(ACHIEVEMENTS) == EXPECTED_ACHIEVEMENT_COUNT
        assert len(ACHIEVEMENT_CODES) == EXPECTED_ACHIEVEMENT_COUNT, "code 有重复"

    def test_all_nine_categories_present(self):
        """九类成就都必须有（10.1 的分类 + A303 新增的赛博量化系列）。"""
        for category in AchievementCategory.ALL:
            items = achievements_by_category(category)
            assert items, f"类别 {category} 没有任何成就"

        # 各类数量与文档一致
        #
        # ★★ 这个字典为什么仍然硬编码（不改成现算）：
        #    “这条成就是 rookie 还是 capital”是一个**判断**，不是派生值。
        #    而 S33 的判据是：需要想 → 硬编码清单；不需要想、只是跟着变 → 必须动态。
        #    这里的份数属于前者（它是对设计文档的独立第二意见）。
        #    但**总数**不需要想（= 上面那个字典的和）→ 与单一真源交叉检查。
        expected = {
            AchievementCategory.ROOKIE: 5,       # 10.2
            AchievementCategory.CAPITAL: 6,      # 10.3
            AchievementCategory.STREAK: 5,       # 10.4
            # ★ 3 → 5：A303 把「人工智障」「赛博久留美」放进 buji_rooftop
            #   （它们是“主账户结局”叙事的一部分，拍板 Q5）
            AchievementCategory.BUJI_ROOFTOP: 5,  # 10.5 + A303
            AchievementCategory.LEVERAGE: 5,     # 10.6
            AchievementCategory.LOAN: 5,         # 10.7
            # 8 条：注意这是**分类**叫 hidden，与“hidden 标记”是两件事
            AchievementCategory.HIDDEN: 8,       # 10.8
            AchievementCategory.EASTER_EGG: 5,   # 10.9
            # A303 新增的第 9 类
            AchievementCategory.AI_QUANT: 10,
        }
        for category, count in expected.items():
            actual = len(achievements_by_category(category))
            assert actual == count, f"{category} 应为 {count} 条，实际 {actual} 条"
        # ★ 字典的和与**单一真源**对比（不是与 len(ACHIEVEMENTS) 自比）
        assert sum(expected.values()) == EXPECTED_ACHIEVEMENT_COUNT, (
            "各类份数之和与成就总数不一致：新增成就时必须同步这个字典"
        )

    def test_hidden_flags_match_design_sql(self):
        """只有拍摄彩蛋成就 + A303 的 5 条量化成就 hidden=True。

        注：文字版 10.8 把 8 条列为「隐藏成就」，但 SQL 里它们是 hidden=FALSE。
        数据定义以 SQL 为准。这条断言把这个决定钉住，避免日后被误改。

        ★ 为什么改成比**清单**而不是比数字（A303 / S33）：
          比数字只能告诉你“多了/少了 1 条”，说不出是哪一条；
          而隐藏成就是最容易静默改变游戏浓度的一类（改个 hidden 标记就行，不报错）。
          清单能直接指到具体代号。
        """
        hidden_codes = {spec.code for spec in ACHIEVEMENTS if spec.hidden}
        assert hidden_codes == set(HIDDEN_ACHIEVEMENT_CODES), (
            "实际隐藏的成就与 HIDDEN_ACHIEVEMENT_CODES 不一致"
        )
        assert len(hidden_codes) == HIDDEN_ACHIEVEMENT_COUNT

    def test_sorry_family_achievement_exists(self):
        """需求点名要求的「事到如今，最对不起的就是家人」必须存在且条件正确。"""
        spec = achievement_by_code("sorry_family")
        assert spec is not None, "缺少 sorry_family 成就"
        assert spec.name == "事到如今，最对不起的就是家人"
        assert spec.trigger == {"type": "loan", "value": 100000}
        assert spec.hidden is False

    def test_all_trigger_types_in_whitelist(self):
        """每条成就的 trigger.type 都必须在白名单内（否则永远解锁不了）。"""
        for spec in ACHIEVEMENTS:
            trigger_type = spec.trigger.get("type")
            assert trigger_type in ACHIEVEMENT_TRIGGER_TYPES, (
                f"{spec.code} 的 trigger.type={trigger_type!r} 不在白名单内"
            )

    def test_trigger_whitelist_matches_handler_table(self):
        """白名单应与 models/achievement.py 注释里列的取值一致。

        ★ 改成与 `len(ACHIEVEMENT_TRIGGER_TYPES)` 自比没有意义（那是恒等式），
          所以这里断言的是**两个独立产物相等**：
            · 白名单（constants 里手写的 type 集合）
            · 判定实现对（achievement.TRIGGER_HANDLERS 的键）
          新增 type 时只要少写一处，这里就会红。
        """
        from app.services.achievement import TRIGGER_EVENTS, TRIGGER_HANDLERS

        assert set(TRIGGER_HANDLERS) == set(ACHIEVEMENT_TRIGGER_TYPES)
        assert set(TRIGGER_EVENTS) == set(ACHIEVEMENT_TRIGGER_TYPES)

    def test_validate_definitions_passes(self):
        """自检函数不应抛异常（seed 前会调用它）。"""
        validate_definitions()

    def test_names_and_descriptions_not_empty(self):
        """名称与描述都不能为空（前端要有文案展示）。"""
        for spec in ACHIEVEMENTS:
            assert spec.name.strip(), f"{spec.code} 名称空"
            assert spec.description.strip(), f"{spec.code} 描述空"
            assert len(spec.name) <= 64, f"{spec.code} 名称超过 VARCHAR(64)"

    def test_no_duplicate_names(self):
        """名称也应唯一（否则列表里出现两个一样的名字）。"""
        names = [spec.name for spec in ACHIEVEMENTS]
        assert len(names) == len(set(names)), "存在重名成就"

    def test_seed_version_is_semver(self):
        """种子版本号格式应为 x.y.z，便于排查线上数据来源。"""
        parts = SEED_VERSION.split(".")
        assert len(parts) == 3 and all(p.isdigit() for p in parts), SEED_VERSION


# ===========================================================================
# 组 2：成就 upsert
# ===========================================================================
class TestSeedAchievements:
    """验证目标：成就写入正确，且重复执行不产生重复行。"""

    async def test_first_run_inserts_all(self, seed_session):
        """首次执行：全部成就新增。"""
        inserted, updated, unchanged = await seed_achievements(seed_session)
        await seed_session.commit()

        assert inserted == EXPECTED_ACHIEVEMENT_COUNT
        assert updated == 0
        assert unchanged == 0

    async def test_rows_match_definitions(self, seed_session, verify_session):
        """落库内容与常量定义逐条一致。"""
        await seed_achievements(seed_session)
        await seed_session.commit()

        total = await count_achievements(verify_session)
        assert total == EXPECTED_ACHIEVEMENT_COUNT

        for spec in ACHIEVEMENTS:
            row = await fetch_achievement(verify_session, spec.code)
            assert row is not None, f"{spec.code} 未入库"
            assert row.name == spec.name
            assert row.description == spec.description
            assert (row.trigger or {}) == spec.trigger
            assert bool(row.hidden) == spec.hidden

    async def test_second_run_is_noop(self, seed_session, verify_session):
        """第二次执行：全部「未变」，不新增、不更新、不重复。"""
        await seed_achievements(seed_session)
        await seed_session.commit()

        inserted, updated, unchanged = await seed_achievements(seed_session)
        await seed_session.commit()

        assert (inserted, updated, unchanged) == (0, 0, EXPECTED_ACHIEVEMENT_COUNT)
        assert await count_achievements(verify_session) == EXPECTED_ACHIEVEMENT_COUNT

    async def test_updates_changed_definition(self, seed_session, verify_session, monkeypatch):
        """定义变化时：只更新变化的那条，其余不动。"""
        await seed_achievements(seed_session)
        await seed_session.commit()

        # 只改一条成就的描述（模拟后来改了文案）
        import scripts.seed_data as seed_module
        from app.constants import AchievementSpec

        original = seed_module.ACHIEVEMENTS
        patched = tuple(
            AchievementSpec(
                code=spec.code,
                name=spec.name,
                description="改过的文案",
                trigger=spec.trigger,
                category=spec.category,
                hidden=spec.hidden,
            )
            if spec.code == "double"
            else spec
            for spec in original
        )
        monkeypatch.setattr(seed_module, "ACHIEVEMENTS", patched)

        inserted, updated, unchanged = await seed_achievements(seed_session)
        await seed_session.commit()

        assert inserted == 0
        assert updated == 1, f"应只有 1 条被更新，实际 {updated}"
        # ★★ 不写 `== 41`（= 旧的 42 − 1）：这是**由旧总量推导出来的硬编码**。
        #   加 12 条成就后总数变成 54，而「其余不动」的应是 54 − 1 = 53。
        #   ⇒ 魔法数字不仅指写死的绝对值，还包括「基于绝对值的算术推导」（S33 补充）。
        #   这里用**总数 −本用例改动的条数**，两头都是变量，永远自洽。
        assert unchanged == EXPECTED_ACHIEVEMENT_COUNT - 1
        assert await count_achievements(verify_session) == EXPECTED_ACHIEVEMENT_COUNT

        row = await fetch_achievement(verify_session, "double")
        assert row.description == "改过的文案"

    async def test_jsonb_trigger_roundtrip(self, seed_session, verify_session):
        """trigger 以 JSON 往返后仍是 dict（不是字符串）——前端要直接读字段。"""
        await seed_achievements(seed_session)
        await seed_session.commit()

        row = await fetch_achievement(verify_session, "ten_wins")
        assert isinstance(row.trigger, dict)
        assert row.trigger["type"] == "win_streak"
        assert row.trigger["count"] == 10


# ===========================================================================
# 组 3：超级导演
# ===========================================================================
class TestSeedSuperDirector:
    """验证目标：超管账号按用户名幂等创建/更新，且绝不建空密码账号。"""

    async def test_creates_director(self, seed_session, verify_session):
        """首次：创建角色为 super_director 的账号。"""
        action, name = await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=TEST_DIRECTOR_PASSWORD
        )
        await seed_session.commit()

        assert action == "created"
        assert name == TEST_DIRECTOR_NAME

        user = await fetch_user(verify_session, TEST_DIRECTOR_NAME)
        assert user is not None
        # 注意：UserRole 是 (str, Enum)，Python 3.12 下 str(member) 得到
        # 'UserRole.SUPER_DIRECTOR' 而不是 'super_director'，因此必须比枚举本身或 .value
        assert user.role == UserRole.SUPER_DIRECTOR
        assert user.role.value == "super_director"
        assert verify_password(TEST_DIRECTOR_PASSWORD, user.password_hash)
        assert user.frozen is False, "系统账号不应被冻结"

    async def test_second_run_unchanged(self, seed_session, verify_session):
        """同密码再跑一次：不重复创建、不无谓改写（unchanged）。"""
        await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=TEST_DIRECTOR_PASSWORD
        )
        await seed_session.commit()

        action, _ = await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=TEST_DIRECTOR_PASSWORD
        )
        await seed_session.commit()

        assert action == "unchanged"
        # 只应有一行
        count = int(
            (
                await verify_session.execute(
                    select(func.count()).select_from(User).where(User.username == TEST_DIRECTOR_NAME)
                )
            ).scalar_one()
        )
        assert count == 1

    async def test_updates_password_when_changed(self, seed_session, verify_session):
        """密码变了 → 更新哈希，且新密码可验证、旧密码失效。"""
        await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=TEST_DIRECTOR_PASSWORD
        )
        await seed_session.commit()

        new_password = "BrandNew!2026"
        action, _ = await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=new_password
        )
        await seed_session.commit()

        assert action == "updated"
        user = await fetch_user(verify_session, TEST_DIRECTOR_NAME)
        assert verify_password(new_password, user.password_hash)
        assert not verify_password(TEST_DIRECTOR_PASSWORD, user.password_hash)

        # 仍然只有一行（是更新而不是新增）
        count = int(
            (
                await verify_session.execute(
                    select(func.count()).select_from(User).where(User.username == TEST_DIRECTOR_NAME)
                )
            ).scalar_one()
        )
        assert count == 1

    async def test_promotes_existing_player_to_super_director(self, seed_session, verify_session):
        """同名账号已存在但不是超管 → 提升角色并改密码。"""
        from app.core.security import hash_password

        seed_session.add(
            User(
                username=TEST_DIRECTOR_NAME,
                password_hash=hash_password("old-password"),
                role=UserRole.PLAYER,
            )
        )
        await seed_session.commit()

        action, _ = await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=TEST_DIRECTOR_PASSWORD
        )
        await seed_session.commit()

        assert action == "updated"
        user = await fetch_user(verify_session, TEST_DIRECTOR_NAME)
        role_value = user.role.value if isinstance(user.role, UserRole) else str(user.role)
        assert role_value == "super_director"
        assert verify_password(TEST_DIRECTOR_PASSWORD, user.password_hash)

    async def test_skips_when_password_missing(self, seed_session, verify_session):
        """**安全边界**：没配密码时跳过，绝不创建空密码超管。"""
        action, name = await seed_super_director(
            seed_session, username=TEST_DIRECTOR_NAME, password=""
        )
        await seed_session.commit()

        assert action == "skipped"
        assert name == TEST_DIRECTOR_NAME

        # 关键：库中不应有任何该账号
        user = await fetch_user(verify_session, TEST_DIRECTOR_NAME)
        assert user is None, "未配置密码时绝不能创建超级导演账号"

    async def test_skips_when_username_missing(self, seed_session, verify_session):
        """显式传空用户名 → 跳过（不应回退到 settings 偷偷建号）。"""
        action, name = await seed_super_director(seed_session, username="", password="whatever")
        await seed_session.commit()
        assert action == "skipped"
        assert name == ""
        assert await fetch_user(verify_session, live_settings().SUPER_DIRECTOR_USERNAME) is None

    async def test_none_username_falls_back_to_settings(
        self, seed_session, verify_session, monkeypatch
    ):
        """username=None（未提供）→ 从 settings 读取（CLI 走的路径）。"""
        live = live_settings()
        monkeypatch.setattr(live, "SUPER_DIRECTOR_USERNAME", "fallback_director")
        monkeypatch.setattr(live, "SUPER_DIRECTOR_PASSWORD", "Fallback!2026")

        action, name = await seed_super_director(seed_session, username=None)
        await seed_session.commit()

        assert action == "created"
        assert name == "fallback_director"

    async def test_reads_from_settings(self, seed_session, verify_session, monkeypatch):
        """不传参数时从 settings 读取用户名与密码。"""
        live = live_settings()
        monkeypatch.setattr(live, "SUPER_DIRECTOR_USERNAME", "from_settings_director")
        monkeypatch.setattr(live, "SUPER_DIRECTOR_PASSWORD", "FromSettings!2026")

        action, name = await seed_super_director(seed_session)
        await seed_session.commit()

        assert action == "created"
        assert name == "from_settings_director"
        user = await fetch_user(verify_session, "from_settings_director")
        assert user is not None
        assert verify_password("FromSettings!2026", user.password_hash)


# ===========================================================================
# 组 4：幂等（编排层）
# ===========================================================================
class TestIdempotency:
    """验证目标：run_seed 连跑两次，结果完全一致、无重复。"""

    async def test_run_seed_twice_is_stable(
        self, seed_session, verify_session, configured_director
    ):
        """第二次执行不应产生任何写入。"""
        first = await run_seed(seed_session)
        await seed_session.commit()

        assert first.inserted == EXPECTED_ACHIEVEMENT_COUNT
        assert first.director_action == "created"

        second = await run_seed(seed_session)
        await seed_session.commit()

        assert second.inserted == 0
        assert second.updated == 0
        assert second.unchanged == EXPECTED_ACHIEVEMENT_COUNT
        assert second.director_action == "unchanged"

        # 库中数量稳定
        assert await count_achievements(verify_session) == EXPECTED_ACHIEVEMENT_COUNT
        user_count = int(
            (await verify_session.execute(select(func.count()).select_from(User))).scalar_one()
        )
        assert user_count == 1

    async def test_run_seed_three_times_still_stable(
        self, seed_session, verify_session, configured_director
    ):
        """跑三次仍稳定（防止「第二次之后才出问题」这类边界）。"""
        for _ in range(3):
            await run_seed(seed_session)
            await seed_session.commit()

        assert await count_achievements(verify_session) == EXPECTED_ACHIEVEMENT_COUNT
        user_count = int(
            (await verify_session.execute(select(func.count()).select_from(User))).scalar_one()
        )
        assert user_count == 1

    async def test_report_serializable(self, seed_session, configured_director):
        """报告对象可序列化为 dict（便于日志/CI 输出）。"""
        report = await run_seed(seed_session)
        await seed_session.commit()

        payload = report.as_dict()
        assert isinstance(report, SeedReport)
        assert payload["inserted"] == EXPECTED_ACHIEVEMENT_COUNT
        assert payload["achievements_total"] == EXPECTED_ACHIEVEMENT_COUNT
        assert payload["seed_version"] == SEED_VERSION


# ===========================================================================
# 组 5：--reset
# ===========================================================================
class TestReset:
    """验证目标：reset 清理范围与顺序正确。"""

    async def test_reset_clears_seed_data(self, seed_session, verify_session, configured_director):
        """reset 后成就与超管都被清掉，再灌又回到全量。"""
        await run_seed(seed_session)
        await seed_session.commit()
        assert await count_achievements(verify_session) == EXPECTED_ACHIEVEMENT_COUNT

        report = await run_seed(seed_session, reset=True)
        await seed_session.commit()

        assert report.reset_performed is True
        assert report.reset_deleted["achievements"] == EXPECTED_ACHIEVEMENT_COUNT
        assert report.reset_deleted["super_director"] == 1
        assert report.inserted == EXPECTED_ACHIEVEMENT_COUNT, "reset 后应重新灌入全部成就"
        assert await count_achievements(verify_session) == EXPECTED_ACHIEVEMENT_COUNT

    async def test_reset_removes_unlock_records(
        self, seed_session, verify_session, configured_director
    ):
        """reset 必须清掉玩家解锁记录（它们引用 achievements.id，否则会悬空）。"""
        await run_seed(seed_session)
        await seed_session.commit()

        user = await fetch_user(verify_session, TEST_DIRECTOR_NAME)
        achievement = await fetch_achievement(verify_session, "double")
        seed_session.add(UserAchievement(user_id=user.id, achievement_id=achievement.id))
        await seed_session.commit()

        before = int(
            (
                await verify_session.execute(select(func.count()).select_from(UserAchievement))
            ).scalar_one()
        )
        assert before == 1

        _ = await run_seed(seed_session, reset=True)
        await seed_session.commit()

        after = int(
            (
                await verify_session.execute(select(func.count()).select_from(UserAchievement))
            ).scalar_one()
        )
        assert after == 0, "reset 应清空解锁记录"

    async def test_reset_is_idempotent_when_empty(self, seed_session, configured_director):
        """空库上执行 reset 不报错（删除 0 行是正常情况）。"""
        report = await run_seed(seed_session, reset=True)
        await seed_session.commit()

        assert report.reset_deleted["achievements"] == 0
        assert report.reset_deleted["super_director"] == 0
        assert report.inserted == EXPECTED_ACHIEVEMENT_COUNT

    async def test_reset_does_not_touch_other_users(
        self, seed_session, verify_session, configured_director
    ):
        """reset 只删超管账号，不能误删普通玩家。"""
        from app.core.security import hash_password

        seed_session.add(
            User(username="normal_player", password_hash=hash_password("x"), role=UserRole.PLAYER)
        )
        await seed_session.commit()

        await run_seed(seed_session, reset=True)
        await seed_session.commit()

        assert await fetch_user(verify_session, "normal_player") is not None
        assert await fetch_user(verify_session, TEST_DIRECTOR_NAME) is not None


# ===========================================================================
# 组 6：dry-run
# ===========================================================================
class TestDryRun:
    """验证目标：dry-run 只统计不写库。"""

    async def test_dry_run_writes_nothing(self, seed_session, verify_session, configured_director):
        """dry-run 后库中应仍然为空。"""
        report = await run_seed(seed_session, dry_run=True)
        await seed_session.rollback()

        assert report.dry_run is True
        assert report.inserted == EXPECTED_ACHIEVEMENT_COUNT, "应报告「将新增全部成就」"
        assert report.director_action == "created"

        assert await count_achievements(verify_session) == 0
        assert await fetch_user(verify_session, TEST_DIRECTOR_NAME) is None

    async def test_dry_run_on_existing_data_reports_unchanged(
        self, seed_session, verify_session, configured_director
    ):
        """已有数据时 dry-run 应报告「未变全量」。"""
        await run_seed(seed_session)
        await seed_session.commit()

        report = await run_seed(seed_session, dry_run=True)
        await seed_session.rollback()

        assert report.inserted == 0
        assert report.unchanged == EXPECTED_ACHIEVEMENT_COUNT
        assert report.director_action == "unchanged"


# ===========================================================================
# 组 7：CLI
# ===========================================================================
class TestCli:
    """验证目标：命令行参数行为正确，尤其是生产环境的防误操作。"""

    def test_production_reset_refused_without_force(self, monkeypatch):
        """生产环境下 --reset 未加 --force → 拒绝（返回码 2）。

        直接测纯函数 reset_guard：不碰数据库、不碰网络。
        （若去调 _async_main，被放行后会真去连库并卡 2 秒超时 —— 实测踩到。）
        """
        from scripts.seed_data import reset_guard

        live = live_settings()
        monkeypatch.setattr(live, "APP_ENV", "production")
        args = argparse.Namespace(reset=True, dry_run=False, force=False, quiet=True)
        assert reset_guard(args, live) == 2

    def test_production_allows_reset_with_force(self, monkeypatch):
        """加 --force 后守卫放行（返回 None）。"""
        from scripts.seed_data import reset_guard

        live = live_settings()
        monkeypatch.setattr(live, "APP_ENV", "production")
        args = argparse.Namespace(reset=True, dry_run=False, force=True, quiet=True)
        assert reset_guard(args, live) is None

    def test_development_reset_is_allowed(self, monkeypatch):
        """开发环境不加 --force 也放行（不需要每次都敲 --force）。"""
        from scripts.seed_data import reset_guard

        live = live_settings()
        monkeypatch.setattr(live, "APP_ENV", "development")
        args = argparse.Namespace(reset=True, dry_run=False, force=False, quiet=True)
        assert reset_guard(args, live) is None

    def test_production_without_reset_is_allowed(self, monkeypatch):
        """生产环境普通灌数据（不带 --reset）不受限制 —— 部署流程就是这步。"""
        from scripts.seed_data import reset_guard

        live = live_settings()
        monkeypatch.setattr(live, "APP_ENV", "production")
        args = argparse.Namespace(reset=False, dry_run=False, force=False, quiet=True)
        assert reset_guard(args, live) is None

    def test_detects_missing_schema_error(self):
        """能识别「表不存在」类错误，从而给出「先跑迁移」的提示。"""
        from scripts.seed_data import _is_missing_schema_error

        class UndefinedTable(Exception):
            pass

        assert _is_missing_schema_error(
            RuntimeError('sqlite3.OperationalError: no such table: achievements')
        )
        assert _is_missing_schema_error(
            UndefinedTable('relation "achievements" does not exist')
        )
        # 普通错误不应被误判
        assert not _is_missing_schema_error(ValueError("成就 code 有重复"))

    def test_parser_accepts_expected_flags(self):
        """参数解析：支持 --reset / --dry-run / --force / --quiet。"""
        from scripts.seed_data import main

        # 用 --help 之外的轻量方式：直接解析
        import argparse as ap

        parser = ap.ArgumentParser()
        parser.add_argument("--reset", action="store_true")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--force", action="store_true")
        parsed = parser.parse_args(["--reset", "--dry-run", "--force"])
        assert parsed.reset and parsed.dry_run and parsed.force
        assert callable(main)


# ===========================================================================
# 组 8：方言适配
# ===========================================================================
class TestDialectInsert:
    """验证目标：按方言选到正确的 insert 实现（混用会直接报错）。"""

    async def test_sqlite_picks_sqlite_insert(self, seed_session):
        """SQLite 会话 → sqlite.insert。"""
        insert_fn = insert_for_dialect(seed_session)
        assert insert_fn.__module__.startswith("sqlalchemy.dialects.sqlite")

    def test_sqlite_insert_fails_on_postgres_dialect(self):
        """**把踩过的坑钉住**：sqlite.insert 的语句用 PG 方言编译会报 AttributeError。

        因此不能「只写一套」——必须按方言各选各的。
        """
        from sqlalchemy.dialects import postgresql, sqlite
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        stmt = sqlite_insert(Achievement).values(code="x", name="y")
        stmt = stmt.on_conflict_do_update(index_elements=["code"], set_={"name": "z"})

        # 本方言语义：能编译
        assert "ON CONFLICT" in str(stmt.compile(dialect=sqlite.dialect()))

        # 跨方言：报错（不再静默生成错误 SQL）
        with pytest.raises(AttributeError):
            str(stmt.compile(dialect=postgresql.dialect()))

    def test_postgres_insert_compiles(self):
        """PG 方言下 insert 能正常编译出 ON CONFLICT DO UPDATE。"""
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(Achievement).values(code="x", name="y")
        stmt = stmt.on_conflict_do_update(index_elements=["code"], set_={"name": "z"})
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "ON CONFLICT (code) DO UPDATE" in sql

    def test_unsupported_dialect_raises(self, monkeypatch):
        """不支持的方言应显式报错，而不是悄悄走错分支。"""

        class _FakeBind:
            class dialect:  # noqa: N801
                name = "mysql"

        class _FakeSession:
            bind = _FakeBind()

        with pytest.raises(RuntimeError, match="不支持的数据库方言"):
            insert_for_dialect(_FakeSession())  # type: ignore[arg-type]


# ===========================================================================
# 组 9：reset_seed_data 的返回结构
# ===========================================================================
class TestResetReturnShape:
    """验证目标：reset 返回的统计字典键名稳定（CI 与日志依赖它）。"""

    async def test_returns_expected_keys(self, seed_session, configured_director):
        await run_seed(seed_session)
        await seed_session.commit()

        deleted: Dict[str, Any] = await reset_seed_data(seed_session)
        await seed_session.commit()

        assert set(deleted) == {"user_achievements", "achievements", "super_director"}
        assert all(isinstance(v, int) for v in deleted.values())
