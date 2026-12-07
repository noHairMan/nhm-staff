"""角色包：roles/*.yaml（不依赖 PyYAML，只解析我们用到的 YAML 子集）。

一个角色 = 系统提示词 + 模型/权限/工具/MCP/插件目录。想换个岗位职责，改这个文件即可。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields

from . import config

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
    memory: str = ""                    # 长期记忆："on" 启用，空字符串禁用

    @property
    def is_leader(self) -> bool:
        return self.wake_on == "*"


def path_for(name: str):
    if not name_ok(name):
        raise ValueError(f"非法角色名：{name!r}")
    return config.ROLES_DIR / f"{name}.yaml"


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
    """角色的 JSON 视图：字段集由 dataclass 定义推导，加字段只改 Role 一处。"""
    return {f: getattr(role, f) for f in _FIELDS}


def merge_update(role: Role, patch: dict) -> Role:
    """部分更新：patch 里非 None 的已知字段覆盖到 role（api 的 PUT 与 cli 的 add 共用）。"""
    for k, v in patch.items():
        if v is not None and k in _FIELDS and k != "name":
            setattr(role, k, v)
    return role


def wakeable(role: Role | None) -> bool:
    """这个角色的轮次该不该被调度器排出去（手动上岗和 wake_on=off 都不排）。"""
    return bool(role) and role.auto_start and role.wake_on != "off"


def remembers(role: Role | None) -> bool:
    """这个角色开没开长期记忆。yaml 里写 on/true/yes 都算开（解析器给的是字符串）。"""
    return bool(role) and str(role.memory).strip().lower() in ("on", "true", "yes", "1")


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
    )


def to_yaml(role: Role) -> str:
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
    lines += _block("prompt", role.prompt)
    if role.goal:
        lines += _block("goal", role.goal)
    if role.backstory:
        lines += _block("backstory", role.backstory)
    return "\n".join(lines) + "\n"


def save(role: Role):
    config.ensure_dirs()
    p = path_for(role.name)
    p.write_text(to_yaml(role), encoding="utf-8")
    _CACHE.pop(role.name, None)        # 落盘即失效，下一轮 registry() 重新解析
    return p


def load(name: str) -> Role | None:
    """读一个角色，每次真读盘。

    返回的是可安全改写的对象（api 的 PUT 与 cli 的 add 都会 setattr 后再 save），
    所以它不走 registry() 的缓存；只读取属性请用 get()。
    """
    if not name_ok(name):
        return None              # 非法名一律当「不存在」，调用方原有 None 分支即可兜住
    p = path_for(name)
    if not p.is_file():
        return None
    return from_dict(name, parse_simple_yaml(p.read_text(encoding="utf-8")))


def list_names() -> list[str]:
    if not config.ROLES_DIR.is_dir():
        return []
    return sorted(p.stem for p in config.ROLES_DIR.glob("*.yaml"))


# name -> (yaml mtime, Role)。调度器主循环每秒要问「谁是 leader / 谁能上岗」，
# 逐次 read+parse 纯属浪费；这里按 mtime 失效，命中只花一次 stat。
_CACHE: dict[str, tuple[float, Role]] = {}


def registry() -> dict[str, Role]:
    """全部角色的缓存视图。返回值请当只读用（要改就调 load()）。"""
    out: dict[str, Role] = {}
    for n in list_names():
        p = config.ROLES_DIR / f"{n}.yaml"
        try:
            mtime = p.stat().st_mtime
        except OSError:
            _CACHE.pop(n, None)
            continue
        hit = _CACHE.get(n)
        if hit is None or hit[0] != mtime:
            try:
                hit = (mtime, from_dict(n, parse_simple_yaml(p.read_text(encoding="utf-8"))))
                _CACHE[n] = hit
            except OSError:
                continue
        out[n] = hit[1]
    return out


def get(name: str) -> Role | None:
    """缓存版单角色读取（只读场景，如判断 is_leader / auto_start）。"""
    return registry().get(name)


def load_all() -> dict[str, Role]:
    return registry()
