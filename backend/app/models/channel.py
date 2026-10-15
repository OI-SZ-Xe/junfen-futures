# 文件路径: backend/app/models/channel.py
# 用途: channels 表（频道）+ channel_members 表（频道成员）+ channel_accounts 表（频道钱包）。
#
# 设计说明
# ------------------------------------------------------------------
# - 频道是 Mode B / Mode C 的广播单元：一个导演带若干玩家。
# - channel_members 使用**复合主键** (channel_id, user_id)：
#   同一个人在同一频道内只会有一条成员记录，天然防重复加入。
#   因此它**不继承** IdMixin（复合主键表没有单列自增 id）。
# - channel_members.role 只有 trader / spectator（设计文档 11.7），
#   导演身份记在 channels.director_id，不作为成员记录。
# - channel_accounts 是频道内的**独立钱包**（与 users.balance 完全并行）。
#   详见该类 docstring。

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import (
    INITIAL_BALANCE,
    Base,
    ChannelMemberRole,
    ChannelMode,
    ChannelStatus,
    CreatedAtMixin,
    IdMixin,
    TimestampMixin,
    string_enum,
)


class Channel(IdMixin, CreatedAtMixin, Base):
    """频道表（设计文档 5.2.2 / 11.1 频道模型）。"""

    __tablename__ = "channels"
    __table_args__ = {"comment": "频道表（Mode B / Mode C 广播单元）"}

    # 导演：删除导演账号时保留频道历史，故用 SET NULL 而不是 CASCADE
    director_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属导演用户 ID",
    )

    name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="频道名称",
    )

    # A / B / C（DDL 为 CHAR(1)）
    mode: Mapped[ChannelMode] = mapped_column(
        string_enum(ChannelMode, length=1, name="channel_mode"),
        nullable=False,
        comment="模式：A 随机 / B 半自动 / C 全手动",
    )

    # 邀请码：玩家凭此加入频道（设计文档 11.3），8 位、全局唯一
    invite_code: Mapped[str] = mapped_column(
        String(8),
        nullable=False,
        unique=True,
        index=True,
        comment="邀请码（玩家凭此加入）",
    )

    # waiting / running / paused / ended（设计文档 11.4）
    status: Mapped[ChannelStatus] = mapped_column(
        string_enum(ChannelStatus, length=16, name="channel_status"),
        nullable=False,
        default=ChannelStatus.WAITING,
        server_default=text("'waiting'"),
        index=True,
        comment="状态：waiting / running / paused / ended",
    )

    # 频道初始资金：新进玩家按此金额发钱（设计与用户初始资金同为 100000）
    initial_fund: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=INITIAL_BALANCE,
        server_default=text("100000"),
        comment="频道初始资金",
    )

    # 导演脚本时间轴（设计文档 12.6 脚本时间轴），自由结构，故用 JSONB。
    # ⚠️ JSONB 不会追踪「原地修改」：要改内容请整体重新赋值，
    #    例如 channel.script = {...}，而不是 channel.script["k"] = v。
    script: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="导演脚本时间轴（JSON）",
    )

    # ★★ 【剧本库】可复用的「一键剧本」（2026-10-15，拍摄效率）。
    #
    #   结构（一个数组，支持同一频道存多个剧本）：
    #     {"version": 1,
    #      "items": [{"name": "朋友爆仓转学", "description": "...",
    #                 "steps": [{"delay_s": 0, "action": "set_price",
    #                            "symbol": "MAT", "value": 6.5}, ...]}, ...]}
    #   实际读写全部经 `services/director_script.py`（口径只在一处）。
    #
    # ⚠️⚠️ 与上面 `script` 列的关系（**请先读完再动手**）
    #   两列名字很像，但用途不同，**不是同一个量的两套口径**：
    #     · `script`  —— 设计文档 12.6 的「**单条**时间轴」占位列，
    #                    从建库起就**没有任何读写方**（全仓零引用，只出现在
    #                    模型/迁移/文档里）。它是“预留但未实现”的遗留物。
    #     · `scripts` —— 本列，**剧本库**（多个具名剧本，可反复运行）。
    #   本条注释就是为了防止将来有人看到两列而随手合并/删除：
    #     要清理 `script`，请**另开一条裁定**（会动 DDL 与 docs/02），
    #     不要在实现脚本功能时“顺手”改掉它 —— 那会让回滚变得不可能。
    #
    # ⚠️ 同样是 JSONB：改内容必须整体重新赋值（`channel.scripts = {...}`）。
    scripts: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="可复用剧本库（多个具名剧本，JSON 数组）",
    )

    ended_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
        comment="频道结束时间",
    )


class ChannelMember(Base):
    """频道成员表（设计文档 5.2.3 / 11.7 玩家权限）。

    复合主键 (channel_id, user_id)：同一玩家在同一频道内只有一条记录。
    复合主键本身已对 channel_id 建立索引（主键索引最左列），
    因此只需为 user_id 额外建索引（对应 DDL 的 idx_channel_members_user）。
    """

    __tablename__ = "channel_members"
    __table_args__ = {"comment": "频道成员表（复合主键）"}

    channel_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="CASCADE"),
        primary_key=True,
        comment="频道 ID（主键之一）",
    )

    # 玩家的成员记录会随账号删除而清理；频道删除时同样级联清理
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="用户 ID（主键之一）",
    )

    # trader / spectator（设计文档 11.7：交易者与观察者两种角色）
    role: Mapped[ChannelMemberRole] = mapped_column(
        string_enum(ChannelMemberRole, length=16, name="channel_member_role"),
        nullable=False,
        default=ChannelMemberRole.TRADER,
        server_default=text("'trader'"),
        comment="成员角色：trader 交易者 / spectator 观察者",
    )

    joined_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="加入时间",
    )

    # ---------- 便捷属性（不落库） ----------
    @property
    def can_trade(self) -> bool:
        """观察者不可交易（设计文档 11.7）。"""
        return self.role == ChannelMemberRole.TRADER


class ChannelAccount(IdMixin, TimestampMixin, Base):
    """频道账户表 —— 频道内的**独立钱包**（用户拍板的「两套钱包并行」）。

    ★★ 为什么需要这张表（核心设计）
      Mode A（交易大厅，channel_id = NULL）与频道内是**两套完全并行的钱包**：

        | 项       | Mode A          | 频道内                        |
        |----------|-----------------|-------------------------------|
        | 余额来源 | users.balance   | channel_accounts.balance      |
        | 持仓筛选 | channel_id NULL | channel_id = 该频道            |
        | 初始资金 | 100,000 固定    | channels.initial_fund（导演可改）|

      进入频道后，Mode A 的余额与持仓**完全不受影响**，反之亦然（D3：不可互转）。
      这样拍摄时同一个人可以在两个场地并行演两条线，互不干扰。

    ★ 为什么权限设计不用 surrogate 主键 + 复合 UNIQUE
      与 channel_members 的复合主键不同，本表带一个自增 id 并另加
      UNIQUE(user_id, channel_id)。这两种做法在本项目都需要成立：
        · 复合主键表（channel_members）无法被单列外键引用；
        · 本表将来可能被别的表引用（如频道内成交要对账到钱包），
          所以需要一个单列主键。
      ⚠️ 约束名字用的是项目统一的命名规范（`uq_<表>_<首列>`），
         不写死随机名 —— 否则后续迁移很难 drop/alter（见 core/database.py 的说明）。

    ★ 关于 `balance` 的精度与「不允许负数」
      精度与 users.balance 完全一致（Numeric(18,4)）——
      两边是同一套业务，精度不同会让「同一个数在两个钱包里显示得不一样」。
      ⚠️ 本列**没有**数据库级 CHECK (balance >= 0)：
         与 users.balance 保持一致（余额可能被贷款/爆仓流程短暂写成负数，
         由 services 层保证不出现负值），若在这里单独加 CHECK，
         会出现「两个钱包一个有不变量一个没有」的不一致。

    ★ 关于 `frozen`
      与 users.frozen 同义（见 models/user.py 文件头与 docs/08 A122）：
      它是**纯展示/会话状态**，**不阻止交易**；真正的门是 users.banned。
      ⚠️ 实话实说：**当前没有任何代码写这一列** —— 它是按需求方的 DDL 预留的。
         若将来不做「频道内的断线冻结展示」，这一列可以删（需另开迁移）。
    """

    __tablename__ = "channel_accounts"
    __table_args__ = (
        # 同一个用户在同一个频道里只会有一个钱包（= 幂等加入的基础）
        UniqueConstraint("user_id", "channel_id", name="uq_channel_accounts_user_id"),
        {"comment": "频道账户表（频道内独立钱包，与 users.balance 完全隔离）"},
    )

    # 用户或频道被删除时，钱包一并清理（它没有独立留存价值 ——
    # 与 settlements/trades 不同，那些是玩家的历史战绩，刻意用 SET NULL 保留）
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="用户 ID",
    )

    channel_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("channels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="频道 ID",
    )

    # 频道内余额。初始值 = channels.initial_fund（加入频道时由
    # services/wallet.ensure_channel_account 创建并写入）。
    # ⚠️ 一旦创建，**再次进入频道不会重置**（D4：存档制）——
    #    所以这里没有 server_default：余额必须显式写入，不允许“默认 10 万”这种隐式行为。
    balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="频道内余额（初始值 = 频道的 initial_fund；再次进入不重置）",
    )

    frozen: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="是否冻结（仅展示/会话状态，不禁止交易；当前无写入方，预留）",
    )

