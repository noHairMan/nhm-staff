"""角色包：roles/*.yaml（不依赖 PyYAML，只解析我们用到的 YAML 子集）。

一个角色 = 系统提示词 + 模型/权限/工具/MCP/插件目录。想换个岗位职责，改这个文件即可。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import config

_NAME_OK = re.compile(r"^[\w一-鿿][\w一-鿿\-]{0,31}$")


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
    model: str = field(default_factory=lambda: config.DEFAULT_MODEL)
    effort: str = field(default_factory=lambda: config.DEFAULT_EFFORT)
    permission_mode: str = "acceptEdits"
    allowed_tools: list[str] = field(default_factory=list)
    mcp_config: str = ""                 # 相对仓库根
    plugin_dirs: list[str] = field(default_factory=list)
    auto_start: bool = True
    wake_on: str = "@me"                 # "@me" | "*"（任何新消息都醒，适合 leader）| "off"
    max_turns: int = 0                   # >0 传给 --max-turns，限制单轮工具调用轮数

    @property
    def is_leader(self) -> bool:
        return self.wake_on == "*"


def path_for(name: str):
    if not name or not _NAME_OK.match(name):
        raise ValueError(f"非法角色名：{name!r}")
    return config.ROLES_DIR / f"{name}.yaml"


_MENTION_RE = re.compile(r"@([\w一-鿿][\w一-鿿\-]*)")


def extract_mentions(text: str, roster: list[str]) -> list[str]:
    """词边界匹配 @角色名：@dev2 不会误命中 dev。与 worker 回包解析同一套规则。"""
    found = set(_MENTION_RE.findall(text or ""))
    return [w for w in roster if w in found]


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
        model=str(d.get("model") or config.DEFAULT_MODEL),
        effort=str(d.get("effort") or config.DEFAULT_EFFORT),
        permission_mode=str(d.get("permission_mode") or "acceptEdits"),
        allowed_tools=list(tools),
        mcp_config=str(d.get("mcp_config") or ""),
        plugin_dirs=list(plugins),
        auto_start=str(d.get("auto_start", "true")).lower() not in ("false", "no", "0"),
        wake_on=str(d.get("wake_on") or "@me"),
        max_turns=max_turns,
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
    lines.append("prompt: |")
    lines += ["  " + ln for ln in (role.prompt or "").splitlines()]
    return "\n".join(lines) + "\n"


def save(role: Role):
    config.ensure_dirs()
    p = path_for(role.name)
    p.write_text(to_yaml(role), encoding="utf-8")
    return p


def load(name: str) -> Role | None:
    if not _NAME_OK.match(name or ""):
        return None          # 非法名一律当「不存在」，调用方原有 None 分支即可兜住
    p = path_for(name)
    if not p.is_file():
        return None
    return from_dict(name, parse_simple_yaml(p.read_text(encoding="utf-8")))


def list_names() -> list[str]:
    if not config.ROLES_DIR.is_dir():
        return []
    return sorted(p.stem for p in config.ROLES_DIR.glob("*.yaml"))


def load_all() -> dict[str, Role]:
    out: dict[str, Role] = {}
    for n in list_names():
        r = load(n)
        if r:
            out[n] = r
    return out
