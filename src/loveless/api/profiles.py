"""系统级大模型配置端点（可以有多条，角色各自选一条）：CRUD + 设默认 + 连通性测试。

（M8 自 api.py 逐字拆出。KeyError(pid)→404 的映射按 A5 保留在本 router 的
handler 里，detail 字符串冻结——裸 KeyError 不做全局映射。）
"""

from __future__ import annotations

from fastapi import HTTPException

from .. import config
from ..core import LovelessRouter
from ..schemas import LLMProfileList, LLMProfilePatch, LLMProfilePublic, Ok, ProbeResult
from ..services import broadcast, profiles as settings, probing, roles, room as bus

router = LovelessRouter()


@router.get("/api/llm-profiles", response_model=LLMProfileList)
def list_llm_profiles() -> LLMProfileList:
    """全部大模型配置。角色的 llm_profile_id 选其中一条；0 = 系统默认那条。

    密钥同样只给 `*_set` / `*_hint`，原文永不出现（LLMProfilePublic 的结构保证）。
    """
    return LLMProfileList(profiles=[settings.public(p) for p in settings.list_profiles()])


@router.post("/api/llm-profiles", response_model=LLMProfilePublic)
def create_llm_profile(body: LLMProfilePatch) -> LLMProfilePublic:
    # 名字必填/不重名/网关地址清洗在服务层抛 LovelessBadRequest，漏斗折 400
    # （原 except ValueError→400 删除）。
    p = settings.create(body)
    # 播报只说「配没配」，永不说配的是哪把钥匙。
    broadcast.profile_created(p)
    return settings.public(p)


@router.put("/api/llm-profiles/{pid}", response_model=LLMProfilePublic)
def update_llm_profile(pid: int, body: LLMProfilePatch) -> LLMProfilePublic:
    """三态写（与角色 PUT 一致）：不传 = 保持，"" = 清空，非空 = 覆盖。"""
    try:
        p = settings.update(pid, body)           # base_url 在 apply 里清洗
    except KeyError:
        raise HTTPException(404, "no such llm profile")
    broadcast.profile_updated(p)
    return settings.public(p)


@router.delete("/api/llm-profiles/{pid}", response_model=Ok)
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
    broadcast.profile_removed(stored.name)
    return Ok()


@router.post("/api/llm-profiles/{pid}/default", response_model=LLMProfilePublic)
def set_default_llm_profile(pid: int) -> LLMProfilePublic:
    try:
        p = settings.set_default(pid)
    except KeyError:
        raise HTTPException(404, "no such llm profile")
    broadcast.default_changed(p.name)
    return settings.public(p)


@router.post("/api/llm-profiles/{pid}/probe", response_model=ProbeResult)
def probe_llm_profile(pid: int, body: LLMProfilePatch) -> ProbeResult:
    """连通性测试某条配置：库里已存值 + 表单当前值拼成候选去测，一个字节都不落库。

    与角色探针同一套判定、脱敏与「同时候测一个」限制（busy 键按配置 id 区分）。
    """
    stored = settings.get(pid)
    if stored is None:
        raise HTTPException(404, "no such llm profile")
    # 表单里的非法网关地址 → 源头抛 LovelessBadRequest，漏斗折 400（原 except 删除）
    p = settings.preview(stored, body.model_dump())     # base_url 在这清洗
    # 候选直接按「表单保存后会是什么」拼：清空的字段就是空（model/effort 只兜 config 默认），
    # 不许再走 resolved_role 把库里旧值填回来——那会测出与保存后行为相反的结论。
    cand = roles.Role(name=f"(配置 {p.name})", prompt="连通性测试占位").model_copy(update={
        "model": p.model or config.DEFAULT_MODEL,
        "effort": p.effort or config.DEFAULT_EFFORT,
        "base_url": p.base_url, "auth_token": p.auth_token, "api_key": p.api_key,
    })
    key = f"(配置 {pid})"
    with probing._PROBE_LOCK:
        if key in probing._PROBE_BUSY:
            return probing.probe_failure(cand, f"已有一个测试在跑（最长 {config.PROBE_TIMEOUT:.0f}s），等它结束再点。")
        probing._PROBE_BUSY.add(key)
    try:
        res = probing.probe(cand, resolve=False)
    except Exception as e:       # 探针内部已吞掉一切异常，这里只兜"实现被改坏"这种情况
        res = {"ok": False, "stage": "http", "status": None, "latency_ms": 0,
               "detail": f"探针没能跑起来：{type(e).__name__} {e}", "checked_at": bus.now_iso()}
    finally:
        with probing._PROBE_LOCK:
            probing._PROBE_BUSY.discard(key)
    res["detail"] = probing._scrub(cand, str(res.get("detail", "")))
    res.setdefault("probed", probing.summary(cand))
    return ProbeResult.model_validate(res)
