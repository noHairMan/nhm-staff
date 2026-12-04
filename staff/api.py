"""FastAPI 后端：只提供 JSON API + SSE，不含任何页面代码（前后端分离）。

进程模型：本 API 与 supervisor 是两个独立进程，共享同一个 SQLite（WAL）。
前端（Vite dev server / 构建产物）通过 /api 访问，跨域由 CORS 中间件放行。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import bus, config, roles

_NAME_RE = re.compile(r"^[\w一-鿿][\w一-鿿\-]{0,31}$")


def _ok(**kw) -> dict:
    return {"ok": True, **kw}


class SayBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    sender: str = "老板"
    mentions: list[str] | None = None


class RoleBody(BaseModel):
    prompt: str | None = None          # 允许部分更新：没传的字段保持原值
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    wake_on: str | None = None
    allowed_tools: list[str] | None = None
    mcp_config: str | None = None
    plugin_dirs: list[str] | None = None
    auto_start: bool | None = None
    max_turns: int | None = None


def create_app() -> FastAPI:
    config.ensure_dirs()
    app = FastAPI(title="nhm-staff", version="0.1.0", docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173", "http://127.0.0.1:5173",   # Vite 默认
            "http://localhost:4173", "http://127.0.0.1:4173",   # vite preview
        ],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---- 群聊 ----------------------------------------------------
    @app.get("/api/messages")
    def get_messages(after: str | None = None, limit: int = Query(100, ge=1, le=500)) -> dict:
        """after 给出则返回其后的增量（前端轮询/SSE 用），否则返回最近一页。"""
        msgs = bus.since(config.ROOM, after, limit=limit) if after else bus.history(config.ROOM, limit=limit)
        return _ok(room=config.ROOM, messages=[m.as_dict() for m in msgs],
                   latest=bus.last_id(config.ROOM))

    @app.get("/api/stream")
    async def stream() -> StreamingResponse:
        """SSE：新消息即时推送，前端比长轮询省事。"""

        async def gen():
            seen = bus.last_id(config.ROOM)
            yield f"event: hello\ndata: {json.dumps({'latest': seen, 'room': config.ROOM})}\n\n"
            while True:
                await asyncio.sleep(0.7)
                new = bus.since(config.ROOM, seen, limit=200)
                for m in new:
                    seen = m.id
                    yield f"event: msg\ndata: {json.dumps(m.as_dict(), ensure_ascii=False)}\n\n"
                if not new:
                    yield ": ping\n\n"

        return StreamingResponse(
            gen(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/say")
    def say(body: SayBody) -> dict:
        text = body.text.strip()
        if not text:
            raise HTTPException(400, "empty")
        roster = roles.list_names()
        mentioned = [m for m in (body.mentions or []) if m in roster] or [
            w for w in roster if f"@{w}" in text
        ]
        m = bus.post(config.ROOM, body.sender or "老板", text, "msg",
                     {"human": True, "mentions": mentioned})
        return _ok(id=m.id, mentions=mentioned)

    # ---- 角色包 --------------------------------------------------
    @app.get("/api/roles")
    def list_roles() -> dict:
        out = []
        for n, r in roles.load_all().items():
            out.append({
                "name": r.name, "model": r.model, "effort": r.effort,
                "permission_mode": r.permission_mode, "wake_on": r.wake_on,
                "auto_start": r.auto_start, "allowed_tools": r.allowed_tools,
                "mcp_config": r.mcp_config, "plugin_dirs": r.plugin_dirs,
                "max_turns": r.max_turns, "prompt": r.prompt,
                "cursor_seen": bus.get_cursor(config.ROOM, r.name) is not None,
            })
        return _ok(roles=out)

    @app.get("/api/roles/{name}")
    def get_role(name: str) -> dict:
        r = roles.load(name)
        if r is None:
            raise HTTPException(404, "no such role")
        return _ok(role={"name": r.name, "prompt": r.prompt, "model": r.model,
                         "effort": r.effort, "permission_mode": r.permission_mode,
                         "wake_on": r.wake_on, "auto_start": r.auto_start,
                         "allowed_tools": r.allowed_tools, "mcp_config": r.mcp_config,
                         "plugin_dirs": r.plugin_dirs, "max_turns": r.max_turns})

    @app.put("/api/roles/{name}")
    def put_role(name: str, body: RoleBody) -> dict:
        if not _NAME_RE.match(name):
            raise HTTPException(400, "角色名只能用中英文/数字/-/_")
        r = roles.load(name) or roles.Role(name=name)
        for f in ("prompt", "model", "effort", "permission_mode", "wake_on",
                  "mcp_config", "auto_start", "max_turns", "allowed_tools", "plugin_dirs"):
            v = getattr(body, f)
            if v is not None:
                setattr(r, f, v)
        if not r.prompt.strip():
            raise HTTPException(400, "prompt 不能为空")
        if r.permission_mode not in ("manual", "acceptEdits", "auto", "bypassPermissions"):
            raise HTTPException(400, "permission_mode 非法")
        if r.wake_on not in ("@me", "*", "off"):
            raise HTTPException(400, "wake_on 只能是 @me / * / off")
        p = roles.save(r)
        bus.post(config.ROOM, "系统", f"角色包已更新：{name}（model={r.model}, wake_on={r.wake_on}）",
                 "sys", {"role": name})
        return _ok(path=str(p.relative_to(config.ROOT)).replace("\\", "/"))

    @app.delete("/api/roles/{name}")
    def del_role(name: str) -> dict:
        p = roles.path_for(name)
        if not p.is_file():
            raise HTTPException(404, "no such role")
        p.unlink()
        bus.post(config.ROOM, "系统", f"角色已移除：{name}", "sys")
        return _ok(name=name)

    # ---- 运行状态 / 控制 ----------------------------------------
    @app.get("/api/status")
    def status() -> dict:
        rs = roles.load_all()
        return _ok(
            room=config.ROOM,
            concurrency=config.MAX_CONCURRENCY,
            max_chain=config.MAX_CHAIN,
            heartbeat_min=config.HEARTBEAT_MIN,
            turn_timeout=config.TURN_TIMEOUT,
            work_dir=str(config.WORK_DIR),
            roles=[{"name": n, "model": r.model, "wake_on": r.wake_on, "auto_start": r.auto_start}
                   for n, r in rs.items()],
            running=bus.running_turns(),
            totals=bus.totals(),
            cursors=bus.all_cursors(config.ROOM),
        )

    @app.get("/api/turns")
    def turns(limit: int = Query(50, ge=1, le=500)) -> dict:
        return _ok(turns=bus.recent_turns(limit))

    @app.post("/api/wake")
    def wake(name: str | None = None, note: str = "") -> dict:
        """手动点名：以老板身份发一条消息，supervisor 下一轮扫描即唤醒。"""
        roster = roles.list_names()
        if name and name not in roster:
            raise HTTPException(404, "no such role")
        targets = [name] if name else roster
        text = note.strip() or "请汇报当前进展与下一步。"
        if not text.startswith("@"):
            text = " ".join(f"@{t}" for t in targets) + " " + text
        m = bus.post(config.ROOM, "老板", text, "msg",
                     {"human": True, "mentions": [t for t in targets if f"@{t}" in text]})
        return _ok(id=m.id, targets=targets)

    @app.get("/api/workdir")
    def workdir() -> dict:
        """看员工到底产出了什么（只列工作目录，浅层）。"""
        root = config.WORK_DIR
        items = []
        if root.is_dir():
            for p in sorted(root.rglob("*"))[:400]:
                rel = p.relative_to(root)
                if any(part.startswith(".") or part in ("node_modules", "__pycache__")
                       for part in rel.parts):
                    continue          # 隐藏目录/依赖目录不算员工产出
                if p.is_file():
                    st = p.stat()
                    items.append({
                        "path": str(rel).replace("\\", "/"),
                        "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                        .isoformat(timespec="seconds"),
                    })
        return _ok(root=str(root), files=items)

    return app


app = create_app()
