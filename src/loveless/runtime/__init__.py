"""调度运行时（design-A rank 4）：线程 + 子进程世界；api 层永不 import 这里——
与调度器只靠 DB 说话。M5 落 env（ANTHROPIC_* 注入契约）；M7 worker / supervisor 落位。
"""
