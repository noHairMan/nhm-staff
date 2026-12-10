"""models 组合行：groups 表一行一组合，行 → 记录转换（多组合改造）。

groups 是**配置表**（同 roles / llm_profiles），不在 db.REBUILD_TABLES 里——
结构版本对不上清运行数据时永不清它。新表靠 migrate() 的 create_all 兜出来，
老库升级零搬迁：消息/游标/轮次那四张运行表从第一天起就带 room 列。
"""

from __future__ import annotations

from sqlalchemy import Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db import Base, JsonList
from ..schemas import Group


class GroupRow(Base):
    """groups 表：一组合一行。组合名即房间名（主键，不可改——改了历史消息对不上号）。

    members 存角色名的引用列表（JsonList）：同一角色可以进任意多个组合，
    这里不设外键——成员允许悬空，取用侧统一按「成员 ∩ 现存角色」过滤。
    """

    __tablename__ = "groups"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    members: Mapped[list] = mapped_column(JsonList, nullable=False, server_default=text("'[]'"))
    note: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    updated: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))

    def to_group(self) -> Group:
        """行 → 记录。字段就四个，逐列平铺；JsonList 读出来已是 list[str]。"""
        return Group(name=self.name, members=list(self.members or []),
                     note=self.note or "", updated=self.updated or "")
