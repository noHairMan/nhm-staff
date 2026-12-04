"""命令行入口：起调度器 / 起 API / 发言 / 管角色。

    python -m staff.cli start            # 只跑调度器（群聊大脑）
    python -m staff.cli api              # 只跑 FastAPI（前端连它）
    python -m staff.cli dev              # 同时起 API + 前端 vite（开发用）
    python -m staff.cli say "任务内容"    # 以老板身份往群里发一条
    python -m staff.cli tail             # 打印最近群聊
    python -m staff.cli roles / add      # 角色包管理
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

from . import bus, config, roles


def cmd_start(a: argparse.Namespace) -> int:
    from . import supervisor

    return supervisor.main(once=a.once)


def cmd_api(a: argparse.Namespace) -> int:
    import uvicorn

    config.ensure_dirs()
    print(f"FastAPI: http://{a.host}:{a.port}  (docs: /api/docs)")
    uvicorn.run("staff.api:app", host=a.host, port=a.port, reload=a.reload)
    return 0


def cmd_dev(a: argparse.Namespace) -> int:
    """后端 uvicorn --reload + 前端 vite dev，Ctrl+C 一起收掉。"""
    config.ensure_dirs()
    procs: list[subprocess.Popen] = []
    env = dict(os.environ)
    if a.api:
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "staff.api:app",
             "--host", "127.0.0.1", "--port", str(config.PORT), "--reload"],
            cwd=str(config.ROOT), env=env))
    fe = config.ROOT / "frontend"
    if fe.is_dir() and not a.no_front:
        npm = "npm.cmd" if os.name == "nt" else "npm"
        procs.append(subprocess.Popen([npm, "run", "dev"], cwd=str(fe), env=env))
    if not procs:
        print("没有可启动的东西（--api / frontend 目录）。", file=sys.stderr)
        return 2
    print(f"已启动 {len(procs)} 个进程：API http://127.0.0.1:{config.PORT} / "
          f"前端 http://localhost:5173  (Ctrl+C 停止)")
    try:
        for p in procs:
            p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
    return 0


def cmd_say(a: argparse.Namespace) -> int:
    config.ensure_dirs()
    text = " ".join(a.text).strip()
    if not text:
        print("说点什么呢。", file=sys.stderr)
        return 2
    mentioned = [w for w in roles.list_names() if f"@{w}" in text]
    bus.post(config.ROOM, "老板", text, "msg", {"human": True, "mentions": mentioned})
    print(f"已发送（点名：{', '.join(mentioned) or '无 → leader 接手'}）")
    return 0


def cmd_tail(a: argparse.Namespace) -> int:
    for m in bus.history(config.ROOM, limit=a.n):
        tag = {"sys": " ·sys", "error": " ·ERR"}.get(m.kind, "")
        print(f"[{m.ts[11:19]}] {m.sender}{tag}: {m.body}")
    return 0


def cmd_roles(a: argparse.Namespace) -> int:
    rs = roles.load_all()
    if not rs:
        print("（还没有角色包，用 `python -m staff.cli add <名字> --prompt \"...\"` 建一个）")
        return 0
    for n, r in rs.items():
        print(f"- {n}: model={r.model} effort={r.effort} wake_on={r.wake_on} "
              f"perm={r.permission_mode} auto={r.auto_start} prompt={len(r.prompt)}字")
    return 0


def cmd_add(a: argparse.Namespace) -> int:
    prompt = ""
    if a.prompt_file:
        prompt = open(a.prompt_file, encoding="utf-8").read()
    elif a.prompt:
        prompt = a.prompt
    r = roles.load(a.name) or roles.Role(name=a.name)
    if prompt:
        r.prompt = prompt.strip()
    if a.model:
        r.model = a.model
    if a.wake:
        r.wake_on = a.wake
    if a.perm:
        r.permission_mode = a.perm
    if a.tools:
        r.allowed_tools = [t.strip() for t in a.tools.split(",") if t.strip()]
    if not r.prompt:
        print("必须给 --prompt 或 --prompt-file（首次创建角色需要系统提示词）", file=sys.stderr)
        return 2
    p = roles.save(r)
    print(f"已保存角色 {a.name} → {p}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="staff", description="nhm-staff AI 员工群聊")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("start", help="启动调度器（群聊大脑，不提供服务）")
    s.add_argument("--once", action="store_true", help="处理完队列即退出（测试用）")
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("api", help="启动 FastAPI 后端")
    s.add_argument("--host", default=config.HOST)
    s.add_argument("--port", type=int, default=config.PORT)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(fn=cmd_api)

    s = sub.add_parser("dev", help="同时起 API 与前端（开发）")
    s.add_argument("--no-front", action="store_true", help="不起 vite")
    s.add_argument("--api", action="store_true", default=True, help="起 uvicorn（默认开）")
    s.set_defaults(fn=cmd_dev)

    s = sub.add_parser("say", help="以老板身份发一条群消息")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_say)

    s = sub.add_parser("tail", help="查看最近群聊")
    s.add_argument("-n", type=int, default=20)
    s.set_defaults(fn=cmd_tail)

    s = sub.add_parser("roles", help="列出角色包")
    s.set_defaults(fn=cmd_roles)

    s = sub.add_parser("add", help="新增/修改角色包")
    s.add_argument("name")
    s.add_argument("--prompt")
    s.add_argument("--prompt-file")
    s.add_argument("--model")
    s.add_argument("--wake", choices=["@me", "*", "off"])
    s.add_argument("--perm", dest="perm",
                   choices=["manual", "acceptEdits", "auto", "bypassPermissions"])
    s.add_argument("--tools", help="逗号分隔，如 Read,Write,Bash")
    s.set_defaults(fn=cmd_add)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
