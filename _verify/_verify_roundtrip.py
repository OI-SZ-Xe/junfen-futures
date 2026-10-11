# 文件路径: backend/_verify_roundtrip.py
# 用途: 【照用户清单跑】SQLite 本地 upgrade → downgrade → upgrade，逐步打印
#       alembic 版本号、positions 列、以及回填后的实际值。
#
# 对应你点名的三条验收：
#   ① 回填的 0.005 落库
#   ② 重复 upgrade 幂等（不覆盖已存在的非 NULL 值）
#   ③ 列已存在时不报 DuplicateColumn
#
# 用法: python _verify_roundtrip.py

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent
PY = sys.executable
REV_BEFORE = "c82a652c8311"
REV_HEAD = "a145b1c9d7e2"


def alembic(db: Path, *args: str) -> tuple[int, str]:
    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = f"sqlite+aiosqlite:///{db.as_posix()}"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [PY, "-m", "alembic", *args],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",  # Windows 默认 gbk 会炸在中文日志上
        errors="replace",
    )
    out = "\n".join(
        line
        for line in ((proc.stdout or "") + (proc.stderr or "")).split("\n")
        if line.strip() and not line.startswith("INFO  [alembic.runtime.migration] Context")
    )
    return proc.returncode, out


def version(db: Path) -> str:
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else "（无）"
    finally:
        con.close()


def has_column(db: Path) -> bool:
    con = sqlite3.connect(db)
    try:
        return any(r[1] == "maintenance_margin_rate" for r in con.execute("PRAGMA table_info(positions)"))
    finally:
        con.close()


def values(db: Path) -> list[tuple]:
    """读 (symbol, 门槛值, SQLite 存储类型)。

    ★★ 列不存在时**不能**查它（本脚本第一版就是踩在这里）
      在“还没升级”的阶段，`maintenance_margin_rate` 列尚不存在，
      直接 SELECT 它会抛：
        sqlite3.OperationalError: no such column: maintenance_margin_rate
      —— 而**这个报错就是我们在修的那个 bug 本身**（代码引用了不存在的列 → 生产 500）。
      所以验证脚本必须能表达“列还不存在”这个状态。
    """
    con = sqlite3.connect(db)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(positions)")}
        if "maintenance_margin_rate" not in cols:
            # 列不存在：只报手数，不碰该列
            return [("（列尚未创建）", None, None)]
        return list(
            con.execute(
                "SELECT symbol, maintenance_margin_rate, "
                "typeof(maintenance_margin_rate) FROM positions"
            )
        )
    finally:
        con.close()


def show(step: str, db: Path) -> None:
    cols = "有" if has_column(db) else "无"
    print(f"  [{step}] alembic_version={version(db)}  列={cols}  positions={values(db)}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="jf_roundtrip_"))
    db = tmp / "rt.db"
    checks: list[tuple[bool, str]] = []

    def check(ok: bool, label: str, extra: str = "") -> None:
        checks.append((ok, label))
        print(f"  {'✅' if ok else '❌'} {label}{(' — ' + extra) if extra else ''}")

    print("=" * 92)
    print("① 先升到 c82a652c8311（= 你生产库现在的版本），插两条「旧持仓」")
    print("=" * 92)
    code, _ = alembic(db, "upgrade", REV_BEFORE)
    check(code == 0, f"upgrade {REV_BEFORE} 成功")
    show("升级到旧版", db)

    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO users (username, balance, role, frozen, banned, created_at) "
        "VALUES ('legacy', 1000, 'player', 0, 0, '2026-01-01 00:00:00')"
    )
    uid = con.execute("SELECT id FROM users LIMIT 1").fetchone()[0]
    for symbol in ("MAT", "ENG"):
        con.execute(
            "INSERT INTO positions (user_id, symbol, side, quantity, entry_price, leverage, margin, "
            "status, opened_at) VALUES (?, ?, 'long', 100, 8.0, 1, 800, 'open', '2026-01-01 00:00:00')",
            (uid, symbol),
        )
    con.commit()
    con.close()
    check(not has_column(db), "此时**没有** maintenance_margin_rate 列（你的报错原因）")
    print("  插入了 2 条旧持仓（MAT / ENG），它们的门槛列还不存在")

    print()
    print("=" * 92)
    print("② upgrade head（第一次）：加列 + 回填")
    print("=" * 92)
    code, out = alembic(db, "upgrade", "head")
    check(code == 0, "upgrade head 成功", "" if code == 0 else out[-300:])
    show("首次升级", db)
    got = values(db)
    check(
        len(got) == 2 and all(row[1] == 0.005 for row in got),
        "★ 回填的 0.005 已落库（两条旧持仓都是 0.005）",
        str(got),
    )
    check(
        all(row[2] in ("real", "integer") for row in got),
        "落库类型是数值型（SQLite 下存为 real）",
        str({row[0]: row[2] for row in got}),
    )
    check(version(db) == REV_HEAD, f"alembic_version = {REV_HEAD}")

    print()
    print("=" * 92)
    print("③ 幂等：先插一条「新仓」（门槛 0.001），再**重放**迁移（回写版本号后 upgrade head）")
    print("=" * 92)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO positions (user_id, symbol, side, quantity, entry_price, leverage, margin, "
        "status, opened_at, maintenance_margin_rate) VALUES (?, 'PHY', 'long', 100, 8.0, 1, 800, "
        "'open', '2026-06-01 00:00:00', 0.001)",
        (uid,),
    )
    con.execute("UPDATE alembic_version SET version_num = ?", (REV_BEFORE,))
    con.commit()
    con.close()
    check(version(db) == REV_BEFORE, "已把版本号回写成旧版（模拟迁移被重放）")
    code, out = alembic(db, "upgrade", "head")
    check(code == 0, "重放 upgrade head 成功")
    check("已存在，跳过 ADD COLUMN" in out, "★ 日志证明**跳过了加列**（不会 DuplicateColumn）")
    show("重放后", db)
    got = {row[0]: row[1] for row in values(db)}
    check(got.get("PHY") == 0.001, "★ 幂等：新仓的 0.001 **没有被**回填覆盖", str(got))
    check(got.get("MAT") == 0.005 and got.get("ENG") == 0.005, "旧仓仍是 0.005", str(got))

    print()
    print("=" * 92)
    print("④ downgrade -1 → upgrade head（往返可重放）")
    print("=" * 92)
    code, _ = alembic(db, "downgrade", "-1")
    check(code == 0, "downgrade -1 成功")
    show("回滚后", db)
    check(not has_column(db), "回滚后列被移除")
    code, _ = alembic(db, "upgrade", "head")
    check(code == 0, "再次 upgrade head 成功")
    show("再次升级", db)
    check(has_column(db), "列又回来了")
    code, _ = alembic(db, "downgrade", "-1")
    code2, _ = alembic(db, "downgrade", "-1")
    check(code == 0 and code2 == 0, "连续两次 downgrade 都成功（列不存在时静默跳过）")

    print()
    print("=" * 92)
    failed = [label for ok, label in checks if not ok]
    print(f"结论：{len(checks) - len(failed)}/{len(checks)} 项通过")
    for label in failed:
        print("  ❌ " + label)
    print("=" * 92)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
