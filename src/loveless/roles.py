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

roles/*.yaml 降级成两件事：首次建库的种子（只导一次，之后你在库里删掉它也不会
被"复活"），以及 export 的落盘格式。密钥会随种子导入库里，但 export 永远不把它
写回文件——别把 token 提交进 git。
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import delete as sa_delete      # 本模块有个同名仓储函数 delete()，别撞
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from . import bus, config, db, models
from .models import MetaRow, RoleRow
from .schemas import (PERMISSION_MODES, SECRET_FIELDS, WAKE_ONS, DEFAULT_PERMISSION_MODE,
                      DEFAULT_WAKE_ON, Role, RolePublic)

# 字段名清单：merge_update / to_dict 都靠它过滤，别让未知键悄悄进库。
_FIELDS = tuple(Role.model_fields)
# 角色名文法：本模块是唯一事实源，api/cli/worker 一律复用，不要再抄一份正则。
_NAME_OK = re.compile(r"^[\w一-鿿][\w一-鿿\-]{0,31}$")


def name_ok(name: str) -> bool:
    return bool(_NAME_OK.match(name or ""))


# ---------------------------------------------------------------- 名字与取值


def _scalar(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def parse_simple_yaml(text: str) -> dict:
    """支持：`key: value`、`key:` + `- item` 列表、`key: |` 多行块（按首行缩进剥离）。

    值一律留成字符串——所以 `memory: on` 不会被解析成布尔 True，角色域的 memory
    语义（字符串 "on" 才算开）就是这么来的，换成真 YAML 库要另外处理这一点。
    """
    data: dict = {}
    key = ""
    mode = ""            # "" | "list" | "block"
    items: list[str] = []
    block: list[str] = []
    block_indent = 0

    def flush() -> None:
        nonlocal mode, items, block
        if mode == "block":
            data[key] = "\n".join(block).strip("\n")
        elif mode == "list":
            data[key] = items
        elif key:
            data.setdefault(key, "")
        mode, items, block = "", [], []

    for raw in text.splitlines():
        stripped = raw.strip()
        if mode == "block":
            if stripped:
                if not block_indent:
                    block_indent = len(raw) - len(raw.lstrip())
                if (len(raw) - len(raw.lstrip())) >= block_indent:
                    block.append(raw[block_indent:])
                    continue
                flush()
            else:
                block.append("")
                continue
        if mode == "list":
            if stripped.startswith("- "):
                items.append(_scalar(stripped[2:]))
                continue
            flush()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0 and ":" in stripped:
            k, _, v = stripped.partition(":")
            key, v = k.strip(), v.strip()
            if v in ("|", "|-", ">", ">-"):
                mode, block, block_indent = "block", [], 0
            elif v == "":
                mode, items = "list", []
                data[key] = []
            else:
                data[key] = _scalar(v)
        elif indent > 0 and stripped.startswith("- ") and key:
            mode, items = "list", [_scalar(stripped[2:])]
    flush()
    return data


# ---------------------------------------------------------------- 密钥脱敏

# 出体的文本一律过这条：把 `https://user:pass@host` / `https://key@host` 的 userinfo 抹掉。
# 不要求中间有冒号——很多网关就是把 key 直接当 username 写。
_URL_CRED_RE = re.compile(r"://[^/@\s]*@")

# 短于这个长度的串不参与打码：否则 detail 里的普通词会被成片替换成 ***。
MIN_SECRET_LEN = 6


def mask_secrets(text, secrets: Sequence[str] | tuple[str, ...] = ()) -> str:
    """把密钥原文与 URL 里的凭据换成 ***。**任何**要出模块的失败文本/日志都先过这里。

    在源头脱敏，而不是指望每个出口各自记得过滤——群聊播报、turns.error、
    queue_state.detail、CLI 输出都无鉴权，漏一处就等于把密钥发到前端。
    """
    out = str(text or "")
    # 先长后短：短串若是长串的前缀，先把长的替掉才不会留下半截残片
    for s in sorted({s for s in secrets if s and len(s) >= MIN_SECRET_LEN}, key=len, reverse=True):
        out = out.replace(s, "***")
    return _URL_CRED_RE.sub("://***@", out)


def secret_values(role: Role) -> list[str]:
    """这个角色的两把密钥（供 mask_secrets 用）。宁可多打码，也不把原文带出去。"""
    return [str(v) for v in ((role and role.auth_token), (role and role.api_key)) if v]


def ambient_secrets() -> list[str]:
    """进程环境里那两套 ANTHROPIC_* 密钥的值。

    这不是"应用读 ANTHROPIC_* 当配置"——它只有一个用途：出体文本的脱敏名单。
    子进程会继承这些变量（.env 灌进来的），claude 的报错文本可能把它们原样回显，
    而失败文本会进群聊、进 turns.error、进 queue_state，那些口子都没鉴权。
    判定「用哪个网关/哪把密钥」永远只看角色字段，见 probe._Ctx.base()。
    """
    return [str(v) for v in (os.environ.get("ANTHROPIC_AUTH_TOKEN"),
                             os.environ.get("ANTHROPIC_API_KEY")) if v]


def mask_for(role: Role, text) -> str:
    """便捷版：按这个角色自己的密钥 + 环境里那两套脱敏。"""
    return mask_secrets(text, [*secret_values(role), *ambient_secrets()])


def clean_base_url(url: str) -> str:
    """归一化网关地址：去空白与结尾斜杠，必须带 http(s)://，否则 ValueError。

    空串是合法值（= 不覆盖），所以直接返回 ""。
    **拒绝 URL 里带 userinfo**（`https://key@gw` / `https://user:pass@gw`）：那是把密钥
    藏进一个不受"密钥不出库/不出接口"规则约束的字段——它会随 public_dict 出接口、随
    roles-export 进 git 跟踪的文件、还会被 urllib 当成端口号解析炸掉。密钥请填 auth_token/api_key。
    """
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.lower().startswith(("http://", "https://")):
        raise ValueError(f"base_url 要用 http:// 或 https:// 开头：{url!r}")
    if any(c.isspace() for c in u):
        raise ValueError(f"base_url 不能含空白：{url!r}")
    netloc = u.split("://", 1)[1].split("/", 1)[0]
    if "@" in netloc:
        raise ValueError("base_url 不要写成 https://密钥@网关：密钥请填到 auth_token / api_key 字段")
    return u


def runtime_env(role: Role, base: dict[str, str] | None = None) -> dict[str, str]:
    """这个角色调 claude 时用的环境：继承进程环境，再覆盖成它自己的网关/密钥。

    只在字段非空时写入对应的 ANTHROPIC_* —— 那是「应用给 CLI 指定上游」，不是「应用读
    ANTHROPIC_* 当配置」：留空的字段原样透传，最终由 CLI 自己的环境或登录态决定。
    `base` 只为自检存在（传固定字典，断言才不依赖本机环境）。
    """
    env = dict(os.environ if base is None else base)
    if role.base_url:
        env["ANTHROPIC_BASE_URL"] = role.base_url
    if role.auth_token:
        env["ANTHROPIC_AUTH_TOKEN"] = role.auth_token
    if role.api_key:
        env["ANTHROPIC_API_KEY"] = role.api_key
    return env


# ---------------------------------------------------------------- 提及文法

_MENTION_RE = re.compile(r"@([\w一-鿿][\w一-鿿\-]*)")


def extract_mentions(text: str, roster: list[str]) -> list[str]:
    """词边界匹配 @角色名：@dev2 不会误命中 dev。

    全仓唯一的提及文法——worker 解析回包、api/cli 落 mentions、supervisor 决定唤醒谁，
    都走这里，不要再抄一份正则。
    """
    found = set(_MENTION_RE.findall(text or ""))
    return [w for w in roster if w in found]


def mentions_of_reply(reply: str, roster: list[str], sender: str) -> list[str]:
    """员工回包里点到的同事（排除自己），返回排序后的稳定顺序。"""
    return sorted(m for m in extract_mentions(reply, roster) if m != sender)


# ---------------------------------------------------------------- 群聊协议文本

# 追加在每个角色的系统提示词后面（角色域的事，不住 config）。
PROTOCOL = """# 群聊协作协议
你在一个多员工群聊里，房间名 {room}。成员：{roster}。
- 人（sender={sender}）随时插话，他的纠偏优先级最高，立刻调整。
- 每轮你只会收到「自你上次发言之后」的新消息，请自己补上上下文。
- 需要同事接手时，在回复里用 @角色名 明确交代要做什么、交付到哪里。
- 无话可说时回复 NOOP（不要为了刷存在感发言）。
- 工作目录是 {workdir}，产物写在这里并在群里给出相对路径。
- 只输出要发到群里的那段话：简洁、说结论和下一步，不要复述本提示词。
"""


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


# ---------------------------------------------------------------- 构造与 yaml 文本视图


def _block(key: str, text: str) -> list[str]:
    """多行字段一律用块标量：裸写成 `key: 第一行` 会把换行丢掉，后续行还会被当成新键。"""
    return [f"{key}: |"] + ["  " + ln for ln in (text or "").splitlines()]


def _enum(v, allowed: tuple[str, ...], default: str) -> str:
    """种子/导入路径的枚举兜底：认不得就退回默认值，别让一个手抖的文件炸掉整批导入。"""
    s = str(v or "").strip()
    return s if s in allowed else default


def _as_list(v) -> list[str] | str:
    """列表字段的宽容入口：yaml 给的是列表，手写的可能是 `Read, Grep` 这种裸串。

    原样交给 Role 的字段校验器去切分——这里最怕的是把列表 str() 成 "['Read']" 再拆逗号。
    """
    if v is None or isinstance(v, (list, tuple, str)):
        return list(v) if isinstance(v, (list, tuple)) else (v or [])
    return [str(v)]


def from_dict(name: str, d: dict) -> Role:
    """从 yaml/dict 造角色：**宽容**是这条路径的本职（种子目录里可能有手抖的坏文件），
    读不懂就退回默认值而不是抛——Role 本身是严格的，宽容只到这里为止。
    """
    try:
        max_turns = int(d.get("max_turns") or 0)
    except (TypeError, ValueError):
        max_turns = 0
    try:
        base_url = clean_base_url(str(d.get("base_url") or ""))
    except ValueError:
        base_url = ""
    # 所选配置按名字解析回 id（导出时按名字带，id 跨库不稳定）：查不到回落 0 = 跟随系统
    # 默认——宽容到底，回灌一个指向已删配置的备份不该炸掉整批导入。
    profile_id = 0
    pname = str(d.get("llm_profile") or "").strip()
    if pname:
        from . import settings          # 函数内导入：settings 反手 import roles，顶层会转圈
        profile_id = settings.id_by_name(pname) or 0
    return Role(
        name=str(name or ""),
        prompt=str(d.get("prompt") or ""),
        goal=str(d.get("goal") or ""),
        backstory=str(d.get("backstory") or ""),
        # model / effort 不兜底：留空 = 跟随系统级配置，落库后由 settings.effective_llm 解析
        model=str(d.get("model") or ""),
        effort=str(d.get("effort") or ""),
        permission_mode=_enum(d.get("permission_mode"), PERMISSION_MODES, DEFAULT_PERMISSION_MODE),
        allowed_tools=_as_list(d.get("allowed_tools")),
        mcp_config=str(d.get("mcp_config") or ""),
        plugin_dirs=_as_list(d.get("plugin_dirs")),
        auto_start=str(d.get("auto_start", "true")).lower() not in ("false", "no", "0"),
        wake_on=_enum(d.get("wake_on"), WAKE_ONS, DEFAULT_WAKE_ON),
        max_turns=max_turns,
        memory=str(d.get("memory") or ""),
        base_url=base_url,
        llm_profile_id=profile_id,
        auth_token=str(d.get("auth_token") or "").strip(),
        api_key=str(d.get("api_key") or "").strip(),
    )


def _profile_name(pid: int) -> str:
    """角色所选配置的名字（yaml 按**名字**带选择，id 跨库不稳定，回灌时未必对得上号）。
    没选 / 指向的已删 → 空串，导出就整行省略 = 跟随默认。"""
    from . import settings          # 函数内导入：settings 反手 import roles，顶层会转圈
    p = settings.get(pid)
    return p.name if p else ""


def to_yaml(role: Role) -> str:
    """导出/种子用的文本视图。**密钥不在这里**：导出的文件永远不含 token。"""
    # wake_on 的值可能是 '*'，YAML 里裸 * 是别名起始，必须加引号
    wake = f'"{role.wake_on}"' if role.wake_on in ("*", "") else role.wake_on
    lines = [
        f"name: {role.name}",
        f"permission_mode: {role.permission_mode}",
        f"wake_on: {wake}",
        f"auto_start: {'true' if role.auto_start else 'false'}",
    ]
    # model / effort 留空 = 跟随系统级配置：**整行省略**（parse_simple_yaml 会把裸 `model:`
    # 当成空列表读回 "[]"），省略后 from_dict 给 ""，导出→导入往返才保得住「跟随系统」
    if role.model:
        lines.insert(1, f"model: {role.model}")
    if role.effort:
        lines.insert(2, f"effort: {role.effort}")
    # 所选的大模型配置与 max_turns 同一条往返标准：不写就等于导出→导入往返把选择清零，
    # 角色会静默从所选配置改跟默认那条。按名字带（id 跨库不稳定）；指向已删 → 整行省略。
    if role.llm_profile_id:
        pname = _profile_name(role.llm_profile_id)
        if pname:
            lines.append(f"llm_profile: {pname}")
    if role.allowed_tools:
        lines.append("allowed_tools:")
        lines += [f"  - {t}" for t in role.allowed_tools]
    if role.mcp_config:
        lines.append(f"mcp_config: {role.mcp_config}")
    if role.plugin_dirs:
        lines.append("plugin_dirs:")
        lines += [f"  - {p}" for p in role.plugin_dirs]
    if role.memory:
        lines.append(f"memory: {role.memory}")
    if role.max_turns:
        lines.append(f"max_turns: {role.max_turns}")   # 不写就等于导出→导入往返清零
    if role.base_url:
        lines.append(f"base_url: {role.base_url}")
    lines += _block("prompt", role.prompt)
    if role.goal:
        lines += _block("goal", role.goal)
    if role.backstory:
        lines += _block("backstory", role.backstory)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 仓储（ORM）

_VERSION_KEY = "roles_version"          # 每次写入 +1，registry 靠它判缓存是否过期
_SEED_KEY = "roles_seeded"              # 种子只导一次的记账

_READY = False
_CACHE: dict[str, Role] = {}
_CACHE_V = -1


def check_enums(role: Role) -> None:
    """枚举校验的闸口。放在写库前最后一个汇合点，而不是放在某个入口。

    重构时曾把这两条挪进请求模型 RolePatch——那只管住了「这次传了什么」，
    管不住「库里已经躺着一副非法值」（yaml 种子、手工 UPDATE、老版本写坏的）。
    那种角色被 PUT 一次（哪怕只改 prompt）就会把非法值原样播报进无鉴权群聊，
    还会当作 --permission-mode 传给 claude。所以：入口可以宽，落库必须严。
    """
    if role.wake_on not in WAKE_ONS:
        raise ValueError(f"wake_on 只能 {' / '.join(WAKE_ONS)}")
    if role.permission_mode not in PERMISSION_MODES:
        raise ValueError(f"permission_mode 只能 {' / '.join(PERMISSION_MODES)}")


def _upsert(s: Session, role: Role) -> None:
    """在调用方的事务里写整行（save 与种子导入共用这一条语句）。

    主键 name 不参与 UPDATE SET；写完顺手推进缓存版本号，和行变更同一个事务落。
    """
    check_enums(role)
    vals = models.role_values(role, updated=db.now_iso())
    stmt = sqlite_insert(RoleRow).values(**vals)
    s.execute(stmt.on_conflict_do_update(
        index_elements=["name"],
        set_={k: getattr(stmt.excluded, k) for k in vals if k != "name"}))
    bus.bump(s, _VERSION_KEY)


def _import_dir(s: Session, d: Path, *, overwrite: bool = False) -> int:
    """把目录里的 yaml 写进库（只动库，不动文件），返回角色数。"""
    if not d.is_dir():
        return 0
    n = 0
    for p in sorted(d.glob("*.yaml")):
        try:
            data = parse_simple_yaml(p.read_text(encoding="utf-8"))
        except OSError:
            continue
        name = str(data.get("name") or p.stem).strip()
        if not name_ok(name):
            continue
        old = s.execute(select(RoleRow.auth_token, RoleRow.api_key)
                        .where(RoleRow.name == name)).first()
        if old is not None and not overwrite:
            continue
        role = from_dict(name, data)
        if old is not None:
            # 导出的 yaml 按设计不含密钥；--overwrite 回灌备份时不能把库里配好的钥匙清空
            role.auth_token = role.auth_token or str(old.auth_token or "")
            role.api_key = role.api_key or str(old.api_key or "")
        _upsert(s, role)
        n += 1
    return n


def _ensure_ready() -> None:
    """首次建库时导入 roles/*.yaml 种子（每进程只做一次），表由 db.migrate() 建。

    记账写在 meta.roles_seeded：哪怕种子目录是空的也照样记，这样你从库里删掉
    一个角色后，下次启动不会被旧 yaml "复活"。
    """
    global _READY
    if _READY:
        return
    with db.tx() as s:
        if s.get(MetaRow, _SEED_KEY) is None:
            _import_dir(s, config.ROLES_DIR)
            s.add(MetaRow(key=_SEED_KEY, value="1"))
    _READY = True


def reset_process_state() -> None:
    """丢掉本进程的角色缓存与建库标记——自检换库（bus.reconnect）后必须调。"""
    global _READY, _CACHE, _CACHE_V
    _READY = False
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
    _ensure_ready()
    with db.tx() as s:
        _upsert(s, role)
    return role.name


def load(name: str) -> Role | None:
    """读一个可直接改写的副本。

    api 的 PUT 与 cli 的 add 都会 setattr 后再 save，所以它不走 registry() 的缓存；
    只读取属性请用 get()。非法名一律当「不存在」，调用方原有 None 分支即可兜住。
    """
    if not name_ok(name):
        return None
    _ensure_ready()
    with db.ro() as s:
        row = s.get(RoleRow, name)
        return row.to_role() if row is not None else None


def delete(name: str) -> bool:
    """从库里删掉一个角色，返回是否真删了（没删到就不推进版本号）。"""
    if not name_ok(name):
        return False
    _ensure_ready()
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
    _ensure_ready()
    with db.ro() as s:
        return list(s.scalars(select(RoleRow.name).order_by(RoleRow.name)).all())


def registry() -> dict[str, Role]:
    """全部角色的缓存视图。**返回的是共享对象，只读用**（要改就调 load()）。

    调度器主循环每秒要问「谁是 leader / 谁能上岗」，逐次全表读 + 解码纯属浪费；
    这里按写入版本号失效，命中只花一次主键读。缓存里放的是 Role 记录，
    不是 ORM 行——库对象不出会话，身份映射就不会跨请求复活。
    """
    global _CACHE, _CACHE_V
    _ensure_ready()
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


# ---------------------------------------------------------------- 种子导入 / 导出


def import_yaml_dir(src: Path | str | None = None, *, overwrite: bool = False) -> int:
    """把一批 yaml 导进库（文件保持不变）。overwrite=True 时同名覆盖。"""
    d = Path(src) if src else config.ROLES_DIR
    _ensure_ready()
    with db.tx() as s:
        return _import_dir(s, d, overwrite=overwrite)


def export_yaml_dir(dst: Path | str | None = None) -> int:
    """把库里的角色导成 yaml（备份 / 版本管理）。返回写出的文件数；密钥不会进文件。"""
    d = Path(dst) if dst else config.ROLES_DIR
    d.mkdir(parents=True, exist_ok=True)
    rs = registry()
    for r in rs.values():
        (d / f"{r.name}.yaml").write_text(to_yaml(r), encoding="utf-8")
    return len(rs)
