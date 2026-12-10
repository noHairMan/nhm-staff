"""models 群聊行：messages / cursors / turns / queue_state 四表与行 → 记录转换器（自 models.py 拆出，M3）。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Float, Index, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db import Base, JsonDict
from ..schemas import MemberState, Message, Turn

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


def _float(v: Any) -> float:
    """同一口径的浮点版：cost_usd 被手写过文本时，/api/status 不该因此 500。"""
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0
