"""schemas 探针结果记录（自 schemas.py 拆出，M1）。"""

from __future__ import annotations

from pydantic import Field

from .base import _Model


class ProbeSummary(_Model):
    """这次探针到底测的是哪套配置（model 的空值兜底口径与 services.probing._Ctx 一致）。"""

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
