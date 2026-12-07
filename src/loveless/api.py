"""FastAPI 后端：只提供 JSON API + SSE，不含任何页面代码（前后端分离）。

进程模型：本 API 与 supervisor 是两个独立进程，共享同一个 SQLite（WAL）。
前端（Vite dev server / 构建产物）通过 /api 访问，跨域由 CORS 中间件放行。
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timezone
from os import scandir
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import bus, config, roles

# 深度探针会真起一次 claude（最长 config.PROBE_DEEP_TIMEOUT 秒，且真花上游配额），
# 而 /api/roles/probe 无鉴权、谁都能连点。同一角色同时只放一个探针进去。
_PROBE_BUSY: set[str] = set()
_PROBE_LOCK = threading.Lock()


def _ok(**kw) -> dict:
    return {"ok": True, **kw}


def _rel(p: Path, root: Path) -> str:
    """展示用相对路径（斜杠分隔）；不在 root 下就原样给绝对路径。"""
    q = p.relative_to(root) if p.is_relative_to(root) else p
    return str(q).replace("\\", "/")


def members_payload() -> dict[str, object]:
    """每个员工的「在不在干活 + 读到哪了」汇总。

    状态来源分两层，互不混淆：
    - 实时状态来自调度器写入的 queue_state（排队/思考/冷却），调度器没跑就没有；
    - 已读水位来自 cursors，是持久事实：unread = 他还没处理的别人发言条数。
    两者拼起来才能区分「空闲且已读完」「闲着但欠消息」「调度器根本没启动」。
    """
    names = roles.list_names()
    states = bus.member_states(config.ROOM)
    reads = bus.read_states(config.ROOM, names)
    latest = bus.latest_seq(config.ROOM)
    age = bus.supervisor_age()
    sup_live = age is not None and age <= bus.SUPERVISOR_LIVE_S

    out = []
    for n in names:
        st = states.get(n, {})
        live = st.get("state", "unknown")
        r = reads.get(n, {"read_seq": 0, "unread": 0, "has_cursor": False, "last_spoke": ""})
        if not sup_live:
            # 调度器停了：queue_state 里残留的 running/queued 都是过期信息，不能当真
            shown = "offline"
        elif live == "running":
            shown = "working"
        elif live == "queued":
            shown = "queued"
        elif live == "retrying":
            shown = "cooldown"
        elif r["unread"]:
            shown = "waiting"        # 空闲但欠消息（没被 @ 到，或等他接手）
        else:
            shown = "idle"
        out.append({
            "name": n,
            "status": shown,             # 给前端显示的最终判定
            "detail": st.get("detail", ""),
            "read_seq": r["read_seq"],
            "unread": r["unread"],
            "has_cursor": r["has_cursor"],
            "last_spoke": r["last_spoke"],
        })
    return {"supervisor_live": sup_live, "supervisor_age": age,
            "latest_seq": latest, "members": out}


class SayBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    sender: str | None = None        # 缺省用 config.HUMAN_SENDER
    mentions: list[str] | None = None


class RoleBody(BaseModel):
    prompt: str | None = None          # 允许部分更新：没传的字段保持原值
    goal: str | None = None
    backstory: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    wake_on: str | None = None
    allowed_tools: list[str] | None = None
    mcp_config: str | None = None
    plugin_dirs: list[str] | None = None
    auto_start: bool | None = None
    max_turns: int | None = None
    memory: str | None = None
    # 独立上游三件套的三态：不传=保持原值，传 ""=清空（回到「由 claude 自己决定上游」），非空=覆盖。
    base_url: str | None = None
    auth_token: str | None = None
    api_key: str | None = None


class ProbeBody(RoleBody):
    name: str | None = None            # 已存角色名；空或不存在 = 只拿 body 拼一个临时候选去测
    deep: bool = False                 # 深度探针：真起一次 claude -p，连 CLI 模型别名一起验


def _scrub(role: roles.Role, text: str) -> str:
    """外发文本的最后一道密钥过滤：实现只有 roles.mask_secrets 一份，这里只管截断。"""
    return roles.mask_for(role, text)[:300]


def _probe_summary(role: roles.Role) -> dict:
    """探针摘要：这次到底测的是哪套配置。口径与 probe._Ctx 完全一致——只看角色自己的字段。"""
    return {"name": role.name, "model": role.model, "base_url": role.base_url,
            "has_auth": bool(role.auth_token or role.api_key)}


def _probe_busy(role: roles.Role) -> dict:
    """同一角色已有探针在跑时的返回体（形状与探针结果一致，前端不用特殊处理）。"""
    return {"ok": False, "stage": "http", "status": None, "latency_ms": 0,
            "detail": "这个角色已有一个测试在跑（深度测试最长要等约 "
                      f"{config.PROBE_DEEP_TIMEOUT:.0f}s），等它结束再点。",
            "checked_at": bus.now_iso(), "probed": _probe_summary(role)}


def _candidate(name: str, patch: dict) -> roles.Role:
    """探针用的候选角色：已存角色是基线，body 覆盖上去；库里没有就凭空拼一个。

    临时候选也给个占位 prompt：契约这么定，而且空 prompt 的角色在这套系统里没意义。
    """
    saved = roles.load(name) if name and roles.name_ok(name) else None
    if saved is not None:
        return roles.merge_update(saved, patch)
    patch = {**patch, "prompt": patch.get("prompt") or "连通性测试占位"}
    return roles.merge_update(roles.Role(name=name or "候选"), patch)


def create_app() -> FastAPI:
    config.ensure_dirs()
    app = FastAPI(title="loveless", version="0.1.0", docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins(),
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
        mentioned = [m for m in (body.mentions or []) if m in roster] or \
            roles.extract_mentions(text, roster)
        m = bus.post_human(text, sender=body.sender, mentions=mentioned)
        return _ok(id=m.id, mentions=mentioned)

    # ---- 角色包 --------------------------------------------------
    @app.get("/api/roles")
    def list_roles() -> dict:
        # 必须走 public_dict：auth_token / api_key 原文永不进响应，只回 *_set / *_hint。
        out = [{**roles.public_dict(r),
                "cursor_seen": bus.get_cursor(config.ROOM, r.name) is not None}
               for r in roles.load_all().values()]
        return _ok(roles=out)

    @app.put("/api/roles/{name}")
    def put_role(name: str, body: RoleBody) -> dict:
        if not roles.name_ok(name):
            raise HTTPException(400, "角色名只能用中英文/数字/-/_")
        try:
            r = roles.merge_update(roles.load(name) or roles.Role(name=name), body.model_dump())
        except ValueError as e:                      # clean_base_url 拒绝非法网关
            raise HTTPException(400, str(e))
        if not r.prompt.strip():
            raise HTTPException(400, "prompt 不能为空")
        if r.permission_mode not in roles.PERMISSION_MODES:
            raise HTTPException(400, f"permission_mode 只能 {' / '.join(roles.PERMISSION_MODES)}")
        if r.wake_on not in roles.WAKE_ONS:
            raise HTTPException(400, f"wake_on 只能 {' / '.join(roles.WAKE_ONS)}")
        roles.save(r)
        # 播报只说「配没配独立网关」，永不说配的是哪把钥匙。
        gw = "已配独立网关" if roles.has_credentials(r) else "未配独立上游"
        bus.post(config.ROOM, config.SYSTEM_SENDER,
                 f"角色包已更新：{r.name}（model={r.model}, wake_on={r.wake_on}, {gw}）",
                 "sys", {"role": name})
        return _ok(name=r.name)

    @app.delete("/api/roles/{name}")
    def del_role(name: str) -> dict:
        if not roles.name_ok(name):
            raise HTTPException(400, "角色名非法")
        if not roles.delete(name):
            raise HTTPException(404, "no such role")
        bus.post(config.ROOM, config.SYSTEM_SENDER, f"角色已移除：{name}", "sys")
        return _ok(name=name)

    @app.post("/api/roles/probe")
    def probe_role(body: ProbeBody) -> dict:
        """连通性测试：只回答「这套网关+密钥+模型能不能打通」，一个字节都不落库。

        同步阻塞是故意的——快速探针最多 20s、深度最多 120s，本地工具点一下等得起，
        换来的是「保存前就能验证」，不用先写脏配置再靠 worker 失败去反推。
        """
        name = (body.name or "").strip()
        patch = body.model_dump(exclude={"name", "deep"})
        try:
            cand = _candidate(name, patch)
        except ValueError as e:      # base_url 非法，或把密钥塞进了 URL 的 userinfo
            raise HTTPException(400, str(e))
        busy_key = cand.name or "(未命名)"
        with _PROBE_LOCK:
            if busy_key in _PROBE_BUSY:
                return _probe_busy(cand)
            _PROBE_BUSY.add(busy_key)
        try:
            from . import probe as probe_mod         # 懒加载：只有点测试按钮才需要它
            res = probe_mod.probe(cand, deep=body.deep)
        except Exception as e:       # 探针内部已吞掉一切异常，这里只兜"实现被改坏"这种情况
            res = {"ok": False, "stage": "http", "status": None, "latency_ms": 0,
                   "detail": f"探针没能跑起来：{type(e).__name__} {e}", "checked_at": bus.now_iso()}
        finally:
            with _PROBE_LOCK:
                _PROBE_BUSY.discard(busy_key)
        res["detail"] = _scrub(cand, str(res.get("detail", "")))
        # probed 摘要由探针自己给（它才知道测的是哪套配置）；漏带时按同一口径补一份——
        # 只认角色自己的字段，探针从不看进程环境里的 ANTHROPIC_*。
        res.setdefault("probed", _probe_summary(cand))
        return res

    # ---- 运行状态 / 控制 ----------------------------------------
    @app.get("/api/status")
    def status() -> dict:
        return _ok(
            room=config.ROOM,
            concurrency=config.MAX_CONCURRENCY,
            max_chain=config.MAX_CHAIN,
            heartbeat_min=config.HEARTBEAT_MIN,
            turn_timeout=config.TURN_TIMEOUT,
            work_dir=str(config.WORK_DIR),
            running=bus.running_turns(),
            totals=bus.totals(),
            **members_payload(),
        )

    @app.post("/api/wake")
    def wake(name: str | None = None, note: str = "") -> dict:
        """手动点名：以老板身份发一条消息，名单直接写进 meta，调度器照单唤醒。"""
        roster = roles.list_names()
        if name and name not in roster:
            raise HTTPException(404, "no such role")
        targets = [name] if name else roster
        text = note.strip() or "请汇报当前进展与下一步。"
        m = bus.post_human(text, mentions=targets)
        return _ok(id=m.id, targets=targets)

    @app.get("/api/workdir")
    def workdir() -> dict:
        """看员工到底产出了什么（只列工作目录）。

        目录级剪枝：隐藏目录 / node_modules / __pycache__ 整个不进栈——
        原先 rglob("*") 会先把它们内部每个条目都枚举出来再丢弃。
        """
        root = config.WORK_DIR
        items: list[dict] = []
        if root.is_dir():
            dirs = [root]
            while dirs and len(items) < 400:
                with scandir(dirs.pop()) as it:
                    for e in sorted(it, key=lambda x: x.name):
                        if e.name.startswith(".") or e.name in ("node_modules", "__pycache__"):
                            continue
                        if e.is_dir():
                            dirs.append(Path(e.path))
                        elif e.is_file():
                            st = e.stat()
                            items.append({
                                "path": _rel(Path(e.path), root),
                                "size": st.st_size,
                                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                                .isoformat(timespec="seconds"),
                            })
                            if len(items) >= 400:
                                break
        return _ok(root=str(root), files=items)

    return app


app = create_app()
