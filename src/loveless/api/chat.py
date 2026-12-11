"""群聊端点：消息分页 / SSE 推流 / 发言 / 手动点名。（M8 自 api.py 逐字拆出；
多组合改造起全部按 room 参数作用域化——组合名即房间名，缺省走默认组合。）

零组合兼容口径：组合表还是空的（老库刚升级、或测试不建组合）时，缺省房间
config.ROOM 一样能用，行为与单房间时代逐字一致；一旦有了组合，房间名就必须
真实存在——写进一个没主的房间等于消息消失。
"""

from __future__ import annotations

import asyncio

from fastapi import HTTPException, Query
from fastapi.responses import StreamingResponse

from .. import config
from ..core import LovelessRouter
from ..schemas import MessagesResponse, SayBody, SayResponse, SseHello, WakeResponse
from ..services import groups, protocol, roles, room as bus

router = LovelessRouter()


def _room(room: str | None) -> str:
    """room 查询参数 → 真实房间名：缺省 = 默认组合；有组合时名字不存在 = 404。"""
    r = room or groups.default_room()
    if groups.list_names() and r not in groups.list_names():
        raise HTTPException(404, "no such group")
    return r


def _roster(room: str) -> list[str]:
    """房间内的有效点名名单（成员 ∩ 现存角色）：mention 过滤只认本组合的同事。"""
    return groups.effective_roster(room)


@router.get("/api/messages", response_model=MessagesResponse)
def get_messages(after: str | None = None,
                 limit: int = Query(100, ge=1, le=500),
                 room: str | None = Query(None)) -> MessagesResponse:
    """after 给出则返回其后的增量（前端轮询/SSE 用），否则返回最近一页。"""
    r = _room(room)
    msgs = bus.since(r, after, limit=limit) if after else bus.history(r, limit=limit)
    return MessagesResponse(room=r, messages=msgs, latest=bus.last_id(r))


@router.get("/api/stream")
async def stream(room: str | None = Query(None)) -> StreamingResponse:
    """SSE：新消息即时推送，前端比长轮询省事。切组合 = 重开一条流（room 参数）。

    bus 是同步 SQLite（全进程一把 RLock），在事件循环上直调会卡住所有流——
    每次查询都经 asyncio.to_thread 下放线程；帧格式/节奏与 2 进程部署（api/dev
    模式下调度器在别的进程，DB 是唯一通道）的兼容性保持不变。
    """
    r = await asyncio.to_thread(_room, room)

    async def gen():
        seen = await asyncio.to_thread(bus.last_id, r)
        hello = SseHello(latest=seen, room=r).model_dump_json()
        yield f"event: hello\ndata: {hello}\n\n"
        while True:
            await asyncio.sleep(0.7)
            new = await asyncio.to_thread(bus.since, r, seen, limit=200)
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
    r = _room(body.room)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "empty")
    roster = _roster(r)
    mentioned = [m for m in (body.mentions or []) if m in roster] or \
        protocol.extract_mentions(text, roster)
    m = bus.post_human(text, sender=body.sender, room=r, mentions=mentioned)
    return SayResponse(id=m.id, mentions=mentioned)


@router.post("/api/wake", response_model=WakeResponse)
def wake(name: str | None = None, note: str = "",
         room: str | None = Query(None)) -> WakeResponse:
    """手动点名：以管理员身份发一条消息，名单直接写进 meta，调度器照单唤醒。
    名单只在本组合成员里挑——跨组合点名视同路人（404 以外的静默路径都别开）。"""
    r = _room(room)
    roster = _roster(r)
    if name and name not in roster:
        raise HTTPException(404, "no such role")
    targets = [name] if name else roster
    text = note.strip() or "请汇报当前进展与下一步。"
    m = bus.post_human(text, room=r, mentions=targets)
    return WakeResponse(id=m.id, targets=targets)
