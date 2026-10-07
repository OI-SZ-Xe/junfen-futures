## 文件路径: backend/alembic/script.py.mako
## 用途: Alembic 迁移脚本模板 —— 生成迁移时，Mako 会把 ${...} 占位符替换成实际值。
##
## ⚠️ 本文件里写模板注释必须用 Mako 注释语法 `##`，**不能**用 Python 的 `#`。
##    因为 Mako 会把 docstring 之前的所有内容**原样输出**到生成的迁移文件里，
##    用 `#` 写的话，这些模板注释会污染每个生成的迁移（实测踩到：
##    生成的迁移文件第 1 行写着“文件路径: backend/alembic/script.py.mako”）。
##
## 模板对生成文件做的定制：
##   1) 提醒 autogenerate 的结果需要人工复核（类型收窄/重命名/约束改名可能推断错）
##   2) 提醒 downgrade 未必能恢复数据（删列/删表类迁移只能恢复结构）
##   3) 给出「本地无 PostgreSQL 时用 SQLite 验证」与「Railway 上执行」的具体命令
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}

注意：本文件由 `alembic revision --autogenerate` 生成，提交前请人工复核：
  - autogenerate 依据「模型元数据 与 数据库现状」的差异推断，
    对列类型收窄、字段重命名、约束改名等场景可能推断错误；
  - 涉及删除列或表的迁移，downgrade() 通常无法真正恢复数据；
  - 需要回填/拆分数据的迁移请手写在 upgrade() 内，并保证可重复执行。

本地验证（不需要安装 PostgreSQL）：
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head
    ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic downgrade -1

生产执行（Railway）：
    railway run alembic upgrade head
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

# revision identifiers, used by Alembic.
revision: str = ${repr(up_revision)}
down_revision: Union[str, None] = ${repr(down_revision)}
branch_labels: Union[str, Sequence[str], None] = ${repr(branch_labels)}
depends_on: Union[str, Sequence[str], None] = ${repr(depends_on)}


def upgrade() -> None:
    """升级：把数据库从上一版推进到本版。"""
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    """回滚：把数据库退回上一版。

    本函数应是 upgrade() 的严格逆操作。
    若 upgrade() 删除了列或表，回滚后只能恢复结构，原数据无法找回。
    """
    ${downgrades if downgrades else "pass"}
