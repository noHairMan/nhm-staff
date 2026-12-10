"""群聊端点：消息分页 / SSE 推流 / 发言 / 手动点名。（M8 自 api.py 逐字拆出）"""

from __future__ import annotations

import asyncio

from fastapi import HTTPException, Query
from fastapi.responses import StreamingResponse

from .. import config
from ..core import LovelessRouter
from ..schemas import MessagesResponse, SayBody, SayResponse, SseHello, WakeResponse
from ..services import protocol, roles, room as bus

router = LovelessRouter()


@router.get("/api/messages", response_model=MessagesResponse)
def get_messages(after: str | None = None,
                 limit: int = Query(100, ge=1, le=500)) -> MessagesResponse:
    """after 给出则返回其后的增量（前端轮询/SSE 用），否则返回最近一页。"""
    msgs = bus.since(config.ROOM, after, limit=limit) if after else bus.history(config.ROOM, limit=limit)
    return MessagesResponse(room=config.ROOM, messages=msgs, latest=bus.last_id(config.ROOM))


@router.get("/api/stream")
async def stream() -> StreamingResponse:
    """SSE：新消息即时推送，前端比长轮询省事。

    帧里没有 SSE 的 id: 字段，断线不可续传——前端靠 hello 事件触发一次补拉。
    """

    async def gen():
        seen = bus.last_id(config.ROOM)
        hello = SseHello(latest=seen, room=config.ROOM).model_dump_json()
        yield f"event: hello\ndata: {hello}\n\n"
        while True:
            await asyncio.sleep(0.7)
            new = bus.since(config.ROOM, seen, limit=200)
            for m in new:
                seen = m.id
                yield f"event: msg\ndata: {m.model_dump_json()}\n\n"
            if not new:
                yield ": ping\n\n"

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/say", response_model=SayResponse)
def say(body: SayBody) -> SayResponse:
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "empty")
    roster = roles.list_names()
    mentioned = [m for m in (body.mentions or []) if m in roster] or \
        protocol.extract_mentions(text, roster)
    m = bus.post_human(text, sender=body.sender, mentions=mentioned)
    return SayResponse(id=m.id, mentions=mentioned)


@router.post("/api/wake", response_model=WakeResponse)
def wake(name: str | None = None, note: str = "") -> WakeResponse:
    """手动点名：以管理员身份发一条消息，名单直接写进 meta，调度器照单唤醒。"""
    roster = roles.list_names()
    if name and name not in roster:
        raise HTTPException(404, "no such role")
    targets = [name] if name else roster
    text = note.strip() or "请汇报当前进展与下一步。"
    m = bus.post_human(text, mentions=targets)
    return WakeResponse(id=m.id, targets=targets)
