"""结构性守卫：分层规则（design-A §2.1 rank 表 + PLAN A8 全 scope）的机械化咬合。

唯一的「结构」用例：AST 扫 src/loveless 全部 import，未来谁把 services 塞进 api、
谁在函数体里藏 import 躲循环、谁复活旧垫片、谁把接缝改 from-import 直绑——门禁当场红。
"""

from __future__ import annotations

from pathlib import Path

import loveless

# services 内部白名单邻接边（精确=按现状钉死）。design-A §2.1 的表先于 M8 写定：
# probing→seed 是「候选拼装」落进 probing 后的事实边；roles→broadcast / profiles→room
# 在 design 表里允许但从未落地。要加边，先改这张表再写代码——这是有意为之。
# groups 是多组合改造加入的域：纯存取 + 花名册逻辑，不依赖 room（播报归 broadcast/api）。
SERVICES_EDGES: dict[str, set[str]] = {
    "room": set(),                       # 最底：meta 记账人人都写，自己不依赖任何 services
    "masking": set(),                    # 叶
    "protocol": set(),                   # 叶
    "memory": set(),                     # 叶
    "roles": {"masking", "room"},
    "groups": {"roles"},
    "profiles": {"masking", "roles"},
    "seed": {"masking", "profiles", "roles"},
    "probing": {"masking", "profiles", "roles", "room", "seed"},
    "board": {"groups", "roles", "room"},
    "broadcast": {"room"},
}

# rank 方向表（loveless 仓内 import 的允许方向；三方/标准库不设限）。rank5 的
# cli/selftest/tests 是组合根与门禁，豁免方向断言。
RANK_ALLOWED: dict[str, frozenset[str]] = {
    "config": frozenset(),
    "schemas": frozenset({"schemas"}),
    "core": frozenset({"config", "core"}),
    "models": frozenset({"core", "schemas", "models"}),
    "services": frozenset({"config", "schemas", "core", "models", "services"}),
    "runtime": frozenset({"config", "schemas", "core", "models", "services", "runtime"}),
    "api": frozenset({"config", "schemas", "core", "services", "api"}),
    "app": frozenset({"config", "core", "api"}),
}
# api/app 额外禁入：api 不直接摸 ORM、不摸调度器；组合根也不许绕过 router 直摸。
API_APP_BANNED = frozenset({"models", "runtime", "cli", "selftest", "tests"})

# 函数体内 import 的既有例外（焊死名单）：新例外必须显式登记，否则门禁红。
# - api/__init__ 的 __getattr__：A3 定的 app/create_app PEP 562 惰性转发
# （roles._ensure_ready 的 seed 反手导入例外已随内置角色种子一并移除）
PINNED_LAZY_IMPORTS = {
    ("api/__init__.py", "__getattr__"),
}

# 可桩接缝：调用方必须走「模块.函数(...)」命名空间调用——from-import 直绑后
# _stub 的 setattr 落不到调用方手里，桩就拦截不到（design-A §2.2 第 4 条）。
STUB_SEAMS = frozenset({"_post", "_opener", "_run_claude", "_wait_slot", "delete"})

# 八个旧垫片（M9 已拆）：文件名不得在包顶复活。
OLD_SHIMS = ("db.py", "bus.py", "memory.py", "roles.py", "settings.py",
             "worker.py", "supervisor.py", "probe.py")

_PKG_LAYER = {"config": "config", "schemas": "schemas", "core": "core",
              "models": "models", "services": "services", "runtime": "runtime",
              "api": "api"}


def t_package_layering_rules_hold() -> None:
    import ast

    root = Path(loveless.__file__).parent
    files = sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)

    # --- 旧垫片残留
    alive = [p.relative_to(root).as_posix() for p in (root / s for s in OLD_SHIMS)
             if p.exists()]
    assert alive == [], f"旧路径垫片复活：{alive}"

    # --- 根 __init__.py（design-A 口径是纯出口，__all__ 只列顶层入口）：不许
    # import 任何 loveless 子模块，要惰性转口去 api 包的 __getattr__ 里写。
    # 从 file_layer 豁免名单摘出单独立规——它不再被无名豁免，有自己的咬合点。
    init_f = root / "__init__.py"
    init_bad: list[str] = []
    for node in ast.walk(ast.parse(init_f.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            init_bad += [a.name for a in node.names if a.name.startswith("loveless")]
        elif isinstance(node, ast.ImportFrom):
            r = resolve_from(node, init_f)
            if r and r.startswith("loveless"):
                init_bad.append(r)
    assert init_bad == [], f"根 __init__.py 不许 import loveless 子模块：{init_bad}"

    def file_layer(rel: str) -> str | None:
        """rank0-4 源文件的层名；rank5（cli/selftest/tests）返回 None。

        fail-closed：顶层只认 config.py / app.py，子包只认 _PKG_LAYER——
        新文件先登记层级才放行，查不到直接断言失败。根 __init__.py 不在
        豁免名单里躺平：由下面专门的断言咬住（零 loveless import）。
        """
        if rel in ("cli.py", "selftest.py", "__main__.py"):
            return None
        if rel == "__init__.py":       # 根包出口：专用断言管，不走 rank 扫描
            return None
        parts = rel.split("/")
        if parts[0] == "tests":
            return None
        if len(parts) == 1 and rel in ("config.py", "app.py"):
            return {"config.py": "config", "app.py": "app"}[rel]
        if len(parts) == 1 or parts[0] not in _PKG_LAYER:
            raise AssertionError(
                f"新文件未登记层级：{rel}——顶层文件登记 {{config.py, app.py}} 名单、"
                f"新子包登记 _PKG_LAYER")
        return _PKG_LAYER[parts[0]]

    def resolve_from(node: "ast.ImportFrom", f: Path) -> str | None:
        """ImportFrom 的仓内绝对目标；level>0 按文件所在包解析，越出包顶返回 None。"""
        if node.level == 0:
            return node.module
        pkg_parts = list(f.relative_to(root).parts[:-1])
        up = node.level - 1
        if up > len(pkg_parts):
            return None
        parts = ["loveless", *pkg_parts[:len(pkg_parts) - up]]
        if node.module:
            parts += node.module.split(".")
        return ".".join(parts)

    def check_target(shown: str, resolved: str, node: ast.stmt, stem: str) -> None:
        """一个仓内 import 目标的 rank 方向校验 + services 邻接边记账。

        api/app 禁入 core.db 有两口：`...core.db` 全名（含 `from ..core.db import x`），
        以及 `from ..core import db` 这种父包别名转口——后者 resolved 只到 loveless.core，
        必须看别名名单才咬得住。
        """
        if not resolved or not resolved.startswith("loveless"):
            return                          # 三方/标准库不设限
        parts = resolved.split(".")
        top = parts[1] if len(parts) > 1 else "root"
        if layer in ("api", "app") and top == "core" \
                and (len(parts) > 2 and parts[2] == "db"
                     or resolved == "loveless.core" and isinstance(node, ast.ImportFrom)
                     and any(a.name == "db" for a in node.names)):
            rank_violations.append(f"{rel}:{node.lineno} {layer} 禁入 core.db")
            return
        if layer == "api" and top == "app":
            rank_violations.append(f"{rel}:{node.lineno} api 禁入 app")
            return
        if top not in RANK_ALLOWED[layer]:
            rank_violations.append(
                f"{rel}:{node.lineno} {layer} → {top} 违反 rank 方向表")
        # --- services 白名单邻接边记账
        if layer == "services" and top == "services" and len(parts) > 2:
            services_edges.setdefault(stem, set()).add(parts[2])

    rank_violations: list[str] = []
    seam_violations: list[str] = []
    lazy_violations: set[tuple[str, str]] = set()
    services_edges: dict[str, set[str]] = {}

    for f in files:
        rel = f.relative_to(root).as_posix()
        layer = file_layer(rel)
        tree = ast.parse(f.read_text(encoding="utf-8"))

        if layer:
            # --- rank 方向（ast.walk 全树扫：if TYPE_CHECKING / try 块里的模块级
            # 条件 import 也算数，只扫 tree.body 会漏掉它们；函数体内的行跳过——
            # 那是下一道「函数体 import 禁令」的地盘，钉死例外就住在那）
            body_lines: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for sub in node.body:
                        body_lines.update(x.lineno for x in ast.walk(sub)
                                          if isinstance(x, (ast.Import, ast.ImportFrom)))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                if node.lineno in body_lines:
                    continue
                if isinstance(node, ast.Import):
                    targets = [(a.name, a.name) for a in node.names]
                else:
                    base = resolve_from(node, f)
                    if base is None:
                        targets = []
                    elif node.module is None:      # from <包> import a, b —— 逐别名解析
                        targets = [(a.name, f"{base}.{a.name}") for a in node.names]
                    else:
                        targets = [(a.name, base) for a in node.names]
                for shown, resolved in targets:
                    check_target(shown, resolved, node, f.stem)

            # --- 动态导入字面量也按同表校验：importlib.import_module("loveless...")。
            # 只认字符串常量实参——变量/拼接传参看不见就放行，机械化守卫只咬字面量。
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                is_import_module = (
                    isinstance(func, ast.Attribute) and func.attr == "import_module"
                    and isinstance(func.value, ast.Name) and func.value.id == "importlib"
                ) or isinstance(func, ast.Name) and func.id == "import_module"
                if is_import_module and node.args \
                        and isinstance(node.args[0], ast.Constant) \
                        and isinstance(node.args[0].value, str) \
                        and node.args[0].value.startswith("loveless"):
                    check_target(node.args[0].value, node.args[0].value, node, f.stem)

            # --- 可桩接缝 from-import 禁令（api 层，函数体内也算）
            if layer == "api":
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        resolved = resolve_from(node, f)
                        if resolved and resolved.startswith(
                                ("loveless.services", "loveless.runtime")):
                            for a in node.names:
                                if a.name in STUB_SEAMS:
                                    seam_violations.append(
                                        f"{rel}:{node.lineno} from {resolved} "
                                        f"import {a.name}——接缝必须走模块命名空间调用")

            # --- 函数体内 import 禁令（rank0-4；例外只有钉死名单里那两处）
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for sub in node.body:
                        if any(isinstance(x, (ast.Import, ast.ImportFrom))
                               for x in ast.walk(sub)):
                            lazy_violations.add((rel, node.name))

    assert rank_violations == [], \
        "rank 方向被破坏：\n    " + "\n    ".join(rank_violations)
    for mod in sorted(set(SERVICES_EDGES) | set(services_edges)):
        want = SERVICES_EDGES.get(mod)
        assert want is not None, \
            f"services 白名单没有 {mod} 这个模块——加模块先登记 SERVICES_EDGES"
        got = services_edges.get(mod, set())
        assert got == want, \
            f"services 邻接边漂移（{mod}）：多 {sorted(got - want)} 少 {sorted(want - got)}"
    assert seam_violations == [], \
        "可桩接缝被 from-import 直绑：\n    " + "\n    ".join(seam_violations)
    assert lazy_violations == PINNED_LAZY_IMPORTS, \
        (f"函数体内 import 例外漂移：多 {sorted(lazy_violations - PINNED_LAZY_IMPORTS)} "
         f"少 {sorted(PINNED_LAZY_IMPORTS - lazy_violations)}")
