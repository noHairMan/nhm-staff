"""连通性探针：配置角色时验证「网关 + 密钥 + 模型」这三件套能不能真打通。

它是**保存前的体检**，不是员工轮次：不起 session、不落 turns 表、不参与全局节流、
不发群消息，所以用户还在填表时就能反复点。两条路径：
- quick：直接 POST {base}/v1/messages（max_tokens=1 的 ping），只验网关与密钥，秒级；
- deep：真的起一次 claude -p，连 CLI 侧的模型别名映射都一并验了，代价是一次完整往返。

对外只有 probe() 一个函数；_post / _run_cli 是给 selftest 打桩的两个接缝，别的模块别调。
返回值固定几个键（ok / stage / status / latency_ms / detail / checked_at / probed），
任何异常都吞掉换成结构化失败——调用方是 Web 接口，宁可回一句中文也不能抛 500。

两条边界跟着 config.py 走：
- **只测角色自己配的网关**。quick 模式看的是角色的 base_url / auth_token / api_key 字段，
  不回落到进程环境里的 ANTHROPIC_*（那组变量属于 claude CLI，不是应用配置）；没填就报
  stage="invalid"，并引导改用 deep——deep 起一次 claude，上游由 CLI 自己的环境决定。
- **detail 里永不出现密钥原文**。脱敏统一用 roles.mask_secrets（全仓一份实现），且探针
  不跟随 3xx 重定向，否则 authorization 会被送到跳转目标。
"""

from __future__ import annotations

import json
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import bus, config, roles, worker

# 深度探针的提示词：只要让模型回一句话，就能证明 CLI 到网关整条链路是通的。
PROBE_PROMPT = "只回复 OK"

_VERSION_HEADER = "2023-06-01"


def _mask(text, secrets) -> str:
    """脱敏统一走 roles.mask_secrets —— 全仓一份实现，别在这儿养第二套正则。

    worker 的失败播报、CLI 输出、这里的 detail 都指向同一个函数，才不会这个口严那个口漏。
    """
    return roles.mask_secrets(text, secrets)


def _secrets(role: roles.Role, env: dict[str, str]) -> list[str]:
    """需要打码的密钥串集合。

    env 里那两套 ANTHROPIC_* 只是**拿来打码**的（深度测试会让子进程继承它们，
    claude 的报错文本有可能把它们回显出来），不参与"测哪个网关"的判定——
    判定只看角色自己的字段，见 _Ctx.base()。
    """
    vals = (role.auth_token, role.api_key,
            env.get("ANTHROPIC_AUTH_TOKEN"), env.get("ANTHROPIC_API_KEY"))
    return [str(v) for v in vals if v]


def _why(exc: BaseException) -> str:
    """异常一行话：带上类型名，否则 ConnectionResetError('') 之类只剩空串，没法排障。"""
    return f"{type(exc).__name__}: {exc}"


def _ssl_context():
    """自建网关常用自签证书：LOVELESS_PROBE_INSECURE=1 时退化成不校验，否则交给默认上下文。"""
    if not config.PROBE_INSECURE:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """探针绝不跟重定向。

    urllib 默认会把 301/302/303/307 的 POST 自动重发一次，**连 authorization 与 x-api-key 一起
    带到新地址**——网关只要配了个跳转（或被 DNS 劫持），角色的密钥就离开本机了。
    redirect_request 返回 None 让它改成抛 HTTPError，3xx 交给 verdict 判定。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):   # noqa: ARG002
        return None


def _opener():
    """按本次调用拼 opener。

    坑在这里：`urlopen()` 认 `context=`，`OpenerDirector.open()` **不认**——把它直接塞给
    opener 会让每次探针都以 TypeError 收场（被兜底吞成 stage="http"，看起来像网关有问题）。
    所以 TLS 上下文必须做成 HTTPSHandler 交给 build_opener。
    """
    handlers: list = [_NoRedirect()]
    ctx = _ssl_context()
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def _post(url: str, headers: dict, body: dict, timeout: float) -> tuple[int, str]:
    """发一次请求，返回 (HTTP 状态码, 响应文本)。

    4xx/5xx **不抛异常**：上游有用的信息（invalid_request_error 的 message）只在响应体里，
    直接返回给调用方判定。网络层异常（DNS/TLS/超时/拒连）照原样抛出，由 _Ctx.from_exc 分类。
    """
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    with _opener().open(req, timeout=timeout) as resp:
        return int(resp.status or 200), _read(resp)


def _run_cli(cmd: list[str], env: dict, timeout: float) -> tuple[int, str, str]:
    """起一次 claude，返回 (returncode, stdout, stderr)。提示词走 stdin，不进 argv。"""
    proc = subprocess.run(cmd, input=PROBE_PROMPT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          cwd=_workdir(), env=env, timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _workdir() -> str:
    """claude 的工作目录。建不出来就直接把原路径交给 subprocess，让它自己报错。"""
    try:
        config.WORK_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return str(config.WORK_DIR)


def _read(resp) -> str:
    try:
        raw = resp.read()
    except Exception:                 # 连接被上游掐断时也别抛，空响应照样能判定
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return str(raw or "")[:4000]      # 上游偶尔吐一大坨 HTML 错误页，截断够了


@dataclass
class _Ctx:
    """一次探针的上下文：把 role/env/密钥/计时器传到底，免得每层都带四个参数。"""

    t0: float
    role: roles.Role
    env: dict[str, str] = field(default_factory=dict)
    secrets: list[str] = field(default_factory=list)
    redirect: str = ""                      # 3xx 的 Location，只用来写清楚"它想把我们跳去哪"

    @property
    def model(self) -> str:
        return self.role.model or config.DEFAULT_MODEL

    def base(self) -> str:
        """探针要打的网关 = 角色自己填的 base_url。

        刻意**不**回落到进程环境里的 ANTHROPIC_BASE_URL：那组变量是给 claude CLI 用的，
        不是应用配置，应用拿它当"全局兜底"就等于偷偷读了别人的命名空间。
        没填就明确报 invalid 并引导走深度测试（深度测试起 claude 子进程，由 CLI 自己的环境决定上游）。
        地址在 probe() 入口就已清洗校验过，这里不再兜异常。
        """
        return self.role.base_url

    def host(self) -> str:
        try:
            return urllib.parse.urlparse(self.base()).hostname or self.base()
        except ValueError:
            return self.base()

    def brief(self, text, limit: int = 180) -> str:
        s = _mask(" ".join(str(text or "").split()), self.secrets).strip()
        return (s[:limit] + "…") if len(s) > limit else s

    def done(self, ok: bool, stage: str, status: int | None, detail: str) -> dict:
        base = self.base()
        return {
            "ok": bool(ok),
            "stage": stage,
            "status": int(status) if status else None,
            "latency_ms": int((time.monotonic() - self.t0) * 1000),
            "detail": _mask(detail, self.secrets),
            "checked_at": bus.now_iso(),
            "probed": {
                "name": self.role.name or "",
                "model": self.model,
                "base_url": _mask(base, self.secrets),
                "has_auth": bool(self.role.auth_token or self.role.api_key),
            },
        }

    # ---- quick：打上游 /v1/messages ------------------------------------------

    def quick(self) -> dict:
        base = self.base()
        if not base:
            return self.done(False, "invalid", None,
                             "这个角色没填 base_url：快速测试只测角色自己配的网关，"
                             "不去猜 CLI 的环境变量。填上网关地址，或改用深度测试（起一次 claude，"
                             "由 CLI 自己的环境/登录态决定上游）。")
        auth = self.role.auth_token
        key = self.role.api_key
        if not auth and not key:
            return self.done(False, "invalid", None,
                             "没配密钥：auth_token 与 api_key 至少要有一个才能做快速测试；"
                             "想测「不配密钥、靠 claude 自己的登录态」就用深度测试。")
        headers = {"content-type": "application/json", "anthropic-version": _VERSION_HEADER}
        if auth:
            headers["authorization"] = f"Bearer {auth}"
        if key:
            headers["x-api-key"] = key
        body = {"model": self.model, "max_tokens": 1,
                "messages": [{"role": "user", "content": "ping"}]}
        try:
            status, text = _post(f"{base}/v1/messages", headers, body, config.PROBE_TIMEOUT)
        except urllib.error.HTTPError as exc:      # 真实现已吞掉，桩函数可能直接抛
            status, text = exc.code, _read(exc)
            try:
                self.redirect = str((exc.headers or {}).get("location") or "")
            except Exception:
                self.redirect = ""
        except Exception as exc:
            return self.from_exc(exc)
        return self.verdict(status, text)

    def verdict(self, status, text: str) -> dict:
        s = int(status or 0)
        if s == 200:
            return self.done(True, "ok", s, "网关与密钥可用。")
        if s in (401, 403):
            return self.done(False, "auth", s, f"密钥被拒（{s}）：{self.upstream(text)}")
        if s == 404:
            return self.done(False, "model", s,
                             f"路径或模型名不对（404）：核对网关地址与模型 {self.model}。")
        if s == 429:
            # 限流说明网关认了这个密钥，连通性本身是通的，别报成失败吓用户
            return self.done(True, "limited", s, "网关与密钥可用，当前限流。")
        if s in (400, 422):
            msg = self.upstream(text)
            if "model" in (text or "").lower():
                return self.done(False, "model", s, f"模型名不对（{s}）：{msg}")
            return self.done(False, "http", s, f"请求被拒（{s}）：{msg}")
        if s >= 300 and s < 400:
            # _NoRedirect 把 3xx 变成 HTTPError 交到这里：跟着跳会把密钥送到别的主机，所以不跳
            loc = str(self.redirect or "")[:120]
            return self.done(False, "http", s,
                             f"网关返回重定向（{s}）：探针不跟随跳转，否则密钥会送到别的主机。"
                             + (f"目标 {self.brief(loc)}" if loc else ""))
        if s >= 500:
            return self.done(False, "http", s, f"网关出错（{s}）：{self.upstream(text)}")
        return self.done(False, "http", s, f"网关返回 {s}：{self.upstream(text)}")

    def upstream(self, text: str) -> str:
        """从上游响应体里挑一句人话：错误体长这样 {"error":{"type":..,"message":..}}。"""
        raw = str(text or "").strip()
        try:
            j = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            j = None
        if isinstance(j, dict):
            err = j.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("type") or "")
            else:
                msg = str(err or j.get("message") or j.get("detail") or "")
            if msg.strip():
                return self.brief(msg)
        return self.brief(raw) or "上游没有返回错误说明"

    def from_exc(self, exc: Exception) -> dict:
        """网络层异常 → stage。只发契约里列出的取值，前端才敢穷举。"""
        reason = getattr(exc, "reason", None) or exc
        blob = f"{type(reason).__name__} {reason} {exc}".lower()
        if isinstance(exc, ssl.SSLError) or isinstance(reason, ssl.SSLError) \
                or "ssl" in blob or "certificate" in blob:
            return self.done(False, "tls", None,
                             f"TLS 握手失败：{self.brief(_why(reason))}；"
                             "自建网关若是自签证书，可设 LOVELESS_PROBE_INSECURE=1 再试。")
        if isinstance(reason, TimeoutError) or isinstance(exc, TimeoutError) \
                or "timed out" in blob or "timeout" in blob:
            return self.done(False, "timeout", None,
                             f"网关 {config.PROBE_TIMEOUT:.0f}s 内没响应：{self.host()} 不通或太慢。")
        if isinstance(reason, socket.gaierror) or "getaddrinfo" in blob or "name not known" in blob:
            return self.done(False, "dns", None, f"域名解析失败：{self.host()} 解不出来。")
        if isinstance(exc, OSError) or isinstance(reason, OSError):
            return self.done(False, "connect", None,
                             f"连不上网关 {self.host()}：{self.brief(_why(reason))}")
        return self.done(False, "http", None, f"探针内部错误：{self.brief(_why(exc))}")

    # ---- deep：真的起一次 claude ---------------------------------------------

    def deep(self) -> dict:
        # 探针不是轮次：--max-turns 1 + 一句废话提示，只求把 CLI→网关这条路走通
        cmd = [config.CLAUDE_BIN, "-p", "--output-format", "json", "--model", self.model,
               "--max-turns", "1", "--permission-mode", "manual"]
        try:
            rc, out, errtext = _run_cli(cmd, self.env, config.PROBE_DEEP_TIMEOUT)
        except FileNotFoundError:
            return self.done(False, "cli", None,
                             f"找不到 claude 可执行文件（LOVELESS_CLAUDE_BIN={config.CLAUDE_BIN}）")
        except subprocess.TimeoutExpired:
            return self.done(False, "timeout", None,
                             f"claude {config.PROBE_DEEP_TIMEOUT:.0f}s 内没返回。")
        except Exception as exc:
            return self.done(False, "cli", None, f"起不来 claude：{self.brief(_why(exc))}")

        data = worker._last_result_json(out or "")
        if data is None:
            why = errtext or out
            return self.done(False, "cli", None,
                             f"CLI 输出无法解析（rc={rc}）：{self.brief(why) or '无输出'}")
        status = data.get("api_error_status")
        if data.get("is_error"):
            return self.done(False, "cli", status,
                             f"claude 报错：{self.brief(data.get('result')) or '未知错误'}")
        return self.done(True, "cli", status,
                         f"claude 可用，模型 {self.model} 正常回复。")


def _as_role(role) -> roles.Role:
    """宽容接参：api 可能传 Role，也可能直接传还没落库的 dict。"""
    if isinstance(role, roles.Role):
        return role
    if isinstance(role, dict):
        return roles.from_dict(str(role.get("name") or ""), role)
    return roles.Role(name=str(getattr(role, "name", "") or ""))


def probe(role, *, deep: bool = False) -> dict:
    """探测一个角色的网关配置。role 可以是已落库的 Role，也可以是还没存的候选。"""
    t0 = time.monotonic()
    r = _as_role(role) if isinstance(role, (roles.Role, dict)) else roles.Role(name="")
    env: dict[str, str] = {}
    secrets: list[str] = []
    try:
        r = _as_role(role)
        # 先校验再往下走：非法地址（含 https://密钥@网关 这种）连深度测试都不该跑，
        # 也保证 runtime_env / probed 里出现的 base_url 一定是清洗过的
        r.base_url = roles.clean_base_url(r.base_url)
        env = roles.runtime_env(r)
        secrets = _secrets(r, env)
        ctx = _Ctx(t0=t0, role=r, env=env, secrets=secrets)
        return ctx.deep() if deep else ctx.quick()
    except ValueError as exc:                      # clean_base_url 的「必须 http(s)://」
        ctx = _Ctx(t0=t0, role=r, env=env, secrets=secrets)
        return ctx.done(False, "invalid", None, f"网关地址不合法：{ctx.brief(exc)}")
    except Exception as exc:                       # 兜底：探针任何意外都得是结构化的
        ctx = _Ctx(t0=t0, role=r, env=env, secrets=secrets)
        return ctx.done(False, "invalid", None, f"探针没能跑起来：{ctx.brief(_why(exc))}")
