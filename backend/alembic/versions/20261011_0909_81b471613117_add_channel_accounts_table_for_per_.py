"""add channel_accounts table for per-channel wallet

新增 `channel_accounts` 表 —— 频道内的**独立钱包**（用户拍板的「两套钱包并行」）。

背景（为什么需要这张表）
------------------------------------------------------------------
在此之前，频道内的交易也读写 `users.balance`：进频道玩一轮，回大厅就发现
余额被频道里的事改了。而 Mode A（交易大厅）与频道是**两套并行的玩法**，
必须各有各的钱包：

    | 项       | Mode A          | 频道内                          |
    |----------|-----------------|---------------------------------|
    | 余额来源 | users.balance   | channel_accounts.balance        |
    | 持仓筛选 | channel_id NULL | channel_id = 该频道              |
    | 初始资金 | 100,000 固定    | channels.initial_fund（导演可改）|

本次迁移做了什么
------------------------------------------------------------------
**只做一件事：建 `channel_accounts` 表**（含 2 个外键、1 个复合唯一约束、2 个索引）。

★★ 关于需求里提到的另外两件事，本迁移**刻意不做**（原因如下，不是漏了）
------------------------------------------------------------------
1) **不再加 `channels.initial_fund` 列**
   该列**已经存在**：它在首个迁移 `20261007_1033_77075789f34f_initial_schema.py`
   里就已建立（`sa.Column('initial_fund', sa.Numeric(precision=18, scale=4),
   server_default=sa.text('(100000)'), nullable=False)`）。
   再 `ADD COLUMN` 会直接 `DuplicateColumn` 报错 —— 部署必挂在一个“本来该没事”的迁移上。
   （可用 `alembic upgrade --sql | grep initial_fund` 复核。）

2) **没有任何回填 UPDATE**
   本迁移**不新增可空列**，因此没有「存量行需要补值」这回事：
   · 新表 `channel_accounts` 为空表，没有存量行；
   · `channels.initial_fund` 是 `NOT NULL`，不可能有 NULL 行需要回填。
   所以「回填 `WHERE initial_fund IS NULL`」在这里是**空操作**。

   ★ 这一点值得单独说明：**没有 `op.execute` 就天然没有 `$1::VARCHAR` 那类事故**。
     上一次 `a145b1c9d7e2` 回填 numeric 列时用字符串参数绑定，编译成了
     `... = $1::VARCHAR`，在 PostgreSQL 上直接失败（SQLite 因为是动态类型，一直没暴露）。
     本迁移一条 `op.execute` 都没有，因此那类风险为零。

⚠️ 历史与数据说明
------------------------------------------------------------------
· 旧频道数据（`positions` / `orders` / `trades` / `settlements` 里
  `channel_id IS NOT NULL` 的行）是**按旧语义**产生的（当时用的是全局钱包），
  与本迁移不兼容。它们的清理**不在这里做**，而是交给
  `python -m scripts.reset_channel_data`（可二次确认 / `--force`）。
  ★ 为什么不放在迁移里：迁移要能"无论何时重放都得到同一结果"，
    而"删数据"是不可重放的破坏性操作，混进迁移会让 `upgrade` 变得危险。
· `downgrade()` **会丢数据**：它删掉整张表。这是可接受的 ——
  回滚意味着退回「频道共用全局钱包」的旧代码，那时这张表本就无人使用。

关于幂等（可安全重放）
------------------------------------------------------------------
`ADD TABLE` 没有「IF NOT EXISTS」的标准写法（`op.create_table` 也不支持），
因此与 `a145b1c9d7e2` 用**同一套做法**：先反射判断表/索引是否已存在，
已存在则跳过（并打印），不存在才建。
· 有人手工建过表（现场止血）→ 不会 `DuplicateTable`；
· 本迁移被重放（回滚后再升级）→ 不会报错；
· 索引各自独立判断 → 手工建的表也能被补齐索引。

★ 也**兼容 `alembic upgrade --sql`（离线生成 SQL）**：离线时无法反射数据库，
  存在性判断退化为「按不存在生成 CREATE」——这正是 `--sql` 模式的用途
  （先审阅 SQL 再上线，由人工确认）。⚠️ 不要用 `op.get_context().as_sql` 之外
  的方式绕开这一点：离线模式下直接 `sa.inspect(op.get_bind())` 会抛
  `NoInspectionAvailable`（a145 踩过这个坑，会让 `--sql` 完全用不了）。

本地验证（不需要 PostgreSQL）
------------------------------------------------------------------
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic downgrade -1
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head   # 幂等

生产执行（Railway）
------------------------------------------------------------------
    railway run alembic upgrade head
    railway run python -m scripts.reset_channel_data --force
"""

# --------------------------------------------------------------------------
# 生成后由 scripts/gen_migration.py 做的规范化（可审计）：
#   · N3 修正 2 处 `sa.text('(CURRENT_TIMESTAMP)')` → `sa.func.now()`
#     （PG 得到 now()，SQLite 得到 CURRENT_TIMESTAMP，两边都合法）
# --------------------------------------------------------------------------

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '81b471613117'
down_revision: Union[str, None] = 'a145b1c9d7e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# ===========================================================================
# 存在性判断（幂等守卫，与 a145b1c9d7e2 同一套做法）
# ===========================================================================
def _table_exists(table_name: str) -> "bool | None":
    """目标库里是否已经有这张表。**返回 None 表示“当前模式下无法判断”**。

    :return: True 已存在 / False 不存在 / None 离线模式（`--sql`）无法反射

    ★ 为什么返回三态而不是 bool：
      `alembic upgrade --sql` 只生成 SQL、不连库，此时 `op.get_bind()` 是
      `MockConnection`，`sa.inspect()` 会抛 `NoInspectionAvailable`。
      把「无法判断」和「不存在」混为一谈，会让离线模式**整个用不了**。
    """
    if op.get_context().as_sql:
        return None
    inspector = sa.inspect(op.get_bind())
    return table_name in inspector.get_table_names()


def _index_exists(table_name: str, index_name: str) -> "bool | None":
    """目标表上是否已经有这个索引。语义与 `_table_exists` 一致（三态）。"""
    if op.get_context().as_sql:
        return None
    inspector = sa.inspect(op.get_bind())
    return any(index["name"] == index_name for index in inspector.get_indexes(table_name))


def _report(step: str, exists: "bool | None") -> None:
    """打印「跳过 / 创建 / 离线」三种情况，让日志能自证做了哪一步。"""
    if exists is None:
        print(f"[81b471613117] 离线模式（--sql）：无法反射数据库，按“不存在”生成 {step}。")
    elif exists:
        print(f"[81b471613117] {step} 已存在，跳过。")


def upgrade() -> None:
    """升级：建 `channel_accounts` 表（可安全重放，兼容 `--sql` 离线模式）。

    ★ 本函数**没有任何 `op.execute`** —— 因此不存在「字符串参数被推断成 VARCHAR、
      写不进 numeric 列」那类只在 PostgreSQL 上炸的问题（a145 的教训）。
    """
    table_exists = _table_exists("channel_accounts")
    _report("channel_accounts 表", table_exists)

    # ---- 1. 建表（仅在不存在时）----
    if table_exists is not True:
        op.create_table(
            'channel_accounts',
            sa.Column('user_id', sa.BigInteger(), nullable=False, comment='用户 ID'),
            sa.Column('channel_id', sa.BigInteger(), nullable=False, comment='频道 ID'),
            sa.Column(
                'balance',
                sa.Numeric(precision=18, scale=4),
                nullable=False,
                comment='频道内余额（初始值 = 频道的 initial_fund；再次进入不重置）',
            ),
            sa.Column(
                'frozen',
                sa.Boolean(),
                server_default=sa.text('(false)'),
                nullable=False,
                comment='是否冻结（仅展示/会话状态，不禁止交易；当前无写入方，预留）',
            ),
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键'),
            sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False, comment='创建时间'),
            sa.Column('updated_at', sa.DateTime(), server_default=sa.func.now(), nullable=False, comment='更新时间'),
            sa.ForeignKeyConstraint(
                ['channel_id'], ['channels.id'],
                name=op.f('fk_channel_accounts_channel_id_channels'), ondelete='CASCADE',
            ),
            sa.ForeignKeyConstraint(
                ['user_id'], ['users.id'],
                name=op.f('fk_channel_accounts_user_id_users'), ondelete='CASCADE',
            ),
            sa.PrimaryKeyConstraint('id', name=op.f('pk_channel_accounts')),
            # 同一个用户在同一个频道里只会有一个钱包 —— 这是「幂等加入」的基础
            # （ensure_channel_account 靠它做 INSERT ... ON CONFLICT）
            sa.UniqueConstraint('user_id', 'channel_id', name='uq_channel_accounts_user_id'),
            comment='频道账户表（频道内独立钱包，与 users.balance 完全隔离）',
        )

    # ---- 2. 建索引（逐条独立判断：手工建过表的情况也能补齐索引）----
    #
    # ⚠️ 关于 ix_channel_accounts_user_id 的冗余性（如实记录，不擅自删）：
    #   上面的 UNIQUE(user_id, channel_id) 在 PostgreSQL 上会创建一个
    #   (user_id, channel_id) 的唯一 B-tree 索引，**其最左列就是 user_id** ——
    #   因此 `WHERE user_id = ?` 本来就能用上它，这个单列索引在技术上**冗余**。
    #   但它是需求方 DDL 明确要求的（idx_channel_accounts_user），
    #   故保留并在此标注；若将来想省掉这点写入开销，删掉这一个索引即可。
    for index_name, column in (
        ('ix_channel_accounts_user_id', 'user_id'),
        ('ix_channel_accounts_channel_id', 'channel_id'),
    ):
        index_exists = _index_exists("channel_accounts", index_name)
        _report(f"索引 {index_name}", index_exists)
        if index_exists is not True:
            with op.batch_alter_table('channel_accounts', schema=None) as batch_op:
                batch_op.create_index(batch_op.f(index_name), [column], unique=False)

    # ---- 3. 没有回填步骤（见文件头「刻意不做」第 2 条）----


def downgrade() -> None:
    """回滚：删索引 + 删表（可安全重放，兼容 `--sql` 离线模式）。

    ⚠️ 会**丢失全部频道余额**（整张表被删）。这可以接受 ——
    回滚意味着退回「频道共用全局钱包」的旧代码，那时这张表本就无人读。
    """
    table_exists = _table_exists("channel_accounts")
    if table_exists is None:
        print("[81b471613117] 离线模式（--sql）：无法反射数据库，按“表存在”生成 DROP。")
    elif not table_exists:
        print("[81b471613117] channel_accounts 表不存在，跳过回滚。")
        return

    for index_name in ('ix_channel_accounts_user_id', 'ix_channel_accounts_channel_id'):
        index_exists = _index_exists("channel_accounts", index_name)
        if index_exists is None or index_exists:
            with op.batch_alter_table('channel_accounts', schema=None) as batch_op:
                batch_op.drop_index(batch_op.f(index_name))

    op.drop_table('channel_accounts')
