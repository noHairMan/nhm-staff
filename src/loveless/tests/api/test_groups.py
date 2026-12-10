"""api 组合端点 + room 查询参数的作用域契约"""

from __future__ import annotations

from loveless import config
from loveless.services import groups, room as bus
from loveless.tests.harness import _client, _group, _role



def t_groups_api_crud_and_room_scope() -> None:
    """组合 CRUD 的形状与失败语义；/api/messages|say|wake|status 的 room 作用域。"""
    from loveless.services import roles
    roles.save(_role(name="dev"))
    roles.save(_role(name="qa"))
    c = _client()

    # 新建：成员去重去空白，文法外的名字不进库
    r = c.post("/api/groups", json={"name": "小分队", "members": ["dev", " dev ", "dev", "bad x"]})
    assert r.status_code == 200 and r.json() == {"ok": True, "name": "小分队"}, r.text
    assert groups.members_of("小分队") == ["dev"], groups.members_of("小分队")
    body = c.get("/api/groups").json()
    assert sorted(body) == ["groups", "ok"]
    assert sorted(body["groups"][0]) == ["members", "name", "note", "updated"], body

    # 失败语义：重名/非法名 400（中文整句），改不存在的 404，重复删 404
    assert c.post("/api/groups", json={"name": "小分队"}).status_code == 400
    assert c.post("/api/groups", json={"name": "bad x"}).status_code == 400
    assert "组合名只能用" in c.post("/api/groups", json={"name": "bad x"}).json()["detail"]
    assert c.put("/api/groups/没这个", json={"members": ["dev"]}).status_code == 404
    assert c.delete("/api/groups/没这个").status_code == 404

    # 更新：整表覆盖
    assert c.put("/api/groups/小分队", json={"members": ["qa"], "note": "倒班"}).json() == \
        {"ok": True, "name": "小分队"}
    assert groups.load("小分队").members == ["qa"]

    # room 作用域：消息/发言/点名/状态互不串门（建组/改组还会往房里播 sys，别按条数断言）
    groups.create(config.ROOM, members=["dev"])
    groups.update("小分队", {"members": ["qa"]})
    bus.post(config.ROOM, "管理员", "大厅的话", "msg", {"human": True})
    bus.post("小分队", "管理员", "小队的话", "msg", {"human": True})
    msgs_a = c.get("/api/messages?room=小分队").json()["messages"]
    msgs_b = c.get(f"/api/messages?room={config.ROOM}").json()["messages"]
    assert "小队的话" in [m["body"] for m in msgs_a]
    assert "大厅的话" not in [m["body"] for m in msgs_a]
    assert "大厅的话" in [m["body"] for m in msgs_b]
    assert "小队的话" not in [m["body"] for m in msgs_b]
    assert c.get("/api/messages?room=没这个").status_code == 404

    # say 的点名过滤只认本组合成员；写进没主的房间 = 404
    s = c.post("/api/say", json={"text": "@dev @qa 看一下", "room": "小分队"}).json()
    assert s["mentions"] == ["qa"], s
    assert c.post("/api/say", json={"text": "x", "room": "没这个"}).status_code == 404

    # wake 的名单同样按组合过滤：跨组合点名 404
    assert c.post("/api/wake", params={"name": "dev", "room": "小分队"}).status_code == 404
    w = c.post("/api/wake", params={"name": "qa", "room": "小分队"}).json()
    assert w["targets"] == ["qa"] and w["ok"] is True

    # status 按房间看成员与最新序号（序号透传仓储口径，两房间互不相等）
    st = c.get("/api/status?room=小分队").json()
    st2 = c.get(f"/api/status?room={config.ROOM}").json()
    assert st["room"] == "小分队" and [m["name"] for m in st["members"]] == ["qa"]
    assert [m["name"] for m in st2["members"]] == ["dev"]
    assert st["latest_seq"] == bus.latest_seq("小分队") > bus.latest_seq(config.ROOM)
    assert st2["latest_seq"] == bus.latest_seq(config.ROOM)

    # 删除组合（消息留档不删）
    assert c.delete("/api/groups/小分队").json() == {"ok": True, "name": "小分队"}
    assert not groups.exists("小分队")
