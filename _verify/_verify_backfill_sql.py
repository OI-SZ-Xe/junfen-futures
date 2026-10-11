# 文件路径: backend/_verify_backfill_sql.py
# 用途: 【独立验证，不依赖 pytest】验证回填语句在 **PostgreSQL + asyncpg** 下是真的 numeric。
#
# ★★★ 为什么必须有这个脚本（而不是沿用上一轮的 SQLite 验证）
#
#   上一轮的六组现场验证**全部跑在 SQLite** 上，而 SQLite 是**动态类型**：
#   把字符串 '0.005' 塞进 NUMERIC 列**不会报错** —— 所以那个"字符串参数"的缺陷
#   在本地怎么验都是绿的，却在上线（PostgreSQL）时直接炸：
#
#       column "maintenance_margin_rate" is of type numeric
#       but expression is of type character varying
#       [SQL: UPDATE positions SET maintenance_margin_rate = $1::VARCHAR WHERE ...]
#
#   教训（本项目 docs/09 的同一条元原则）：
#     **「在 SQLite 上通过」不能证明「在 PostgreSQL 上正确」。**
#   本脚本因此改用**方言编译**来验证类型 —— 这正是能抓住该缺陷的手段。
#
# 四组检查
#   A  用 asyncpg 方言编译**旧写法**，断言它确实渲染成 `$1::VARCHAR`（复现缺陷机制）
#   B  从**真实迁移文件**里取出回填语句，断言它编译后没有任何绑定参数、且含裸数字
#   C  全仓扫描：迁移里不得再有 `op.execute` 搭配 bindparams/params 传字符串
#   D  用 `alembic upgrade --sql`（PostgreSQL 方言）生成离线 SQL，断言 UPDATE 行是裸数字
#
# 用法: python _verify_backfill_sql.py

from __future__ import annotations

import re
import sys
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg

BACKEND_ROOT = Path(__file__).resolve().parent
MIGRATIONS = BACKEND_ROOT / "alembic" / "versions"

CHECKS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, extra: str = "") -> None:
    CHECKS.append((ok, label))
    print(f"  {'✅' if ok else '❌'} {label}{(' — ' + extra) if extra else ''}")


def section(title: str) -> None:
    print()
    print("=" * 92)
    print(title)
    print("=" * 92)


def compile_pg(stmt: sa.Executable) -> tuple[str, dict]:
    compiled = stmt.compile(dialect=pg_asyncpg.dialect())
    return str(compiled), dict(compiled.params)


def code_only(source: str) -> str:
    """只保留可执行代码：去掉**模块 docstring**与所有整行注释。

    ★★ 为什么必须剥（本脚本第一版就是踩在这里）
      `_backfill_sql()` 的 docstring 里**故意写出了旧写法**作为反例说明：
          .bindparams(rate="0.005")          # ← 传的是**字符串**
      于是扫描器把“解释这个 bug 的文字”当成了 bug 本身，报出 4 处假阳性。
      这是 docs/09 附录 B 那条元原则的原样重演：
        **检查工具命中自己的说明文字 = 假阳性；假阳性多了，真问题就没人看了。**
      tests/test_migration.py 里的 `code_only()` 是同一手法（那里早就踩过）。
    """
    without_docstring = re.sub(r'^\s*""".*?"""', "", source, count=1, flags=re.DOTALL)
    # 去掉**所有**三引号块（函数 docstring）
    without_all = re.sub(r'""".*?"""', "", without_docstring, flags=re.DOTALL)
    # 去掉整行注释（行内注释保留：`xxx # 注释` 里的代码部分仍需被检查）
    return "\n".join(
        line for line in without_all.split("\n") if not line.strip().startswith("#")
    )


def main() -> int:
    # 注：不再单独保存 dialect 变量（编译时直接用 pg_asyncpg.dialect()）
    # 保留这个注释是为了提醒：**要验类型必须用 asyncpg 方言**，默认方言看不出问题。
    # =================================================================
    section("A · 复现缺陷机制：字符串参数 → `$1::VARCHAR`（SQLite 下不会报错）")
    legacy = sa.text(
        "UPDATE positions SET maintenance_margin_rate = :rate "
        "WHERE maintenance_margin_rate IS NULL"
    ).bindparams(rate="0.005")  # ← 旧写法：Python str
    legacy_sql, legacy_params = compile_pg(legacy)
    print(f"    旧写法编译：{legacy_sql}")
    print(f"    参数：{legacy_params}")
    check("::VARCHAR" in legacy_sql, "旧写法确实被推断成 VARCHAR（= 生产报错的 SQL）")
    check(
        legacy_params == {"rate": "0.005"},
        "旧写法传进去的是 Python str（驱动按此推断类型）",
        str(legacy_params),
    )

    # 对照 B 方案（显式 Numeric）—— 正确但多写
    from decimal import Decimal

    typed = sa.text(
        "UPDATE positions SET maintenance_margin_rate = :rate "
        "WHERE maintenance_margin_rate IS NULL"
    ).bindparams(sa.bindparam("rate", value=Decimal("0.005"), type_=sa.Numeric(8, 6)))
    typed_sql, _ = compile_pg(typed)
    print(f"    方案 B 编译：{typed_sql}")
    check("::NUMERIC" in typed_sql.upper(), "方案 B（显式 Numeric 类型）会带 ::NUMERIC(8, 6)")

    # =================================================================
    section("B · 真实迁移文件里的回填语句：必须无参数绑定、且是裸数字")
    target = MIGRATIONS / "20261010_0900_a145b1c9d7e2_add_position_maintenance_margin_rate.py"
    source = target.read_text(encoding="utf-8")
    check(target.exists(), f"迁移文件存在（{target.name}）")

    # 直接从迁移模块里调用它自己的生成函数（真正的产品代码，不是复制品）
    sys.path.insert(0, str(BACKEND_ROOT))
    import importlib.util

    spec = importlib.util.spec_from_file_location("_mig_a145", target)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    sql_text = module._backfill_sql()
    print(f"    _backfill_sql() 返回：{sql_text}")
    check(
        re.search(r"=\s*0\.005\s+WHERE", sql_text) is not None,
        "回填 SQL 里是**裸数字字面量** 0.005（不是 '0.005'、也不是 :rate）",
    )
    check(":rate" not in sql_text and "$1" not in sql_text, "回填 SQL 里**没有**任何占位符")
    check("'" not in sql_text, "回填 SQL 里**没有**引号（引号会被当成文本类型）")

    executed = sa.text(sql_text)
    executed_sql, executed_params = compile_pg(executed)
    print(f"    asyncpg 编译：{executed_sql}")
    print(f"    参数：{executed_params or '（无）'}")
    check(executed_params == {}, "编译后**没有任何绑定参数**（不存在类型推断环节）", str(executed_params))
    check("VARCHAR" not in executed_sql.upper(), "编译后不含 VARCHAR")
    check("$1" not in executed_sql, "编译后不含 $1 占位符")

    # =================================================================
    section("C · 全仓扫描：迁移不得再有「op.execute + 字符串参数」")
    # ⚠️ 扫描的是**去掉 docstring 与注释后的代码**（见 code_only 的说明）
    risky: list[str] = []
    for path in sorted(MIGRATIONS.glob("*.py")):
        text = code_only(path.read_text(encoding="utf-8"))
        for index, line in enumerate(text.split("\n"), start=1):
            if "bindparams(" in line or re.search(r"op\.execute\([^)]*,", line):
                risky.append(f"{path.name}:{index}: {line.strip()}")
    check(not risky, "全仓迁移里没有「op.execute 传参数」的写法（已剥 docstring/注释）", "\n".join(risky))

    # 迁移文件里若出现 sa.text(...bindparams...) 且值为字符串，同样算风险
    str_binds: list[str] = []
    for path in sorted(MIGRATIONS.glob("*.py")):
        for index, line in enumerate(code_only(path.read_text(encoding="utf-8")).split("\n"), start=1):
            if re.search(r"bindparams\(\s*\w+\s*=\s*['\"]", line):
                str_binds.append(f"{path.name}:{index}: {line.strip()}")
            if re.search(r"bindparam\([^)]*value\s*=\s*['\"]", line):
                str_binds.append(f"{path.name}:{index}: {line.strip()}")
    check(not str_binds, "没有把**字符串**绑给参数（str → VARCHAR 的根源）", "\n".join(str_binds))

    # 回到源码级：确认那份迁移里 op.execute 只有一处、且用的是生成函数
    executes = re.findall(r"op\.execute\(([^\n]*)", code_only(source))
    check(len(executes) == 1, f"该迁移里 op.execute 恰好 1 处（实际 {len(executes)}）")
    if executes:
        check("_backfill_sql()" in executes[0], "op.execute 的参数是 _backfill_sql()", executes[0].strip())

    # =================================================================
    section("D · `alembic upgrade --sql` 离线 SQL（PostgreSQL 方言）里的 UPDATE 行")
    import os
    import subprocess

    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = "postgresql+asyncpg://u:p@localhost:5432/junfen"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "c82a652c8311:head", "--sql"],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    offline = proc.stdout or ""
    update_lines = [ln for ln in offline.split("\n") if ln.upper().startswith("UPDATE POSITIONS")]
    print("    生成的 UPDATE 行：")
    for ln in update_lines:
        print(f"      {ln}")
    check(proc.returncode == 0, "离线 SQL 生成成功（exit 0）", proc.stderr[-200:] if proc.returncode else "")
    check(bool(update_lines), "离线 SQL 里包含 UPDATE positions 语句")
    if update_lines:
        joined = " ".join(update_lines)
        check("= 0.005 " in joined, "UPDATE 用的是裸数字 0.005")
        check("$1" not in joined and ":rate" not in joined, "UPDATE 里没有占位符")
        check("VARCHAR" not in joined.upper(), "UPDATE 里没有 VARCHAR")
    check("ALTER TABLE positions ADD COLUMN maintenance_margin_rate NUMERIC(8, 6)" in offline,
          "离线 SQL 里加列语句是就地 ALTER + NUMERIC(8, 6)")

    # =================================================================
    print()
    print("=" * 92)
    failed = [label for ok, label in CHECKS if not ok]
    print(f"结论：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    for label in failed:
        print("  ❌ " + label)
    print("=" * 92)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
