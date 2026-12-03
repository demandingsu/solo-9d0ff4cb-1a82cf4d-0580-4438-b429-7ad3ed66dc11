"""围栏交接 API 自测脚本：待办生成、摆撤确认、过期/版本冲突退回、
封道接续边界、审批与摆撤确认交错（顺序化两种生效顺序 + 真并发撞车）。

用法：python3 scripts/fence_smoke_test.py [base_url]
默认 base_url = http://127.0.0.1:8000
注意：脚本假定服务用的是全新空库（无获批批次、无围栏确认）。
所有时间均为当日分钟（含起点、不含终点）。
"""

import sys
import threading

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

passed = 0
failed = 0
confirm_ok = 0  # 本脚本成功写入的摆撤确认数（用于最终与落库流水对账）
race_branches: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {extra}")


def find_todo(todos: list[dict], corridor_id: str, action: str | None = None) -> dict | None:
    for t in todos:
        if t["corridor_id"] == corridor_id and (action is None or t["action"] == action):
            return t
    return None


def post_batch(client: httpx.Client, cid: str, start: int, end: int, note: str) -> httpx.Response:
    return client.post(
        "/batches",
        json={"note": note, "closures": [
            {"corridor_id": cid, "start_minute": start, "end_minute": end}
        ]},
    )


def confirm(client: httpx.Client, cid: str, action: str, minute: int, version: int,
            note: str = "fence-smoke") -> httpx.Response:
    return client.post(
        "/fences/confirm",
        json={
            "corridor_id": cid,
            "action": action,
            "handled_minute": minute,
            "expected_version": version,
            "note": note,
        },
    )


def todos_at(client: httpx.Client, minute: int) -> list[dict]:
    r = client.get("/fences/todos", params={"minute": minute})
    assert r.status_code == 200, r.text
    return r.json()["todos"]


client = httpx.Client(base_url=BASE, timeout=15)

# 前置条件：本脚本与 scripts/smoke_test.py 一样假定服务使用全新空库
# （无获批批次、无围栏确认），否则早期"初始状态"断言不成立。
_pre_batches = client.get("/batches").json()["batches"]
_pre_events = client.get("/fences/events").json()["count"]
if _pre_batches or _pre_events:
    print(
        f"前置条件不满足：{BASE} 的库非空（已有 {len(_pre_batches)} 个获批批次、"
        f"{_pre_events} 条围栏确认）。\n"
        "请用全新空库启动服务后再跑，例如：\n"
        "  DB_PATH=/tmp/fence-fresh.db HOME=/tmp/fakehome \\\n"
        "    python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000\n"
        "Docker 方式则先 docker compose down -v 清掉命名卷。"
    )
    sys.exit(2)

print("== 0. /docs、接口注册与参数校验（空库初始状态） ==")
r = client.get("/docs")
check("GET /docs 返回 200（Swagger UI）", r.status_code == 200)
spec = client.get("/openapi.json").json()
for path in ("/fences/todos", "/fences/state", "/fences/events", "/fences/confirm"):
    check(f"OpenAPI 已注册 {path}", path in spec["paths"])

r = client.get("/fences/todos")
check("不带 minute 也可查询（缺省取服务器当前分钟）", r.status_code == 200 and 0 <= r.json()["minute"] <= 1439, r.text)
r = client.get("/fences/todos", params={"minute": 630})
body = r.json()
check("空库 10:30 无待办", r.status_code == 200 and body["todos"] == [] and body["summary"] ==
      {"total": 0, "place": 0, "remove": 0}, r.text)
check("响应回显 minute/time", body["minute"] == 630 and body["time"] == "10:30")

r = client.get("/fences/state")
state = {c["corridor_id"]: c for c in r.json()["corridors"]}
check("GET /fences/state 返回 9 条过道", r.status_code == 200 and len(state) == 9, r.text)
check("初始全部无栏且 fence_version=0",
      all(c["current_state"] == "none" and c["fence_version"] == 0 and c["latest_confirmation"] is None
          for c in state.values()), r.text)
r = client.get("/fences/events")
check("初始确认流水为空", r.status_code == 200 and r.json()["count"] == 0)

r = confirm(client, "C99", "place", 630, 0)
check("未知过道确认返回 422", r.status_code == 422, r.text)
r = client.post("/fences/confirm", json={"corridor_id": "C9", "action": "paint",
                                         "handled_minute": 630, "expected_version": 0})
check("非法 action 返回 422", r.status_code == 422, r.text)
r = confirm(client, "C9", "place", 1440, 0)
check("办理分钟越界返回 422", r.status_code == 422, r.text)
r = client.post("/fences/confirm", json={"corridor_id": "C9", "action": "place",
                                         "handled_minute": 630})
check("缺 expected_version 返回 422", r.status_code == 422, r.text)
r = client.get("/fences/events", params={"corridor_id": "C99"})
check("events 按未知过道过滤返回 422", r.status_code == 422, r.text)

print("== 1. C9 首段封道 [600,660)：摆栏待办与确认 ==")
r = post_batch(client, "C9", 600, 660, "F1 首段封C9")
check("C9 首段批次获批 201", r.status_code == 201, r.text)
batch_c9_a = r.json()["batch_id"]

t = find_todo(todos_at(client, 630), "C9")
check("10:30 生成 C9 摆栏待办", t is not None and t["action"] == "place", str(t))
if t:
    check("待办现状无栏、版本 0", t["current_state"] == "none" and t["fence_version"] == 0)
    check("待办带端点与动作文案", t["endpoints"] == ["J1", "J3"] and t["action_text"] == "摆放围栏")
    check("待办带覆盖它的获批封道（批次/时段）",
          len(t["active_closures"]) == 1
          and t["active_closures"][0]["batch_id"] == batch_c9_a
          and t["active_closures"][0]["period"] == "10:00-11:00", str(t["active_closures"]))
check("边界 600（含起点）仍是摆栏待办", find_todo(todos_at(client, 600), "C9", "place") is not None)
check("边界 659 仍是摆栏待办", find_todo(todos_at(client, 659), "C9", "place") is not None)
check("边界 660（不含终点）首段结束、无接续时无待办", todos_at(client, 660) == [])
check("599（开始前）无待办", todos_at(client, 599) == [])

r = confirm(client, "C9", "place", 635, 0, "F1 已摆栏")
check("确认摆栏 201", r.status_code == 201, r.text)
if r.status_code == 201:
    d = r.json()
    e_c9_place1 = d["confirmation_id"]
    confirm_ok += 1
    check("响应回写有栏与新版本", d["current_state"] == "fenced"
          and d["fence_version"] == e_c9_place1 and d["recorded"] is True)
    check("确认后 635 无待办", d["todos"] == [])
else:
    e_c9_place1 = None

r = client.get("/fences/state")
c9 = {c["corridor_id"]: c for c in r.json()["corridors"]}["C9"]
check("state 中 C9 为有栏、版本=确认 id",
      c9["current_state"] == "fenced" and c9["fence_version"] == e_c9_place1
      and c9["latest_confirmation"]["action"] == "place"
      and c9["latest_confirmation"]["handled_minute"] == 635, str(c9))
r = client.get("/fences/events", params={"corridor_id": "C9"})
check("C9 流水恰 1 条 place", r.json()["count"] == 1
      and r.json()["events"][0]["action"] == "place", r.text)

print("== 2. 重复确认 / 陈旧版本被退回，记录照旧 ==")
r = confirm(client, "C9", "place", 640, e_c9_place1)
check("已摆栏且封道覆盖时再确认摆栏 -> 409", r.status_code == 409, r.text)
detail = r.json().get("detail", {})
check("退回码 fence_action_not_needed", detail.get("error") == "fence_action_not_needed", str(detail))
check("退回指明办理分钟仍被覆盖", detail.get("covered_at_handled_minute") is True)
check("退回携带当前待办且与 GET 一致",
      detail.get("todos") == todos_at(client, 640), f"{detail.get('todos')} vs {todos_at(client, 640)}")

r = confirm(client, "C9", "place", 640, 0)
check("用取单时旧版本 0 确认 -> 409", r.status_code == 409, r.text)
detail = r.json().get("detail", {})
check("退回码 fence_record_updated", detail.get("error") == "fence_record_updated", str(detail))
check("退回给出当前版本", detail.get("current_version") == e_c9_place1
      and detail.get("expected_version") == 0)
check("版本冲突退回的当前待办与 GET 一致", detail.get("todos") == todos_at(client, 640))
r = client.get("/fences/events", params={"corridor_id": "C9"})
check("两次退回均未落库（C9 仍 1 条记录）", r.json()["count"] == 1, r.text)
r = client.get("/fences/state")
c9 = {c["corridor_id"]: c for c in r.json()["corridors"]}["C9"]
check("C9 现状仍为有栏、版本不变", c9["current_state"] == "fenced" and c9["fence_version"] == e_c9_place1)

print("== 3. C9 撤栏待办与确认 ==")
t = find_todo(todos_at(client, 670), "C9")
check("11:10 首段已结束、围栏仍在 -> C9 撤栏待办",
      t is not None and t["action"] == "remove" and t["fence_version"] == e_c9_place1
      and t["current_state"] == "fenced", str(t))
check("撤栏待办带最近一段封道时段", t and t["latest_closure"]["period"] == "10:00-11:00", str(t))
t660 = find_todo(todos_at(client, 660), "C9", "remove")
check("边界 660（首段结束瞬间）即生成撤栏待办", t660 is not None, str(todos_at(client, 660)))

r = confirm(client, "C9", "remove", 665, e_c9_place1, "F1 已撤栏")
check("确认撤栏 201", r.status_code == 201, r.text)
if r.status_code == 201:
    d = r.json()
    e_c9_remove1 = d["confirmation_id"]
    confirm_ok += 1
    check("响应回写无栏与新版本", d["current_state"] == "none" and d["fence_version"] == e_c9_remove1)
    check("撤栏确认后 665 无待办", d["todos"] == [])
else:
    e_c9_remove1 = None
r = client.get("/fences/events", params={"corridor_id": "C9"})
check("C9 流水为 place->remove 两条",
      [e["action"] for e in r.json()["events"]] == ["place", "remove"], r.text)

r = confirm(client, "C9", "remove", 670, e_c9_remove1)
check("已是无栏再确认撤栏 -> 409", r.status_code == 409
      and r.json()["detail"]["error"] == "fence_action_not_needed", r.text)
r = confirm(client, "C9", "remove", 670, e_c9_place1)
check("撤栏用旧版本 -> 409 fence_record_updated",
      r.status_code == 409 and r.json()["detail"]["error"] == "fence_record_updated", r.text)
r = client.get("/fences/events", params={"corridor_id": "C9"})
check("失败确认不落库（C9 仍 2 条）", r.json()["count"] == 2)

print("== 4. 封道接续：C9 第二段 [660,720)，边界围栏连续 ==")
r = post_batch(client, "C9", 660, 720, "F2 接续封C9")
check("C9 接续段批次获批 201", r.status_code == 201, r.text)
batch_c9_b = r.json()["batch_id"]

t = find_todo(todos_at(client, 659), "C9", "place")
check("659 仍由首段覆盖 -> 摆栏待办（现状无栏）", t is not None, str(todos_at(client, 659)))
t = find_todo(todos_at(client, 660), "C9", "place")
check("660 接续边界由第二段覆盖 -> 仍是摆栏待办（不会误撤）",
      t is not None and t["active_closures"][0]["batch_id"] == batch_c9_b, str(t))
check("670 由第二段覆盖 -> 摆栏待办", find_todo(todos_at(client, 670), "C9", "place") is not None)
check("719 第二段最后一分钟仍覆盖", find_todo(todos_at(client, 719), "C9", "place") is not None)
check("720 第二段结束后无 C9 待办（现状无栏）",
      find_todo(todos_at(client, 720), "C9") is None, str(todos_at(client, 720)))

r = confirm(client, "C9", "place", 660, e_c9_remove1, "F2 接续边界摆栏")
check("在接续边界 660 确认摆栏 201（第二段含起点）", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c9_place2 = r.json()["confirmation_id"]
    confirm_ok += 1
    check("C9 现状恢复有栏、版本更新", r.json()["current_state"] == "fenced"
          and r.json()["fence_version"] == e_c9_place2)
else:
    e_c9_place2 = None
check("摆栏后 660/700 均无 C9 待办",
      find_todo(todos_at(client, 660), "C9") is None and find_todo(todos_at(client, 700), "C9") is None)

print("== 4b. 其他申报获批、本动作仍有效 -> 照常确认（C5 凌晨段） ==")
r = post_batch(client, "C5", 300, 420, "F3 C5 凌晨首段")
check("C5 [05:00,07:00) 不在开放校验窗口，获批 201", r.status_code == 201, r.text)
batch_c5_a = r.json()["batch_id"]
t = find_todo(todos_at(client, 360), "C5", "place")
check("06:00 C5 摆栏待办 v0", t is not None and t["fence_version"] == 0
      and t["active_closures"][0]["batch_id"] == batch_c5_a, str(t))
# 取单之后，其他批次陆续获批：无关过道、深夜段、同过道另一段（均不覆盖办理分钟 365）
r1 = post_batch(client, "C8", 1200, 1260, "F3 无关过道 C8 夜段")
r2 = post_batch(client, "C7", 0, 60, "F3 无关过道 C7 午夜段")
r3 = post_batch(client, "C5", 420, 540, "F3 C5 接续另一段（不覆盖 06:05）")
check("取单后三个其他申报全部获批 201",
      r1.status_code == 201 and r2.status_code == 201 and r3.status_code == 201,
      f"{r1.status_code},{r2.status_code},{r3.status_code} {r1.text} {r2.text} {r3.text}")
r = confirm(client, "C5", "place", 365, 0, "F3 仍有效，照常摆栏")
check("其他申报获批后 C5 摆栏确认仍 201（动作在 06:05 仍有效）", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c5_place = r.json()["confirmation_id"]
    confirm_ok += 1
    check("C5 记录为有栏", r.json()["current_state"] == "fenced" and r.json()["fence_version"] == e_c5_place)
else:
    e_c5_place = None

print("== 5. 审批先于撤栏确认落库（顺序化交错，C2）：退回并给当前待办 ==")
r = post_batch(client, "C2", 780, 840, "F4 C2 13:00-14:00")
check("C2 首段获批 201（C9/C3 绕行，开放展区仍可达）", r.status_code == 201, r.text)
t = find_todo(todos_at(client, 800), "C2", "place")
check("13:20 C2 摆栏待办 v0", t is not None and t["fence_version"] == 0, str(t))
r = confirm(client, "C2", "place", 800, 0, "F4 C2 已摆")
check("C2 摆栏确认 201", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c2_place = r.json()["confirmation_id"]
    confirm_ok += 1
else:
    e_c2_place = None
t = find_todo(todos_at(client, 845), "C2", "remove")
check("14:05 首段已结束 -> C2 撤栏待办（版本=摆栏确认）",
      t is not None and t["fence_version"] == e_c2_place, str(t))
r = post_batch(client, "C2", 840, 900, "F4 C2 接续段（抢在撤栏确认前获批）")
check("C2 接续段获批 201", r.status_code == 201, r.text)
r = confirm(client, "C2", "remove", 845, e_c2_place, "F4 陈旧撤栏")
check("撤栏确认时接续段已覆盖 14:05 -> 409", r.status_code == 409, r.text)
detail = r.json().get("detail", {})
check("退回码 fence_action_not_needed", detail.get("error") == "fence_action_not_needed", str(detail))
check("退回明细：办理分钟被覆盖、现状仍有栏、版本未变",
      detail.get("covered_at_handled_minute") is True
      and detail.get("current_state") == "fenced"
      and detail.get("current_version") == e_c2_place, str(detail))
live_todos = todos_at(client, 845)
check("退回给出的当前待办与 GET /fences/todos?minute=845 完全一致",
      detail.get("todos") == live_todos, f"detail={detail.get('todos')}\nlive={live_todos}")
check("当前待办中已无 C2（有栏且接续覆盖，状态一致）", find_todo(live_todos, "C2") is None)
check("当前待办仍含此前遗留的 C5/C9 撤栏项",
      find_todo(live_todos, "C5", "remove") is not None and find_todo(live_todos, "C9", "remove") is not None,
      str([(t["corridor_id"], t["action"]) for t in live_todos]))
r = client.get("/fences/events", params={"corridor_id": "C2"})
check("C2 撤栏被退、记录照旧（仍只有 1 条 place）",
      r.json()["count"] == 1 and r.json()["events"][0]["action"] == "place", r.text)
r = client.get("/fences/state")
c2 = {c["corridor_id"]: c for c in r.json()["corridors"]}["C2"]
check("C2 现状仍为有栏、版本不变", c2["current_state"] == "fenced" and c2["fence_version"] == e_c2_place)

print("== 5b. 撤栏确认先于接续审批提交（确定性实际顺序，C6）：撤成功后新审批生出摆栏待办 ==")
r = post_batch(client, "C6", 480, 540, "F5 C6 08:00-09:00（B 未开放）")
check("C6 首段获批 201", r.status_code == 201, r.text)
t = find_todo(todos_at(client, 500), "C6", "place")
check("08:20 C6 摆栏待办 v0", t is not None and t["fence_version"] == 0, str(t))
r = confirm(client, "C6", "place", 500, 0, "F5 C6 已摆")
check("C6 摆栏确认 201", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c6_place = r.json()["confirmation_id"]
    confirm_ok += 1
else:
    e_c6_place = None
t = find_todo(todos_at(client, 545), "C6", "remove")
check("09:05 首段结束、C6 有栏 -> 撤栏待办",
      t is not None and t["fence_version"] == e_c6_place, str(t))
# 顺序一：撤栏确认先提交（此刻接续段尚未获批，545 无 C6 覆盖）
r = confirm(client, "C6", "remove", 545, e_c6_place, "F5 C6 已撤")
check("撤栏确认先落库 -> 201（按当时实际生效顺序有效）", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c6_remove = r.json()["confirmation_id"]
    confirm_ok += 1
    check("C6 现状变无栏", r.json()["current_state"] == "none" and r.json()["fence_version"] == e_c6_remove)
else:
    e_c6_remove = None
# 顺序二：接续审批随后到达 [540,600)，边界 540 与首段首尾相接
r = post_batch(client, "C6", 540, 600, "F5 C6 接续段（B 10:00 才开放）")
check("C6 接续段获批 201", r.status_code == 201, r.text)
t = find_todo(todos_at(client, 545), "C6", "place")
check("接续审批后 09:05 重新出现 C6 摆栏待办（围栏需重新留设），版本=撤栏确认",
      t is not None and t["fence_version"] == e_c6_remove, str(t))
r = confirm(client, "C6", "place", 545, e_c6_remove, "F5 接续，重新摆栏")
check("按新待办重新确认摆栏 201", r.status_code == 201, r.text)
if r.status_code == 201:
    confirm_ok += 1
    check("C6 最终回到有栏", r.json()["current_state"] == "fenced")
r = client.get("/fences/events", params={"corridor_id": "C6"})
check("C6 流水为 place->remove->place 三条",
      [e["action"] for e in r.json()["events"]] == ["place", "remove", "place"], r.text)

print("== 6. 审批与撤栏确认真并发撞车（C3，Barrier 同时发） ==")
r = post_batch(client, "C3", 900, 960, "RACE-C3 首段 15:00-16:00")
check("C3 首段获批 201", r.status_code == 201, r.text)
t = find_todo(todos_at(client, 905), "C3", "place")
check("15:05 C3 摆栏待办", t is not None and t["fence_version"] == 0, str(t))
r = confirm(client, "C3", "place", 905, 0, "RACE-C3 已摆")
check("C3 摆栏确认 201", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c3_place = r.json()["confirmation_id"]
    confirm_ok += 1
else:
    e_c3_place = None
t = find_todo(todos_at(client, 965), "C3", "remove")
check("16:05 C3 撤栏待办（版本=摆栏确认）",
      t is not None and t["fence_version"] == e_c3_place, str(t))

race_results: dict[str, httpx.Response] = {}
barrier3 = threading.Barrier(2)


def race_c3_remove() -> None:
    barrier3.wait()
    race_results["remove"] = confirm(client, "C3", "remove", 965, e_c3_place, "RACE-C3 撤栏")


def race_c3_approve() -> None:
    barrier3.wait()
    race_results["approve"] = post_batch(client, "C3", 960, 1020, "RACE-C3 接续段 16:00-17:00")


th_r = threading.Thread(target=race_c3_remove)
th_a = threading.Thread(target=race_c3_approve)
th_r.start(); th_a.start(); th_r.join(); th_a.join()

check("并发的接续审批始终获批 201", race_results["approve"].status_code == 201,
      race_results["approve"].text)
r_rem = race_results["remove"]
check("并发撤栏确认结果为 201 或 409（线性化二选一）",
      r_rem.status_code in (201, 409), r_rem.text)
final_todos_965 = todos_at(client, 965)
c3_state = {c["corridor_id"]: c for c in client.get("/fences/state").json()["corridors"]}["C3"]
c3_events = client.get("/fences/events", params={"corridor_id": "C3"}).json()["events"]
if r_rem.status_code == 201:
    race_branches.append("C3:remove-first(201)")
    confirm_ok += 1
    d = r_rem.json()
    check("[顺序=撤栏先提交] 撤栏响应为无栏、新版本", d["current_state"] == "none"
          and d["fence_version"] == d["confirmation_id"])
    check("[顺序=撤栏先提交] 最终 C3 现状无栏、流水 place->remove",
          c3_state["current_state"] == "none"
          and [e["action"] for e in c3_events] == ["place", "remove"], str(c3_events))
    t = find_todo(final_todos_965, "C3", "place")
    check("[顺序=撤栏先提交] 接续审批生效后 16:05 生出 C3 摆栏待办（版本=撤栏确认）",
          t is not None and t["fence_version"] == d["confirmation_id"], str(final_todos_965))
else:
    race_branches.append("C3:approve-first(409)")
    detail = r_rem.json().get("detail", {})
    check("[顺序=审批先提交] 退回码 action_not_needed",
          detail.get("error") == "fence_action_not_needed", str(detail))
    check("[顺序=审批先提交] 退回当前待办与最终 GET 一致",
          detail.get("todos") == final_todos_965, f"{detail.get('todos')} vs {final_todos_965}")
    check("[顺序=审批先提交] C3 记录照旧：仍有栏、版本不变、仅 1 条 place",
          c3_state["current_state"] == "fenced" and c3_state["fence_version"] == e_c3_place
          and [e["action"] for e in c3_events] == ["place"], str(c3_state) + str(c3_events))
    check("[顺序=审批先提交] 16:05 C3 无待办（接续覆盖且围栏在）",
          find_todo(final_todos_965, "C3") is None, str(final_todos_965))

print("== 7. 第二组真并发撞车（C4，17:00 后 D 已闭馆的窗口） ==")
r = post_batch(client, "C4", 1020, 1080, "RACE-C4 首段 17:00-18:00")
check("C4 首段获批 201（D 17:00 闭馆，不影响开放展区）", r.status_code == 201, r.text)
t = find_todo(todos_at(client, 1025), "C4", "place")
check("17:05 C4 摆栏待办", t is not None and t["fence_version"] == 0, str(t))
r = confirm(client, "C4", "place", 1025, 0, "RACE-C4 已摆")
check("C4 摆栏确认 201", r.status_code == 201, r.text)
if r.status_code == 201:
    e_c4_place = r.json()["confirmation_id"]
    confirm_ok += 1
else:
    e_c4_place = None
t = find_todo(todos_at(client, 1085), "C4", "remove")
check("18:05 C4 撤栏待办（版本=摆栏确认）",
      t is not None and t["fence_version"] == e_c4_place, str(t))

race4: dict[str, httpx.Response] = {}
barrier4 = threading.Barrier(2)


def race_c4_remove() -> None:
    barrier4.wait()
    race4["remove"] = confirm(client, "C4", "remove", 1085, e_c4_place, "RACE-C4 撤栏")


def race_c4_approve() -> None:
    barrier4.wait()
    race4["approve"] = post_batch(client, "C4", 1080, 1140, "RACE-C4 接续段 18:00-19:00")


th_r = threading.Thread(target=race_c4_remove)
th_a = threading.Thread(target=race_c4_approve)
th_r.start(); th_a.start(); th_r.join(); th_a.join()

check("C4 并发接续审批获批 201", race4["approve"].status_code == 201, race4["approve"].text)
r_rem4 = race4["remove"]
check("C4 并发撤栏结果为 201 或 409", r_rem4.status_code in (201, 409), r_rem4.text)
final_todos_1085 = todos_at(client, 1085)
c4_state = {c["corridor_id"]: c for c in client.get("/fences/state").json()["corridors"]}["C4"]
c4_events = client.get("/fences/events", params={"corridor_id": "C4"}).json()["events"]
if r_rem4.status_code == 201:
    race_branches.append("C4:remove-first(201)")
    confirm_ok += 1
    d = r_rem4.json()
    check("[C4 撤栏先提交] 最终无栏且 18:05 生出 C4 摆栏待办",
          c4_state["current_state"] == "none"
          and find_todo(final_todos_1085, "C4", "place") is not None
          and find_todo(final_todos_1085, "C4", "place")["fence_version"] == d["confirmation_id"],
          str(final_todos_1085))
else:
    race_branches.append("C4:approve-first(409)")
    detail = r_rem4.json().get("detail", {})
    check("[C4 审批先提交] 409 且当前待办与 GET 一致、C4 记录照旧",
          detail.get("error") == "fence_action_not_needed"
          and detail.get("todos") == final_todos_1085
          and c4_state["current_state"] == "fenced"
          and c4_state["fence_version"] == e_c4_place
          and [e["action"] for e in c4_events] == ["place"],
          str(detail) + str(c4_state))

print("== 8. 落库总账：获批批次与确认流水 ==")
batches = client.get("/batches").json()["batches"]
check("共 14 个获批批次（本脚本所有申报均合法获批）", len(batches) == 14, f"实际 {len(batches)}")
all_closures = [c for b in batches for c in b["closures"]]
check("每批次 1 条封道明细，共 14 条", len(all_closures) == 14, f"实际 {len(all_closures)}")
c9_periods = sorted((c["start_minute"], c["end_minute"]) for c in all_closures
                     if c["corridor_id"] == "C9")
check("C9 四段? 实为两段接续 [600,660)+[660,720)", c9_periods == [(600, 660), (660, 720)], str(c9_periods))
c6_periods = sorted((c["start_minute"], c["end_minute"]) for c in all_closures
                     if c["corridor_id"] == "C6")
check("C6 两段接续 [480,540)+[540,600)", c6_periods == [(480, 540), (540, 600)], str(c6_periods))

events = client.get("/fences/events").json()
check(f"确认流水总数 = 成功确认数 {confirm_ok}", events["count"] == confirm_ok,
      f"events={events['count']} ok={confirm_ok}")
check("流水按 id 升序", [e["id"] for e in events["events"]] == sorted(e["id"] for e in events["events"]))
c9_final = {c["corridor_id"]: c for c in client.get("/fences/state").json()["corridors"]}["C9"]
check("C9 最终现状有栏、版本为第 3 号确认（place@660）",
      c9_final["current_state"] == "fenced" and c9_final["fence_version"] == e_c9_place2, str(c9_final))

print(f"\n并发撞车实际线性化顺序：{', '.join(race_branches)}")
print(f"结果：{passed} 通过，{failed} 失败（成功确认 {confirm_ok} 条）")
sys.exit(1 if failed else 0)
