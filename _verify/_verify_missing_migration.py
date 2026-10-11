# 文件路径: backend/_verify_missing_migration.py
# 用途: 【注入验证】把这条迁移**临时移走**，证明「模型改了但迁移没跟上」确实会被抓住。
#
# 为什么值得单独做：
#   本次事故（生产上 positions 列不存在 → 查询 500）的本质就是
#   「代码引用了某列，但数据库没有它」。
#   要证明防线有效，不能只看“现在全绿”，而要**故意制造故障**看是否变红。
#
# 做法：
#   1) 把迁移文件改名为 .bak
#   2) 拿**模型元数据**建一个 SQLite 库（= 跑在内存库上的测试、本地开发）
#   3) 拿**迁移链**建另一个库（此时新列不会出现）
#   4) 对比 positions 的列 → 必须出现差异（否则说明检查无效）
#   5) 无论成败都把文件名改回去（finally）
#
# 用法: python _verify_missing_migration.py

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent
VERSIONS = BACKEND_ROOT / "alembic" / "versions"
MIGRATION = VERSIONS / "20261010_0900_a145b1c9d7e2_add_position_maintenance_margin_rate.py"
BACKUP = MIGRATION.with_suffix(".py.bak")


def columns(db: Path, table: str) -> set[str]:
    con = sqlite3.connect(db)
    try:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


def main() -> int:
    if not MIGRATION.exists():
        print(f"❌ 找不到迁移文件：{MIGRATION}")
        return 1

    checks: list[tuple[bool, str]] = []
    tmp = Path(tempfile.mkdtemp(prefix="jf_missing_"))

    # ---- 基准（迁移在位）----
    db_ok = tmp / "with_migration.db"
    env_backup = dict(__import__("os").environ)
    env_backup["ALEMBIC_DATABASE_URL"] = f"sqlite+aiosqlite:///{db_ok.as_posix()}"
    env_backup["PYTHONIOENCODING"] = "utf-8"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_ROOT),
        env=env_backup,
        capture_output=True,
        text=True,
        # ⚠️ 必须显式指定 utf-8：Windows 默认用 gbk 解码子进程输出，
        #   而 alembic 会输出中文日志 → UnicodeDecodeError 在子进程读取线程里抛，
        #   主线程看不到异常，但捕获到的输出是垃圾（本脚本自己踩到过）。
        encoding="utf-8",
        errors="replace",
    )
    with_migration = columns(db_ok, "positions")
    print(f"迁移在位时 positions 列数：{len(with_migration)}")
    ok = "maintenance_margin_rate" in with_migration
    checks.append((ok, "迁移在位 → 新列存在"))
    print(f"  {'✅' if ok else '❌'} 迁移在位 → 新列存在")

    # ---- 注入：把迁移移走 ----
    MIGRATION.rename(BACKUP)
    try:
        print(f"\n已把迁移临时改名为 {BACKUP.name}（模拟“没生成迁移”）")
        db_bad = tmp / "without_migration.db"
        env_bad = dict(__import__("os").environ)
        env_bad["ALEMBIC_DATABASE_URL"] = f"sqlite+aiosqlite:///{db_bad.as_posix()}"
        env_bad["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(BACKEND_ROOT),
            env=env_bad,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        without = columns(db_bad, "positions")
        print(f"迁移缺失时 positions 列数：{len(without)}（alembic exit={proc.returncode}）")
        missing = "maintenance_margin_rate" not in without
        checks.append((missing, "迁移缺失 → 新列**确实**不存在（复现事故）"))
        print(f"  {'✅' if missing else '❌'} 迁移缺失 → 新列确实不存在（复现事故）")

        # ---- 模型路径（create_all）总是有新列 → 两条路径必然不一致 ----
        sys.path.insert(0, str(BACKEND_ROOT))
        import importlib

        for _name in (
            "achievement", "audit", "channel", "director_application", "director_log",
            "event", "loan", "news", "order", "position", "rooftop", "settlement",
            "tick", "trade", "user",
        ):
            importlib.import_module(f"app.models.{_name}")
        from app.core.database import Base
        from app.core.sqlite_compat import register_sqlite_type_hooks
        from sqlalchemy import create_engine

        register_sqlite_type_hooks()
        db_model = tmp / "model.db"
        engine = create_engine(f"sqlite:///{db_model.as_posix()}")
        Base.metadata.create_all(engine)
        engine.dispose()
        model_cols = columns(db_model, "positions")
        drift = model_cols != without
        checks.append((drift, "★ 两条建表路径出现 schema 漂移（这正是会被测试抓住的差异）"))
        print(f"  {'✅' if drift else '❌'} 两条路径出现漂移：模型多 {model_cols - without}，迁移多 {without - model_cols}")
        print("\n  → 也就是说：tests/test_migration.py::test_same_columns 与")
        print("     test_no_pending_autogenerate_diff 会**当场变红**。")
    finally:
        # ---- 恢复（无论上面发生什么）----
        if BACKUP.exists():
            BACKUP.rename(MIGRATION)
        restored = MIGRATION.exists() and not BACKUP.exists()
        checks.append((restored, "迁移文件已恢复原位"))
        print(f"\n  {'✅' if restored else '❌'} 迁移文件已恢复原位（{MIGRATION.name}）")

    print()
    print("=" * 90)
    failed = [label for ok, label in checks if not ok]
    print(f"结论：{len(checks) - len(failed)}/{len(checks)} 项通过")
    for label in failed:
        print("  ❌ " + label)
    print("=" * 90)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
