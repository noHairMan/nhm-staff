"""FastAPI 后端：只提供 JSON API + SSE，不含任何页面代码（前后端分离）。

进程模型：本 API 与 supervisor 是两个独立进程，共享同一个 SQLite（WAL）。
前端（Vite dev server / 构建产物）通过 /api 访问，跨域由 CORS 中间件放行。

这一层的规矩：

- **每个端点都有 response_model**（`/api/stream` 的帧除外，SSE 没有响应体可挂）。
  返回的是 schemas 里的 pydantic 模型，字段少一个、类型歪一处，序列化时就会炸出来，
  而不是等到前端渲染空白才发现——`/api/docs` 里的 schema 也因此是真的。
- **校验放在请求模型里**（schemas.RolePatch / SayBody），端点只管业务规则：
  比如「prompt 合并后不能为空」依赖库里的旧值，那只能在端点判。
- 请求校验失败的响应**折成 400 + 一句中文 detail**（见 _validation_handler）：
  FastAPI 默认回 422 + 结构化数组，但前端是把 detail 原样贴给用户看的，
  历史契约就是 400 一句话。要改成标准 422 得连前端一起改，别只动一半。
- 密钥永不进响应：读方向只有 `*_set` / `*_hint`（RolePublic 的结构保证，
  不是靠每个端点记得过滤）。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from os import scandir
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from . import bus, config, roles, settings
from .schemas import (LLMProfile, LLMProfileList, LLMProfilePatch, LLMProfilePublic, Member, MessagesResponse,
                      Ok, ProbeRequest, ProbeResult, ProbeSummary, ReadState, RoleNameResponse,
                      RolePatch, RolesResponse, SayBody, SayResponse, SseHello, StatusResponse,
                      WakeResponse, WorkdirResponse, WorkFile)


def _rel(p: Path, root: Path) -> str:
    """展示用相对路径（斜杠分隔）；不在 root 下就原样给绝对路径。"""
    q = p.relative_to(root) if p.is_relative_to(root) else p
    return str(q).replace("\\", "/")


def _field(err: dict) -> str:
    """校验错误落在哪个字段上（去掉 body/query/path 这些位置前缀）。"""
    loc = [str(x) for x in err.get("loc", ()) if x not in ("body", "query", "path")]
    return ".".join(loc) or "请求"


def _readable(exc: RequestValidationError) -> str:
    """把 pydantic 的校验错误翻成一句能直接给人看的话。

    自定义校验器抛的就是中文整句（"wake_on 只能 @me / * / off"），pydantic 会在前面
    加一段 "Value error, "，这里剥掉——历史 detail 文案不能变。
    """
    out: list[str] = []
    for err in exc.errors()[:3]:
        msg = str(err.get("msg", "")).strip()
        if msg.startswith("Value error, "):
            out.append(msg[len("Value error, "):])
        else:
            out.append(f"{_field(err)}: {msg}")
    tail = "" if len(exc.errors()) <= 3 else f"（还有 {len(exc.errors()) - 3} 处）"
    return "；".join(out) + tail


def member_views() -> list[Member]:
    """每个员工的「在不在干活 + 读到哪了」汇总。

    状态来源分两层，互不混淆：
    - 实时状态来自调度器写入的 queue_state（排队/思考/冷却），调度器没跑就没有；
    - 已读水位来自 cursors，是持久事实：unread = 他还没处理的别人发言条数。
    两者拼起来才能区分「空闲且已读完」「闲着但欠消息」「调度器根本没启动」。
    """
    names = roles.list_names()
    states = bus.member_states(config.ROOM)
    reads = bus.read_states(config.ROOM, names)
    sup_live, _ = bus.supervisor_status()

    out: list[Member] = []
    for n in names:
        st = states.get(n)
        live = st.state if st else ""
        r = reads.get(n) or ReadState()
        if not sup_live:
            shown = "offline"           # queue_state 里残留的 running/queued 都是过期信息
        elif live == "running":
            shown = "working"
        elif live == "queued":
            shown = "queued"
        elif live == "retrying":
            shown = "cooldown"
        elif r.unread:
            shown = "waiting"           # 空闲但欠消息（没被 @ 到，或等他接手）
        else:
            shown = "idle"
        out.append(Member(name=n, status=shown,            # type: ignore[arg-type]
                          detail=st.detail if st else "",
                          read_seq=r.read_seq, unread=r.unread,
                          has_cursor=r.has_cursor, last_spoke=r.last_spoke))
    return out


# 探针虽然只是一次 ping，但 /api/roles/probe 无鉴权、谁都能连点，而且最长阻塞
# config.PROBE_TIMEOUT 秒。同一角色同时只放一个进去。
_PROBE_BUSY: set[str] = set()
_PROBE_LOCK = threading.Lock()


def _scrub(role: roles.Role, text: str) -> str:
    """外发文本的最后一道密钥过滤：实现只有 roles.mask_secrets 一份，这里只管截断。"""
    return roles.mask_for(role, text)[:300]


def _gw_word(p: LLMProfile) -> str:
    """播报里的网关说法：只说配没配。"""
    return "网关已配" if (p.base_url or p.auth_token or p.api_key) else "网关未配"


def _candidate(name: str, patch: dict) -> roles.Role:
    """探针用的候选角色：已存角色是基线，body 覆盖上去；库里没有就凭空拼一个。

    拼完按角色选的大模型配置补齐留空字段——探针的契约是「测真用的时候会是什么」，
    角色留空的 model/网关在生效时本来就会继承所选配置。
    临时候选也给个占位 prompt：契约这么定，而且空 prompt 的角色在这套系统里没意义。
    """
    saved = roles.load(name) if name and roles.name_ok(name) else None
    if saved is not None:
        cand = roles.merge_update(saved, patch)
    else:
        patch = {**patch, "prompt": patch.get("prompt") or "连通性测试占位"}
        cand = roles.merge_update(roles.Role(name=name or "候选"), patch)
    return settings.resolved_role(cand)


def _probe_failed(cand: roles.Role, detail: str) -> ProbeResult:
    """探针没跑起来/正忙时的响应体：形状与真结果一致，前端不用特殊处理。"""
    return ProbeResult(ok=False, stage="http", status=None, latency_ms=0,
                       detail=detail[:300], checked_at=bus.now_iso(),
                       probed=ProbeSummary.model_validate(_summary(cand)))


def _summary(cand: roles.Role) -> dict:
    """「这次测的是哪套配置」的口径只有 probe.summary 一份（含 base_url 脱敏）。"""
    from . import probe as probe_mod
    return probe_mod.summary(cand)


def create_app() -> FastAPI:
    config.ensure_dirs()
    app = FastAPI(title="loveless", version="0.1.0", docs_url="/api/docs",
                  openapi_url="/api/openapi.json")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins(),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content={"detail": _readable(exc)})

    # ---- 群聊 ----------------------------------------------------
    @app.get("/api/messages", response_model=MessagesResponse)
    def get_messages(after: str | None = None,
                     limit: int = Query(100, ge=1, le=500)) -> MessagesResponse:
        """after 给出则返回其后的增量（前端轮询/SSE 用），否则返回最近一页。"""
        msgs = bus.since(config.ROOM, after, limit=limit) if after else bus.history(config.ROOM, limit=limit)
        return MessagesResponse(room=config.ROOM, messages=msgs, latest=bus.last_id(config.ROOM))

    @app.get("/api/stream")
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

    @app.post("/api/say", response_model=SayResponse)
    def say(body: SayBody) -> SayResponse:
        text = body.text.strip()
        if not text:
            raise HTTPException(400, "empty")
        roster = roles.list_names()
        mentioned = [m for m in (body.mentions or []) if m in roster] or \
            roles.extract_mentions(text, roster)
        m = bus.post_human(text, sender=body.sender, mentions=mentioned)
        return SayResponse(id=m.id, mentions=mentioned)

    # ---- 角色包 --------------------------------------------------
    @app.get("/api/roles", response_model=RolesResponse)
    def list_roles() -> RolesResponse:
        # RolePublic 里没有密钥原文，只有 *_set / *_hint；cursor_seen 是这里附加的读视图字段。
        return RolesResponse(roles=[roles.public_view(r, cursor_seen=bus.get_cursor(config.ROOM, r.name) is not None)
                                    for r in roles.load_all().values()])

    @app.put("/api/roles/{name}", response_model=RoleNameResponse)
    def put_role(name: str, body: RolePatch) -> RoleNameResponse:
        if not roles.name_ok(name):
            raise HTTPException(400, "角色名只能用中英文/数字/-/_")
        try:
            r = roles.merge_update(roles.load(name) or roles.Role(name=name), body.model_dump())
            if not r.prompt.strip():
                raise HTTPException(400, "prompt 不能为空")
            if r.llm_profile_id and settings.get(r.llm_profile_id) is None:
                raise HTTPException(400, f"没有 id={r.llm_profile_id} 的大模型配置，先在「大模型配置」里建一条")
            roles.save(r)         # 枚举/网关地址的校验在 roles.check_enums 里，落库前最后一道闸
        except HTTPException:
            raise
        except ValueError as e:                      # 非法 base_url、库里已有非法枚举
            raise HTTPException(400, str(e))
        # 播报只说「网关用谁的」，永不说配的是哪把钥匙。
        eff = settings.effective_llm(r)
        if roles.has_credentials(r):
            gw = "已配独立网关"
        elif settings.has_gateway(r):
            gw = "跟随配置网关"
        else:
            gw = "未配独立上游"
        bus.post(config.ROOM, config.SYSTEM_SENDER,
                 f"角色包已更新：{r.name}（配置={eff.profile_name or '未配'}, model={eff.model}, "
                 f"wake_on={r.wake_on}, {gw}）",
                 "sys", {"role": name})
        return RoleNameResponse(name=r.name)

    @app.delete("/api/roles/{name}", response_model=RoleNameResponse)
    def del_role(name: str) -> RoleNameResponse:
        if not roles.name_ok(name):
            raise HTTPException(400, "角色名非法")
        if not roles.delete(name):
            raise HTTPException(404, "no such role")
        bus.post(config.ROOM, config.SYSTEM_SENDER, f"角色已移除：{name}", "sys", {"role": name})
        return RoleNameResponse(name=name)

    @app.post("/api/roles/probe", response_model=ProbeResult)
    def probe_role(body: ProbeRequest) -> ProbeResult:
        """连通性测试：只回答「这套网关+密钥+模型能不能打通」，一个字节都不落库。

        就一次 max_tokens=1 的 ping，最多 config.PROBE_TIMEOUT 秒——不起 claude、不占员工
        配额，所以填表途中也能反复点。同步阻塞是故意的：本地工具点一下等得起，换来的是
        「保存前就能验证」，不用先写脏配置再靠 worker 失败去反推。
        """
        name = (body.name or "").strip()
        patch = body.model_dump(exclude={"name"})
        try:
            cand = _candidate(name, patch)
        except ValueError as e:      # base_url 非法，或把密钥塞进了 URL 的 userinfo
            raise HTTPException(400, str(e))
        busy_key = cand.name or "(未命名)"
        with _PROBE_LOCK:
            if busy_key in _PROBE_BUSY:
                return _probe_failed(cand, f"这个角色已有一个测试在跑（最长 {config.PROBE_TIMEOUT:.0f}s），等它结束再点。")
            _PROBE_BUSY.add(busy_key)
        try:
            from . import probe as probe_mod         # 懒加载：只有点测试按钮才需要它
            res = probe_mod.probe(cand)
        except Exception as e:       # 探针内部已吞掉一切异常，这里只兜"实现被改坏"这种情况
            res = {"ok": False, "stage": "http", "status": None, "latency_ms": 0,
                   "detail": f"探针没能跑起来：{type(e).__name__} {e}", "checked_at": bus.now_iso()}
        finally:
            with _PROBE_LOCK:
                _PROBE_BUSY.discard(busy_key)
        res["detail"] = _scrub(cand, str(res.get("detail", "")))
        res.setdefault("probed", _summary(cand))
        return ProbeResult.model_validate(res)

    # ---- 系统级大模型配置（可以有多条，角色各自选一条）------------
    @app.get("/api/llm-profiles", response_model=LLMProfileList)
    def list_llm_profiles() -> LLMProfileList:
        """全部大模型配置。角色的 llm_profile_id 选其中一条；0 = 系统默认那条。

        密钥同样只给 `*_set` / `*_hint`，原文永不出现（LLMProfilePublic 的结构保证）。
        """
        return LLMProfileList(profiles=[settings.public(p) for p in settings.list_profiles()])

    @app.post("/api/llm-profiles", response_model=LLMProfilePublic)
    def create_llm_profile(body: LLMProfilePatch) -> LLMProfilePublic:
        try:
            p = settings.create(body)
        except ValueError as e:
            raise HTTPException(400, str(e))
        # 播报只说「配没配」，永不说配的是哪把钥匙。
        bus.post(config.ROOM, config.SYSTEM_SENDER,
                 f"大模型配置已新建：{p.name}（model={p.model or '未配'}，{_gw_word(p)}）", "sys")
        return settings.public(p)

    @app.put("/api/llm-profiles/{pid}", response_model=LLMProfilePublic)
    def update_llm_profile(pid: int, body: LLMProfilePatch) -> LLMProfilePublic:
        """三态写（与角色 PUT 一致）：不传 = 保持，"" = 清空，非空 = 覆盖。"""
        try:
            p = settings.update(pid, body)           # base_url 在 apply 里清洗
        except KeyError:
            raise HTTPException(404, "no such llm profile")
        except ValueError as e:
            raise HTTPException(400, str(e))
        bus.post(config.ROOM, config.SYSTEM_SENDER,
                 f"大模型配置已更新：{p.name}（model={p.model or '未配'}，{_gw_word(p)}）", "sys")
        return settings.public(p)

    @app.delete("/api/llm-profiles/{pid}", response_model=Ok)
    def delete_llm_profile(pid: int) -> Ok:
        stored = settings.get(pid)           # 预检只为拿播报要的名字
        if stored is None:
            raise HTTPException(404, "no such llm profile")
        try:
            settings.delete(pid)             # 内部会重查：行没了抛 KeyError
        except KeyError:
            # get→delete 两步之间可能被并发的 DELETE 抢先删掉（同步端点跑线程池，可重叠）；
            # 与 update / set_default 同一契约回 404，漏了这句 FastAPI 就兜成 500
            raise HTTPException(404, "no such llm profile")
        bus.post(config.ROOM, config.SYSTEM_SENDER,
                 f"大模型配置已删除：{stored.name}（引用它的角色已改回跟随默认）", "sys")
        return Ok()

    @app.post("/api/llm-profiles/{pid}/default", response_model=LLMProfilePublic)
    def set_default_llm_profile(pid: int) -> LLMProfilePublic:
        try:
            p = settings.set_default(pid)
        except KeyError:
            raise HTTPException(404, "no such llm profile")
        bus.post(config.ROOM, config.SYSTEM_SENDER, f"系统默认大模型配置已切换为：{p.name}", "sys")
        return settings.public(p)

    @app.post("/api/llm-profiles/{pid}/probe", response_model=ProbeResult)
    def probe_llm_profile(pid: int, body: LLMProfilePatch) -> ProbeResult:
        """连通性测试某条配置：库里已存值 + 表单当前值拼成候选去测，一个字节都不落库。

        与角色探针同一套判定、脱敏与「同时候测一个」限制（busy 键按配置 id 区分）。
        """
        stored = settings.get(pid)
        if stored is None:
            raise HTTPException(404, "no such llm profile")
        try:
            p = settings.preview(stored, body.model_dump())     # base_url 在这清洗
        except ValueError as e:
            raise HTTPException(400, str(e))
        # 候选直接按「表单保存后会是什么」拼：清空的字段就是空（model/effort 只兜 config 默认），
        # 不许再走 resolved_role 把库里旧值填回来——那会测出与保存后行为相反的结论。
        cand = roles.Role(name=f"(配置 {p.name})", prompt="连通性测试占位").model_copy(update={
            "model": p.model or config.DEFAULT_MODEL,
            "effort": p.effort or config.DEFAULT_EFFORT,
            "base_url": p.base_url, "auth_token": p.auth_token, "api_key": p.api_key,
        })
        key = f"(配置 {pid})"
        with _PROBE_LOCK:
            if key in _PROBE_BUSY:
                return _probe_failed(cand, f"已有一个测试在跑（最长 {config.PROBE_TIMEOUT:.0f}s），等它结束再点。")
            _PROBE_BUSY.add(key)
        try:
            from . import probe as probe_mod         # 懒加载：只有点测试按钮才需要它
            res = probe_mod.probe(cand, resolve=False)
        except Exception as e:       # 探针内部已吞掉一切异常，这里只兜"实现被改坏"这种情况
            res = {"ok": False, "stage": "http", "status": None, "latency_ms": 0,
                   "detail": f"探针没能跑起来：{type(e).__name__} {e}", "checked_at": bus.now_iso()}
        finally:
            with _PROBE_LOCK:
                _PROBE_BUSY.discard(key)
        res["detail"] = _scrub(cand, str(res.get("detail", "")))
        res.setdefault("probed", _summary(cand))
        return ProbeResult.model_validate(res)

    # ---- 运行状态 / 控制 ----------------------------------------
    @app.get("/api/status", response_model=StatusResponse)
    def status() -> StatusResponse:
        live, age = bus.supervisor_status()
        return StatusResponse(
            room=config.ROOM,
            concurrency=config.MAX_CONCURRENCY,
            max_chain=config.MAX_CHAIN,
            heartbeat_min=config.HEARTBEAT_MIN,
            turn_timeout=config.TURN_TIMEOUT,
            work_dir=str(config.WORK_DIR),
            running=bus.running_turns(),
            totals=bus.totals(),
            supervisor_live=live,
            supervisor_age=age,
            latest_seq=bus.latest_seq(config.ROOM),
            members=member_views(),
        )

    @app.post("/api/wake", response_model=WakeResponse)
    def wake(name: str | None = None, note: str = "") -> WakeResponse:
        """手动点名：以老板身份发一条消息，名单直接写进 meta，调度器照单唤醒。"""
        roster = roles.list_names()
        if name and name not in roster:
            raise HTTPException(404, "no such role")
        targets = [name] if name else roster
        text = note.strip() or "请汇报当前进展与下一步。"
        m = bus.post_human(text, mentions=targets)
        return WakeResponse(id=m.id, targets=targets)

    @app.get("/api/workdir", response_model=WorkdirResponse)
    def workdir() -> WorkdirResponse:
        """看员工到底产出了什么（只列工作目录）。

        目录级剪枝：隐藏目录 / node_modules / __pycache__ 整个不进栈——
        原先 rglob("*") 会先把它们内部每个条目都枚举出来再丢弃。
        """
        root = config.WORK_DIR
        items: list[WorkFile] = []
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
                            items.append(WorkFile(
                                path=_rel(Path(e.path), root),
                                size=st.st_size,
                                mtime=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                                .isoformat(timespec="seconds"),
                            ))
                            if len(items) >= 400:
                                break
        return WorkdirResponse(root=str(root), files=items)

    return app


app = create_app()
