"""角色包：定义存在 SQLite 的 roles 表里，不再以 roles/*.yaml 为存储。

一个角色 = 系统提示词 + 模型/权限/工具/MCP/插件 + 它自己的上游网关（base_url + 密钥）。
大模型五个字段（model / effort / base_url / auth_token / api_key）**留空 = 跟随系统级
配置**（settings.effective_llm 是解析的唯一出口）；本模块只管存取与角色域规则，不解析。
本模块是这个领域的唯一事实源：名字文法、合法取值、子进程环境注入、对外脱敏视图、
读写仓储都在这里，api / cli / worker / 前端一律复用，别再各自抄一份。

分层（这次改造的分工）：
    schemas.Role       字段与默认值（pydantic）
    models.RoleRow     列与类型（SQLAlchemy），行 → Role 的转换
    db.migrate()       建表 + 给老库 ALTER 补列——所以「加一个字段」= 改两处：
                       Role 加字段、RoleRow 加列；漏了第二处有自检咬你
                       （t_role_fields_and_columns_stay_in_sync）。
    本模块             读写仓储 + 领域规则，一条裸 SQL 都没有

roles/*.yaml 已随内置角色一并移除（仓库不内置任何角色，也没有首启种子导入）；
yaml 只剩备份交换格式（loveless roles-import/export，显式路径）。密钥只在库里，
export 永远不把它写回文件——别把 token 提交进 git。

（M5 落位 services/roles.py；M9 拆除旧路径垫片，本模块即角色仓储的唯一入口。）
"""

from __future__ import annotations

import re

from sqlalchemy import delete as sa_delete      # 本模块有个同名仓储函数 delete()，别撞
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .. import models
from ..core import db, LovelessBadRequest
from ..models import LLMProfileRow, RoleRow
from ..schemas import PERMISSION_MODES, SECRET_FIELDS, WAKE_ONS, Role, RolePublic
# 密钥脱敏基建住在 services/masking.py（M4 剥离）：本模块只用 clean_base_url，
# 其余脱敏旧名（mask_secrets / secret_values / ambient_secrets / mask_for）由消费者
# 直取 services.masking（M9 垫片拆除后旧聚合面不再存在）。
from . import room as bus
from .masking import clean_base_url

# 字段名清单：merge_update / to_dict 都靠它过滤，别让未知键悄悄进库。
_FIELDS = tuple(Role.model_fields)
# 角色名文法：本模块是唯一事实源，api/cli/worker 一律复用，不要再抄一份正则。
_NAME_OK = re.compile(r"^[\w一-鿿][\w一-鿿\-]{0,31}$")


def name_ok(name: str) -> bool:
    return bool(_NAME_OK.match(name or ""))


# ---------------------------------------------------------------- 视图与部分更新


def to_dict(role: Role) -> dict:
    """角色的完整视图（含密钥）：只有本进程内部用，出接口一律走 public_dict。"""
    return role.model_dump()


def public_dict(role: Role) -> dict:
    """给接口/前端的视图：密钥永不外泄，只回「配没配 + 尾 4 位」。

    形状由 RolePublic 定义（读方向的唯一事实源），这里只还原成 dict 供老调用方用。
    """
    return RolePublic.from_role(role).model_dump(exclude={"cursor_seen"})


def public_view(role: Role, *, cursor_seen: bool | None = None) -> RolePublic:
    """出接口的模型本体（api 直接 return 它）。"""
    return RolePublic.from_role(role, cursor_seen=cursor_seen)


def merge_update(role: Role, patch: dict) -> Role:
    """部分更新：patch 里非 None 的已知字段覆盖到 role（api 的 PUT 与 cli 的 add 共用）。

    密钥的三态靠 None 区分：不传 = 保持原值，传 "" = 清空，传非空 = 覆盖。
    未知键与 name 一律丢弃——主键不可变，未知键进不了列。
    """
    for k, v in patch.items():
        if v is None or k not in _FIELDS or k == "name":
            continue
        if k == "base_url":
            v = clean_base_url(str(v))
        elif k in SECRET_FIELDS or k == "model":
            v = str(v).strip()
        elif k == "llm_profile_id":
            v = max(0, int(v))
        setattr(role, k, v)
    return role


def wakeable(role: Role | None) -> bool:
    """这个角色的轮次该不该被调度器排出去（手动上岗和 wake_on=off 都不排）。"""
    return bool(role) and role.auto_start and role.wake_on != "off"


def remembers(role: Role | None) -> bool:
    """这个角色开没开长期记忆。库里存的是字符串，写 on/true/yes 都算开。"""
    return bool(role) and str(role.memory).strip().lower() in ("on", "true", "yes", "1")


def has_credentials(role: Role) -> bool:
    """这个角色是不是自带上游配置。没自带 = 跟随系统级配置（settings.has_gateway 判断
    系统有没有配）；系统也没配才是「由 CLI 自己的环境/登录态决定」。
    前端与播报文案都据这句话讲，别说成"沿用应用全局配置"。
    """
    return bool(role and (role.base_url or role.auth_token or role.api_key))


# ---------------------------------------------------------------- 仓储（ORM）

_VERSION_KEY = "roles_version"          # 每次写入 +1，registry 靠它判缓存是否过期

_CACHE: dict[str, Role] = {}
_CACHE_V = -1


def check_enums(role: Role) -> None:
    """枚举校验的闸口。放在写库前最后一个汇合点，而不是放在某个入口。

    重构时曾把这两条挪进请求模型 RolePatch——那只管住了「这次传了什么」，
    管不住「库里已经躺着一副非法值」（手工 UPDATE、老版本写坏的）。
    那种角色被 PUT 一次（哪怕只改 prompt）就会把非法值原样播报进无鉴权群聊，
    还会当作 --permission-mode 传给 claude。所以：入口可以宽，落库必须严。

    拒绝时抛 LovelessBadRequest（ValueError 子类，M8 起）：api 层漏斗把它折成
    400 + str(e)，其余调用方（seed 导入、cli）的 except ValueError 零改动。
    """
    if role.wake_on not in WAKE_ONS:
        raise LovelessBadRequest(f"wake_on 只能 {' / '.join(WAKE_ONS)}")
    if role.permission_mode not in PERMISSION_MODES:
        raise LovelessBadRequest(f"permission_mode 只能 {' / '.join(PERMISSION_MODES)}")


def _upsert(s: Session, role: Role) -> None:
    """在调用方的事务里写整行（save 与 yaml 导入共用这一条语句）。

    主键 name 不参与 UPDATE SET；写完顺手推进缓存版本号，和行变更同一个事务落。
    """
    check_enums(role)
    vals = models.role_values(role, updated=db.now_iso())
    stmt = sqlite_insert(RoleRow).values(**vals)
    s.execute(stmt.on_conflict_do_update(
        index_elements=["name"],
        set_={k: getattr(stmt.excluded, k) for k in vals if k != "name"}))
    bus.bump(s, _VERSION_KEY)


def reset_process_state() -> None:
    """丢掉本进程的角色缓存——自检换库（bus.reconnect）后必须调。"""
    global _CACHE, _CACHE_V
    _CACHE = {}
    _CACHE_V = -1


def save(role: Role) -> str:
    """落库（整行覆盖），返回角色名。非法名直接抛，别让脏主键进表。

    model / effort 不再回落默认值：空串 = 跟随系统级配置，是存进库里的合法语义
    （生效值由 settings.effective_llm 在使用时解析，永远非空）。
    """
    if not name_ok(role.name):
        raise ValueError(f"非法角色名：{role.name!r}")
    role.base_url = clean_base_url(role.base_url)
    role.model = (role.model or "").strip()
    role.effort = (role.effort or "").strip()
    with db.tx() as s:
        _upsert(s, role)
    return role.name


def upsert_role(name: str, patch: dict) -> Role:
    """PUT /api/roles/{name} 的服务层落库闸：合并 → prompt 非空 → 所选配置存在 → 落库。

    校验不过抛 LovelessBadRequest（ValueError 子类，M8 起）：api 层的全局漏斗折成
    400 + str(e)——原 handler 手写的「prompt 不能为空」/ FK 缺失两条 HTTPException(400)
    与一条 except ValueError→400 由此收敛进漏斗。
    cli 的 add **不走本函数**（不获得 prompt 非空检查，CLI 行为零变化）。
    FK 存在性直查 llm_profiles 表行而不 import profiles——白名单边上 profiles 反手
    import roles，顶层会转圈；此处与 profiles.get 同一张表、同一个主键读，语义等价。
    """
    r = merge_update(load(name) or Role(name=name), patch)
    if not r.prompt.strip():
        raise LovelessBadRequest("prompt 不能为空")
    if r.llm_profile_id:
        with db.ro() as s:
            known = s.get(LLMProfileRow, r.llm_profile_id) is not None
        if not known:
            raise LovelessBadRequest(
                f"没有 id={r.llm_profile_id} 的大模型配置，先在「大模型配置」里建一条")
    save(r)         # 枚举/网关地址的校验在 check_enums 里，落库前最后一道闸
    return r


def load(name: str) -> Role | None:
    """读一个可直接改写的副本。

    api 的 PUT 与 cli 的 add 都会 setattr 后再 save，所以它不走 registry() 的缓存；
    只读取属性请用 get()。非法名一律当「不存在」，调用方原有 None 分支即可兜住。
    """
    if not name_ok(name):
        return None
    with db.ro() as s:
        row = s.get(RoleRow, name)
        return row.to_role() if row is not None else None


def delete(name: str) -> bool:
    """从库里删掉一个角色，返回是否真删了（没删到就不推进版本号）。"""
    if not name_ok(name):
        return False
    with db.tx() as s:
        hit = s.execute(sa_delete(RoleRow).where(RoleRow.name == name)).rowcount
    if hit:
        bus.meta_bump(_VERSION_KEY)
    return bool(hit)


def detach_profile(s: Session, profile_id: int) -> int:
    """删大模型配置时把还指着它的角色挪回「跟随默认」（llm_profile_id = 0）。

    在调用方的事务里做，缓存版本号同事务推进——否则 registry() 缓存里还是旧 id。
    返回挪了几个角色。
    """
    hit = s.execute(update(RoleRow).where(RoleRow.llm_profile_id == profile_id)
                    .values(llm_profile_id=0)).rowcount
    if hit:
        bus.bump(s, _VERSION_KEY)
    return hit


def list_names() -> list[str]:
    """花名册（按名字排序）。这条不缓存：调度器每秒问的是 registry()，
    而这个在角色增删后要立刻反映到前端与播报里。"""
    with db.ro() as s:
        return list(s.scalars(select(RoleRow.name).order_by(RoleRow.name)).all())


def registry() -> dict[str, Role]:
    """全部角色的缓存视图。**返回的是共享对象，只读用**（要改就调 load()）。

    调度器主循环每秒要问「谁是 leader / 谁能上岗」，逐次全表读 + 解码纯属浪费；
    这里按写入版本号失效，命中只花一次主键读。缓存里放的是 Role 记录，
    不是 ORM 行——库对象不出会话，身份映射就不会跨请求复活。
    """
    global _CACHE, _CACHE_V
    try:
        v = int(bus.meta_get(_VERSION_KEY, "0") or 0)
    except (TypeError, ValueError):
        v = -1
    if v != _CACHE_V:
        with db.ro() as s:
            _CACHE = {r.name: r.to_role() for r in
                      s.scalars(select(RoleRow).order_by(RoleRow.name)).all()}
        _CACHE_V = v
    return _CACHE


def get(name: str) -> Role | None:
    """缓存版单角色读取（只读场景，如判断 is_leader / auto_start）。"""
    return registry().get(name)


def load_all() -> dict[str, Role]:
    return registry()


def columns() -> tuple[str, ...]:
    """roles 表的列名（自检用它对齐 Role 的字段，防止加字段漏加列）。"""
    return tuple(c.name for c in RoleRow.__table__.columns)
