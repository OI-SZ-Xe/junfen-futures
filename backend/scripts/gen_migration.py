# 文件路径: backend/scripts/gen_migration.py
# 用途: 生成数据库迁移文件（**本地无需安装 PostgreSQL**），并自动修正
#       Alembic autogenerate 在本项目模型上产生的三类已知渲染缺陷。
#
# 用法
# ------------------------------------------------------------------
#   cd backend
#   python -m scripts.gen_migration "add loan overdue fields"
#   python -m scripts.gen_migration "add xxx" --sqlite C:/tmp/scratch.db
#
# 工作原理
# ------------------------------------------------------------------
#   1) 用一个**临时 SQLite 库**当作「空数据库」反射基准（所以不装 PG 也能 autogenerate）；
#   2) 调 `alembic revision --autogenerate` —— 走的是 Alembic 官方代码路径，
#      生成的迁移文件仍按**模型声明**渲染类型（postgresql.JSONB / Numeric(18,4) 等），
#      因此可直接用于生产 PostgreSQL；
#   3) 对生成结果做三类**可审计的规范化**（见下），并打印修改清单；
#   4) 删除临时库。
#
# 为什么必须做规范化（这三条都是实测踩到的，不是理论问题）
# ------------------------------------------------------------------
#   N1  `astext_type=Text()` 缺模块前缀
#       Alembic 渲染 dialects 下的类型时用 repr()，嵌套类型拿不到 `sa.` 前缀，
#       于是生成 `postgresql.JSONB(astext_type=Text())` —— 而 `Text` 并未导入。
#       执行迁移时直接 NameError，迁移完全跑不起来。
#       修法：补成 `sa.Text()`（语义等价）。
#
#   N2  枚举列产生**重复的 CHECK 约束**
#       模型里的枚举是 `Enum(..., native_enum=False, create_constraint=True, name='xxx')`。
#       Alembic autogenerate 会同时渲染：
#         · 列类型自带的约束          `sa.CheckConstraint("...", name='xxx')`
#         · 表级约束（命名规范已生效） `sa.CheckConstraint("...", name=op.f('ck_表_xxx'))`
#       两条 SQL 完全相同 → 建表后**同一个 CHECK 出现两次**（名字还不同）。
#       修法：把列类型上的 `create_constraint` 置为 False（不再由类型生成），
#             并删掉那条无 `op.f()` 的重复行，只保留与模型元数据一致的那条。
#       验证：规范化后 CHECK 总数恰为 16（= 模型元数据的 16 个枚举列）。
#
#   N3  `server_default` 被 SQLite 方言「污染」
#       `server_default=func.now()` 是按**目标方言**编译的：
#         PostgreSQL → `now()`        SQLite → `CURRENT_TIMESTAMP`
#       用 SQLite 做基准就会把 `sa.text('(CURRENT_TIMESTAMP)')` 写进迁移文件。
#       更要命的是：SQLite **不支持** `DEFAULT now()`（实测直接 syntax error），
#       而本地开发与测试恰恰跑在 SQLite 上。
#       修法：改成 `sa.func.now()` —— 它在迁移执行时按方言编译：
#         PostgreSQL → `DEFAULT now()`（与设计文档 DDL 一致）
#         SQLite     → `DEFAULT CURRENT_TIMESTAMP`（合法）
#       两边都对，且不依赖任何硬编码字面量。
#
# ⚠️ 规范化只处理「已知且可解释」的模式；其余内容原样保留。
#     生成后仍应人工复核一遍（尤其是删列/改类型这类迁移）。

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"
VERSIONS_DIR = BACKEND_ROOT / "alembic" / "versions"

# 规范化时用到的模式（全部是「字面量替换」，不做语义推断）
JSONB_NESTED_TYPE = ("astext_type=Text()", "astext_type=sa.Text()")
SQLITE_NOW_DEFAULT = ("sa.text('(CURRENT_TIMESTAMP)')", "sa.func.now()")
ENUM_CREATE_CONSTRAINT = ("create_constraint=True", "create_constraint=False")

# 期望的枚举 CHECK 约束数量不写死 —— 由代码自身推导（见 normalize_migration 里的自检）：
# 每个枚举列会带上 create_constraint=False，每一列恰好对应一条表级 CHECK。
# 这样全量迁移、增量迁移都能用同一套自检逻辑。


# ===========================================================================
# 规范化
# ===========================================================================
def _split_create_table_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """找出每个 `op.create_table(...)` 的行区间 [start, end)。

    依赖 Alembic 稳定的排版：块以 `    op.create_table(` 开头，
    以单独一行的 `    )` 结束。
    """
    blocks: list[tuple[int, int]] = []
    start: int | None = None
    for index, line in enumerate(lines):
        if start is None and re.match(r"^    op\.create_table\(", line):
            start = index
        elif start is not None and line == "    )":
            blocks.append((start, index + 1))
            start = None
    return blocks


def _normalize_duplicate_enum_checks(lines: list[str]) -> tuple[list[str], int, int]:
    """删除枚举列产生的重复 CHECK 约束，并把列类型的 create_constraint 置为 False。

    :return: (新行列表, 删除的重复约束数, 改动的枚举列数)

    判定「重复」的规则（保守做法，避免误删）：
      同一 create_table 块内，若两条 CheckConstraint 的 SQL 文本**完全相同**，
      且其中一条带 `op.f(`（命名规范已生效、与模型元数据一致）、另一条不带，
      则删除不带 `op.f(` 的那条。
    """
    removed = 0
    enum_fixed = 0
    drop_indexes: set[int] = set()

    for start, end in _split_create_table_blocks(lines):
        block = lines[start:end]

        # 1) 收集本块的 CheckConstraint 行
        checks: list[tuple[int, str, bool]] = []  # (索引, sql 文本, 是否带 op.f()
        for offset, line in enumerate(block):
            match = re.match(r"^\s*sa\.CheckConstraint\((.+?),\s*name=(.+)\),?\s*$", line)
            if not match:
                continue
            sql_text = match.group(1).strip()
            name_expr = match.group(2).strip()
            checks.append((start + offset, sql_text, "op.f(" in name_expr))

        # 2) 同 SQL 文本成对出现 → 删掉不带 op.f( 的那条
        for index, sql_text, has_op_f in checks:
            if has_op_f:
                continue
            duplicated = any(
                other_sql == sql_text and other_has_op_f
                for other_index, other_sql, other_has_op_f in checks
                if other_index != index
            )
            if duplicated:
                drop_indexes.add(index)

        # 3) 本块若保留了解释性更强的表级 CHECK，则让枚举列不再自行生成约束
        if any(has_op_f for _i, _s, has_op_f in checks):
            for offset, line in enumerate(block):
                if "sa.Enum(" in line and ENUM_CREATE_CONSTRAINT[0] in line:
                    lines[start + offset] = line.replace(*ENUM_CREATE_CONSTRAINT)
                    enum_fixed += 1

    if drop_indexes:
        lines = [line for index, line in enumerate(lines) if index not in drop_indexes]
        removed = len(drop_indexes)

    return lines, removed, enum_fixed


def normalize_migration(text: str) -> tuple[str, list[str]]:
    """对生成的迁移源码做三类规范化。

    :return: (规范化后的源码, 人类可读的修改说明列表)
    """
    notes: list[str] = []
    code = text

    # ---- N1: JSONB 的嵌套类型补 sa. 前缀 ----
    count_n1 = code.count(JSONB_NESTED_TYPE[0])
    if count_n1:
        code = code.replace(*JSONB_NESTED_TYPE)
        notes.append(
            f"N1 修正 {count_n1} 处 `astext_type=Text()` → `sa.Text()`"
            "（否则迁移执行时 NameError: name 'Text' is not defined）"
        )

    # ---- N3: server_default 改成按方言编译的 sa.func.now() ----
    count_n3 = code.count(SQLITE_NOW_DEFAULT[0])
    if count_n3:
        code = code.replace(*SQLITE_NOW_DEFAULT)
        notes.append(
            f"N3 修正 {count_n3} 处 `sa.text('(CURRENT_TIMESTAMP)')` → `sa.func.now()`"
            "（PG 得到 now()，SQLite 得到 CURRENT_TIMESTAMP，两边都合法）"
        )

    # ---- N2: 删除重复的枚举 CHECK 约束 ----
    lines, removed, enum_fixed = _normalize_duplicate_enum_checks(code.split("\n"))
    if removed or enum_fixed:
        code = "\n".join(lines)
        notes.append(
            f"N2 删除 {removed} 条重复的枚举 CHECK 约束，"
            f"并把 {enum_fixed} 个枚举列改为 create_constraint=False"
            "（否则同一 CHECK 会在库里出现两次，名字还不同）"
        )

    # 自检：**只在对得上时才报** —— 每条枚举 CHECK 唯一对应一个枚举列。
    #   预期值直接由代码自身推导（枚举列会带上 create_constraint=False），
    #   而不是写死 16，这样任何增量迁移都能用：
    #     · 全量迁移：16 个枚举列 ↔ 16 条 CHECK
    #     · 只加一列：0 ↔ 0
    #     · 新增一张含 2 个枚举的表：2 ↔ 2
    expected_checks = code.count("create_constraint=False")
    actual_checks = code.count("sa.CheckConstraint(")
    if actual_checks != expected_checks:
        notes.append(
            f"⚠️ 自检异常：CHECK 约束数为 {actual_checks}，"
            f"但枚举列数为 {expected_checks}（二者应相等，请人工复核）"
        )

    return code, notes


def _annotate_migration(text: str, notes: list[str]) -> str:
    """把规范化说明写进迁移文件的头部注释，便于日后审计。"""
    if not notes:
        return text

    banner = "\n".join(
        ["", "# " + "-" * 74, "# 生成后由 scripts/gen_migration.py 做的规范化（可审计）："]
        + [f"#   · {note}" for note in notes]
        + ["# " + "-" * 74, ""]
    )

    # 插到 import 段之前（docstring 之后），保证不影响模块 docstring 的位置
    marker = "\nfrom __future__ import annotations"
    if marker in text:
        return text.replace(marker, banner + marker, 1)
    return text + banner


# ===========================================================================
# 主流程
# ===========================================================================
def _display_path(path: Path) -> Path | str:
    """相对路径优先（日志更短）；不在工程目录内（测试用临时路径）则原样输出。"""
    try:
        return path.relative_to(BACKEND_ROOT)
    except ValueError:
        return path


def find_new_version_file(before: set[str]) -> Path:
    """找出本次新生成的迁移文件（按集合差集判断，最可靠）。"""
    after = {p.name for p in VERSIONS_DIR.glob("*.py")}
    new_files = sorted(after - before)
    if not new_files:
        raise RuntimeError("未找到新生成的迁移文件，请检查 alembic 输出")
    if len(new_files) > 1:
        raise RuntimeError(f"一次生成了多个迁移文件：{new_files}，请人工确认")
    return VERSIONS_DIR / new_files[0]


def _run_alembic(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    """执行一条 alembic 命令（统一捕获输出，便于失败时打印）。"""
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def generate(message: str, sqlite_path: str | None = None) -> Path:
    """生成一个迁移文件并规范化。"""
    before = {p.name for p in VERSIONS_DIR.glob("*.py")}

    # 临时 SQLite 库充当「当前数据库」——这样不装 PostgreSQL 也能 autogenerate
    if sqlite_path:
        scratch = Path(sqlite_path)
        scratch.unlink(missing_ok=True)
    else:
        handle, tmp_name = tempfile.mkstemp(suffix=".db", prefix="jf_autogen_")
        os.close(handle)
        scratch = Path(tmp_name)
        scratch.unlink(missing_ok=True)

    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = f"sqlite+aiosqlite:///{scratch.as_posix()}"
    env.setdefault("PYTHONIOENCODING", "utf-8")

    print(f"[gen_migration] 基准库（临时）：{scratch}")

    try:
        # ---- 步骤 1：把临时库升到当前 head ----
        # ★ 这一步必不可少。autogenerate 是「模型元数据 ↔ 数据库现状」的**差异**，
        #   若拿一个**空库**做基准，那么每次都会生成「建全部 16 张表」的迁移，
        #   而不是真正的增量 —— 对于第 2 个及以后的迁移，这会把 schema 搞乱。
        #   （首次生成时 versions/ 为空，upgrade head 是空操作，正好得到全量建表。）
        #   ⚠️ 必须**包含**已完成但尚未应用的迁移（若目标库落后，这里也会带上）。
        baseline = _run_alembic(["upgrade", "head"], env)
        if baseline.returncode != 0:
            print("[gen_migration] 在临时库上执行 upgrade head 失败：")
            print(baseline.stdout)
            print(baseline.stderr)
            raise SystemExit(baseline.returncode)

        # ---- 步骤 2：autogenerate（得到真正的增量）----
        print(f"[gen_migration] 生成迁移：{message!r}")
        proc = _run_alembic(["revision", "--autogenerate", "-m", message], env)
        if proc.returncode != 0:
            print("[gen_migration] alembic 失败，输出如下：")
            print(proc.stdout)
            print(proc.stderr)
            raise SystemExit(proc.returncode)

        path = find_new_version_file(before)

        # ---- 步骤 3：规范化 ----
        original = path.read_text(encoding="utf-8")
        normalized, notes = normalize_migration(original)
        path.write_text(_annotate_migration(normalized, notes), encoding="utf-8")
    finally:
        scratch.unlink(missing_ok=True)

    print(f"\n[gen_migration] 已生成：{_display_path(path)}")
    if notes:
        print("[gen_migration] 规范化：")
        for note in notes:
            print("  · " + note)
    else:
        print("[gen_migration] 无需规范化（未发现已知缺陷模式）")

    tables = normalized.count("op.create_table(")
    dropped = normalized.count("op.drop_table(")
    checks = normalized.count("sa.CheckConstraint(")
    print(
        f"[gen_migration] 自检：create_table {tables} 张、drop_table {dropped} 张、"
        f"CHECK 约束 {checks} 条"
    )
    if tables == 0 and dropped == 0 and "op.add_column(" not in normalized and "op.create_index(" not in normalized:
        print(
            "[gen_migration] 注：本次迁移内容为空（模型与数据库已一致），"
            "若不需要请删除该文件"
        )
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="用 SQLite 作基准生成 Alembic 迁移（无需 PostgreSQL），并自动修正已知渲染缺陷"
    )
    parser.add_argument("message", help="迁移说明，会作为 -m 参数（如 'add loan overdue fields'）")
    parser.add_argument(
        "--sqlite",
        default=None,
        help="指定基准库路径（默认用系统临时目录；文件会在生成后删除）",
    )
    args = parser.parse_args(argv)

    generate(args.message, args.sqlite)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
