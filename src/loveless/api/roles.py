"""角色包端点：列表 / PUT / DELETE / 连通性测试。（M8 自 api.py 逐字拆出；
多组合改造：角色播报发到收编它的每个组合，删除时摘除各组合的引用。）"""

from __future__ import annotations

from fastapi import HTTPException

from .. import config
from ..core import LovelessRouter
from ..schemas import ProbeRequest, ProbeResult, RoleNameResponse, RolePatch, RolesResponse
from ..services import broadcast, groups, profiles as settings, probing, roles, room as bus

router = LovelessRouter()


@router.get("/api/roles", response_model=RolesResponse)
def list_roles() -> RolesResponse:
    # RolePublic 里没有密钥原文，只有 *_set / *_hint；cursor_seen 是这里附加的读视图字段。
    # 多组合后游标按 (房间, 角色) 记账，这里回答「在**任一**组合里上岗过没有」。
    return RolesResponse(roles=[roles.public_view(
        r, cursor_seen=any(bus.get_cursor(room, r.name) is not None
                           for room in groups.rooms_of_role(r.name)))
        for r in roles.load_all().values()])


@router.put("/api/roles/{name}", response_model=RoleNameResponse)
def put_role(name: str, body: RolePatch) -> RoleNameResponse:
    if not roles.name_ok(name):
        raise HTTPException(400, "角色名只能用中英文/数字/-/_")
    # 合并 + prompt 非空 + 所选配置存在性 + 落库都在服务层（roles.upsert_role）；
    # 校验不过它抛 LovelessBadRequest，全局漏斗折成 400 + str(e)
    # （原手写的两处 HTTPException(400) 与 except ValueError→400 收敛进漏斗）。
    r = roles.upsert_role(name, body.model_dump())
    # 播报只说「网关用谁的」，永不说配的是哪把钥匙；发到收编它的每个组合
    eff = settings.effective_llm(r)
    if roles.has_credentials(r):
        gw = "已配独立网关"
    elif settings.has_gateway(r):
        gw = "跟随配置网关"
    else:
        gw = "未配独立上游"
    broadcast.role_updated(r, eff, gw, name, groups.rooms_of_role(r.name))
    return RoleNameResponse(name=r.name)


@router.delete("/api/roles/{name}", response_model=RoleNameResponse)
def del_role(name: str) -> RoleNameResponse:
    if not roles.name_ok(name):
        raise HTTPException(400, "角色名非法")
    rooms = groups.rooms_of_role(name)       # 先记下它身在哪些组合，删完逐间播报
    if not roles.delete(name):
        raise HTTPException(404, "no such role")
    groups.remove_role_everywhere(name)      # 摘除引用：组合成员里不再躺死名字
    broadcast.role_removed(name, rooms)
    return RoleNameResponse(name=name)


@router.post("/api/roles/probe", response_model=ProbeResult)
def probe_role(body: ProbeRequest) -> ProbeResult:
    """连通性测试：只回答「这套网关+密钥+模型能不能打通」，一个字节都不落库。

    就一次 max_tokens=1 的 ping，最多 config.PROBE_TIMEOUT 秒——不起 claude、不占员工
    配额，所以填表途中也能反复点。同步阻塞是故意的：本地工具点一下等得起，换来的是
    「保存前就能验证」，不用先写脏配置再靠 worker 失败去反推。
    """
    name = (body.name or "").strip()
    patch = body.model_dump(exclude={"name"})
    # 网关地址非法 → 源头抛 LovelessBadRequest，全局漏斗折 400（原 except ValueError→400 删除）
    cand = probing._candidate(name, patch)
    busy_key = cand.name or "(未命名)"
    with probing._PROBE_LOCK:
        if busy_key in probing._PROBE_BUSY:
            return probing.probe_failure(cand, f"这个角色已有一个测试在跑（最长 {config.PROBE_TIMEOUT:.0f}s），等它结束再点。")
        probing._PROBE_BUSY.add(busy_key)
    try:
        res = probing.probe(cand)
    except Exception as e:       # 探针内部已吞掉一切异常，这里只兜"实现被改坏"这种情况
        res = {"ok": False, "stage": "http", "status": None, "latency_ms": 0,
               "detail": f"探针没能跑起来：{type(e).__name__} {e}", "checked_at": bus.now_iso()}
    finally:
        with probing._PROBE_LOCK:
            probing._PROBE_BUSY.discard(busy_key)
    res["detail"] = probing._scrub(cand, str(res.get("detail", "")))
    res.setdefault("probed", probing.summary(cand))
    return ProbeResult.model_validate(res)
