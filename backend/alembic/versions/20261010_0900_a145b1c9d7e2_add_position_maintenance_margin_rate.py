"""add positions.maintenance_margin_rate

把「维持保证金率（爆仓线）」从全局固定 0.5% 改成**按杠杆分档、开仓时锁定**（A145）。

背景（为什么必须加这一列，而不是在强平时按当前规则现算）
------------------------------------------------------------------
门槛要看开仓时的杠杆并按档取值（当时的表：1~10 → 1.00% / 11~100 → 0.75% /
101~1000 → 0.50%；**后来已下调**，见下方「历史留存说明」）。
如果强平时按“当前规则”现算，那么**任何一次规则调整都会回头改变已持仓玩家的爆仓线** ——
规则一改，低杠杆老仓就会当场从“安全”变成“已被击穿”。
玩家的风险应当在开仓那一刻定死。因此把门槛写进持仓，跟随这一笔一辈子。

本次迁移做了什么
------------------------------------------------------------------
1) 加列 `positions.maintenance_margin_rate`（Numeric(8,6)，**可空**）
2) 把**存量行回填为 0.005**（改制前生效的旧规则值）
   → 保证「已有持仓不因新规则变化」是**写在数据里的事实**，
     而不是依赖“NULL 就当 0.5%”这种口头约定。

⚠️ 历史留存说明（本文件正文保持当时原样，不随后来调参而改写）
------------------------------------------------------------------
本迁移创建时，分档表是 1~10 倍 1.00% / 11~100 倍 0.75% / 101~1000 倍 0.50%；
**随后**用户拍板「方案 A：低杠杆更宽松」，分档表改为
**1~10 倍 0.10% / 11~100 倍 0.25% / 101~1000 倍 0.50%**（见 docs/08 A146b）。

★ 为什么**不改写**本文件里的数值：
  迁移必须“无论何时重放都得到同一结果”。改迁移里的字面值会让
  「已经跑过本迁移的库」与「新库」产生不同历史，而**回填值 0.005 本来就该保持**
  （旧持仓的爆仓线就是当时的 0.5%，不能因为后来调参而变）。
  分档**值**只在 `core/config.py` 里维护，不放在迁移里。
★ 也不需要新增迁移：本列是**可空**的，且新仓由代码显式写入当前档位值 ——
  调参不涉及表结构变更。

关于 NULL 的语义（为什么列是可空的）
------------------------------------------------------------------
新代码把 NULL 一律按 0.5% 处理（services.position.position_maintenance_margin），
因此即便某行没被回填（或有人手工 INSERT）也不会算错，只会退化为旧行为。
生产库里正常不会出现 NULL：回填后由两条建仓路径（place_order / fill_limit_order）显式赋值。

本地验证（不需要 PostgreSQL）
------------------------------------------------------------------
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic downgrade -1

★ 本迁移**可安全重放**：若目标库已经有该列（例如现场为止血手工补过列），
  ADD COLUMN 会被跳过而不是报 DuplicateColumn；回填 UPDATE 仍会执行（只动 NULL 行）。
★ 也**兼容 `alembic upgrade --sql`（离线生成 SQL）**：离线时无法反射数据库，
  存在性判断退化为“按列不存在生成 ADD COLUMN”（可用人工审阅后再执行）。

生产执行（Railway）
------------------------------------------------------------------
    railway run alembic upgrade head
"""

from __future__ import annotations

from typing import Sequence, Union

# 标准库（按项目习惯放在最前）
import re
from decimal import Decimal

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a145b1c9d7e2"
down_revision: Union[str, None] = "c82a652c8311"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 改制前的旧规则值（= settings.MAINTENANCE_MARGIN 的默认值）。
# ⚠️ 这里刻意**写死数值**而不是 import settings：
#    迁移必须“无论将来配置怎么改，重放同一版本都得到同一结果”，
#    否则同一条迁移在不同时间/环境跑出来的数据会不一样。
#
# ⚠️ 用 Decimal 而不是 str：它会被**直接写成 SQL 数字字面量**（见 _backfill_sql），
#    详见 _backfill_sql 的 docstring（那里记录了生产上真实炸过的一次）。
LEGACY_MAINTENANCE_MARGIN = Decimal("0.005")

#: 允许出现在 SQL 字面量里的形态：可选负号 + 数字 + 可选小数点 + 数字
#: （用于保证拼进 SQL 的确实是**纯十进制字面量**，而不是 '0.005' 这种带引号的东西）
_DECIMAL_LITERAL = re.compile(r"^-?\d+(\.\d+)?$")


def _backfill_sql() -> str:
    """生成回填 SQL（**数字直写**，不做参数绑定）。

    ★★★ 为什么不能用参数绑定（这是生产上真实炸过的一次）
      原写法是：

          op.execute(
              sa.text("UPDATE positions SET maintenance_margin_rate = :rate "
                      "WHERE maintenance_margin_rate IS NULL")
              .bindparams(rate="0.005")          # ← 传的是**字符串**
          )

      · **SQLite 下完全正常** —— SQLite 是**动态类型**，字符串塞进 NUMERIC 列不报错，
        所以本地/测试全绿（本项目所有迁移验证都跑在 SQLite 上，因此它漏过了）；
      · **PostgreSQL + asyncpg 下直接失败**：

          column "maintenance_margin_rate" is of type numeric
          but expression is of type character varying
          [SQL: UPDATE positions SET maintenance_margin_rate = $1::VARCHAR WHERE ...]
          [parameters: ('0.005',)]

      机制：asyncpg 是**二进制协议**驱动，它按 **Python 值的类型** 推断参数类型 ——
      `str` → `VARCHAR` → PG 拒绝把 VARCHAR 写进 numeric 列。
      （也就是说：这里的类型推断**不看列定义**，只看你传进去的 Python 对象。）

    ★ 三种写法的实际编译结果（用 asyncpg 方言编译验证过）
        旧（字符串参数）：  ... = $1::VARCHAR        ← 生产上报错的就是它
        B（显式类型参数）： ... = $1::NUMERIC(8, 6)  ← 正确，但要多写 bindparam/Decimal
        A（**本文件采用**）： ... = 0.005              ← 正确，且没有参数

    ★ 为什么“直写”更安全
      数字字面量的类型由 **SQL 词法**决定（0.005 就是 numeric），
      不存在任何推断环节，也不可能被驱动行为的变化影响。

    ★ 为什么直写不会引入注入风险
      这里内联的是**模块级常量**，不是用户输入。但为了防住“将来有人把常量改成
      字符串/表达式”这种退化，下面用正则校验渲染结果必须是**纯十进制字面量**；
      不合规就当场抛错（迁移宁可起不来，也不要写出可疑或语法错误的 SQL）。
    """
    rendered = format(LEGACY_MAINTENANCE_MARGIN, "f")  # Decimal → "0.005"（不用科学计数法）
    if not _DECIMAL_LITERAL.match(rendered):
        raise ValueError(
            f"回填值的渲染结果 {rendered!r} 不是纯十进制字面量，拒绝拼进 SQL。\n"
            "请把 LEGACY_MAINTENANCE_MARGIN 改回数字（Decimal 或数字字面量），"
            "不要用字符串 —— 字符串会被驱动当作文本类型，在 PostgreSQL 上写不进 numeric 列。"
        )
    return (
        f"UPDATE positions SET maintenance_margin_rate = {rendered} "
        "WHERE maintenance_margin_rate IS NULL"
    )


def _column_exists(table_name: str, column_name: str) -> "bool | None":
    """目标库里是否已经有这一列。**返回 None 表示“当前模式下无法判断”**。

    ★★ 为什么要这个判断（生产现场真实会撞到）
      当某个环境已经因为「代码引用了不存在的列 → 所有 positions 查询 500」
      而被**手工补过列**（人工加一列先止血），或本迁移在上一个环境已跑过，
      而 `alembic version` 表还停在 c82a652c8311 时，
      直接 `ADD COLUMN` 会抛：
        DuplicateColumn: column "maintenance_margin_rate" of relation "positions" already exists
      → 部署直接失败，而且失败点在一个“本来该没事”的迁移上（最难排查）。

    ★★ 为什么要处理“无法判断”（这是我加守卫时引入过的真实回归）
      `alembic upgrade --sql`（离线模式：只生成 SQL、不连库）下，
      `op.get_bind()` 给的是一个 `MockConnection`，**不支持反射** ——
      直接 `sa.inspect()` 会抛：
        NoInspectionAvailable: No inspection system is available for object of type MockConnection
      也就是说：加了守卫却不管离线模式，会让 `--sql` **完全用不了**
      （而 “先看一遍 SQL 再上线” 是发布前的常规动作）。
      所以离线时返回 None（= 按“列不存在”生成规范的 ADD COLUMN），
      由人工审阅生成的 SQL —— 这正是 `--sql` 模式存在的意义。

    ★ 已存在的列**不**被改写：只跳 ADD COLUMN，
      下面的回填 UPDATE 照常执行（它只改 NULL 行，对已手工写入的值不构成风险）。

    ★ 用 alembic 官方推荐的 inspector 写法，PostgreSQL 与 SQLite 都适用。
    """
    # 离线模式（alembic upgrade --sql）：没有真实连接，无法反射
    if op.get_context().as_sql:
        return None
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    return any(col["name"] == column_name for col in inspector.get_columns(table_name))


def upgrade() -> None:
    """升级：加列 + 回填存量行（可安全重放，兼容 `--sql` 离线模式）。"""
    # ---- 1. 加列（带存在性判断，可安全重放）----
    exists = _column_exists("positions", "maintenance_margin_rate")
    if exists is None:
        print(
            "[a145] 离线模式（--sql）：无法反射数据库，按“列不存在”生成 ADD COLUMN。"
            "若目标库已有该列，请手工删除生成的 ADD COLUMN 后再执行。"
        )
    elif exists:
        print(
            "[a145] positions.maintenance_margin_rate 已存在，跳过 ADD COLUMN"
            "（下面仍会执行回填补齐 NULL 行）"
        )
    if exists is not True:
        with op.batch_alter_table("positions", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "maintenance_margin_rate",
                    sa.Numeric(precision=8, scale=6),
                    nullable=True,
                    comment="开仓时锁定的维持保证金率（爆仓线）；NULL=改制前旧持仓，按 0.5%",
                )
            )

    # ---- 2. 回填：只动 NULL 的行（幂等：重复执行不会覆盖新仓自己锁定的值）----
    # ★ 为什么用 `IS NULL` 而不是全表 UPDATE：
    #   本迁移在“已经跑过一段时间的库”上可能被重放（例如回滚后再升级），
    #   无条件 UPDATE 会把新开仓的门槛（如 0.001/0.0025）抹成 0.005 —— 那是数据损坏。
    #
    # ★★ 回填语句由 _backfill_sql() 生成：数字**直写**进 SQL，**不做参数绑定**。
    #    原因见该函数 docstring（字符串参数在 PostgreSQL 上会被推断成 VARCHAR 而写不进 numeric 列，
    #    而 SQLite 因为是动态类型所以一直没暴露）。
    op.execute(_backfill_sql())


def downgrade() -> None:
    """回滚：把列去掉（列不存在时静默跳过，兼容 `--sql` 离线模式）。

    ⚠️ 回滚会**丢失**每笔持仓锁定的门槛，
    退回后所有持仓都按 0.5% 判定 —— 这是可接受的：
    降级后代码里 position_maintenance_margin 的 NULL 分支就是 0.5%。
    """
    exists = _column_exists("positions", "maintenance_margin_rate")
    if exists is False:
        print("[a145] positions.maintenance_margin_rate 不存在，跳过 DROP COLUMN")
        return
    with op.batch_alter_table("positions", schema=None) as batch_op:
        batch_op.drop_column("maintenance_margin_rate")
