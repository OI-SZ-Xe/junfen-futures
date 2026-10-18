# 文件路径: backend/tests/test_migration.py
# 用途: 迁移正确性测试 —— 静态校验生成的迁移文件 + 运行时对比「两条建表路径」的 schema。
#
# 为什么要这么测（本项目的现实约束）
# ------------------------------------------------------------------
#   本地与 CI 都**不装 PostgreSQL**（部署到 Railway 时才用真 PG）。
#   因此迁移的验证方式是：把迁移真的跑到 SQLite 上，再与
#   `Base.metadata.create_all` 的结果逐项比对 ——
#   两条路径必须产出**完全一致**的 schema，
#   否则说明「模型改了但迁移没跟上」或「迁移写错了」。
#
# 三组测试
# ------------------------------------------------------------------
#   组 1  TestMigrationSource   静态：直接读迁移源码，校验表数/类型/外键/约束（快，不需要跑库）
#   组 2  TestSchemaParity      运行时：create_all 与 alembic upgrade 的 schema 逐项一致
#   组 3  TestAlembicEnv        单测 env.py 的地址解析与脱敏
#   组 4  TestDowngrade         运行时：downgrade base 能干净回滚
#
# 【为什么用子进程跑 alembic 而不是直接调用】
#   alembic/env.py 内部用 asyncio.run() 驱动异步引擎。
#   在 pytest-asyncio 已经跑着事件循环的线程里再调 asyncio.run 会直接报错
#   （"asyncio.run() cannot be called from a running event loop"）。
#   子进程既避开这个问题，也顺带验证了「命令行真的能用」——
#   这正是 Railway 上 `railway run alembic upgrade head` 的方式。
#
# 【两个路径的 DDL 为什么能一致】
#   关键在于三处：
#     · BigInteger → INTEGER、JSONB → JSON：由 app/core/sqlite_compat.py 统一注册，
#       create_all 与迁移（env.py 里调用）用的是同一套钩子；
#     · server_default 用 sa.func.now()：按方言编译，两边都得到 CURRENT_TIMESTAMP；
#     · 枚举 CHECK 约束只有一条：迁移生成时已由 scripts/gen_migration.py 去重。
#   这三条也正是 scripts/gen_migration.py 存在的原因（详见该文件头注释）。
#
# ==================================================================
# ★★★ 新增一张表时，维护者必须改哪几处？（给下一个人看的）
# ==================================================================
# 【必须手动改】—— 下面三处是**人工写的独立清单**，不会自己变
#   1. EXPECTED_TABLES          加表名。这是本文件的核心「第二意见」：
#                               它故意不从 Base.metadata 推导 —— 如果推导，
#                               test_same_table_set 就变成 A == A 的恒等式，
#                               永远绿，等于没测。
#   2. INITIAL_INCREMENTAL_TABLES
#                               若新表是由**增量迁移**创建的，加进这里；
#                               若合并进了首个迁移，则不加（保持「首个迁移
#                               只建 16 张」这个不变量的含义）。
#   3. EXPECTED_JSONB_COLUMNS   若新表有 JSONB 列，加 (表名, 列名)。
#
# 【自动派生，不用改】—— 改错了反而会掩盖问题
#   · CHECK / 索引 / 主键 / 外键 / 列属性的「总数」断言
#     → 都从 Base.metadata 现算，与迁移侧指纹对比（见 test_same_check_constraints）
#   · test_target_metadata_is_shared_base 的表数
#     → 用 len(EXPECTED_TABLES)，不写死数字
#   · test_registered_job_count_matches_reality 的任务数
#     → 用 scheduler 模块的 JOB_* 常量集合现算，不写死数字
#
# 【历史教训（真实发生过）】
#   · 加 AI 策略功能时新增了 3 张表 + 2 个枚举 CHECK + 3 个 JSONB 列，
#     但上面的清单没同步 → 5 个迁移用例当场变红。
#   · 更隐蔽的是：test_same_check_constraints 原本**只遍历 EXPECTED_TABLES**，
#     所以「新表漏写进清单」时它不是变红，而是**静默跳过新表**——
#     测试全绿，但新表的 CHECK 从未被检查过。现已改为遍历 Base.metadata 全库。
#
# 【为什么不用「写死一个总数」】
#   写死 17 → 改成 19，下次加枚举列还是会红，维护者就会习惯性地「跟着改数字」，
#   而这个动作**不需要想**，于是它退化成一个无意义的仪式。
#   动态派生之后，红只可能意味着「模型与迁移真的不一致」——那才值得看。
# ==================================================================

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import pytest
from sqlalchemy import create_engine, inspect, text

from app.core.alembic_support import masked_url, resolve_database_url

BACKEND_ROOT = Path(__file__).resolve().parents[1]
VERSIONS_DIR = BACKEND_ROOT / "alembic" / "versions"
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"

# 期望的表清单（21 张，与 app/models 一致；不含 alembic 自己的版本表）
# 注：前 16 张在首个迁移（initial_schema）里创建；
#     director_applications 是后续的增量迁移（P24 导演申请审批）；
#     channel_accounts 是第二批增量迁移（频道资金独立改造：频道内独立钱包，
#                       与 users.balance 并行）；
#     strategies / strategy_unlocks / strategy_logs 是第三批增量迁移
#                       （AI 量化策略，20261018_0608）。
# ⚠️ 新增表时必须同步本集合 —— 否则 test_same_table_set / test_same_columns
#    等用例会当场变红（这是**刻意**的：它就是“模型改了但忘了写迁移”的永久防线）。
# ★ 本集合必须**人工维护**，不能改成 set(Base.metadata.tables)：
#   那样 test_same_table_set 就退化成 A == A 的恒等式，永远绿、等于没测。
EXPECTED_TABLES: Set[str] = {
    "users",
    "channels",
    "channel_members",
    "channel_accounts",
    "orders",
    "trades",
    "positions",
    "settlements",
    "loans",
    "ticks",
    "news",
    "channel_events",
    "achievements",
    "user_achievements",
    "audit_logs",
    "rooftop_records",
    "director_logs",
    # P24：导演申请与审批历史（含 status 一个枚举列 → 全库 CHECK 数 16 → 17）
    "director_applications",
    # AI 量化策略：策略实例 / 解锁记录 / 运行日志
    #   strategies.status        → 枚举 CHECK
    #   strategy_logs.kind       → 枚举 CHECK
    #   ⇒ 全库 CHECK 数 17 → 19
    "strategies",
    "strategy_unlocks",
    "strategy_logs",
}

# 首个迁移（initial_schema）负责建的表。
# 后续**增量迁移**加的表都不属于它，两个「只看首个迁移源码」的用例
# （建表 / 删表）必须与 EXPECTED_TABLES 区分开 ——
# 否则每次新增一个增量迁移，这两个用例都会假失败。
#   · director_applications —— P24 导演申请审批
#   · channel_accounts —— 频道资金独立改造（第二批增量迁移）
#   · strategies / strategy_unlocks / strategy_logs —— AI 量化策略（第三批）
INITIAL_INCREMENTAL_TABLES: Set[str] = {
    "director_applications",
    "channel_accounts",
    "strategies",
    "strategy_unlocks",
    "strategy_logs",
}
INITIAL_MIGRATION_TABLES: Set[str] = EXPECTED_TABLES - INITIAL_INCREMENTAL_TABLES

# 期望使用 JSONB 的列（表名, 列名）
#
# ⚠️ 这是**全量**清单（跨所有迁移），不只看首个迁移：
#    2026-10-18 之前这里只列了首个迁移的 5 列，于是后来增量迁移加进来的
#    channels.scripts 以及策略三列从未被检查过 —— 写错类型也不会红。
EXPECTED_JSONB_COLUMNS: Set[Tuple[str, str]] = {
    # 首个迁移
    ("achievements", "trigger"),
    ("audit_logs", "detail"),
    ("channel_events", "symbols"),
    ("channels", "script"),
    ("director_logs", "detail"),
    # 增量迁移：channel_scripts（20261015_1052）
    ("channels", "scripts"),
    # 增量迁移：AI 量化策略（20261018_0608）
    ("strategies", "params"),
    ("strategies", "position_snapshot"),
    ("strategy_logs", "detail"),
}

# 期望的复合主键
EXPECTED_COMPOSITE_PKS: Dict[str, Set[str]] = {
    "channel_members": {"channel_id", "user_id"},
    "user_achievements": {"user_id", "achievement_id"},
}


# ===========================================================================
# 工具
# ===========================================================================
def migration_files() -> List[Path]:
    """所有迁移脚本（排除 __pycache__ 与 .gitkeep）。"""
    return sorted(p for p in VERSIONS_DIR.glob("*.py") if p.name != "__init__.py")


def all_migration_code() -> str:
    """所有迁移文件的**可执行代码**拼接（逐文件剥离注释/docstring）。

    ★ 为什么要“全量”而不是只看首个迁移：
      增量迁移里的结构（后来的 JSONB 列、新增表的 CHECK）如果只看首个迁移，
      就会**静默漏检** —— 测试全绿，但那些列从未被看过。

    ★ 为什么是「逐文件 code_only 再拼」而不是「拼了再 code_only」：
      `code_only()` 只剥**最前面**那个模块 docstring（count=1）。
      拼接后再剥，第 2 个及以后文件的 docstring 会原样留着，
      而它们里有 `ALEMBIC_DATABASE_URL=...` 这类说明文字，
      容易让“不得包含某字符串”的断言误伤（这正是 code_only 存在的第一个理由）。
    """
    return "\n".join(code_only(p.read_text(encoding="utf-8")) for p in migration_files())


def metadata_check_count() -> int:
    """从 `Base.metadata`（模型定义）数出**数据库实际会生成**的 CHECK 约束条数。

    ★★ 为什么不用“写死一个数”（比如 19）
      写死的话，下次加一个枚举列 → 红 → 维护者“跟着改数字”。
      而这个动作**不需要想**，于是退化成无意义的仪式；
      更糟的是，它会让人形成“红了就改数字”的习惯，
      真正的不一致（模型与迁移真的不同）反而被这种习惯掩盖。
      动态派生之后，红只可能意味着「模型与迁移真的不一致」—— 那才值得看。

    ★ 为什么不能只数 `table.constraints` 里的 CheckConstraint
      `string_enum()` 用的是 `Enum(..., create_constraint=True)`。
      这类约束在不同 SQLAlchemy 版本里**是否作为 CheckConstraint 对象
      挂在 `table.constraints` 上**并不稳定（有的版本只到 DDL 编译期才产出）。
      只数一种会得到 0（假红）或 38（重复计数）。

    ★ 本实现的稳定性来自「**按名字去重**」：
      · 表级 CheckConstraint 的名字已由命名规范生成为 `ck_<表>_<约束名>`；
      · Enum 列将来生成的约束名同样由命名规范拼成 `ck_<表>_<enum.name>`
        （NAMING_CONVENTION 的 ck 模板：`ck_%(table_name)s_%(constraint_name)s`）。
      两者拼出来是**同一个名字**，所以不管 SQLAlchemy 用哪种表示，
      集合大小都不变。
    """
    from sqlalchemy import CheckConstraint, Enum

    from app.core.database import Base

    names: Set[str] = set()
    for table in Base.metadata.tables.values():
        # ① 显式声明的表级 CHECK（本项目目前没有，但保留以免将来漏掉）
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint):
                names.add(constraint.name or f"ck_{table.name}_<unnamed>")
        # ② 枚举列自带的那一条（native_enum=False + create_constraint=True）
        for column in table.columns:
            column_type = column.type
            if isinstance(column_type, Enum) and getattr(
                column_type, "create_constraint", False
            ):
                names.add(f"ck_{table.name}_{column_type.name}")
    return len(names)


def metadata_jsonb_count() -> int:
    """从 `Base.metadata` 数出 JSONB 列的数量（用于与迁移侧交叉核对）。

    ⚠️ 这里必须判 `isinstance(col.type, JSONB)` 而不是“名字里有 JSON”：
       `sa.JSON` 在 SQLite 上降级为 TEXT、在 PG 上是 JSON（不是 JSONB），
       **JSONB 索引与查询性能全丢**，而一切照常能跑。
       （需求侧明确要求：这是隐患，不是“反正能跑”。）
    """
    from sqlalchemy.dialects.postgresql import JSONB

    from app.core.database import Base

    return sum(
        1
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, JSONB)
    )


@pytest.fixture(scope="module")
def initial_migration_source() -> str:
    """首个迁移的源码。"""
    files = migration_files()
    assert files, "alembic/versions/ 下没有迁移文件"
    return files[0].read_text(encoding="utf-8")


def _split_create_table_blocks(source: str) -> Dict[str, List[str]]:
    """把源码按 `op.create_table('x', ...)` 切块，返回 {表名: 该块的行列表}。"""
    blocks: Dict[str, List[str]] = {}
    current: str | None = None
    buffer: List[str] = []

    for line in source.split("\n"):
        match = re.match(r"^    op\.create_table\('(\w+)'", line)
        if match:
            current = match.group(1)
            buffer = [line]
            continue
        if current is not None:
            if line == "    )":
                buffer.append(line)
                blocks[current] = buffer
                current = None
                buffer = []
            else:
                buffer.append(line)

    return blocks


def _extract_checks(sql: str) -> List[Tuple[str, str]]:
    """从建表 SQL 里提取 (约束名, 归一化表达式) 列表。

    手写括号配平而不是用非贪婪正则：
    CHECK 表达式内部可能嵌套括号（如 `col IN ('a','b')` 里的括号、函数调用等），
    非贪婪正则会提前截断。
    """
    results: List[Tuple[str, str]] = []
    pattern = re.compile(r"CONSTRAINT\s+(\w+)\s+CHECK\s*\(", re.IGNORECASE)

    for match in pattern.finditer(sql):
        name = match.group(1)
        start = match.end() - 1  # 指向 '('
        depth = 0
        for index in range(start, len(sql)):
            char = sql[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    expression = sql[start + 1 : index]
                    results.append((name, _normalize_sql(expression)))
                    break

    return results


def _normalize_sql(fragment: str) -> str:
    """归一化 SQL 片段，消除排版差异（空白、引号风格）。"""
    return re.sub(r"\s+", " ", fragment.replace('"', "'")).strip().lower()


def code_only(source: str) -> str:
    """只保留可执行代码：去掉**模块 docstring** 与所有整行注释。

    ★ 为什么需要：
      1) scripts/gen_migration.py 会把「做了哪些规范化」写进迁移文件头部注释，
         而那些注释里恰好包含 `astext_type=Text()`、`(CURRENT_TIMESTAMP)` 等字样；
      2) script.py.mako 生成的 docstring 里写有
         `ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db` 这类使用说明。
      若直接对全文做「不得包含」断言，会被自己的说明文字误伤（实测踩到）。
    """
    # 1) 去掉模块开头的三引号 docstring
    without_docstring = re.sub(r'^\s*""".*?"""', "", source, count=1, flags=re.DOTALL)
    # 2) 去掉整行注释
    return "\n".join(
        line for line in without_docstring.split("\n") if not line.strip().startswith("#")
    )


def _extract_foreign_keys(source: str) -> List[str]:
    """提取完整的 `sa.ForeignKeyConstraint(...)` 文本（含 ondelete 等参数）。

    ★ 必须做括号配平：约束里含 `op.f('fk_...')` 这类嵌套括号，
      用非贪婪正则会提前截断，从而误判「所有外键都缺少 ondelete」（实测踩到）。
    """
    results: List[str] = []
    for match in re.finditer(r"sa\.ForeignKeyConstraint\(", source):
        depth = 0
        for index in range(match.end() - 1, len(source)):
            char = source[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    results.append(source[match.start() : index + 1])
                    break
    return results


def _normalize_default(value: Any) -> Any:
    """归一化列默认值。

    SQLite 会把 DDL 里的 DEFAULT 原样存下来，于是：
      · `DEFAULT (100000)` 与 `DEFAULT 100000` 只差一层括号
      · `DEFAULT 'player'` 与 `DEFAULT ('player')` 同理
      · `DEFAULT CURRENT_TIMESTAMP` 大小写可能不同
    这些都不是真实差异，因此统一去掉外层括号并小写。
    """
    if value is None:
        return None
    text_value = str(value).strip()
    # 反复剥掉最外层成对括号
    while len(text_value) > 1 and text_value[0] == "(" and text_value[-1] == ")":
        inner = text_value[1:-1].strip()
        if not inner:
            break
        text_value = inner
    return text_value.lower()


def schema_fingerprint(db_path: Path) -> Dict[str, Any]:
    """把一个 SQLite 库的全部结构抽成可比较的「指纹」。

    :return: {表名: {columns, pk, fks, indexes, checks}}
    """
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    inspector = inspect(engine)
    fingerprint: Dict[str, Any] = {}

    with engine.connect() as conn:
        for table in inspector.get_table_names():
            if table == "alembic_version":
                continue  # Alembic 自己的版本表不属于业务 schema

            raw_sql = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:n"),
                {"n": table},
            ).scalar() or ""

            columns = {
                col["name"]: (
                    str(col["type"]).upper().replace(" ", ""),
                    bool(col["nullable"]),
                    _normalize_default(col["default"]),
                )
                for col in inspector.get_columns(table)
            }

            pk = inspector.get_pk_constraint(table)
            pk_columns = sorted(pk.get("constrained_columns") or [])

            fks = sorted(
                (
                    fk["constrained_columns"][0],
                    fk["referred_table"],
                    fk["referred_columns"][0],
                    (fk.get("options") or {}).get("ondelete"),
                )
                for fk in inspector.get_foreign_keys(table)
            )

            indexes = sorted(
                (
                    index["name"],
                    tuple(index["column_names"]),
                    bool(index["unique"]),
                )
                for index in inspector.get_indexes(table)
                # SQLite 为 UNIQUE 约束自动建的索引不带我们的命名规范，忽略
                if not index["name"].startswith("sqlite_autoindex")
            )

            fingerprint[table] = {
                "columns": columns,
                "pk": pk_columns,
                "fks": fks,
                "indexes": indexes,
                "checks": sorted(_extract_checks(raw_sql)),
            }

    engine.dispose()
    return fingerprint


def run_alembic(args: List[str], db_path: Path) -> subprocess.CompletedProcess:
    """在子进程里跑 alembic（见文件头说明：避开 asyncio.run 冲突）。"""
    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    env["PYTHONIOENCODING"] = "utf-8"

    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# ===========================================================================
# 模块级夹具：两条建表路径的 schema 指纹（只算一次，整组共享）
# ===========================================================================
@pytest.fixture(scope="module")
def create_all_fingerprint(tmp_path_factory) -> Dict[str, Any]:
    """路径 A：模型元数据直接 create_all（对应测试里的内存 SQLite、以及本地开发）。"""
    from app.core.database import Base
    from app.core.sqlite_compat import register_sqlite_type_hooks

    # 与 env.py 用**同一套**类型降级钩子，否则两边 DDL 必然不同
    register_sqlite_type_hooks()

    db_path = tmp_path_factory.mktemp("create_all") / "a.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    engine.dispose()

    return schema_fingerprint(db_path)


@pytest.fixture(scope="module")
def migration_fingerprint(tmp_path_factory) -> Dict[str, Any]:
    """路径 B：跑 alembic upgrade head（子进程，即 Railway 上的真实方式）。"""
    db_path = tmp_path_factory.mktemp("alembic") / "b.db"
    result = run_alembic(["upgrade", "head"], db_path)

    assert result.returncode == 0, (
        f"alembic upgrade head 失败：\n--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}"
    )
    return schema_fingerprint(db_path)


# ===========================================================================
# 组 1：迁移源码的静态校验
# ===========================================================================
class TestMigrationSource:
    """验证目标：迁移文件本身包含了模型要求的全部结构与类型。"""

    def test_creates_all_sixteen_tables(self, initial_migration_source):
        """首个迁移必须建 16 张表（后加的增量表不属于它）。

        ⚠️ 表数不再写死 16 而由集合推导：新增增量迁移时只需改上面的集合，
           不会出现「集合对了但数字忘了改」这种一半对一半错的状态。
        """
        blocks = _split_create_table_blocks(initial_migration_source)
        assert set(blocks) == INITIAL_MIGRATION_TABLES, (
            f"缺失: {INITIAL_MIGRATION_TABLES - set(blocks)}；"
            f"多出: {set(blocks) - INITIAL_MIGRATION_TABLES}"
        )
        assert len(blocks) == len(INITIAL_MIGRATION_TABLES)

    def test_downgrade_drops_all_tables(self, initial_migration_source):
        """首个迁移的 downgrade 必须把它建的 16 张表全部删掉（顺序为 upgrade 的逆序）。"""
        drops = re.findall(r"op\.drop_table\('(\w+)'", initial_migration_source)
        assert set(drops) == INITIAL_MIGRATION_TABLES
        assert len(drops) == len(INITIAL_MIGRATION_TABLES)

    def test_jsonb_columns_use_postgresql_jsonb(self, initial_migration_source):
        """全部 JSONB 列必须用 postgresql.JSONB，且嵌套类型带 sa. 前缀。

        带 sa. 前缀是必须的：Alembic 渲染 dialects 下的类型时用 repr()，
        嵌套类型拿不到模块前缀，会生成 `Text()` 而 Text 并未导入 →
        迁移一执行就 NameError（这是实测踩到的真 bug）。

        ★ 2026-10-18 从「只看首个迁移的 5 列」改为「跨全部迁移的 9 列」：
          旧写法下，增量迁移加进来的 channels.scripts 与策略三列**从未被检查过**。
          如果当初写成了 `sa.JSON`，测试依然全绿，而 JSONB 索引/查询性能已经没了。
        """
        # ① 首个迁移自己的性质（保持不变）
        initial_code = code_only(initial_migration_source)
        assert "astext_type=Text()" not in initial_code
        assert initial_code.count("astext_type=sa.Text()") == 5

        # ② 全量：每个期望的列都必须是 postgresql.JSONB
        all_code = all_migration_code()
        for table, column in EXPECTED_JSONB_COLUMNS:
            pattern = rf"sa\.Column\('{column}',\s*postgresql\.JSONB\("
            assert re.search(pattern, all_code), (
                f"{table}.{column} 未使用 postgresql.JSONB（疑似写成了 sa.JSON）"
            )

        # ③ ★ 不得出现“裸 JSON”（后者在 PG 上是 JSON 而非 JSONB → 降级隐患）
        for bad in ("sa.JSON(", "sqlalchemy.JSON(", "sa.types.JSON("):
            assert bad not in all_code, (
                f"迁移里出现了 {bad} —— 应该用 postgresql.JSONB。"
                "sa.JSON 在 PG 上是 JSON（不是 JSONB），索引与查询性能会丢掉；"
                "在 SQLite 上还会降级成 TEXT。这是隐患，不是“反正能跑”。"
            )

        # ④ ★ 动态交叉核对：模型侧 JSONB 列数 == 迁移侧 postgresql.JSONB 出现次数
        #    这一条能同时抓两种漂移：
        #    · 模型加了 JSONB 列但迁移没加（或写成了别的类型）
        #    · 迁移有 JSONB 但模型删了
        #    ★ 不写死 9：下次加列时它自己会变，不会变成“红了就改数字”的仪式
        model_count = metadata_jsonb_count()
        migration_count = all_code.count("postgresql.JSONB(")
        assert migration_count == model_count, (
            f"JSONB 列数不一致：模型 {model_count} 个，迁移 {migration_count} 个。"
            "模型多了 → 迁移漏写；迁移多了 → 模型删了但迁移没跟。"
        )
        assert model_count == len(EXPECTED_JSONB_COLUMNS), (
            f"EXPECTED_JSONB_COLUMNS 漏了：模型有 {model_count} 个 JSONB 列，"
            f"清单只列了 {len(EXPECTED_JSONB_COLUMNS)} 个"
        )

        # ⑤ 每个 JSONB 都要带 astext_type=sa.Text()（与 JSONB 出现次数一致）
        assert all_code.count("astext_type=sa.Text()") == model_count

    def test_money_columns_use_numeric_18_4(self, initial_migration_source):
        """金额/价格/数量列必须是 Numeric(18, 4)。

        唯一的例外是 channel_events.magnitude（百分比幅度），
        设计文档 DDL 明确写的是 NUMERIC(8,4)。
        """
        code = code_only(initial_migration_source)
        numeric = re.findall(r"sa\.Numeric\(precision=(\d+),\s*scale=(\d+)\)", code)
        assert numeric, "迁移里没有任何 Numeric 列"

        distribution: Dict[Tuple[str, str], int] = {}
        for precision, scale in numeric:
            distribution[(precision, scale)] = distribution.get((precision, scale), 0) + 1

        # 只允许这两种精度，且 18,4 占绝大多数
        assert set(distribution) == {("18", "4"), ("8", "4")}, f"出现未预期精度: {set(distribution)}"
        assert distribution[("8", "4")] == 1, "(8,4) 只应用于 channel_events.magnitude"
        assert distribution[("18", "4")] >= 21, f"(18,4) 列偏少: {distribution[('18', '4')]}"

        # magnitude 那一列确实用的是 8,4
        magnitude_line = next(
            line for line in code.split("\n") if "sa.Column('magnitude'" in line
        )
        assert "sa.Numeric(precision=8, scale=4)" in magnitude_line

    def test_every_foreign_key_has_ondelete(self, initial_migration_source):
        """22 条外键必须全部显式声明 ondelete（否则删除父行会报错或误级联）。"""
        fks = _extract_foreign_keys(code_only(initial_migration_source))
        assert len(fks) == 22, f"外键数量应为 22，实际 {len(fks)}"

        missing = [fk for fk in fks if "ondelete=" not in fk]
        assert not missing, "以下外键缺少 ondelete:\n" + "\n".join(missing)

        # ondelete 取值只允许这两种（与模型定义一致）
        values = set(re.findall(r"ondelete='([^']+)'", initial_migration_source))
        assert values <= {"CASCADE", "SET NULL"}, f"出现了未预期的 ondelete: {values}"
        assert values == {"CASCADE", "SET NULL"}, (
            f"两种规则都应出现（CASCADE 用于用户相关的强从属关系，SET NULL 用于可选的频道关联），"
            f"实际: {values}"
        )

        # 抽查几条：关键外键的 ondelete 必须正确
        by_target = {
            (fk.split("'")[1], fk.split("'")[3]): fk
            for fk in fks
        }
        assert "ondelete='CASCADE'" in by_target[("user_id", "users.id")], "订单/持仓等删除用户时应级联"
        assert "ondelete='SET NULL'" in by_target[("channel_id", "channels.id")], "频道删除后应置空"

    def test_composite_primary_keys(self, initial_migration_source):
        """两张多对多表必须是复合主键，其余 14 张是单列自增主键。"""
        blocks = _split_create_table_blocks(initial_migration_source)

        for table, expected_columns in EXPECTED_COMPOSITE_PKS.items():
            block_text = "\n".join(blocks[table])
            pk_match = re.search(
                r"sa\.PrimaryKeyConstraint\(([^)]*?),\s*name=", block_text, re.DOTALL
            )
            assert pk_match, f"{table} 没有 PrimaryKeyConstraint"
            columns = {
                col.strip().strip("'\"") for col in pk_match.group(1).split(",") if col.strip()
            }
            assert columns == expected_columns, f"{table} 主键列不对: {columns}"
            # 复合主键表不应有单独的 id 自增主键
            assert "autoincrement=True" not in block_text, f"{table} 不应有自增主键"

        # 其余 14 张表各有且仅有一个自增 id
        for table, block in blocks.items():
            if table in EXPECTED_COMPOSITE_PKS:
                continue
            assert "sa.Column('id', sa.BigInteger(), autoincrement=True" in "\n".join(block), (
                f"{table} 缺少自增 id 主键"
            )

    def test_enum_check_constraints_are_not_duplicated(self, initial_migration_source):
        """每个枚举列只应有一条 CHECK 约束（共 16 条）。

        背景：Alembic 对 `Enum(create_constraint=True)` 会同时渲染
        「列类型自带的约束」与「表级约束」，两条 SQL 完全相同。
        若不去重，建表后同一个 CHECK 会出现两次（名字还不同），
        与模型元数据不一致 —— 属于真实的 schema 漂移。
        """
        code = code_only(initial_migration_source)

        assert code.count("sa.CheckConstraint(") == 16, (
            f"CHECK 约束应为 16 条，实际 {code.count('sa.CheckConstraint(')}"
        )

        # 每条都必须带 op.f()（说明名字来自命名规范、与模型一致）
        without_op_f = [
            line for line in code.split("\n") if "sa.CheckConstraint(" in line and "op.f(" not in line
        ]
        assert not without_op_f, "存在未使用命名规范的 CHECK 约束：\n" + "\n".join(without_op_f)

        # 枚举列不应再自行生成约束
        assert "create_constraint=True" not in code
        assert code.count("create_constraint=False") == 16

    def test_server_defaults_are_dialect_portable(self, initial_migration_source):
        """server_default 必须是按方言编译的 sa.func.now()，而不是硬编码字面量。

        SQLite **不支持** `DEFAULT now()`（实测 syntax error），
        而 PostgreSQL 支持 `DEFAULT CURRENT_TIMESTAMP`。
        因此 `sa.func.now()` 是唯一两边都正确的写法：
          PG → now()（与设计文档 DDL 一致）／SQLite → CURRENT_TIMESTAMP。
        """
        code = code_only(initial_migration_source)

        assert code.count("sa.func.now()") == 13, (
            f"应有 13 处 sa.func.now()（每个带 created_at 类默认值的列），实际 {code.count('sa.func.now()')}"
        )
        assert "(CURRENT_TIMESTAMP)" not in code, (
            "出现了 SQLite 方言渲染出的 (CURRENT_TIMESTAMP)，说明生成时未走 sa.func.now()"
        )
        assert "sa.text('now()')" not in code, (
            "出现了 sa.text('now()')：它在 SQLite 上是非法 DDL，本地跑不了迁移"
        )

    def test_no_sqlite_specific_dialect_leaked(self, initial_migration_source):
        """迁移文件里不得残留 SQLite 专属类型（说明生成基准污染了产物）。"""
        code = code_only(initial_migration_source)

        assert "from sqlalchemy.dialects import sqlite" not in code
        assert "sqlite.INTEGER" not in code
        assert "sqlite.JSON" not in code
        # 生成好的迁移必须使用 PG 方言类型
        assert "postgresql.JSONB" in code
        assert "sa.BigInteger()" in code, "主键必须是 BigInteger（PG 的 BIGSERIAL）"
        # 也不应把 SQLite 的类型降级（INTEGER/JSON）写进迁移
        assert "sa.Integer(), autoincrement" not in code

    def test_mako_template_comments_do_not_leak(self, initial_migration_source):
        """迁移文件里不得出现模板自身的注释。

        ★ Mako 会把 docstring 之前的内容**原样输出**到生成文件里，
          所以脚本模板（script.py.mako）的注释必须用 Mako 语法 `##`。
          用 Python 的 `#` 写会导致每个生成的迁移第 1 行写着
          “文件路径: backend/alembic/script.py.mako”（实测踩到）。
        """
        assert "script.py.mako" not in initial_migration_source
        assert "Mako" not in initial_migration_source
        # 文件必须以 docstring 开头（前面不能有杂物）
        assert initial_migration_source.lstrip().startswith('"""')

    def test_file_naming_convention(self):
        """文件名应包含日期、版本号与 slug（便于人工按时间排序排查）。"""
        for path in migration_files():
            assert re.match(r"^\d{8}_\d{4}_[0-9a-f]{12}_[a-z0-9_]+\.py$", path.name), (
                f"迁移文件名不符合模板：{path.name}"
            )


class TestGenMigrationNormalizer:
    """验证目标：生成器的三类规范化逻辑本身正确（不跑 alembic，纯函数级）。

    为什么单独测这个：scripts/gen_migration.py 的规范化是「修正 Alembic 缺陷」的
    关键环节；若它自己写错了，会静默地生成错误的迁移（比直接报错更难查）。
    """

    @staticmethod
    def _sample() -> str:
        """一段包含了三类缺陷的迷你迁移代码。"""
        return "\n".join(
            [
                '    op.create_table(\'demo\',',
                "    sa.Column('payload', postgresql.JSONB(astext_type=Text()), nullable=True),",
                "    sa.Column('mode', sa.Enum('A', 'B', name='demo_mode', native_enum=False, create_constraint=True), nullable=True),",
                "    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),",
                '    sa.CheckConstraint("mode IN (\'A\', \'B\')", name=\'demo_mode\'),',
                '    sa.CheckConstraint("mode IN (\'A\', \'B\')", name=op.f(\'ck_demo_demo_mode\')),',
                "    sa.PrimaryKeyConstraint('id', name=op.f('pk_demo')),",
                "    )",
            ]
        )

    def test_fixes_all_three_defects(self):
        """N1/N3/N2 三类缺陷应全部被修正。"""
        from scripts.gen_migration import normalize_migration

        normalized, notes = normalize_migration(self._sample())

        # N1：JSONB 的嵌套类型补 sa. 前缀
        assert "astext_type=sa.Text()" in normalized
        assert "astext_type=Text()" not in normalized

        # N3：server_default 改为按方言编译的 sa.func.now()
        assert "sa.func.now()" in normalized
        assert "(CURRENT_TIMESTAMP)" not in normalized

        # N2：只留一条 CHECK（带 op.f() 的那条），枚举列不再自建约束
        assert normalized.count("sa.CheckConstraint(") == 1
        assert "name=op.f('ck_demo_demo_mode')" in normalized
        # 被删掉的是「无 op.f() 的那条约束行」。
        # 注意：不能笼统断言 "name='demo_mode'" 不存在 ——
        #       列类型里的 sa.Enum(..., name='demo_mode') 是**合法必需**的。
        assert "name='demo_mode'))," not in normalized
        assert "create_constraint=False" in normalized
        assert "create_constraint=True" not in normalized

        # 三条规范化说明。样本自洽（1 个枚举列 ↔ 1 条 CHECK），因此**不应**有自检告警。
        assert len(notes) == 3, f"应为 3 条规范化说明，实际 {len(notes)}: {notes}"
        assert sum(1 for note in notes if note.startswith("N")) == 3, notes
        assert not any("自检异常" in note for note in notes), (
            f"1 列 ↔ 1 条 CHECK 应当自洽，不应告警：{notes}"
        )

    def test_reports_expectation_mismatch(self):
        """若枚举列数与 CHECK 数对不上，应给出告警提示（而非静默放过）。

        构造方式：一个枚举列（create_constraint=False）但**没有任何**表级 CHECK ——
        说明生成/规范化过程丢了约束，必须报警。
        """
        from scripts.gen_migration import normalize_migration

        snippet = "\n".join(
            [
                "    op.create_table('broken',",
                "    sa.Column('mode', sa.Enum('A', 'B', name='broken_mode', native_enum=False, create_constraint=False), nullable=True),",
                "    )",
            ]
        )
        _, notes = normalize_migration(snippet)
        assert any("自检异常" in note for note in notes), (
            f"1 个枚举列却没有 CHECK 约束，应当告警：{notes}"
        )

    def test_clean_input_needs_no_change(self):
        """已经正确的代码不应被改动，也不应产生说明。

        注意自检门控：不含 op.create_table( 的片段视为「小改动迁移」，
        不会因为 CHECK 数不等于 16 而告警（否则告警满天飞就没人看了）。
        """
        from scripts.gen_migration import normalize_migration

        clean = "sa.Column('ok', sa.String(length=8), nullable=False)"
        normalized, notes = normalize_migration(clean)
        assert normalized == clean
        assert notes == [], f"无缺陷时不应有说明，实际: {notes}"

    def test_small_migration_does_not_trigger_selfcheck_warning(self):
        """只加一列的小迁移不应触发「CHECK 数不等于 16」的告警。"""
        from scripts.gen_migration import normalize_migration

        small = "\n".join(
            [
                "def upgrade() -> None:",
                "    op.add_column('users', sa.Column('nickname', sa.String(length=32), nullable=True))",
            ]
        )
        _, notes = normalize_migration(small)
        assert notes == [], f"小迁移不应产生告警：{notes}"

    def test_selfcheck_uses_enum_count_not_hardcoded_16(self):
        """自检应以「枚举列数」为准，而不是写死 16 —— 否则增量迁移会一直误报。"""
        from scripts.gen_migration import normalize_migration

        # 新增一张含 2 个枚举列的表：2 列 ↔ 2 条 CHECK → 不应告警
        snippet = "\n".join(
            [
                "    op.create_table('mini',",
                "    sa.Column('a', sa.Enum('X', 'Y', name='mini_a', native_enum=False, create_constraint=False), nullable=True),",
                "    sa.Column('b', sa.Enum('P', 'Q', name='mini_b', native_enum=False, create_constraint=False), nullable=True),",
                '    sa.CheckConstraint("a IN (\'X\', \'Y\')", name=op.f(\'ck_mini_mini_a\')),',
                '    sa.CheckConstraint("b IN (\'P\', \'Q\')", name=op.f(\'ck_mini_mini_b\')),',
                "    )",
            ]
        )
        _, notes = normalize_migration(snippet)
        assert notes == [], f"2 列 ↔ 2 条 CHECK 应当自洽，不应告警：{notes}"


class TestGenMigrationBaseline:
    """验证目标：生成迁移前必须**先把基准库升到 head**（否则会生成全量建表）。

    ★ 这是验收阶段抓到的真实缺陷：
      最初 gen_migration 拿一个**空** SQLite 库作 autogenerate 基准。
      而 autogenerate 算的是「模型 ↔ 数据库现状」的差异 ——
      空库意味着每次都认为「16 张表全是新的」 →
      第 2 个及以后的迁移会重新生成 create_table 全部 16 张表，
      一旦执行就会撞上「表已存在」错误，或（更坏）把 schema 搞乱。

    本用例用 monkeypatch 拦住真实 alembic 调用，只校验**调用顺序**与**基准库已升级**，
    因此很快且不依赖 alembic 本体。
    """

    def test_upgrade_head_runs_before_autogenerate(self, tmp_path, monkeypatch):
        """必须先 upgrade head，再 revision --autogenerate。"""
        import scripts.gen_migration as gen

        calls: list[tuple[str, ...]] = []

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def _fake_run(args, env):  # noqa: ANN001
            calls.append(tuple(args))
            return _Result()

        monkeypatch.setattr(gen, "_run_alembic", _fake_run)

        # 让「找新文件」这一步返回一个临时文件，避免真的写入 versions/
        fake_path = tmp_path / "fake_migration.py"
        fake_path.write_text(
            "def upgrade() -> None:\n    pass\n\ndef downgrade() -> None:\n    pass\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(gen, "find_new_version_file", lambda before: fake_path)

        gen.generate("unit test", str(tmp_path / "scratch.db"))

        assert len(calls) == 2, f"应当恰好调两次 alembic，实际 {len(calls)}: {calls}"
        assert calls[0][0] == "upgrade" and calls[0][1] == "head", (
            f"第一步必须是 upgrade head（把基准库升到当前 schema），实际: {calls[0]}"
        )
        assert calls[1][0] == "revision" and "--autogenerate" in calls[1], (
            f"第二步才是 autogenerate，实际: {calls[1]}"
        )

    def test_baseline_failure_aborts(self, tmp_path, monkeypatch):
        """基准库 upgrade 失败时必须中止（不能带着不确定的基准生成迁移）。"""
        import scripts.gen_migration as gen

        class _Fail:
            returncode = 1
            stdout = ""
            stderr = "boom"

        monkeypatch.setattr(gen, "_run_alembic", lambda args, env: _Fail())

        with pytest.raises(SystemExit):
            gen.generate("should fail", str(tmp_path / "scratch.db"))

    def test_no_false_positive_on_similar_lines(self):
        """形近但语义不同的 CHECK 不应被误删（避免过度规范化）。"""
        from scripts.gen_migration import normalize_migration

        snippet = "\n".join(
            [
                "    op.create_table('x',",
                '    sa.CheckConstraint("a > 0", name=op.f(\'ck_x_a\')),',
                '    sa.CheckConstraint("b > 0", name=op.f(\'ck_x_b\')),',
                "    )",
            ]
        )
        normalized, _ = normalize_migration(snippet)
        # 两条 SQL 不同 → 都不该被删
        assert normalized.count("sa.CheckConstraint(") == 2


# ===========================================================================
# 组 2：两条建表路径的 schema 一致性
# ===========================================================================
class TestSchemaParity:
    """验证目标：`create_all` 与 `alembic upgrade head` 产出完全一致的 schema。

    这是本项目在没有 PostgreSQL 的情况下，能对迁移做的最强验证。

    ★ 两个 schema 指纹用模块级夹具（而不是 class 作用域方法）：
      pytest 会警告「class 作用域夹具定义为实例方法」，而且实例属性
      对每个测试方法不可见（每个方法拿到新实例）。改成模块级最干净：
      指纹只算一次，整组测试共享。
    """

    def test_same_table_set(self, create_all_fingerprint, migration_fingerprint):
        """两条路径建出的表集合完全相同。"""
        assert set(create_all_fingerprint) == set(migration_fingerprint)
        assert set(create_all_fingerprint) == EXPECTED_TABLES

    def test_same_columns(self, create_all_fingerprint, migration_fingerprint):
        """每张表的列（名字 / 类型 / 可空 / 默认值）完全一致。"""
        for table in sorted(EXPECTED_TABLES):
            expected = create_all_fingerprint[table]["columns"]
            actual = migration_fingerprint[table]["columns"]

            assert set(expected) == set(actual), (
                f"{table} 列名不一致：模型多 {set(expected) - set(actual)}，"
                f"迁移多 {set(actual) - set(expected)}"
            )
            for column in sorted(expected):
                if expected[column] != actual[column]:
                    pytest.fail(
                        f"{table}.{column} 定义不一致：\n"
                        f"  模型(create_all) = {expected[column]}\n"
                        f"  迁移(upgrade)    = {actual[column]}"
                    )

    def test_same_primary_keys(self, create_all_fingerprint, migration_fingerprint):
        """主键列完全一致（含两张复合主键表）。"""
        for table in sorted(EXPECTED_TABLES):
            assert create_all_fingerprint[table]["pk"] == migration_fingerprint[table]["pk"], (
                f"{table} 主键不一致"
            )

    def test_same_foreign_keys(self, create_all_fingerprint, migration_fingerprint):
        """外键（含 ondelete 动作）完全一致。"""
        for table in sorted(EXPECTED_TABLES):
            expected = create_all_fingerprint[table]["fks"]
            actual = migration_fingerprint[table]["fks"]
            assert expected == actual, f"{table} 外键不一致：\n模型={expected}\n迁移={actual}"

    def test_same_check_constraints(self, create_all_fingerprint, migration_fingerprint):
        """CHECK 约束（名字 + 表达式）完全一致 —— 这条能抓出重复约束问题。

        ★★ 2026-10-18 两个改动（对应 A 类第 7 个失败）

        【改动 1：遍历范围从 EXPECTED_TABLES 改为 Base.metadata 全库】
          旧写法只遍历清单。后果不是“变红”，而是**静默跳过新表**：
          加 AI 策略那轮新增了 strategies / strategy_unlocks / strategy_logs，
          但清单没同步 → 这 3 张表的 CHECK 从未被检查过，测试却全绿。
          “清单漏项时测试静默”是最坏的一种失效，所以改成全库遍历。

        【改动 2：总数从写死 17 改为从 Base.metadata 现算】
          旧注释写「16 张表共 16 个枚举列；director_applications.status 是第 17 个」。
          策略功能加了 2 个枚举列（strategies.status / strategy_logs.kind）→ 19。
          但直接把 17 改成 19 是错的：下次再加枚举列又会红，
          而“红了就改数字”这个动作**不需要想**，久了就没人看它守的是什么了。
          详见 metadata_check_count() 的 docstring（含为何按名字去重）。
        """
        from app.core.database import Base

        total = 0
        # ★ 遍历**全库**而不是 EXPECTED_TABLES：清单漏项时也不会静默跳过
        for table in sorted(Base.metadata.tables):
            expected = create_all_fingerprint[table]["checks"]
            actual = migration_fingerprint[table]["checks"]
            assert expected == actual, f"{table} CHECK 约束不一致：\n模型={expected}\n迁移={actual}"
            total += len(actual)

        # ★ 与模型定义现算的数量对比（不是恒等式：total 来自迁移后的库，
        #   metadata_check_count() 来自模型定义）
        model_total = metadata_check_count()
        assert total == model_total, (
            f"全库 CHECK 约束数不一致：迁移后的库 {total} 条，模型定义 {model_total} 条。"
            "迁移少了 → 有枚举列没生成约束（或 CHECK 被 gen_migration 误删）；"
            "迁移多了 → 有重复约束。"
        )
        # 不得 vaccously 通过：至少要有一条
        assert total > 0

    def test_same_indexes(self, create_all_fingerprint, migration_fingerprint):
        """索引（名字 / 列 / 唯一性）完全一致。"""
        total = 0
        for table in sorted(EXPECTED_TABLES):
            expected = create_all_fingerprint[table]["indexes"]
            actual = migration_fingerprint[table]["indexes"]
            assert expected == actual, f"{table} 索引不一致：\n模型={expected}\n迁移={actual}"
            total += len(actual)
        assert total >= 30, f"索引数偏少（{total}），可能有索引没被迁移创建"

    def test_no_pending_autogenerate_diff(self, tmp_path):
        """**最强的一条**：对已迁移的库再跑一次 autogenerate 检查，必须无差异。

        做法：用 alembic 的 `check` 命令 —— 它在检测到差异时以非 0 退出。
        如果「模型」与「迁移后的库」有任何结构差异（列/类型/索引/约束），
        这条测试就会失败，从而保证迁移与模型不会悄悄漂移。
        """
        db_path = tmp_path / "check.db"

        upgrade = run_alembic(["upgrade", "head"], db_path)
        assert upgrade.returncode == 0, upgrade.stderr

        check = run_alembic(["check"], db_path)
        combined = (check.stdout or "") + (check.stderr or "")
        assert check.returncode == 0, (
            "模型与迁移后的数据库存在差异（说明迁移未覆盖模型的最新改动）：\n" + combined
        )
        assert "No new upgrade operations detected" in combined or "no new upgrade" in combined.lower(), (
            "alembic check 的输出未表明无差异：\n" + combined
        )


# ===========================================================================
# 组 3：env.py 的地址解析
# ===========================================================================
class TestAlembicEnv:
    """验证目标：数据库地址解析优先级正确、日志脱敏不泄露密码。

    ★ 测的是 app.core.alembic_support（而不是 alembic/env.py）：
      env.py 模块顶层就访问 alembic.context.config，无法被当作普通模块导入，
      也正因如此这两个纯函数才被抽到 alembic_support 里以便单测。
      env.py 对它们的接线由 test_gen_migration_script 里的静态检查保证。
    """

    def test_alembic_database_url_takes_priority(self):
        """ALEMBIC_DATABASE_URL 优先级最高（本地用 SQLite 只改这一个变量）。"""
        url = resolve_database_url(
            "postgresql+asyncpg://ignored@localhost/db",
            env={"ALEMBIC_DATABASE_URL": "sqlite+aiosqlite:///./local.db"},
            settings_url="postgresql+asyncpg://settings@localhost/db",
        )
        assert url == "sqlite+aiosqlite:///./local.db"

    def test_ini_url_is_second_priority(self):
        """没有环境变量时用 ini 里的地址（优先级高于 settings）。"""
        url = resolve_database_url(
            "postgresql+asyncpg://from-ini@localhost/db",
            env={},
            settings_url="postgresql+asyncpg://from-settings@localhost/db",
        )
        assert url == "postgresql+asyncpg://from-ini@localhost/db"

    def test_falls_back_to_settings(self):
        """两者都空时回落到与业务代码同一个真源（部署时无需额外配置）。"""
        url = resolve_database_url("", env={}, settings_url="postgresql+asyncpg://x@localhost/db")
        assert url == "postgresql+asyncpg://x@localhost/db"

    def test_falls_back_to_real_settings(self, monkeypatch):
        """不传 settings_url 时应真的去读 settings.DATABASE_URL。"""
        from app.core.config import get_settings

        monkeypatch.delenv("ALEMBIC_DATABASE_URL", raising=False)
        assert resolve_database_url("") == get_settings().DATABASE_URL

    def test_raises_when_nothing_available(self):
        """三者都空 → 直接报错（宁可起不来，也不要静默连到错误的库）。"""
        with pytest.raises(RuntimeError, match="无法确定数据库地址"):
            resolve_database_url("", env={}, settings_url="")

    @pytest.mark.parametrize(
        "raw,expected",
        [
            (
                "postgresql+asyncpg://jf:secret123@localhost:5432/jf_market",
                "postgresql+asyncpg://jf:***@localhost:5432/jf_market",
            ),
            # 没有密码（无冒号）不改动
            ("postgresql+asyncpg://jf@localhost:5432/db", "postgresql+asyncpg://jf@localhost:5432/db"),
            # 没有认证段
            ("sqlite+aiosqlite:///./dev.db", "sqlite+aiosqlite:///./dev.db"),
            ("./dev.db", "./dev.db"),
            ("", ""),
        ],
    )
    def test_masked_url_hides_password(self, raw, expected):
        """日志里的连接串必须隐藏密码。"""
        assert masked_url(raw) == expected
        assert "secret123" not in masked_url(raw), "密码泄漏到日志里了"

    def test_masked_url_handles_password_with_special_chars(self):
        """密码里含 @ 或 : 时仍能正确脱敏（不会把 host 也吃掉）。"""
        masked = masked_url("postgresql+asyncpg://user:p%40ss@host:5432/db")
        assert "p%40ss" not in masked
        assert masked.endswith("@host:5432/db")

    def test_env_py_wires_support_module(self):
        """静态检查：env.py 确实用了这两个函数（而不是自己又写了一份）。"""
        env_source = (BACKEND_ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
        assert "from app.core.alembic_support import" in env_source
        assert "resolve_database_url(" in env_source
        assert "masked_url(" in env_source
        # env.py 里不应再出现明文密码拼装
        assert ':***' not in env_source

    def test_target_metadata_is_shared_base(self):
        """target_metadata 必须是应用那一个 Base.metadata（否则 autogenerate 会误判）。

        校验方式：解析 env.py 源码（不导入模块，原因见类 docstring）。
        """
        from app.core.database import Base

        env_source = (BACKEND_ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
        assert "target_metadata = Base.metadata" in env_source
        # ★ 不再写死 18：与 EXPECTED_TABLES 交叉对比。
        #   与迁移清单互相约束，两边任一漏项都会红；
        #   同时又不像 `len(Base.metadata.tables) == len(Base.metadata.tables)` 那样是恒等式。
        assert len(Base.metadata.tables) == len(EXPECTED_TABLES), (
            f"模型有 {len(Base.metadata.tables)} 张表，清单 EXPECTED_TABLES 有 "
            f"{len(EXPECTED_TABLES)} 张 —— 新增表时必须同步清单"
        )

    def test_env_py_registers_sqlite_hooks(self):
        """env.py 必须在连引擎前注册 SQLite 类型降级钩子（否则本地无法迁移）。"""
        env_source = (BACKEND_ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
        assert "register_sqlite_type_hooks()" in env_source
        assert "render_as_batch" in env_source

    def test_env_py_uses_async_engine(self):
        """必须使用异步引擎（DATABASE_URL 用的是 asyncpg 驱动）。"""
        env_source = (BACKEND_ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
        assert "async_engine_from_config" in env_source
        assert "run_sync(do_run_migrations)" in env_source
        assert "NullPool" in env_source


# ===========================================================================
# 组 4：回滚
# ===========================================================================
class TestDowngrade:
    """验证目标：downgrade 能干净回滚（否则出问题无法快速回退）。"""

    def test_downgrade_to_base_drops_everything(self, tmp_path):
        """upgrade head → downgrade base：业务表应全部清空。"""
        db_path = tmp_path / "roundtrip.db"

        upgrade = run_alembic(["upgrade", "head"], db_path)
        assert upgrade.returncode == 0, upgrade.stderr
        assert set(schema_fingerprint(db_path)) == EXPECTED_TABLES

        downgrade = run_alembic(["downgrade", "base"], db_path)
        assert downgrade.returncode == 0, (
            f"downgrade base 失败：\n--- stdout ---\n{downgrade.stdout}\n"
            f"--- stderr ---\n{downgrade.stderr}"
        )

        remaining = set(schema_fingerprint(db_path))
        assert remaining == set(), f"回滚后仍有残留表: {remaining}"

    def test_upgrade_is_repeatable_after_downgrade(self, tmp_path):
        """回滚后能再次成功升级（验证 downgrade 没有留下半成品结构）。"""
        db_path = tmp_path / "again.db"

        assert run_alembic(["upgrade", "head"], db_path).returncode == 0
        assert run_alembic(["downgrade", "base"], db_path).returncode == 0

        second = run_alembic(["upgrade", "head"], db_path)
        assert second.returncode == 0, second.stderr
        assert set(schema_fingerprint(db_path)) == EXPECTED_TABLES
