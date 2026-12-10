"""models 角色行：roles 表一行一角色，to_role 读时兜底策略与 role_values 列值出口（自 models.py 拆出，M3）。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Boolean, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db import Base, JsonList
from ..schemas import (SECRET_FIELDS, DEFAULT_PERMISSION_MODE, DEFAULT_WAKE_ON, Role,
                       RoleBase)

# ---------------------------------------------------------------- 角色包


class RoleRow(Base):
    """roles 表：一角色一行。列名与 schemas.RoleBase 的字段名一一对应（有测试盯着）。

    列上的 DEFAULT 全是空串/0/1，只为让老库结构对得上；真正的默认值以 Role 为准。
    model / effort 的空串是**有语义的**（= 跟随所选大模型配置，见 settings.effective_llm），
    不再在读时补默认——worker 拼参数用的是解析后的 effective 值，永远非空。
    """

    __tablename__ = "roles"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    prompt: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    goal: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    backstory: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    model: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    effort: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    permission_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    allowed_tools: Mapped[list] = mapped_column(JsonList, nullable=False, server_default=text("''"))
    mcp_config: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    plugin_dirs: Mapped[list] = mapped_column(JsonList, nullable=False, server_default=text("''"))
    auto_start: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("1"))
    wake_on: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    max_turns: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    memory: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    base_url: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    auth_token: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    api_key: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    llm_profile_id: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))

    # 空串要回落成默认值的列。老库被 ALTER 补出来的列全是 ''，permission_mode / wake_on
    # 的空串没有语义，直接拿去拼 `--permission-mode ""` 会把 claude 打懵（历史上真漏过
    # model 这一个）。model / effort 的空串 = 跟随系统，**不在**这里兜底——
    # 默认值本身住在 schemas/config，这里只引用常量，不再抄第二份字面量。
    _EMPTY_FALLBACK = {
        "permission_mode": lambda: DEFAULT_PERMISSION_MODE,
        "wake_on": lambda: DEFAULT_WAKE_ON,
    }

    def to_role(self) -> Role:
        """行 → 记录。**遍历模型字段**而不是逐列手写：加字段时漏了列会当场炸，
        而不是像手写映射那样安静地把新列的值丢掉。
        """
        kw: dict = {}
        for name in RoleBase.model_fields:
            v = getattr(self, name)              # 列不存在 → AttributeError，好过静默丢
            if name in self._EMPTY_FALLBACK and v in (None, ""):
                v = self._EMPTY_FALLBACK[name]()
            elif name == "auto_start":
                v = bool(v)
            elif name in ("max_turns", "llm_profile_id"):
                v = _int(v)
            elif name in ("allowed_tools", "plugin_dirs"):
                v = list(v or [])
            elif v is None or isinstance(v, str):
                v = v or ""
            kw[name] = v
        for name in SECRET_FIELDS:
            kw[name] = getattr(self, name) or ""
        return Role(**kw)


def _int(v: Any) -> int:
    """列值 → int，读不懂就 0。手工往 max_turns 里塞汉字不该让调度器整个循环炸掉。"""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def role_values(role: Role, *, updated: str) -> dict[str, Any]:
    """Role → roles 表的列值（整行 upsert 吃这个字典）。"""
    vals: dict[str, Any] = {f: getattr(role, f) for f in RoleBase.model_fields}
    for k in SECRET_FIELDS:
        vals[k] = getattr(role, k, "")
    vals["updated"] = updated
    return vals
