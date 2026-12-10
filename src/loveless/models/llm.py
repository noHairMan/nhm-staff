"""models 大模型配置行：llm_profiles 表（配置表，REBUILD_TABLES 不含它）与 to_profile（自 models.py 拆出，M3）。"""

from __future__ import annotations

from sqlalchemy import Boolean, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db import Base
from ..schemas import LLMProfile

class LLMProfileRow(Base):
    """llm_profiles 表：系统级大模型配置，一行一条（可以有多条），schemas.LLMProfile 的落点。

    和 roles / meta 一样属于**配置**：REBUILD_TABLES 不含它，schema 版本对不上清空
    运行数据表时它原样保留。name 唯一；is_default 全库至多一条为真，由 settings 的写入口
    在同一事务里维护（先清后设），这里不靠数据库约束。
    """

    __tablename__ = "llm_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True, server_default=text("''"))
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("0"))
    model: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    effort: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    base_url: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    auth_token: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    api_key: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    updated: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))

    def to_profile(self) -> LLMProfile:
        return LLMProfile(id=self.id, name=self.name or "", is_default=bool(self.is_default),
                          model=self.model or "", effort=self.effort or "",
                          base_url=self.base_url or "", auth_token=self.auth_token or "",
                          api_key=self.api_key or "", updated=self.updated or "")
