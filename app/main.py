"""封道审批 + 围栏交接 API。

- 内置展馆入口、双向过道、各展区当天开放时段（见 app/data.py）。
- 场务批量申报封道：与已获批封道叠加后逐分钟校验，任一开放展区从入口
  走不通则整批退回，并指出最早走不通的分钟和当时受影响的展区。
- 校验与入库在同一事务内串行完成，同时送审的批次获批后叠加也必然安全。
- 路线查询只计入已批准的封道。
- 围栏交接：按当日分钟对照获批封道覆盖与 SQLite 中的最近一次摆撤确认，
  列出摆栏/撤栏待办；确认时带办理分钟与取单版本，记录过期或动作已失效
  则 409 退回并附当前待办。审批与摆撤确认共用同一写锁/事务串行化，
  碰撞时按实际提交（生效）顺序核对。
"""

from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import db, logic
from .data import CORRIDORS, ENTRANCE, NODES, ZONES, hhmm
from .schemas import BatchIn, FenceConfirmIn


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logic.check_base_graph()
    db.connect()
    yield


app = FastAPI(
    title="展馆封道审批与围栏交接 API",
    description=(
        "换展封过道审批：批量申报、逐分钟可达性校验、断路整批退回、"
        "按分钟查入口到开放展区的路线（只计已批准封道）。\n\n"
        "围栏交接：`GET /fences/todos` 按当日分钟对照获批封道与摆撤确认"
        "列出摆栏/撤栏待办（该分钟仍有获批封道覆盖的过道围栏必须留着）；"
        "`POST /fences/confirm` 由场务填办理分钟确认，记录已更新或动作"
        "按办理分钟已无需执行时返回 409 与当前待办。\n\n"
        "时间均为当日分钟，含起点、不含终点。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/layout", summary="内置展馆布局：入口、过道、展区开放时段")
def get_layout() -> dict:
    return {
        "entrance": ENTRANCE,
        "nodes": [{"id": nid, "name": name} for nid, name in NODES.items()],
        "corridors": [
            {"id": cid, "endpoints": [a, b], "bidirectional": True}
            for cid, (a, b) in CORRIDORS.items()
        ],
        "zones": [
            {
                "id": zid,
                "name": NODES[zid],
                "open_start": info["open_start"],
                "open_end": info["open_end"],
                "open_hours": f"{hhmm(info['open_start'])}-{hhmm(info['open_end'])}",
            }
            for zid, info in ZONES.items()
        ],
    }


@app.post("/batches", status_code=201, summary="批量申报封道（整批同过同退）")
def submit_batch(batch: BatchIn) -> dict:
    unknown = sorted({c.corridor_id for c in batch.closures} - set(CORRIDORS))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"未知过道编号: {unknown}，可选: {sorted(CORRIDORS)}",
        )

    new_closures = [(c.corridor_id, c.start_minute, c.end_minute) for c in batch.closures]

    # 校验 + 入库在同一事务内串行完成：同时送审的批次逐一校验，
    # 后到的批次校验时已包含先获批批次的封道，叠加后依然安全。
    with db.write_txn() as conn:
        approved = db.load_approved_closures(conn)
        blocked = logic.find_earliest_blocked(approved + new_closures)
        if blocked is not None:
            minute = blocked["minute"]
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "batch_rejected",
                    "message": "与已获批封道叠加后，有展区在开放时段从入口走不通，整批退回",
                    "earliest_blocked_minute": minute,
                    "earliest_blocked_time": hhmm(minute),
                    "affected_zones": [
                        {"id": z, "name": NODES[z]} for z in blocked["zones"]
                    ],
                },
            )
        batch_id = db.insert_batch(conn, batch.note, new_closures)

    return {
        "batch_id": batch_id,
        "status": "approved",
        "closures": [
            {
                "corridor_id": cid,
                "start_minute": start,
                "end_minute": end,
                "period": f"{hhmm(start)}-{hhmm(end)}",
            }
            for cid, start, end in new_closures
        ],
    }


@app.get("/batches", summary="已获批的封道批次列表")
def get_batches() -> dict:
    batches = db.list_batches()
    for batch in batches:
        for closure in batch["closures"]:
            closure["period"] = (
                f"{hhmm(closure['start_minute'])}-{hhmm(closure['end_minute'])}"
            )
    return {"batches": batches}


@app.get("/route", summary="按分钟查从入口到指定开放展区的路线（只计已批准封道）")
def get_route(
    zone_id: str = Query(description="展区编号，如 C", examples=["C"]),
    minute: int = Query(ge=0, le=1439, description="当日分钟，0-1439", examples=[630]),
) -> dict:
    if zone_id not in ZONES:
        raise HTTPException(
            status_code=404,
            detail=f"未知展区: {zone_id}，可选: {sorted(ZONES)}",
        )
    info = ZONES[zone_id]
    zone_open = info["open_start"] <= minute < info["open_end"]

    with db.read_txn() as conn:
        approved = db.load_approved_closures(conn)
    steps = logic.shortest_path(zone_id, minute, approved)

    return {
        "zone_id": zone_id,
        "zone_name": NODES[zone_id],
        "minute": minute,
        "time": hhmm(minute),
        "zone_open": zone_open,
        "zone_open_hours": f"{hhmm(info['open_start'])}-{hhmm(info['open_end'])}",
        "reachable": steps is not None,
        "closed_corridors": sorted(logic.closed_at(approved, minute)),
        "path": steps,
        "path_text": (
            " -> ".join([ENTRANCE] + [s["to"] for s in steps]) if steps is not None else None
        ),
    }


# ---------------------------------------------------------------------------
# 围栏交接
# ---------------------------------------------------------------------------

def _current_day_minute() -> int:
    """服务器当前本地时间对应的当日分钟（供 /docs 直接 Try it out 缺省使用）。"""
    now = datetime.now()
    return now.hour * 60 + now.minute


def _event_brief(event: dict | None) -> dict | None:
    if event is None:
        return None
    return {
        "confirmation_id": event["id"],
        "action": event["action"],
        "action_text": "摆放围栏" if event["action"] == logic.FENCE_PLACE else "撤除围栏",
        "handled_minute": event["handled_minute"],
        "handled_time": hhmm(event["handled_minute"]),
        "note": event["note"],
        "created_at": event["created_at"],
    }


@app.get(
    "/fences/todos",
    tags=["围栏交接"],
    summary="围栏交接待办：按当日分钟对照获批封道与摆撤确认",
)
def get_fence_todos(
    minute: int | None = Query(
        default=None,
        ge=0,
        le=1439,
        description="对照用当日分钟（0-1439，含起点语义）；缺省取服务器当前分钟",
        examples=[630],
    ),
) -> dict:
    """列出该分钟需要摆栏或撤栏的过道。

    判定：该分钟有获批封道覆盖而最近确认现状为无栏 -> `place`；
    该分钟无获批封道覆盖而最近确认现状为有栏 -> `remove`；一致则不列。
    每条待办带 `fence_version`，确认时需原样回传 `expected_version`。
    """
    if minute is None:
        minute = _current_day_minute()
    with db.read_txn() as conn:
        details = db.load_closure_details(conn)
        latest_map = db.latest_fence_map(conn)
    todos = logic.build_fence_todos(details, latest_map, minute)
    return {
        "minute": minute,
        "time": hhmm(minute),
        "rule": "该分钟仍有获批封道覆盖的过道，围栏就应留着；现状按最近一次摆撤确认判断，无记录为无栏。",
        "todos": todos,
        "summary": {
            "total": len(todos),
            "place": sum(t["action"] == logic.FENCE_PLACE for t in todos),
            "remove": sum(t["action"] == logic.FENCE_REMOVE for t in todos),
        },
    }


@app.get(
    "/fences/state",
    tags=["围栏交接"],
    summary="各过道围栏现状（最近一次摆撤确认；无记录初始为无栏）",
)
def get_fence_state() -> dict:
    """全量过道的当前围栏状态与最近一次确认，供交班核对。"""
    events = db.list_fence_events()
    latest_by_corridor: dict[str, dict] = {}
    for event in events:  # 按 id 升序，后者覆盖前者 => 最近一次
        latest_by_corridor[event["corridor_id"]] = event

    corridors = []
    for cid in sorted(CORRIDORS):
        event = latest_by_corridor.get(cid)
        state = logic.fence_state_of(event["action"] if event else None)
        a, b = CORRIDORS[cid]
        corridors.append(
            {
                "corridor_id": cid,
                "endpoints": [a, b],
                "current_state": state,
                "current_state_text": "有栏" if state == logic.FENCE_STATE_FENCED else "无栏",
                "fence_version": event["id"] if event else 0,
                "latest_confirmation": _event_brief(event),
            }
        )
    return {"corridors": corridors}


@app.get(
    "/fences/events",
    tags=["围栏交接"],
    summary="围栏摆撤确认流水（SQLite 落库记录，可按过道过滤）",
)
def get_fence_events(
    corridor_id: str | None = Query(
        default=None, description="只看某条过道，如 C9；缺省返回全部", examples=["C9"]
    ),
) -> dict:
    """列出全部摆撤确认记录（按确认先后排序）。"""
    if corridor_id is not None and corridor_id not in CORRIDORS:
        raise HTTPException(
            status_code=422,
            detail=f"未知过道编号: {corridor_id}，可选: {sorted(CORRIDORS)}",
        )
    events = db.list_fence_events(corridor_id)
    for event in events:
        event["handled_time"] = hhmm(event["handled_minute"])
        event["action_text"] = (
            "摆放围栏" if event["action"] == logic.FENCE_PLACE else "撤除围栏"
        )
    return {"corridor_id": corridor_id, "count": len(events), "events": events}


@app.post(
    "/fences/confirm",
    status_code=201,
    tags=["围栏交接"],
    summary="确认一条围栏待办（填办理分钟；冲突/失效时 409 并回当前待办）",
)
def confirm_fence(payload: FenceConfirmIn) -> dict:
    """场务办理待办后提交确认。

    事务内按实际生效顺序依次核对（与 POST /batches 共用写锁和
    ``BEGIN IMMEDIATE``，审批与确认碰撞时串行化）：

    1. ``expected_version`` 必须等于该过道当前最近确认 id，否则说明取单后
       该处围栏记录已有更新 -> 409 ``fence_record_updated``；
    2. 按 ``handled_minute`` 读取最新获批封道，该动作必须仍与覆盖/现状匹配
       （摆栏要求当时有覆盖且现状无栏；撤栏要求当时无覆盖且现状有栏），
       否则 -> 409 ``fence_action_not_needed``。

    两种退回都不写任何记录，响应 ``detail.todos`` 为按办理分钟重算的当前待办。
    其他过道的新获批、或本过道其他时段的新封道不影响本动作时，照常确认。
    """
    cid = payload.corridor_id
    if cid not in CORRIDORS:
        raise HTTPException(
            status_code=422,
            detail=f"未知过道编号: {cid}，可选: {sorted(CORRIDORS)}",
        )

    with db.write_txn() as conn:
        latest_row = db.latest_fence_event(conn, cid)
        current_version = latest_row["id"] if latest_row is not None else 0
        current_state = logic.fence_state_of(
            latest_row["action"] if latest_row is not None else None
        )
        details = db.load_closure_details(conn)
        latest_map = db.latest_fence_map(conn)

        # 核对 1：取单后该处围栏记录是否已有更新
        if payload.expected_version != current_version:
            current_todos = logic.build_fence_todos(details, latest_map, payload.handled_minute)
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "fence_record_updated",
                    "message": "取单后该过道的围栏确认记录已有更新，本次确认未记录；请按返回的当前待办重新取单",
                    "corridor_id": cid,
                    "action": payload.action,
                    "expected_version": payload.expected_version,
                    "current_version": current_version,
                    "current_state": current_state,
                    "minute": payload.handled_minute,
                    "time": hhmm(payload.handled_minute),
                    "todos": current_todos,
                },
            )

        # 核对 2：按办理分钟的最新获批安排，这项动作是否仍需做
        covered = logic.corridor_covered_at(details, cid, payload.handled_minute)
        action_needed = (
            payload.action == logic.FENCE_PLACE
            and covered
            and current_state == logic.FENCE_STATE_NONE
        ) or (
            payload.action == logic.FENCE_REMOVE
            and not covered
            and current_state == logic.FENCE_STATE_FENCED
        )
        if not action_needed:
            current_todos = logic.build_fence_todos(details, latest_map, payload.handled_minute)
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "fence_action_not_needed",
                    "message": "按办理分钟的最新获批封道安排，该动作已无需执行，本次确认未记录；请按返回的当前待办处理",
                    "corridor_id": cid,
                    "action": payload.action,
                    "handled_minute": payload.handled_minute,
                    "handled_time": hhmm(payload.handled_minute),
                    "covered_at_handled_minute": covered,
                    "current_state": current_state,
                    "current_version": current_version,
                    "minute": payload.handled_minute,
                    "time": hhmm(payload.handled_minute),
                    "todos": current_todos,
                },
            )

        event_id = db.insert_fence_event(
            conn, cid, payload.action, payload.handled_minute, payload.note
        )
        new_state = logic.fence_state_of(payload.action)

    # 提交后再组装一次当前待办（不含本过道：确认后现状与办理分钟应有状态一致）
    with db.read_txn() as conn:
        details = db.load_closure_details(conn)
        latest_map = db.latest_fence_map(conn)
        remaining_todos = logic.build_fence_todos(details, latest_map, payload.handled_minute)

    return {
        "confirmation_id": event_id,
        "corridor_id": cid,
        "action": payload.action,
        "action_text": "摆放围栏" if payload.action == logic.FENCE_PLACE else "撤除围栏",
        "handled_minute": payload.handled_minute,
        "handled_time": hhmm(payload.handled_minute),
        "note": payload.note,
        "recorded": True,
        "current_state": new_state,
        "current_state_text": "有栏" if new_state == logic.FENCE_STATE_FENCED else "无栏",
        "fence_version": event_id,
        "todos": remaining_todos,
    }
