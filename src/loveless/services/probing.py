"""连通性探针：配置角色时验证「网关 + 密钥 + 模型」这三件套能不能真打通。

**只做最小化探测**：往 `{base_url}/v1/messages` 发一个 `max_tokens=1` 的 ping 就收工——
不起 claude 子进程、不占员工配额、不落 turns 表、不参与全局节流、不发群消息，
所以用户还在填表时就能反复点，单次最多 config.PROBE_TIMEOUT 秒。

对外只有 probe() 一个函数；_post 是给 selftest 打桩的接缝，别的模块别调。
返回值固定几个键（ok / stage / status / latency_ms / detail / checked_at / probed），
任何异常都吞掉换成结构化失败——调用方是 Web 接口，宁可回一句中文也不能抛 500。

两条边界跟着 config.py / profiles.py 走：
- **测的是「真用的时候会是什么」**：候选角色留空的 model/effort/网关字段先按系统级配置
  补齐（profiles.resolved_role，应用自己的配置链），两级都空才判 stage="invalid"。
  但**绝不**回落到进程环境里的 ANTHROPIC_*（那组变量属于 claude CLI，不是应用配置），
  不去猜一个"看起来能通"的地址。
- **detail 里永不出现密钥原文**。脱敏统一用 masking.mask_secrets（全仓一份实现），且探针
  不跟随 3xx 重定向，否则 authorization 会被送到跳转目标。

（M8 逐字落位 services/probing.py：除 import 行随包深度调整外，函数体一字不改；
api 两个探针端点的共用件——busy 锁、候选拼装、失败响应 _probe_failed 正名
probe_failure——也并入本模块，见文末一节。旧路径垫片已于 M9 拆除。
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .. import config
from ..schemas import ProbeResult, ProbeSummary
from . import masking, profiles as settings, roles, room as bus, seed

_VERSION_HEADER = "2023-06-01"


def _mask(text, secrets) -> str:
    """脱敏统一走 masking.mask_secrets —— 全仓一份实现，别在这儿养第二套正则。

    worker 的失败播报、CLI 输出、这里的 detail 都指向同一个函数，才不会这个口严那个口漏。
    """
    return masking.mask_secrets(text, secrets)


def _secrets(role: roles.Role) -> list[str]:
    """需要打码的密钥串集合：候选已按系统级配置补齐，名单就是生效的那两把。

    探针不起子进程，本机环境里的 ANTHROPIC_* 压根不会出现在这条请求的任何一处，
    不必（也不该）去读它们。
    """
    return masking.secret_values(role)


def summary(role) -> dict:
    """"这次测的是哪套配置"——出接口的 probed 摘要只有这一份口径。

    api 的忙回包/兜底也要同一份，所以它不自己再拼一遍：那边漏了 model 空值兜底、
    也漏了 base_url 脱敏，同一个字段会从两条路给出两种值。
    """
    r = _as_role(role)
    secrets = _secrets(r)
    return {"name": r.name or "", "model": r.model or config.DEFAULT_MODEL,
            "base_url": _mask(r.base_url, secrets),
            "has_auth": bool(r.auth_token or r.api_key)}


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
    """一次探针的上下文：把 role/密钥/计时器传到底，免得每层都带三个参数。"""

    t0: float
    role: roles.Role
    secrets: list[str] = field(default_factory=list)
    redirect: str = ""                      # 3xx 的 Location，只用来写清楚"它想把我们跳去哪"

    @property
    def model(self) -> str:
        return self.role.model or config.DEFAULT_MODEL

    def base(self) -> str:
        """探针要打的网关 = 解析后的生效地址（角色自己填的，或角色留空时系统级配置的）。

        刻意**不**回落到进程环境里的 ANTHROPIC_BASE_URL：那组变量是给 claude CLI 用的，
        不是应用配置，应用拿它当"全局兜底"就等于偷偷读了别人的命名空间。
        两级（角色 → 系统）都没填才判 invalid：应用不去猜一个"也许能通"的地址，
        那样测出来的结论是假的。地址在 probe() 入口就已清洗校验过，这里不再兜异常。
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
        return {
            "ok": bool(ok),
            "stage": stage,
            "status": int(status) if status else None,
            "latency_ms": int((time.monotonic() - self.t0) * 1000),
            "detail": _mask(detail, self.secrets),
            "checked_at": bus.now_iso(),
            "probed": summary(self.role),
        }

    # ---- 一次最小化探测：打上游 /v1/messages -----------------------------------

    def run(self) -> dict:
        base = self.base()
        if not base:
            return self.done(False, "invalid", None,
                             "没填 base_url：连通性测试需要一个网关地址，填上再测。")
        auth = self.role.auth_token
        key = self.role.api_key
        if not auth and not key:
            return self.done(False, "invalid", None,
                             "没配密钥：填 auth_token 或 api_key 才能测。")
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


def _as_role(role) -> roles.Role:
    """宽容接参：api 可能传 Role，也可能直接传还没落库的 dict。"""
    if isinstance(role, roles.Role):
        return role
    if isinstance(role, dict):
        return seed.from_dict(str(role.get("name") or ""), role)
    return roles.Role(name=str(getattr(role, "name", "") or ""))


def probe(role, *, resolve: bool = True) -> dict:
    """最小化探测一个角色的网关配置：一次 max_tokens=1 的 ping，仅此而已。

    role 可以是已落库的 Role，也可以是还没存的候选（用户刚敲进表单的那份）。
    resolve=True（默认）：角色留空的 model/effort/网关字段先按系统级配置补齐——探针测的
    是「真用的时候会是什么」。系统级探针的候选已是最终形态（表单清空 = 保存后也为空），
    必须传 resolve=False，否则库里旧值会把刚清空的字段偷偷填回去，测出相反的结论。
    """
    t0 = time.monotonic()
    r = _as_role(role) if isinstance(role, (roles.Role, dict)) else roles.Role(name="")
    secrets: list[str] = []
    try:
        r = _as_role(role)
        # 先清洗自己填的部分（非法地址根本不该拿去拼请求），再按需补齐留空字段
        r.base_url = masking.clean_base_url(r.base_url)
        if resolve:
            r = settings.resolved_role(r)
        secrets = _secrets(r)
        ctx = _Ctx(t0=t0, role=r, secrets=secrets)
        return ctx.run()
    except ValueError as exc:                      # clean_base_url 的「必须 http(s)://」
        ctx = _Ctx(t0=t0, role=r, secrets=secrets)
        return ctx.done(False, "invalid", None, f"网关地址不合法：{ctx.brief(exc)}")
    except Exception as exc:                       # 兜底：探针任何意外都得是结构化的
        ctx = _Ctx(t0=t0, role=r, secrets=secrets)
        return ctx.done(False, "invalid", None, f"探针没能跑起来：{ctx.brief(_why(exc))}")


# ---------------------------------------------------------------- api 两个探针端点共用（M8 自 api.py 移入）

# 探针虽然只是一次 ping，但 /api/roles/probe 无鉴权、谁都能连点，而且最长阻塞
# config.PROBE_TIMEOUT 秒。同一角色同时只放一个进去。进程级全局搬家保留（design-A §5）：
# api 层从此不持有任何可变全局，两个探针 router 共用同一把锁正是搬家的动机。
_PROBE_BUSY: set[str] = set()
_PROBE_LOCK = threading.Lock()


def _scrub(role: roles.Role, text: str) -> str:
    """外发文本的最后一道密钥过滤：实现只有 masking.mask_secrets 一份，这里只管截断。"""
    return masking.mask_for(role, text)[:300]


def _candidate(name: str, patch: dict) -> roles.Role:
    """探针用的候选角色：已存角色是基线，body 覆盖上去；库里没有就凭空拼一个。

    拼完按角色选的大模型配置补齐留空字段——探针的契约是「测真用的时候会是什么」，
    角色留空的 model/网关在生效时本来就会继承所选配置。
    临时候选也给个占位 prompt：契约这么定，而且空 prompt 的角色在这套系统里没意义。
    """
    saved = roles.load(name) if name and roles.name_ok(name) else None
    if saved is not None:
        cand = roles.merge_update(saved, patch)
    else:
        patch = {**patch, "prompt": patch.get("prompt") or "连通性测试占位"}
        cand = roles.merge_update(roles.Role(name=name or "候选"), patch)
    return settings.resolved_role(cand)


def probe_failure(cand: roles.Role, detail: str) -> ProbeResult:
    """探针没跑起来/正忙时的响应体：形状与真结果一致，前端不用特殊处理。

    （原 api._probe_failed，M8 落位本模块时正名 probe_failure——两个探针端点共用
    这一份「探针没跑起来」的契约，selftest 引用同一步翻转。）
    """
    return ProbeResult(ok=False, stage="http", status=None, latency_ms=0,
                       detail=detail[:300], checked_at=bus.now_iso(),
                       probed=ProbeSummary.model_validate(summary(cand)))

