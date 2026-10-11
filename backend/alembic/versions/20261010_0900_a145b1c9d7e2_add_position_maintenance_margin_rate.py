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

生产执行（Railway）
------------------------------------------------------------------
    railway run alembic upgrade head
"""

from __future__ import annotations

from typing import Sequence, Union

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
LEGACY_MAINTENANCE_MARGIN = "0.005"


def upgrade() -> None:
    """升级：加列 + 回填存量行。"""
    with op.batch_alter_table("positions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "maintenance_margin_rate",
                sa.Numeric(precision=8, scale=6),
                nullable=True,
                comment="开仓时锁定的维持保证金率（爆仓线）；NULL=改制前旧持仓，按 0.5%",
            )
        )

    # 回填：只动 NULL 的行（幂等：重复执行不会覆盖新仓自己锁定的值）
    # ★ 为什么用 `IS NULL` 而不是全表 UPDATE：
    #   本迁移在“已经跑过一段时间的库”上可能被重放（例如回滚后再升级），
    #   无条件 UPDATE 会把新开仓的门槛（如 0.001/0.0025）抹成 0.005 —— 那是数据损坏。
    op.execute(
        sa.text(
            "UPDATE positions SET maintenance_margin_rate = :rate "
            "WHERE maintenance_margin_rate IS NULL"
        ).bindparams(rate=LEGACY_MAINTENANCE_MARGIN)
    )


def downgrade() -> None:
    """回滚：把列去掉。

    ⚠️ 回滚会**丢失**每笔持仓锁定的门槛，
    退回后所有持仓都按 0.5% 判定 —— 这是可接受的：
    降级后代码里 position_maintenance_margin 的 NULL 分支就是 0.5%。
    """
    with op.batch_alter_table("positions", schema=None) as batch_op:
        batch_op.drop_column("maintenance_margin_rate")
