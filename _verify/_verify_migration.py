# 文件路径: backend/_verify_migration.py
# 用途: 【独立验证，不依赖 pytest】在**真实的 SQLite 库**上把这条迁移的四种现场都跑一遍：
#       A 全新库 → head          （列存在、可空、类型正确）
#       B 旧库有存量持仓 → head  （回填为 0.005）
#       C 列已存在 → head        （**不能报 DuplicateColumn**，这是本轮新增的防护）
#       D downgrade → 再 upgrade （可重放）
#       并把 alembic_version 每一步都打出来（对应你看到的 `alembic current`）。
#
# 用法: python _verify_migration.py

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

CHECKS: list[tuple[bool, str]] = []


def check(ok: bool, label: str, extra: str = "") -> None:
    CHECKS.append((ok, label))
    print(f"  {'✅' if ok else '❌'} {label}{(' — ' + extra) if extra else ''}")


def section(title: str) -> None:
    print()
    print("=" * 90)
    print(title)
    print("=" * 90)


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
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    # 只留人看得懂的行（alembic 的 INFO 噪音很多）
    keep = [
        line
        for line in out.split("\n")
        if line.strip() and not line.startswith("INFO  [alembic.runtime.migration] Context")
    ]
    return proc.returncode, "\n".join(keep)


def current_rev(db: Path) -> str:
    code, out = alembic(db, "current")
    for line in out.split("\n"):
        if REV_HEAD in line:
            return REV_HEAD
        if REV_BEFORE in line:
            return REV_BEFORE
    return out.strip() or "（空）"


def columns(db: Path) -> list[str]:
    con = sqlite3.connect(db)
    try:
        return [row[1] for row in con.execute("PRAGMA table_info(positions)")]
    finally:
        con.close()


def insert_legacy_position(db: Path) -> int:
    """插一条“改制前开的持仓”（此时还没有新列）。返回 user_id。"""
    con = sqlite3.connect(db)
    try:
        cur = con.cursor()
        cur.execute(
            "INSERT INTO users (username, balance, role, frozen, banned, created_at) "
            "VALUES ('legacy', 1000, 'player', 0, 0, '2026-01-01 00:00:00')"
        )
        uid = cur.lastrowid
        cur.execute(
            "INSERT INTO positions (user_id, symbol, side, quantity, entry_price, leverage, "
            "margin, status, opened_at) VALUES (?, 'MAT', 'long', 100, 8.0, 1, 800, 'open', "
            "'2026-01-01 00:00:00')",
            (uid,),
        )
        con.commit()
        return uid
    finally:
        con.close()


def rates(db: Path) -> list[tuple]:
    con = sqlite3.connect(db)
    try:
        return list(con.execute("SELECT symbol, maintenance_margin_rate FROM positions"))
    finally:
        con.close()


def count_positions(db: Path) -> int:
    """数持仓行 —— **不引用新列**。

    ★ 为什么需要这个辅助函数（本脚本自己踩到过）：
      列还不存在时就去 `SELECT maintenance_margin_rate`，会抛
        sqlite3.OperationalError: no such column: maintenance_margin_rate
      —— 这正好**就是生产上 500 的报错本身**（代码引用了不存在的列）。
      验证脚本里必须把“还没加列”的阶段与“加完列”的阶段分开。
    """
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="jf_mig_"))

    # =================================================================
    section("A · 全新库 → upgrade head（新建环境：新库必须能一次跑到 head）")
    db_a = tmp / "a_fresh.db"
    code, out = alembic(db_a, "upgrade", "head")
    check(code == 0, "upgrade head 成功", "" if code == 0 else out[-400:])
    cols = columns(db_a)
    check("maintenance_margin_rate" in cols, "新列已创建")
    check(current_rev(db_a) == REV_HEAD, f"alembic current = {REV_HEAD}", current_rev(db_a))
    # 可空性（你的第 3 条检查点）
    con = sqlite3.connect(db_a)
    info = {r[1]: r for r in con.execute("PRAGMA table_info(positions)")}
    con.close()
    row = info.get("maintenance_margin_rate")
    if row:
        # PRAGMA: (cid, name, type, notnull, dflt_value, pk)
        check(row[3] == 0, "列是 nullable（notnull=0）—— 因此不需要 server_default", str(row))
        check("NUMERIC" in str(row[2]).upper() or "DECIMAL" in str(row[2]).upper(), f"类型 = {row[2]}")

    # =================================================================
    section("B · 旧库（停在 c82a652c8311）+ 存量持仓 → upgrade head（回填验证）")
    db_b = tmp / "b_legacy.db"
    code, _ = alembic(db_b, "upgrade", REV_BEFORE)
    check(code == 0, f"先升到 {REV_BEFORE}（模拟你现在的生产库）")
    check(current_rev(db_b) == REV_BEFORE, f"current = {REV_BEFORE}（= 你现在看到的状态）")
    check("maintenance_margin_rate" not in columns(db_b), "此时**确实没有**这一列（你的报错原因）")
    insert_legacy_position(db_b)
    check(count_positions(db_b) == 1, "已插入 1 条改制前的持仓")
    # ★ 演示生产报错本身：列不存在时引用它，就是这个异常
    try:
        rates(db_b)
        check(False, "列不存在时查询应当报错（演示生产 500 的成因）")
    except sqlite3.OperationalError as exc:
        check(
            "no such column" in str(exc),
            "列不存在时引用它 → `no such column: maintenance_margin_rate`（= 生产 500 的成因）",
            str(exc),
        )
    code, out = alembic(db_b, "upgrade", "head")
    check(code == 0, "upgrade head 成功", "" if code == 0 else out[-400:])
    check("maintenance_margin_rate" in columns(db_b), "列已加上")
    got = rates(db_b)
    check(got == [("MAT", 0.005)] if got else False, "存量行被回填为 0.005", str(got))
    check(current_rev(db_b) == REV_HEAD, f"current = {REV_HEAD}")

    # ---- 回填只动 NULL 行（幂等）：用 alembic **真正重放**一遍迁移 ----
    # ★ 怎么构造“重放”而又不把列删掉：
    #   回滚（downgrade）会删列，数据必然丢失 —— 那是**不可逆**的，不能用来验幂等。
    #   真正要防的场景是：**列已经在库里，但 alembic_version 还停在旧版**
    #   （现场手工补列止血、或版本号回写失败），此时再 upgrade head 会重跑本迁移。
    #   所以：先插一行门槛 = 0.001 的“新仓”，再把 version_num 改回旧版，然后 upgrade head。
    con = sqlite3.connect(db_b)
    cur = con.cursor()
    uid = cur.execute("SELECT id FROM users LIMIT 1").fetchone()[0]
    cur.execute(
        "INSERT INTO positions (user_id, symbol, side, quantity, entry_price, leverage, margin, "
        "status, opened_at, maintenance_margin_rate) VALUES (?, 'ENG', 'long', 100, 8.0, 1, 800, "
        "'open', '2026-06-01 00:00:00', 0.001)",
        (uid,),
    )
    cur.execute(
        "UPDATE alembic_version SET version_num = ?",
        (REV_BEFORE,),
    )
    con.commit()
    con.close()
    check(current_rev(db_b) == REV_BEFORE, "已把版本号回写成旧版（模拟重放现场）")
    code, out = alembic(db_b, "upgrade", "head")
    check(code == 0, "重放 upgrade head 成功", "" if code == 0 else out[-400:])
    check("已存在，跳过 ADD COLUMN" in out, "重放时跳过了加列（不会 DuplicateColumn）")
    got = dict(rates(db_b))
    check(got.get("ENG") == 0.001, "★ 重放**不覆盖**已存在行上的非 NULL 值（ENG 仍为 0.001）", str(got))
    check(got.get("MAT") == 0.005, "旧仓（原本 NULL）仍是 0.005", str(got))
    check(current_rev(db_b) == REV_HEAD, f"current = {REV_HEAD}")

    # =================================================================
    section("C · 列已存在（现场手工补列止血）→ upgrade head（**不能报 DuplicateColumn**）")
    db_c = tmp / "c_prepatched.db"
    alembic(db_c, "upgrade", REV_BEFORE)
    insert_legacy_position(db_c)
    con = sqlite3.connect(db_c)
    # 模拟“有人手工加列止血”：不加注释、类型也不同
    con.execute("ALTER TABLE positions ADD COLUMN maintenance_margin_rate REAL")
    con.commit()
    con.close()
    check("maintenance_margin_rate" in columns(db_c), "已在 c82a652c8311 基础上手工补了列")
    code, out = alembic(db_c, "upgrade", "head")
    check(code == 0, "★ upgrade head 未报错（跳过 ADD COLUMN）", "" if code == 0 else out[-500:])
    check("已存在，跳过 ADD COLUMN" in out, "日志明确说明跳过了加列")
    check(current_rev(db_c) == REV_HEAD, f"current 仍推进到 {REV_HEAD}")
    got = rates(db_c)
    check(got == [("MAT", 0.005)] if got else False, "手工补的列上 NULL 行也被回填", str(got))

    # =================================================================
    section("D · 可重放性：连续 upgrade head 两次 + downgrade/upgrade 循环")
    db_d = tmp / "d_replay.db"
    c1, _ = alembic(db_d, "upgrade", "head")
    c2, o2 = alembic(db_d, "upgrade", "head")  # 已在 head → 应为空操作
    check(c1 == 0 and c2 == 0, "连续两次 upgrade head 都成功")
    check(current_rev(db_d) == REV_HEAD, "current 稳定在 head")
    c3, _ = alembic(db_d, "downgrade", "-1")
    c4, _ = alembic(db_d, "upgrade", "head")
    check(c3 == 0 and c4 == 0, "downgrade -1 → upgrade head 往返成功")
    check("maintenance_margin_rate" in columns(db_d), "往返后列仍在")
    c5, o5 = alembic(db_d, "downgrade", "-1")
    c6, o6 = alembic(db_d, "downgrade", "-1")  # 列已不在，第二次 downgrade 也要安全
    check(c5 == 0 and c6 == 0, "连续两次 downgrade 都成功（列不存在时静默跳过）")

    # =================================================================
    section("E · 模型 ↔ 迁移链 是否同步（`alembic check`：应当“没有待生成的迁移”）")
    db_e = tmp / "e_check.db"
    alembic(db_e, "upgrade", "head")
    code, out = alembic(db_e, "check")
    check(
        code == 0 and "No new upgrade operations detected" in out,
        "alembic check：模型与库一致（无遗漏的迁移）",
        out.strip().split("\n")[-1] if out.strip() else "",
    )

    # =================================================================
    section("F · ★ 两条建表路径一致性（= tests/test_migration.py::test_same_columns 的独立复现）")
    # 为什么单独重做一遂（而直接跑 pytest 更简单）：
    #   本轮被要求**不跑 pytest**。但「模型改了、迁移没跟上」正是本次事故的类型，
    #   所以把那个断言用脚本形式独立重做一遂（不依赖测试框架）。
    db_f = tmp / "f_parity.db"
    alembic(db_f, "upgrade", "head")

    def cols_of(db: Path, table: str) -> dict:
        con = sqlite3.connect(db)
        try:
            return {
                row[1]: (str(row[2]).upper().replace(" ", ""), row[3] == 0, row[4])
                for row in con.execute(f"PRAGMA table_info({table})")
            }
        finally:
            con.close()

    # 路径 A：模型元数据直接建表
    db_create = tmp / "f_createall.db"
    sys.path.insert(0, str(BACKEND_ROOT))
    # ★★ 必须先导入全部模型模块！
    #   `Base.metadata` 只是个容器 —— 只有模型类被**导入**（从而向 metadata 注册表）后
    #   create_all 才知道要建什么。漏掉这些 import，create_all 会“成功”地建出 **0 张表**，
    #   然后后续的逐项比较会**全部空洞通过**（比直接报错危险得多 —— 本脚本自己踩到过）。
    import importlib  # noqa: E402

    _MODEL_MODULES = [
        "achievement", "audit", "channel", "director_application", "director_log",
        "event", "loan", "news", "order", "position", "rooftop", "settlement",
        "tick", "trade", "user",
    ]
    for _name in _MODEL_MODULES:
        importlib.import_module(f"app.models.{_name}")
    from app.core.database import Base  # noqa: E402
    from app.core.sqlite_compat import register_sqlite_type_hooks as _hooks  # noqa: E402

    _hooks()  # 与 env.py 同一套类型降级钩子，否则两边 DDL 必然不同
    from sqlalchemy import create_engine as _create_engine  # noqa: E402

    check(len(Base.metadata.tables) == 17, f"模型元数据已注册 17 张表（实际 {len(Base.metadata.tables)}）")
    engine = _create_engine(f"sqlite:///{db_create.as_posix()}")
    Base.metadata.create_all(engine)
    engine.dispose()

    # 表集合一致
    con = sqlite3.connect(db_f)
    mig_tables = {
        r[0]
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if r[0] != "alembic_version"
    }
    con.close()
    con = sqlite3.connect(db_create)
    all_tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    check(mig_tables == all_tables, f"两条路径表集合一致（{len(all_tables)} 张）", 
          f"迁移多 {mig_tables - all_tables}，模型多 {all_tables - mig_tables}" if mig_tables != all_tables else "")

    # positions 表的列逐项一致（含新列）
    a_cols = cols_of(db_create, "positions")
    b_cols = cols_of(db_f, "positions")
    check("maintenance_margin_rate" in b_cols, "迁移路径也有 maintenance_margin_rate 列")
    check(a_cols == b_cols, "positions 列定义逐项一致（名字/类型/可空/默认值）",
          "" if a_cols == b_cols else f"模型={a_cols}\n迁移={b_cols}")
    check(
        a_cols.get("maintenance_margin_rate") == b_cols.get("maintenance_margin_rate")
        == ("NUMERIC(8,6)", True, None),
        "新列定义 = (NUMERIC(8,6), nullable, 无默认)",
        str(b_cols.get("maintenance_margin_rate")),
    )

    # 全库所有表逐项比（任一表漂移都应暴露）
    # ⚠️ 先确认“两张路径都有表”，否则下面的循环会**空洞通过**（本脚本自己踩到过）
    check(len(all_tables) > 0 and len(mig_tables) > 0, "两条路径都确实建出了表（防止空洞比较）",
          f"create_all={len(all_tables)} 张 / 迁移={len(mig_tables)} 张")
    diffs = []
    for table in sorted(all_tables | mig_tables):
        if cols_of(db_create, table) != cols_of(db_f, table):
            diffs.append(table)
    check(not diffs, f"全部 {len(all_tables)} 张表的列定义逐项一致（无 schema 漂移）", str(diffs))

    # =================================================================
    print()
    print("=" * 90)
    failed = [label for ok, label in CHECKS if not ok]
    print(f"结论：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    for label in failed:
        print("  ❌ " + label)
    print("=" * 90)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
