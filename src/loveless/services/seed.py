"""mini-YAML 子集解析/序列化 + 角色 yaml 导入/导出（M5 自 services/roles.py 剥离的 yaml 全套）。

出口：parse_simple_yaml / from_dict / to_yaml / import_yaml_dir / export_yaml_dir
（+ 私有帮手 _scalar/_block/_enum/_as_list/_profile_name/_import_dir）。
yaml 只是备份交换格式（loveless roles-import/export，显式路径），库里才是事实源；
内置角色与首启种子导入已随仓库根的 roles/ 目录一并移除。密钥会随导入进库里，
但 export 永远不把它写回文件——别把 token 提交进 git。

仓储本体（_upsert/registry）留在 services/roles.py，本模块经
`roles.` 命名空间复用（design-A 白名单边 seed → roles）。配置模块随 M6 正名落位
loveless/services/profiles.py，M9 起为模块顶层 import（白名单边 seed → profiles，
roles↔profiles 循环已消亡，顶层图无环）。
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core import db
from ..models import RoleRow
from ..schemas import (PERMISSION_MODES, WAKE_ONS, DEFAULT_PERMISSION_MODE,
                       DEFAULT_WAKE_ON, Role)
from . import profiles, roles
from .masking import clean_base_url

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


# ---------------------------------------------------------------- 构造与 yaml 文本视图


def _block(key: str, text: str) -> list[str]:
    """多行字段一律用块标量：裸写成 `key: 第一行` 会把换行丢掉，后续行还会被当成新键。"""
    return [f"{key}: |"] + ["  " + ln for ln in (text or "").splitlines()]


def _enum(v, allowed: tuple[str, ...], default: str) -> str:
    """导入路径的枚举兜底：认不得就退回默认值，别让一个手抖的文件炸掉整批导入。"""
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
    """从 yaml/dict 造角色：**宽容**是这条路径的本职（导入目录里可能有手抖的坏文件），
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
        profile_id = profiles.id_by_name(pname) or 0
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
    p = profiles.get(pid)
    return p.name if p else ""


def to_yaml(role: Role) -> str:
    """导出用的文本视图。**密钥不在这里**：导出的文件永远不含 token。"""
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
        if not roles.name_ok(name):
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
        roles._upsert(s, role)
        n += 1
    return n


# ---------------------------------------------------------------- yaml 导入 / 导出


def import_yaml_dir(src: Path | str, *, overwrite: bool = False) -> int:
    """把一批 yaml 导进库（文件保持不变）。overwrite=True 时同名覆盖。"""
    with db.tx() as s:
        return _import_dir(s, Path(src), overwrite=overwrite)


def export_yaml_dir(dst: Path | str) -> int:
    """把库里的角色导成 yaml（备份 / 版本管理）。返回写出的文件数；密钥不会进文件。"""
    d = Path(dst)
    d.mkdir(parents=True, exist_ok=True)
    rs = roles.registry()
    for r in rs.values():
        (d / f"{r.name}.yaml").write_text(to_yaml(r), encoding="utf-8")
    return len(rs)
