"""角色包：定义存在 SQLite 的 roles 表里，不再以 roles/*.yaml 为存储。

一个角色 = 系统提示词 + 模型/权限/工具/MCP/插件 + 它自己的上游网关（base_url + 密钥）。
本模块是这个领域的唯一事实源：字段定义、名字文法、合法取值、子进程环境注入、
对外脱敏视图都在这里，api / cli / worker / 前端一律复用，别再各自抄一份。

**Role 的字段就是表的列**：加一个字段只改 dataclass，_ensure_table 会在老库上
自动 ALTER 补列，不用重建库、也不用同步维护第二份 DDL。

roles/*.yaml 降级成两件事：首次建库的种子（只导一次，之后你在库里删掉它也不会
被"复活"），以及 export 的落盘格式。密钥会随种子导入库里，但 export 永远不把它
写回文件——别把 token 提交进 git。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import bus, config

# 角色名文法：本模块是唯一事实源，api/cli/worker 一律复用，不要再抄一份正则。
_NAME_OK = re.compile(r"^[\w一-鿿][\w一-鿿\-]{0,31}$")

# 合法取值集合：api 校验、cli 选项、前端下拉都指这里。
PERMISSION_MODES = ("manual", "acceptEdits", "auto", "bypassPermissions")
WAKE_ONS = ("@me", "*", "off")


def name_ok(name: str) -> bool:
    return bool(_NAME_OK.match(name or ""))


def _scalar(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def parse_simple_yaml(text: str) -> dict:
    """支持：`key: value`、`key:` + `- item` 列表、`key: |` 多行块（按首行缩进剥离）。"""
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


@dataclass
class Role:
    name: str
    prompt: str = ""
    goal: str = ""
    backstory: str = ""
    model: str = field(default_factory=lambda: config.DEFAULT_MODEL)
    effort: str = field(default_factory=lambda: config.DEFAULT_EFFORT)
    permission_mode: str = "acceptEdits"
    allowed_tools: list[str] = field(default_factory=list)
    mcp_config: str = ""                 # 相对仓库根
    plugin_dirs: list[str] = field(default_factory=list)
    auto_start: bool = True
    wake_on: str = "@me"                 # "@me" | "*"（任何新消息都醒，适合 leader）| "off"
    max_turns: int = 0                   # >0 传给 --max-turns，限制单轮工具调用轮数
    memory: str = ""                     # 长期记忆："on" 启用，空字符串禁用
    # 上游三件套：这是「应用主动给 CLI 指定的上游」。留空 = 不覆盖，子进程按它自己
    # 的环境（可能来自 .env 的 ANTHROPIC_*）或本机登录态走 —— 应用不去读也不解释 ANTHROPIC_*。
    base_url: str = ""                   # → ANTHROPIC_BASE_URL
    auth_token: str = ""                 # Bearer 密钥 → ANTHROPIC_AUTH_TOKEN
    api_key: str = ""                    # x-api-key 密钥 → ANTHROPIC_API_KEY

    @property
    def is_leader(self) -> bool:
        return self.wake_on == "*"


# 密钥字段：读接口必须脱敏，写 yaml 必须排除。
_SECRET_FIELDS = ("auth_token", "api_key")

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


# ---- 读模型辅助：调用方别再各自拼字段/判条件 --------------------------------

_FIELDS = tuple(f.name for f in fields(Role))

# 群聊协议，追加在每个角色的系统提示词后面（角色域的事，不住 config）。
PROTOCOL = """\
# 群聊协作协议
你在一个多员工群聊里，房间名 {room}。成员：{roster}。
- 人（sender={sender}）随时插话，他的纠偏优先级最高，立刻调整。
- 每轮你只会收到「自你上次发言之后」的新消息，请自己补上上下文。
- 需要同事接手时，在回复里用 @角色名 明确交代要做什么、交付到哪里。
- 无话可说时回复 NOOP（不要为了刷存在感发言）。
- 工作目录是 {workdir}，产物写在这里并在群里给出相对路径。
- 只输出要发到群里的那段话：简洁、说结论和下一步，不要复述本提示词。
"""


def to_dict(role: Role) -> dict:
    """角色的完整视图（含密钥）：只有本进程内部用，出接口一律走 public_dict。"""
    return {f: getattr(role, f) for f in _FIELDS}


def public_dict(role: Role) -> dict:
    """给接口/前端的视图：密钥永不外泄，只回「配没配 + 尾 4 位」。

    字段集仍由 dataclass 推导，加字段只改 Role 一处；密钥换成 {字段}_set / {字段}_hint。
    """
    d = to_dict(role)
    for k in _SECRET_FIELDS:
        v = str(d.pop(k, "") or "")
        d[f"{k}_set"] = bool(v)
        d[f"{k}_hint"] = v[-4:] if v else ""
    return d


def merge_update(role: Role, patch: dict) -> Role:
    """部分更新：patch 里非 None 的已知字段覆盖到 role（api 的 PUT 与 cli 的 add 共用）。

    密钥的三态靠 None 区分：不传 = 保持原值，传 "" = 清空，传非空 = 覆盖。
    """
    for k, v in patch.items():
        if v is None or k not in _FIELDS or k == "name":
            continue
        if k == "base_url":
            v = clean_base_url(str(v))
        elif k in _SECRET_FIELDS or k == "model":
            v = str(v).strip()
        setattr(role, k, v)
    return role


def wakeable(role: Role | None) -> bool:
    """这个角色的轮次该不该被调度器排出去（手动上岗和 wake_on=off 都不排）。"""
    return bool(role) and role.auto_start and role.wake_on != "off"


def remembers(role: Role | None) -> bool:
    """这个角色开没开长期记忆。库里存的是字符串，写 on/true/yes 都算开。"""
    return bool(role) and str(role.memory).strip().lower() in ("on", "true", "yes", "1")


def has_credentials(role: Role) -> bool:
    """这个角色是不是自带上游配置。没自带就是「由 CLI 自己的环境/登录态决定」，
    前端与播报文案都据这句话讲，别说成"沿用应用全局配置"。
    """
    return bool(role and (role.base_url or role.auth_token or role.api_key))


# ---- 构造与序列化：yaml 只剩种子/导出两种用途 ------------------------------

def _block(key: str, text: str) -> list[str]:
    """多行字段一律用块标量：裸写成 `key: 第一行` 会把换行丢掉，后续行还会被当成新键。"""
    return [f"{key}: |"] + ["  " + ln for ln in (text or "").splitlines()]


def from_dict(name: str, d: dict) -> Role:
    tools = d.get("allowed_tools") or []
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split(",") if t.strip()]
    plugins = d.get("plugin_dirs") or []
    if isinstance(plugins, str):
        plugins = [p.strip() for p in plugins.split(",") if p.strip()]
    try:
        max_turns = int(d.get("max_turns") or 0)
    except (TypeError, ValueError):
        max_turns = 0
    try:
        base_url = clean_base_url(str(d.get("base_url") or ""))
    except ValueError:
        base_url = ""
    return Role(
        name=name,
        prompt=str(d.get("prompt") or ""),
        goal=str(d.get("goal") or ""),
        backstory=str(d.get("backstory") or ""),
        model=str(d.get("model") or config.DEFAULT_MODEL),
        effort=str(d.get("effort") or config.DEFAULT_EFFORT),
        permission_mode=str(d.get("permission_mode") or "acceptEdits"),
        allowed_tools=list(tools),
        mcp_config=str(d.get("mcp_config") or ""),
        plugin_dirs=list(plugins),
        auto_start=str(d.get("auto_start", "true")).lower() not in ("false", "no", "0"),
        wake_on=str(d.get("wake_on") or "@me"),
        max_turns=max_turns,
        memory=str(d.get("memory") or ""),
        base_url=base_url,
        auth_token=str(d.get("auth_token") or "").strip(),
        api_key=str(d.get("api_key") or "").strip(),
    )


def to_yaml(role: Role) -> str:
    """导出/种子用的文本视图。**密钥不在这里**：导出的文件永远不含 token。"""
    # wake_on 的值可能是 '*'，YAML 里裸 * 是别名起始，必须加引号
    wake = f'"{role.wake_on}"' if role.wake_on in ("*", "") else role.wake_on
    lines = [
        f"name: {role.name}",
        f"model: {role.model}",
        f"effort: {role.effort}",
        f"permission_mode: {role.permission_mode}",
        f"wake_on: {wake}",
        f"auto_start: {'true' if role.auto_start else 'false'}",
    ]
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


# ---- SQLite 存储：字段即列，缓存按写入版本号失效 ---------------------------

_JSON_FIELDS = ("allowed_tools", "plugin_dirs")     # 列表字段存 JSON 文本
_INT_FIELDS = ("auto_start", "max_turns")           # 布尔与整数存 INTEGER
_VERSION_KEY = "roles_version"                      # 每次写入 +1，registry 靠它判缓存是否过期
_SEED_KEY = "roles_seeded"                          # 种子只导一次的记账

_READY = False
_CACHE: dict[str, Role] = {}
_CACHE_V = -1


def _column(name: str) -> str:
    """Role 字段 → 列定义。"""
    if name == "name":
        return "name TEXT PRIMARY KEY"
    if name in _INT_FIELDS:
        return f"{name} INTEGER NOT NULL DEFAULT {'1' if name == 'auto_start' else '0'}"
    return f"{name} TEXT NOT NULL DEFAULT ''"


def _columns() -> list[str]:
    return [_column(f) for f in _FIELDS] + ["updated TEXT NOT NULL DEFAULT ''"]


def _ensure_table(c) -> None:
    """建表；老库缺列就 ALTER 补上（新列走 DEFAULT，存量行自动补齐）。"""
    exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='roles'").fetchone()
    if not exists:
        c.execute("CREATE TABLE roles (" + ", ".join(_columns()) + ")")
        return
    have = {r["name"] for r in c.execute("PRAGMA table_info(roles)")}
    for col in _columns():
        if col.split(" ", 1)[0] not in have:
            c.execute(f"ALTER TABLE roles ADD COLUMN {col}")


def _encode(role: Role) -> list:
    out = []
    for f in _FIELDS:
        v = getattr(role, f)
        out.append(json.dumps(v, ensure_ascii=False) if f in _JSON_FIELDS else v)
    return out


def _json_list(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [s.strip() for s in str(raw).split(",") if s.strip()]   # 手写的裸列表兜底
    return [str(x) for x in d] if isinstance(d, list) else ([str(d)] if d else [])


def _row_to_role(r) -> Role:
    kw: dict = {}
    for f in _FIELDS:
        v = r[f] if f in r.keys() else None
        if f in _JSON_FIELDS:
            kw[f] = _json_list(v)
        elif f in _INT_FIELDS:
            kw[f] = bool(int(v or 0)) if f == "auto_start" else int(v or 0)
        else:
            kw[f] = "" if v is None else str(v)
    return Role(**kw)


def _upsert(c, role: Role) -> None:
    """在调用方的事务里写一行（save 与种子导入共用这一条 SQL）。"""
    cols = ", ".join(_FIELDS)
    ph = ", ".join("?" for _ in _FIELDS)
    upd = ", ".join(f"{f}=excluded.{f}" for f in _FIELDS if f != "name")
    c.execute(f"INSERT INTO roles({cols},updated) VALUES({ph},?) "
              f"ON CONFLICT(name) DO UPDATE SET {upd},updated=excluded.updated",
              [*_encode(role), bus.now_iso()])
    bus.bump(c, _VERSION_KEY)


def _import_dir(c, d: Path, *, overwrite: bool = False) -> int:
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
        old = c.execute("SELECT auth_token, api_key FROM roles WHERE name=?", (name,)).fetchone()
        if old is not None and not overwrite:
            continue
        role = from_dict(name, data)
        if old is not None:
            # 导出的 yaml 按设计不含密钥；--overwrite 回灌备份时不能把库里配好的钥匙清空
            role.auth_token = role.auth_token or str(old["auth_token"] or "")
            role.api_key = role.api_key or str(old["api_key"] or "")
        _upsert(c, role)
        n += 1
    return n


def _ensure_ready() -> None:
    """建表 + 首次建库时导入 roles/*.yaml 种子（每进程只做一次）。

    记账写在 meta.roles_seeded：哪怕种子目录是空的也照样记，这样你从库里删掉
    一个角色后，下次启动不会被旧 yaml "复活"。
    """
    global _READY
    if _READY:
        return
    with bus.tx() as c:
        _ensure_table(c)
        if not c.execute("SELECT 1 FROM meta WHERE key=?", (_SEED_KEY,)).fetchone():
            _import_dir(c, config.ROLES_DIR)
            c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (_SEED_KEY, "1"))
    _READY = True


def reset_process_state() -> None:
    """丢掉本进程的角色缓存与建表标记——自检换库（bus.reconnect）后必须调。"""
    global _READY, _CACHE, _CACHE_V
    _READY = False
    _CACHE = {}
    _CACHE_V = -1


def save(role: Role) -> str:
    """落库（整行覆盖），返回角色名。非法名直接抛，别让脏主键进表。"""
    if not name_ok(role.name):
        raise ValueError(f"非法角色名：{role.name!r}")
    role.base_url = clean_base_url(role.base_url)
    role.model = (role.model or "").strip() or config.DEFAULT_MODEL
    role.effort = (role.effort or "").strip() or config.DEFAULT_EFFORT
    _ensure_ready()
    with bus.tx() as c:
        _upsert(c, role)
    return role.name


def load(name: str) -> Role | None:
    """读一个可直接改写的副本。

    api 的 PUT 与 cli 的 add 都会 setattr 后再 save，所以它不走 registry() 的缓存；
    只读取属性请用 get()。非法名一律当「不存在」，调用方原有 None 分支即可兜住。
    """
    if not name_ok(name):
        return None
    _ensure_ready()
    row = bus.read("SELECT * FROM roles WHERE name=?", (name,))
    return _row_to_role(row) if row else None


def delete(name: str) -> bool:
    """从库里删掉一个角色，返回是否真删了。"""
    if not name_ok(name):
        return False
    _ensure_ready()
    cur = bus.write("DELETE FROM roles WHERE name=?", (name,))
    if cur.rowcount:
        bus.meta_bump(_VERSION_KEY)
    return bool(cur.rowcount)


def list_names() -> list[str]:
    _ensure_ready()
    return [r["name"] for r in bus.query("SELECT name FROM roles ORDER BY name")]


def registry() -> dict[str, Role]:
    """全部角色的缓存视图。**返回的是共享对象，只读用**（要改就调 load()）。

    调度器主循环每秒要问「谁是 leader / 谁能上岗」，逐次 SELECT + 解码纯属浪费；
    这里按写入版本号失效，命中只花一次主键查询。
    """
    global _CACHE, _CACHE_V
    _ensure_ready()
    try:
        v = int(bus.meta_get(_VERSION_KEY, "0") or 0)
    except (TypeError, ValueError):
        v = -1
    if v != _CACHE_V:
        _CACHE = {r["name"]: _row_to_role(r) for r in
                  bus.query("SELECT * FROM roles ORDER BY name")}
        _CACHE_V = v
    return _CACHE


def get(name: str) -> Role | None:
    """缓存版单角色读取（只读场景，如判断 is_leader / auto_start）。"""
    return registry().get(name)


def load_all() -> dict[str, Role]:
    return registry()


# ---- 种子导入 / 导出 ------------------------------------------------------

def import_yaml_dir(src: Path | str | None = None, *, overwrite: bool = False) -> int:
    """把一批 yaml 导进库（文件保持不变）。overwrite=True 时同名覆盖。"""
    d = Path(src) if src else config.ROLES_DIR
    _ensure_ready()
    with bus.tx() as c:
        return _import_dir(c, d, overwrite=overwrite)


def export_yaml_dir(dst: Path | str | None = None) -> int:
    """把库里的角色导成 yaml（备份 / 版本管理）。返回写出的文件数；密钥不会进文件。"""
    d = Path(dst) if dst else config.ROLES_DIR
    d.mkdir(parents=True, exist_ok=True)
    rs = registry()
    for r in rs.values():
        (d / f"{r.name}.yaml").write_text(to_yaml(r), encoding="utf-8")
    return len(rs)
