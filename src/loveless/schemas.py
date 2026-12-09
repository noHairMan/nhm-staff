"""数据定义：域内记录、API 请求体、API 响应体，全部用 pydantic 说清楚。

分层约定（谁是什么的事实源）：

    schemas.py   pydantic —— 字段、类型、默认值、校验、对外视图     ← 看接口长什么样就读这里
    models.py    SQLAlchemy ORM —— 表、列、索引，行 ↔ 记录的转换
    db.py        连接层 —— 引擎、会话、进程内串行锁、轻量迁移
    bus.py / roles.py   仓储与领域规则（不再出现裸 SQL，也不再手拼响应 dict）

三条不能动的规矩（前端 oldmony 按字段名逐字渲染，见 src/oldmony/src/types.ts）：

1. 出体的键一律 snake_case，禁止 alias_generator 之类的驼峰改写。
2. `None` 与「缺键」不等价：响应里该出 null 的字段必须显式出 null
   （probe.status、status.supervisor_age），前端靠它区分「没测到」和「没这个键」。
   所以别给任何响应模型加 exclude_none。
3. 读方向永不出现 auth_token / api_key 原文，只有 `{字段}_set` / `{字段}_hint`；
   密钥只存在于写方向的 RolePatch 里。前端 Role / RolePatch 两个类型就是这条的镜像。

写方向的三态（PUT 与 probe 共用，别在模型里"顺手"改成 exclude_unset）：
    不传 / 传 null  = 保持库里原值
    传 ""          = 清空
    传非空          = 覆盖

`RolePublic` 与 `Role` 共用 RoleBase（15 个无密钥字段只写一遍）：加一个角色字段，
读视图自动跟着长，密钥那两列永远进不了响应——这件事由类型结构保证，不靠记得过滤。

大模型配置有两级：系统级的「大模型配置」（settings.py 存 llm_profiles 表，可以有多条，
每条有名字）与角色级。角色通过 llm_profile_id 选一条；0 = 用系统默认那条。角色自己填的
model / effort / base_url / auth_token / api_key 覆盖所选配置；角色留空的字段逐个跟随所选配置；
所选配置也留空时 model/effort 回落 config.DEFAULT_*，网关三件套回落「claude 自己的配置」。
解析链只有 settings.effective_llm 一份，别在别的模块自己拼。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import config

# 角色字段的默认值只写在这里一次：Role 的字段默认、models.to_role 的读时兜底、
# roles.from_dict 的种子兜底、以及下面那两组合法取值，都引用这两个常量，
# 不许再各抄一份字面量（历史上 model/effort/permission_mode/wake_on 的默认值抄过三份）。
DEFAULT_PERMISSION_MODE = "acceptEdits"
DEFAULT_WAKE_ON = "@me"

# 合法取值集合：api 校验、cli 选项、前端下拉、roles.check_enums 都指这里
# （值照抄 claude CLI，别改成 snake_case）。
PERMISSION_MODES = ("manual", DEFAULT_PERMISSION_MODE, "auto", "bypassPermissions")
WAKE_ONS = (DEFAULT_WAKE_ON, "*", "off")

# 出体枚举的分工，别搞反：
#   - 值由我们自己算出来的（Member.status 是 queue_state + 水位映射出来的）→ 用 Literal，
#     它能真拦住「新增一个状态、前端查样式表拿到 undefined 就渲染成空胶囊」；
#   - 值直接从库里读出来的（Message.kind / Turn.state）→ 用 str。
#     库里躺着过什么值没人保证（手工 UPDATE、从更早的备份回灌、以后新增一种 kind），
#     一行脏值就够让 /api/messages 整页 500、SSE 首帧后断流、每个员工每轮 bus.since() 抛错。
#     旧版是透传的，这次不在这里变严格。
MemberStatus = Literal["working", "queued", "cooldown", "waiting", "idle", "offline"]


class _Model(BaseModel):
    """公共基类：允许从 ORM 行/任意带属性的对象直接校验，省一遍手工映射。"""

    model_config = ConfigDict(from_attributes=True)


# ================================================================ 域内记录


class Message(_Model):
    """一条群聊消息。seq 是 SQLite 的 rowid，全库单调递增，已读水位全靠它比大小。

    meta 是开放结构（不同 kind 带不同键），所以是 dict 而不是模型——
    但要出体的地方必须保证它是个 dict，前端 Room.vue 直接取 m.meta.chain。
    """

    id: str
    room: str
    sender: str
    kind: str = "msg"                  # 库里读到什么就传什么，理由见文件头那段注释
    body: str
    meta: dict[str, Any] = Field(default_factory=dict)
    ts: str = ""
    seq: int = 0


class RoleBase(_Model):
    """角色的无密钥部分：Role 与 RolePublic 的共同底座。"""

    name: str
    prompt: str = ""
    goal: str = ""
    backstory: str = ""
    # 留空 = 跟随系统级配置（settings.effective_llm 解析；系统也没配才回落 config.DEFAULT_*）。
    # 别在这里把默认值写成 config.DEFAULT_MODEL：那会把「跟随系统」顶成「写死一份旧值」，
    # 存进库后系统级配置就再也管不到这个角色了。
    model: str = ""
    effort: str = ""
    permission_mode: str = DEFAULT_PERMISSION_MODE
    allowed_tools: list[str] = Field(default_factory=list)
    mcp_config: str = ""                 # 相对仓库根
    plugin_dirs: list[str] = Field(default_factory=list)
    auto_start: bool = True
    wake_on: str = DEFAULT_WAKE_ON       # "@me" | "*"（任何新消息都醒，适合 leader）| "off"
    max_turns: int = 0                   # >0 传给 --max-turns，限制单轮工具调用轮数
    memory: str = ""                     # 长期记忆：字符串 "on" 才算开（别改成 bool，前端按串判）
    base_url: str = ""                   # → ANTHROPIC_BASE_URL；留空 = 不覆盖上游
    # 选用的系统级大模型配置（llm_profiles 表的 id）。0 = 用系统默认那条；指向已不存在的
    # id 同样回落默认（删配置时会把指向它的角色先挪回 0，所以正常情况下碰不到这条兜底）。
    llm_profile_id: int = 0

    @field_validator("allowed_tools", "plugin_dirs", mode="before")
    @classmethod
    def _tolerate_csv(cls, v: Any) -> Any:
        """逗号分隔的裸字符串也算列表：命令行、老 yaml、手工 UPDATE 都这么传。"""
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return v


class Role(RoleBase):
    """一个角色 = 系统提示词 + 模型/权限/工具/MCP/插件 + 它自己的上游网关。

    这是领域记录，不是表：表在 models.RoleRow，列定义与行转换都在那里。
    字段默认值只有这里一份是权威的（列上的 DEFAULT 只为让老库结构能对上）。
    """

    auth_token: str = ""                 # Bearer 密钥 → ANTHROPIC_AUTH_TOKEN
    api_key: str = ""                    # x-api-key 密钥 → ANTHROPIC_API_KEY

    @property
    def is_leader(self) -> bool:
        return self.wake_on == "*"


# 密钥字段名：读接口必须脱敏，写 yaml 必须排除，全仓指这一处。
SECRET_FIELDS = ("auth_token", "api_key")


class LLMProfile(_Model):
    """一条系统级大模型配置（llm_profiles 表的一行）：含密钥原文，只在服务端内部流转。

    系统里可以有多条，角色通过 RoleBase.llm_profile_id 选其中一条。is_default 的那条是
    「角色没选 / 选的已不存在」时用的兜底；有配置时全库恰好一条为真（settings 的写入口维护）。
    字段与 RoleBase 的同名子集同义——角色留空时逐字段继承这里。
    """

    id: int = 0
    name: str = ""
    is_default: bool = False
    model: str = ""
    effort: str = ""
    base_url: str = ""
    auth_token: str = ""
    api_key: str = ""
    updated: str = ""


class LLMProfilePublic(_Model):
    """配置的对外视图：密钥只给「配没配 + 尾 4 位」，原文永不出现（结构保证）。"""

    id: int
    name: str
    is_default: bool
    model: str
    effort: str
    base_url: str
    auth_token_set: bool
    auth_token_hint: str
    api_key_set: bool
    api_key_hint: str
    updated: str

    @classmethod
    def from_profile(cls, p: LLMProfile) -> LLMProfilePublic:
        d: dict[str, Any] = {f: getattr(p, f) for f in
                             ("id", "name", "is_default", "model", "effort", "base_url", "updated")}
        for k in SECRET_FIELDS:
            raw = str(getattr(p, k, "") or "")
            d[f"{k}_set"] = bool(raw)
            d[f"{k}_hint"] = raw[-4:]
        return cls(**d)


class LLMProfilePatch(BaseModel):
    """POST/PUT /api/llm-profiles 与 POST /api/llm-profiles/{id}/probe 的请求体。

    三态与 RolePatch 一致：不传 = 保持原值，传 "" = 清空，传非空 = 覆盖。
    name 新建时必填（settings.create 校验），更新时传空串会被拒。
    """

    name: str | None = Field(default=None, max_length=60)
    model: str | None = Field(default=None, max_length=120)
    effort: str | None = Field(default=None, max_length=40)
    base_url: str | None = Field(default=None, max_length=500)
    auth_token: str | None = Field(default=None, max_length=400)
    api_key: str | None = Field(default=None, max_length=400)


class LLMProfileList(_Model):
    profiles: list[LLMProfilePublic]


class EffectiveLLM(_Model):
    """一个角色实际生效的大模型配置（解析链的唯一出口，worker/probe/api/cli 都吃这个）。

    五个字段保证非空可用：model/effort 空到最后会回落 config.DEFAULT_*；
    网关三件套空到最后 = 不注入环境、由 claude 自己决定上游。
    profile_id / profile_name 标明这份值来自哪条配置（没有任何配置时为 0 / ""）。
    """

    profile_id: int = 0
    profile_name: str = ""
    model: str = ""
    effort: str = ""
    base_url: str = ""
    auth_token: str = ""
    api_key: str = ""


class Turn(_Model):
    """一轮员工执行的台账（turns 表的全行视图，出接口就是这 10 个键）。"""

    id: str
    room: str
    who: str
    state: str                         # 同上：库值透传，别让历史脏值变成 500
    trigger: str = ""
    session_id: str = ""
    cost_usd: float = 0.0
    error: str = ""
    started_at: str = ""
    ended_at: str = ""          # "" = 还在跑，别改成 None（前端按字符串渲染）


class ReadState(_Model):
    """某人的已读水位（持久事实，来自 cursors + messages）。"""

    read_seq: int = 0
    has_cursor: bool = False
    unread: int = 0             # 只在最近 2000 条内统计，所以是下界
    last_spoke: str = ""


class MemberState(_Model):
    """调度器写下的实时状态（queue_state 表的一行）。"""

    state: str = ""
    detail: str = ""
    updated: str = ""


class Totals(_Model):
    turns: int = 0
    cost_usd: float = 0.0
    messages: int = 0


class WorkFile(_Model):
    path: str
    size: int
    mtime: str


class ProbeSummary(_Model):
    """这次探针到底测的是哪套配置（model 的空值兜底口径与 probe._Ctx 一致）。"""

    name: str = ""
    model: str = ""
    base_url: str = ""
    has_auth: bool = False


class ProbeResult(_Model):
    """连通性测试的响应体。

    这里的 `ok` 是「网关通不通」，与其他接口的 `ok`（请求成没成功）不是一回事——
    所以它不套 Ok 基类。stage 是开放字符串（前端按未知值兜底原样显示），别收成 Literal。
    """

    ok: bool
    stage: str = "http"
    status: int | None = None
    latency_ms: int = 0
    detail: str = ""
    checked_at: str = ""
    probed: ProbeSummary = Field(default_factory=ProbeSummary)


class Member(_Model):
    """群聊页一人一行的状态汇总：实时状态 + 已读水位拼出来的最终判定。"""

    name: str
    status: MemberStatus = "idle"
    detail: str = ""
    read_seq: int = 0
    unread: int = 0
    has_cursor: bool = False
    last_spoke: str = ""


# ================================================================ 请求体


class SayBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    sender: str | None = None        # 缺省用 config.HUMAN_SENDER
    mentions: list[str] | None = None


class RolePatch(BaseModel):
    """PUT /api/roles/{name} 与 POST /api/roles/probe 的请求体（三态见模块 docstring）。

    枚举用 str + 校验器而不是 Literal：报错文案要和历史一致（中文列出取值），
    同时把 enum 标进 schema，前端下拉与 /api/docs 照样受益。
    """

    prompt: str | None = Field(default=None, max_length=40000)
    goal: str | None = Field(default=None, max_length=10000)
    backstory: str | None = Field(default=None, max_length=10000)
    model: str | None = Field(default=None, max_length=120)
    effort: str | None = Field(default=None, max_length=40)
    permission_mode: str | None = Field(
        default=None, json_schema_extra={"enum": list(PERMISSION_MODES)})
    wake_on: str | None = Field(default=None, json_schema_extra={"enum": list(WAKE_ONS)})
    allowed_tools: list[str] | None = None
    mcp_config: str | None = Field(default=None, max_length=500)
    plugin_dirs: list[str] | None = Field(default=None, max_length=64)
    auto_start: bool | None = None
    # 0 = 不限。必须有上界：这列最终进 INTEGER，负数没意义，2^63 直接把 PUT 打成 500。
    max_turns: int | None = Field(default=None, ge=0, le=10000)
    memory: str | None = Field(default=None, max_length=40)
    base_url: str | None = Field(default=None, max_length=500)
    auth_token: str | None = Field(default=None, max_length=400)
    api_key: str | None = Field(default=None, max_length=400)
    llm_profile_id: int | None = Field(default=None, ge=0, le=2**31 - 1)

    @field_validator("permission_mode")
    @classmethod
    def _check_perm(cls, v: str | None) -> str | None:
        if v is not None and v not in PERMISSION_MODES:
            raise ValueError(f"permission_mode 只能 {' / '.join(PERMISSION_MODES)}")
        return v

    @field_validator("wake_on")
    @classmethod
    def _check_wake(cls, v: str | None) -> str | None:
        if v is not None and v not in WAKE_ONS:
            raise ValueError(f"wake_on 只能 {' / '.join(WAKE_ONS)}")
        return v


class ProbeRequest(RolePatch):
    name: str | None = None            # 已存角色名；空或不存在 = 只拿 body 拼一个临时候选去测


# ================================================================ 响应体


class Ok(_Model):
    """成功包裹：`ok` 恒为 true（失败走 HTTPException，不会带着 ok=false 回来）。"""

    ok: bool = True


class MessagesResponse(Ok):
    room: str
    messages: list[Message] = Field(default_factory=list)
    latest: str | None = None


class SayResponse(Ok):
    id: str
    mentions: list[str] = Field(default_factory=list)


class RolePublic(RoleBase):
    """给接口/前端的角色视图：密钥换成 `*_set` / `*_hint`，原文永不出现。"""

    auth_token_set: bool = False
    auth_token_hint: str = ""
    api_key_set: bool = False
    api_key_hint: str = ""
    cursor_seen: bool | None = None      # 只有列表接口会填

    @classmethod
    def from_role(cls, role: Role, *, cursor_seen: bool | None = None) -> RolePublic:
        d = {f: getattr(role, f) for f in RoleBase.model_fields}
        for k in SECRET_FIELDS:
            raw = str(getattr(role, k, "") or "")
            d[f"{k}_set"] = bool(raw)
            d[f"{k}_hint"] = raw[-4:]
        out = cls(**d)
        if cursor_seen is not None:
            out.cursor_seen = cursor_seen
        return out


class RolesResponse(Ok):
    roles: list[RolePublic] = Field(default_factory=list)


class RoleNameResponse(Ok):
    name: str


class WakeResponse(Ok):
    id: str
    targets: list[str] = Field(default_factory=list)


class StatusResponse(Ok):
    room: str
    concurrency: int
    max_chain: int
    heartbeat_min: float
    turn_timeout: float
    work_dir: str
    running: list[Turn] = Field(default_factory=list)
    totals: Totals = Field(default_factory=Totals)
    supervisor_live: bool = False
    supervisor_age: float | None = None
    latest_seq: int = 0
    members: list[Member] = Field(default_factory=list)


class WorkdirResponse(Ok):
    root: str
    files: list[WorkFile] = Field(default_factory=list)


class SseHello(_Model):
    """SSE 首帧 hello 的负载：前端据此判定连上了，并补拉断线窗口的消息。"""

    latest: str | None = None
    room: str = ""
