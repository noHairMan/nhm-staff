"""schemas 域内记录：消息 / 轮次 / 已读与成员状态 / SSE 首帧（自 schemas.py 拆出，M1）。"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from .base import _Model
from .constants import MemberStatus


class Message(_Model):
    """一条群聊消息。seq 是 SQLite 的 rowid，全库单调递增，已读水位全靠它比大小。

    meta 是开放结构（不同 kind 带不同键），所以是 dict 而不是模型——
    但要出体的地方必须保证它是个 dict，前端 Room.vue 直接取 m.meta.chain。
    """

    id: str
    room: str
    sender: str
    kind: str = "msg"                  # 库里读到什么就传什么，理由见文件头那段注释
    body: str
    meta: dict[str, Any] = Field(default_factory=dict)
    ts: str = ""
    seq: int = 0


class Turn(_Model):
    """一轮员工执行的台账（turns 表的全行视图，出接口就是这 10 个键）。"""

    id: str
    room: str
    who: str
    state: str                         # 同上：库值透传，别让历史脏值变成 500
    trigger: str = ""
    session_id: str = ""
    cost_usd: float = 0.0
    error: str = ""
    started_at: str = ""
    ended_at: str = ""          # "" = 还在跑，别改成 None（前端按字符串渲染）


class ReadState(_Model):
    """某人的已读水位（持久事实，来自 cursors + messages）。"""

    read_seq: int = 0
    has_cursor: bool = False
    unread: int = 0             # 只在最近 2000 条内统计，所以是下界
    last_spoke: str = ""


class MemberState(_Model):
    """调度器写下的实时状态（queue_state 表的一行）。"""

    state: str = ""
    detail: str = ""
    updated: str = ""


class Totals(_Model):
    turns: int = 0
    cost_usd: float = 0.0
    messages: int = 0


class Member(_Model):
    """群聊页一人一行的状态汇总：实时状态 + 已读水位拼出来的最终判定。"""

    name: str
    status: MemberStatus = "idle"
    detail: str = ""
    read_seq: int = 0
    unread: int = 0
    has_cursor: bool = False
    last_spoke: str = ""


class SseHello(_Model):
    """SSE 首帧 hello 的负载：前端据此判定连上了，并补拉断线窗口的消息。"""

    latest: str | None = None
    room: str = ""
