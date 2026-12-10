"""HTTP 表现层：按资源拆 router（chat / roles / profiles / status），handler 只做「解析→委托→序列化」。

这一层的规矩（原 api.py 的 docstring，M8 拆包后住到这里）：

- **每个端点都有 response_model**（`/api/stream` 的帧除外，SSE 没有响应体可挂）。
  返回的是 schemas 里的 pydantic 模型，字段少一个、类型歪一处，序列化时就会炸出来，
  而不是等到前端渲染空白才发现——`/api/docs` 里的 schema 也因此是真的
  （LovelessAPI.enforce_contracts 在 include_router 后逐条咬）。
- **校验放在请求模型里**（schemas.RolePatch / SayBody），端点只管业务规则：
  比如「prompt 合并后不能为空」依赖库里的旧值，那只能在服务层判。
- 请求校验失败的响应**折成 400 + 一句中文 detail**（core.fastapi 的全局漏斗）：
  FastAPI 默认回 422 + 结构化数组，但前端是把 detail 原样贴给用户看的，
  历史契约就是 400 一句话。要改成标准 422 得连前端一起改，别只动一半。
- 密钥永不进响应：读方向只有 `*_set` / `*_hint`（RolePublic 的结构保证，
  不是靠每个端点记得过滤）。

A3（组合根收敛）：建 app 的**唯一**构造点是 loveless.app（含模块级
`app = create_app()`）。本包**不在顶层 import app**——包级互引会把 mkdir 与路由
装配执行两次。uvicorn 目标串 `loveless.api:app` 与 selftest 的
`api_mod.create_app()` 都是 getattr 语义，走下面的 PEP 562 访问时转发，零感知
（副作用时序注记：mkdir 从「import api」移到「首次 getattr app」——全部真实
消费者都在 import 后立即访问）。
"""

_MANAGED = frozenset({"app", "create_app"})


def __getattr__(name):
    if name in _MANAGED:
        import loveless.app as _m
        return getattr(_m, name)
    raise AttributeError(name)


def __dir__():
    return sorted(set(globals()) | _MANAGED)
