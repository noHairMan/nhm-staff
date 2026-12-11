"""回归自检 runner：`uv run loveless selftest`（或 `uv run python -m loveless.selftest`）。

M10 起拆薄：用例本体按被测对象镜像分置 src/loveless/tests/（公共夹具在 tests/harness.py），
这里只做收集与执行——pkgutil.walk_packages 按「约定注册」扫全部 t_*，无中心清单；
跨模块重名即 FAIL；扁平全局字母序执行（用例名不改则与旧单文件 globals() 扫描逐位等价，
安全网语义零漂移：谁漏了 finally，就在字母序里紧跟其后的桩敏感用例上炸）。
探针靠替换 probing._post 这个接缝来跑，全部离线、不起 claude、不碰真实的 .loveless/。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import pkgutil
import tempfile
import traceback
from pathlib import Path

from loveless.services import roles, room as bus
from loveless.tests import PINNED_TEST_NAMES
from loveless.tests.harness import _isolate, _reset_state


def _rethrow(exc: Exception) -> None:
    raise exc


def _collect() -> list[tuple[str, object]]:
    """从 loveless.tests 收集全部 t_*，并做三道名单自检：下限、跨模块重名、钉版快照全等。"""
    import loveless.tests as tests_pkg

    found: dict[str, object] = {}
    owner: dict[str, str] = {}
    for m in pkgutil.walk_packages(tests_pkg.__path__, prefix="loveless.tests.",
                                   onerror=_rethrow):
        mod = importlib.import_module(m.name)
        for name, obj in vars(mod).items():
            if name.startswith("t_") and callable(obj):
                if name in found:
                    raise RuntimeError(f"测试名跨模块重复：{name}（{owner[name]} 与 {m.name}）")
                found[name] = obj
                owner[name] = m.name
    names = sorted(found)
    assert len(names) >= 112, f"用例数下限 112，实际只有 {len(names)}——测试树在静默缩水"
    extra = sorted(set(names) - set(PINNED_TEST_NAMES))
    missing = sorted(set(PINNED_TEST_NAMES) - set(names))
    assert not extra and not missing, \
        f"用例名单与钉版快照漂移：多 {extra} 少 {missing}（改名必须同步 tests/__init__.py）"
    return [(n, found[n]) for n in names]


def main() -> int:
    try:
        tests = _collect()
    except Exception as e:
        print(f"FAIL 测试树收集：{e}")
        return 1
    passed, failed = 0, []
    with tempfile.TemporaryDirectory(prefix="loveless-selftest-") as tmp:
        _isolate(Path(tmp))
        try:
            for name, fn in tests:
                try:
                    _reset_state()
                    result = fn()
                    if inspect.iscoroutine(result):
                        asyncio.run(result)      # 每条 async 用例一条全新 loop，杜绝跨用例 loop 绑定
                except Exception:
                    failed.append(name)
                    print(f"FAIL {name}")
                    print("".join("    " + l + "\n" for l in
                                  traceback.format_exc().splitlines()[-6:]))
                else:
                    passed += 1
                    print(f"PASS {name}")
        finally:
            # 不关连接，Windows 下 TemporaryDirectory 删不掉（sqlite 还握着文件句柄），
            # 同进程再跑一遍自检还会继续往这个已删的库写。
            bus.reconnect()
            roles.reset_process_state()
    total = len(tests)
    print(f"\n{passed}/{total} PASS" + (f"，失败 {len(failed)}：{', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
