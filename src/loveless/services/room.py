"""消息总线：群聊记录 + 每个员工的已读水位 + 轮次台账。

存储是 ORM（models 声明表，db 管连接与迁移），本模块只剩仓储与规则：
调用方拿到的一律是 schemas 里的 pydantic 记录，**库对象不出会话**——
这样跨线程、跨请求都不会出现「会话早关了才去读属性」那一类问题。

进程模型没变：supervisor、API、CLI 各开各的连接共写一个库文件，WAL 允许多进程读写。

两个必须一直成立的事实，改这里之前先记住：
- `seq` 是 SQLite 的 rowid，全库单调递增，且**插入后不变**：游标水位、已读未读、
  前端进度条全拿它比大小，所以排序永远按 seq，不按 ts（ts 精确到秒，同秒并列是常态）。
- 「已读水位」存的是消息 **id**，读的时候才翻译成 seq（见 cursor_seqs）。
  锚点找不回来时 since() 退回最近一页、history() 直接给空页——这两种不对称都是有意的。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Integer, Text, case, cast, delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .. import config
from ..core import db
from ..core.db import now_iso     # 时间戳口径住在连接层，这里转口给 worker/api/probe
from ..models import CursorRow, MetaRow, MessageRow, QueueStateRow, TurnRow
from ..schemas import Message, MemberState, ReadState, Totals, Turn

# 调度器判活阈值：写入方（beat）与读取方（supervisor_live）都在本模块，阈值不外流。
# 主循环每 ~5s 跳一次，20s 没跳就是没在跑。
SUPERVISOR_LIVE_S = 20.0
# 已读未读的统计窗口：再往前的消息没人关心，别让它拖慢每次轮询。
READ_WINDOW = 2000


# ---------------------------------------------------------------- meta KV


def meta_get(key: str, default: str = "") -> str:
    with db.ro() as s:
        row = s.get(MetaRow, key)
        return row.value if row is not None else default


def meta_set(key: str, value: str) -> None:
    stmt = sqlite_insert(MetaRow).values(key=key, value=value)
    with db.tx() as s:
        s.execute(stmt.on_conflict_do_update(index_elements=["key"],
                                            set_={"value": stmt.excluded.value}))


def bump(s: Session, key: str) -> None:
    """在调用方已有的事务里把整数计数 +1（不提交，跟事务一起落）。

    一条语句搞定，不在 Python 里读改写；双 CAST 是有讲究的：值读不出整数时先归零
    再加一，与历史 SQL 行为逐字一致（roles_version 早期可能是手写的怪值）。
    """
    stmt = sqlite_insert(MetaRow).values(key=key, value="1").on_conflict_do_update(
        index_elements=["key"],
        set_={"value": cast(cast(MetaRow.value, Integer) + 1, Text)})
    s.execute(stmt)


def meta_bump(key: str) -> int:
    """独立事务版 +1，返回新值——角色表的缓存版本号就靠它。"""
    with db.tx() as s:
        bump(s, key)
    return int(meta_get(key, "1"))


# ---------------------------------------------------------------- 消息


def post(room: str, sender: str, body: str, kind: str = "msg", meta: dict | None = None) -> Message:
    m = Message(id=uuid.uuid4().hex, room=room, sender=sender, kind=kind,   # type: ignore[arg-type]
                body=body, meta=meta or {}, ts=now_iso())
    with db.tx() as s:
        row = MessageRow.new(m)
        s.add(row)
        s.flush()                                   # seq 由数据库发号，要当场还给调用方
        return row.to_message()


def post_human(text: str, sender: str | None = None, room: str | None = None,
               mentions: list[str] | None = None) -> Message:
    """以「人」的身份往群里发一条。api 的 /api/say、/api/wake 与 cli 的 say 共用这一处。

    mentions 由调用方算好传入（本模块是存储层，不反向依赖角色域的提及文法）；
    写进 meta 后调度器直接照单唤醒，不再靠拼 @ 前缀再解析回来。
    """
    return post(room or config.ROOM, sender or config.HUMAN_SENDER, text, "msg",
                {"human": True, "mentions": mentions or []})


def since(room: str, last_id: str | None, limit: int = 200) -> list[Message]:
    """返回 last_id 之后的消息（不含本身）；last_id 为空/失效则给最近 limit 条。"""
    with db.ro() as s:
        anchor = (s.scalar(select(MessageRow.seq).where(MessageRow.id == last_id))
                  if last_id else None)
        if anchor is not None:
            rows = s.scalars(select(MessageRow)
                             .where(MessageRow.room == room, MessageRow.seq > anchor)
                             .order_by(MessageRow.seq).limit(limit)).all()
        else:
            rows = s.scalars(select(MessageRow)
                             .where(MessageRow.room == room)
                             .order_by(MessageRow.seq.desc()).limit(limit)).all()
            rows = list(reversed(rows))             # 库里倒着取，出去按时间正序
        return [r.to_message() for r in rows]


def history(room: str, before_id: str | None = None, limit: int = 50) -> list[Message]:
    """向前翻页用（web）。锚点解析不出来时给**空页**，不像 since() 那样退到最近一页。"""
    with db.ro() as s:
        anchor = (s.scalar(select(MessageRow.seq).where(MessageRow.id == before_id))
                  if before_id else None)
        if anchor is None and before_id:
            anchor = -1                             # 失效锚点 = 空页，历史行为，别顺手"修"
        stmt = select(MessageRow).where(MessageRow.room == room)
        if anchor is not None:
            stmt = stmt.where(MessageRow.seq < anchor)
        rows = s.scalars(stmt.order_by(MessageRow.seq.desc()).limit(limit)).all()
        return [r.to_message() for r in reversed(rows)]


def last_id(room: str) -> str | None:
    with db.ro() as s:
        return s.scalar(select(MessageRow.id)
                        .where(MessageRow.room == room)
                        .order_by(MessageRow.seq.desc()).limit(1))


def latest_seq(room: str) -> int:
    """群里最后一条消息的序号，作为「全员读到了吗」的分母。"""
    with db.ro() as s:
        return int(s.scalar(select(func.coalesce(func.max(MessageRow.seq), 0))
                            .where(MessageRow.room == room)) or 0)


# ---------------------------------------------------------------- 已读水位


def get_cursor(room: str, who: str) -> str | None:
    """这条水位存不存在本身有意义（API 用它标「上岗过没有」），所以缺行返回 None。"""
    with db.ro() as s:
        row = s.get(CursorRow, (room, who))
        return row.last_id if row is not None else None


def set_cursor(room: str, who: str, last: str) -> None:
    stmt = sqlite_insert(CursorRow).values(room=room, who=who, last_id=last)
    with db.tx() as s:
        s.execute(stmt.on_conflict_do_update(index_elements=["room", "who"],
                                             set_={"last_id": stmt.excluded.last_id}))


def cursor_seqs(room: str) -> dict[str, int]:
    """每个员工读到了第几号消息；没游标（从没被唤醒过）根本不出现在结果里。

    游标（消息 id）→ seq 的映射只有这一处。有游标但 id 已被清掉 → 记 0，
    与「没游标」是两件事，调用方靠 key 在不在来区分。
    """
    seq_sq = (select(MessageRow.seq).where(MessageRow.id == CursorRow.last_id)
              .correlate(CursorRow).scalar_subquery())
    with db.ro() as s:
        return {who: int(seq or 0) for who, seq in
                s.execute(select(CursorRow.who, func.coalesce(seq_sq, 0))
                          .where(CursorRow.room == room)).all()}


def read_states(room: str, names: list[str]) -> dict[str, ReadState]:
    """已读/未读一览：每人读到第几号、还欠几条别人的发言、上次说话时间。

    只统计 kind='msg'（sys/error 播报不算待办），且只在最近 READ_WINDOW 条内计算——
    所以 unread 是下界。一次遍历算出全部计数，不再每人扫一遍列表。
    """
    seqs = cursor_seqs(room)
    with db.ro() as s:
        tail = [(int(r[0]), r[1]) for r in
                s.execute(select(MessageRow.seq, MessageRow.sender)
                          .where(MessageRow.room == room, MessageRow.kind == "msg")
                          .order_by(MessageRow.seq.desc()).limit(READ_WINDOW)).all()][::-1]
        spoke = {r[0]: r[1] for r in
                 s.execute(select(MessageRow.sender, func.max(MessageRow.ts))
                           .where(MessageRow.room == room, MessageRow.kind == "msg")
                           .group_by(MessageRow.sender)).all()}

    out: dict[str, ReadState] = {}
    for name in names:
        read = seqs.get(name, 0)
        out[name] = ReadState(
            read_seq=read,
            has_cursor=name in seqs,
            unread=sum(1 for seq, sender in tail if seq > read and sender != name),
            last_spoke=spoke.get(name, ""),
        )
    return out


# ---------------------------------------------------------------- 成员实时状态


def set_member_state(room: str, who: str, state: str, detail: str = "") -> None:
    """调度器写成员实时状态（queued/running/retrying/idle），跨进程可读。"""
    stmt = sqlite_insert(QueueStateRow).values(room=room, who=who, state=state,
                                               detail=detail[:300], updated=now_iso())
    with db.tx() as s:
        s.execute(stmt.on_conflict_do_update(
            index_elements=["room", "who"],
            set_={"state": stmt.excluded.state, "detail": stmt.excluded.detail,
                  "updated": stmt.excluded.updated}))


def member_states(room: str) -> dict[str, MemberState]:
    with db.ro() as s:
        return {r.who: r.to_state() for r in
                s.scalars(select(QueueStateRow).where(QueueStateRow.room == room)).all()}


def beat() -> None:
    """调度器心跳：前端据此区分「员工在摸鱼」和「调度器根本没跑」。"""
    meta_set("supervisor_beat", now_iso())


def supervisor_age() -> float | None:
    """距调度器上一次心跳的秒数；从没跳过（或值读不懂）返回 None。"""
    raw = meta_get("supervisor_beat")
    if not raw:
        return None
    try:
        t = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    return max(0.0, (datetime.now(timezone.utc) - t).total_seconds())


def supervisor_status() -> tuple[bool, float | None]:
    """(在不在跑, 距上次心跳几秒)。

    状态接口一次要这两个值：分开调会把同一个 meta 键读两遍。判活口径只有这一处——
    阈值不外流，调用方不许拿 age 自己比。
    """
    age = supervisor_age()
    return (age is not None and age <= SUPERVISOR_LIVE_S), age


def supervisor_live() -> bool:
    """只要「在不在跑」时的便捷出口。"""
    return supervisor_status()[0]


# ---------------------------------------------------------------- 轮次台账


def turn_start(room: str, who: str, trigger: str) -> str:
    """开一轮。其余列（session_id/cost_usd/error/ended_at）留给库默认值——
    空串/0 就是「还在跑」的表示法，别改成 NULL，前端按字符串渲染。"""
    tid = uuid.uuid4().hex
    with db.tx() as s:
        s.add(TurnRow(id=tid, room=room, who=who, state="running",
                      trigger=trigger, started_at=now_iso()))
    return tid


def turn_end(turn_id: str, state: str, *, session_id: str = "", cost: float = 0.0,
             error: str = "") -> None:
    """整行覆盖式收尾：这是有意的——worker 先 turn_note 再 turn_end 时，
    默认 error="" 会把重试备注冲掉，只留最终结论。"""
    with db.tx() as s:
        s.execute(update(TurnRow).where(TurnRow.id == turn_id)
                  .values(state=state, session_id=session_id, cost_usd=cost,
                          error=error[:2000], ended_at=now_iso()))


def turn_note(turn_id: str, note: str) -> None:
    """轮次还在跑时追加一条备注（比如第几次重试），供 /api/status 的 running 观察。

    拼接留在 SQL 侧做（一条语句搞定），不在 Python 里读改写——那样两条并发备注会互相吞。
    """
    sep = case((TurnRow.error == "", ""), else_=" | ")
    with db.tx() as s:
        s.execute(update(TurnRow).where(TurnRow.id == turn_id)
                  .values(error=TurnRow.error + sep + note[:300]))


def running_turns(room: str) -> list[Turn]:
    """某房间里还在跑的轮次（多组合后「谁在思考」按房间看）。"""
    with db.ro() as s:
        return [r.to_turn() for r in s.scalars(
            select(TurnRow).where(TurnRow.state == "running", TurnRow.room == room)
            .order_by(TurnRow.started_at, TurnRow.id)).all()]


def reap_stale_turns() -> int:
    """把上一代调度器被杀时留下的 running 轮次收尾，否则界面永远显示「思考中」。

    同一批回收共用一个 ended_at（旧版每行各取一次时间，同秒精度下没区别）。
    """
    with db.tx() as s:
        res = s.execute(update(TurnRow).where(TurnRow.state == "running")
                        .values(state="failed", error="调度器重启，该轮次已成为孤儿",
                                ended_at=now_iso()))
    return int(res.rowcount or 0)


def totals() -> Totals:
    with db.ro() as s:
        turns, cost = s.execute(select(func.count(), func.coalesce(func.sum(TurnRow.cost_usd), 0))
                                ).one()
        msgs = s.scalar(select(func.count()).select_from(MessageRow)) or 0
    return Totals(turns=int(turns), cost_usd=round(float(cost), 4), messages=int(msgs))


def reconnect() -> None:
    """转口 db.reconnect()：自检换临时库时用（记得连 roles.reset_process_state 一起调）。"""
    db.reconnect()
