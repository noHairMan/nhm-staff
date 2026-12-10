"""业务层：领域规则的物理的家（design-A rank 3，porsche bussiness/ 的实填充版）。

依赖方向：config + schemas + core + models；包内按白名单邻接边单向依赖、不得成环。
M4 落 room / memory / masking；M5 落 protocol / roles / seed（+ runtime/env）；
M6 落 profiles（settings 正名）；M8 落 probing / board / broadcast。到此包齐员。
"""
