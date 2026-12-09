"""ORM 层：表结构用 SQLAlchemy 声明式模型定义，行 ↔ schemas 记录的转换也在这里。

规矩（改这张表之前先读）：

1. **列定义 = 这里**，不再有第二份 DDL。db.migrate() 会建表、给老库 ALTER 补列、
   补建缺失的索引，所以「加一个字段」= 改一次模型（外加把 Role 的字段也加上——
   selftest 的 t_role_fields_and_columns_stay_in_sync 会咬漏改的人）。
2. **非主键列一律带 server_default**，否则 SQLite 不给存量表加非空列，轻量迁移会跳过它。
3. **ORM 对象不出会话**：所有读取都在 db.ro()/db.tx() 的 with 块里转成 schemas 记录再返回。
   这样身份映射不会跨请求复活，自检换库时也不会读到上一轮的旧行。
4. messages 的主键是 `seq`（INTEGER PRIMARY KEY 即 SQLite 的 rowid，由数据库发号，
   多进程并发插入也不撞号）；`id` 是应用生成的 uuid，唯一索引供游标按 id 定位。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Boolean, Float, Index, Integer, Text, TypeDecorator, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .schemas import (SECRET_FIELDS, DEFAULT_PERMISSION_MODE, DEFAULT_WAKE_ON, MemberState,
                      LLMProfile, Message, Role, RoleBase, Turn)

# 结构版本。对不上就直接清空重建运行数据表（清单写在 db.REBUILD_TABLES，roles / meta
# 永不清空）。没发布过正式版本，群聊记录是开发数据——改了列就提一版，别写搬迁代码。
SCHEMA_VERSION = "3"


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- 宽容的 JSON 列


class JsonList(TypeDecorator):
    """列表列：写出去是 JSON 文本（ensure_ascii=False），读回来什么形状都能接。

    宽容是历史包袱也是设计：库里可能是 '[]'、''，也可能是人手改出来的
    `Read, Grep`（roles 表被手工 UPDATE 过），甚至是一个裸标量。这里读崩一次
    就会把调度器主循环带下水，所以一律降级成列表而不是抛。
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> str:
        if value is None or value == "":
            return "[]"
        if isinstance(value, str):
            items = [s.strip() for s in value.split(",") if s.strip()]
        elif isinstance(value, (list, tuple, set)):
            items = [str(v) for v in value]
        else:
            items = [str(value)]
        return json.dumps(items, ensure_ascii=False)

    def process_result_value(self, value: Any, dialect: Any) -> list[str]:
        if not value:
            return []
        if isinstance(value, list):
            return [str(v) for v in value]
        try:
            d = json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError):
            return [s.strip() for s in str(value).split(",") if s.strip()]   # 手写的裸列表兜底
        if isinstance(d, list):
            return [str(v) for v in d]
        return [str(d)] if d else []


class JsonDict(TypeDecorator):
    """字典列（messages.meta）：读不出字典就当 {}，与旧版 _row_msg 的降级口径一致。"""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> str:
        return json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False)

    def process_result_value(self, value: Any, dialect: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if not value:
            return {}
        try:
            d = json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return d if isinstance(d, dict) else {}


# ---------------------------------------------------------------- 群聊记录


class MessageRow(Base):
    """一条群聊消息。表名与列名沿用旧库，v3 只把主键从 id TEXT 换成 seq INTEGER。"""

    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_room", "room"),
    )

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(Text, nullable=False, unique=True, index=True,
                                    server_default=text("''"))
    room: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    sender: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'msg'"))
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    meta: Mapped[dict] = mapped_column(JsonDict, nullable=False, server_default=text("'{}'"))
    ts: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))

    def to_message(self) -> Message:
        return Message(id=self.id, room=self.room, sender=self.sender, kind=self.kind,
                       body=self.body, meta=self.meta, ts=self.ts, seq=int(self.seq or 0))

    @classmethod
    def new(cls, m: Message) -> MessageRow:
        """待插入的行：seq 留空 = 让数据库发号（INTEGER PRIMARY KEY 就是 rowid）。"""
        return cls(id=m.id, room=m.room, sender=m.sender, kind=m.kind,
                   body=m.body, meta=m.meta, ts=m.ts)


class CursorRow(Base):
    """每个员工在某间的已读水位。存的是消息 id，不是 seq——所以 seq 必须稳定可比。"""

    __tablename__ = "cursors"

    room: Mapped[str] = mapped_column(Text, primary_key=True)
    who: Mapped[str] = mapped_column(Text, primary_key=True)
    last_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))


class TurnRow(Base):
    """一轮员工执行的台账。running 行是「谁在思考」的唯一依据，重启时要回收孤儿行。"""

    __tablename__ = "turns"
    __table_args__ = (
        Index("ix_turns_state", "state"),
        Index("ix_turns_started", "started_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    room: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    who: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    # state 用 str 而不是 Enum：库里存的是 claude 侧看得懂的小写词，别再引入一层映射
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'running'"))
    trigger: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    session_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    error: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    started_at: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    ended_at: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))

    def to_turn(self) -> Turn:
        return Turn(id=self.id, room=self.room, who=self.who, state=self.state,
                    trigger=self.trigger, session_id=self.session_id,
                    cost_usd=_float(self.cost_usd), error=self.error,
                    started_at=self.started_at, ended_at=self.ended_at)


class QueueStateRow(Base):
    """调度器写的实时状态。每 (room, who) 只留最后一次，所以能判活不能复盘。"""

    __tablename__ = "queue_state"

    room: Mapped[str] = mapped_column(Text, primary_key=True)
    who: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'idle'"))
    detail: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    updated: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))

    def to_state(self) -> MemberState:
        return MemberState(state=self.state, detail=self.detail, updated=self.updated)


class MetaRow(Base):
    """无类型 KV：心跳时间戳、角色缓存版本号、schema 版本都塞这张表。"""

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))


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


def _float(v: Any) -> float:
    """同一口径的浮点版：cost_usd 被手写过文本时，/api/status 不该因此 500。"""
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def role_values(role: Role, *, updated: str) -> dict[str, Any]:
    """Role → roles 表的列值（整行 upsert 吃这个字典）。"""
    vals: dict[str, Any] = {f: getattr(role, f) for f in RoleBase.model_fields}
    for k in SECRET_FIELDS:
        vals[k] = getattr(role, k, "")
    vals["updated"] = updated
    return vals
