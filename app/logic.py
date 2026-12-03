"""图逻辑：可达性校验与路线查询。

封道、开放时段都是"含起点、不含终点"的当日分钟区间：
某分钟 m 上，区间 [start, end) 生效当且仅当 start <= m < end。
"""

from collections import deque

from .data import CORRIDORS, DAY_MINUTES, ENTRANCE, NODES, ZONES, hhmm

# 一条封道记录：(corridor_id, start_minute, end_minute)
Closure = tuple[str, int, int]

# 围栏动作 / 现状
FENCE_PLACE = "place"          # 摆栏
FENCE_REMOVE = "remove"        # 撤栏
FENCE_STATE_FENCED = "fenced"  # 有栏
FENCE_STATE_NONE = "none"      # 无栏（初始状态）


def build_adjacency(closed: set[str]) -> dict[str, list[tuple[str, str]]]:
    """按被封过道集合建邻接表。邻居按过道编号排序，保证结果确定。"""
    adj: dict[str, list[tuple[str, str]]] = {node: [] for node in NODES}
    for cid in sorted(CORRIDORS):
        if cid in closed:
            continue
        a, b = CORRIDORS[cid]
        adj[a].append((b, cid))
        adj[b].append((a, cid))
    return adj


def closed_at(closures: list[Closure], minute: int) -> set[str]:
    """某分钟生效的封道过道集合（含起点、不含终点）。"""
    return {cid for cid, start, end in closures if start <= minute < end}


def open_zones_at(minute: int) -> list[str]:
    """某分钟处于开放时段的展区。"""
    return sorted(
        z for z, info in ZONES.items()
        if info["open_start"] <= minute < info["open_end"]
    )


def reachable_nodes(closed: set[str]) -> set[str]:
    """从入口出发、绕开被封过道后能到达的节点集合（BFS）。"""
    adj = build_adjacency(closed)
    seen = {ENTRANCE}
    queue: deque[str] = deque([ENTRANCE])
    while queue:
        node = queue.popleft()
        for nxt, _cid in adj[node]:
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def find_earliest_blocked(closures: list[Closure]) -> dict | None:
    """在全天逐分钟检查：任一开放展区从入口走不通的最早分钟。

    返回 None 表示全天所有开放展区都走得通；
    否则返回 {"minute": 最早走不通的分钟, "zones": [当时受影响的展区]}。
    """
    lo = min(info["open_start"] for info in ZONES.values())
    hi = max(info["open_end"] for info in ZONES.values())
    for minute in range(lo, hi):
        zones = open_zones_at(minute)
        if not zones:
            continue
        closed = closed_at(closures, minute)
        if not closed:
            continue  # 无封道时基础图连通（启动时已断言），必然全通
        reachable = reachable_nodes(closed)
        blocked = [z for z in zones if z not in reachable]
        if blocked:
            return {"minute": minute, "zones": blocked}
    return None


def shortest_path(zone: str, minute: int, approved: list[Closure]) -> list[dict] | None:
    """某分钟从入口到指定展区的最短路线（按经过过道数，BFS）。

    只计入 approved 里给出的已批准封道。
    返回 None 表示走不通；否则返回途经步骤列表。
    """
    closed = closed_at(approved, minute)
    adj = build_adjacency(closed)
    prev: dict[str, tuple[str, str] | None] = {ENTRANCE: None}
    queue: deque[str] = deque([ENTRANCE])
    while queue:
        node = queue.popleft()
        if node == zone:
            break
        for nxt, cid in adj[node]:
            if nxt not in prev:
                prev[nxt] = (node, cid)
                queue.append(nxt)
    if zone not in prev:
        return None
    steps: list[dict] = []
    node = zone
    while prev[node] is not None:
        parent, cid = prev[node]
        steps.append({"from": parent, "to": node, "corridor": cid})
        node = parent
    steps.reverse()
    return steps


def check_base_graph() -> None:
    """启动自检：无任何封道时，所有展区都必须从入口可达。"""
    reachable = reachable_nodes(set())
    missing = [z for z in ZONES if z not in reachable]
    assert not missing, f"内置布局不连通，展区不可达: {missing}"
    assert DAY_MINUTES == 1440


# ---------------------------------------------------------------------------
# 围栏交接：按当日分钟对照"获批封道覆盖"与"最近一次摆撤确认现状"
#
# 核心规则：某分钟 m 上，只要还有任一获批封道区间 [start, end) 覆盖该过道
# （start <= m < end），围栏就应当留着（有栏）。现状只由该过道最近一次
# fence_events 确认决定：place -> 有栏，remove 或从无记录 -> 无栏。
# 于是待办只有两类：
#   - 该分钟有封道覆盖 + 现状无栏 -> place（摆栏）
#   - 该分钟无封道覆盖 + 现状有栏 -> remove（撤栏）
# 两者一致则无待办。封道首尾相接（如 [600,660) 后接 [660,720)）时，
# 边界分钟 660 仍被后一段覆盖，围栏连续留设，不会误生撤栏待办。
# ---------------------------------------------------------------------------

def fence_state_of(last_action: str | None) -> str:
    """最近一次确认动作 -> 围栏现状；无记录/撤栏均为无栏。"""
    return FENCE_STATE_FENCED if last_action == FENCE_PLACE else FENCE_STATE_NONE


def closure_brief(c: dict) -> dict:
    """封道明细 -> 对外简短结构。"""
    return {
        "batch_id": c["batch_id"],
        "note": c.get("batch_note"),
        "start_minute": c["start_minute"],
        "end_minute": c["end_minute"],
        "period": f"{hhmm(c['start_minute'])}-{hhmm(c['end_minute'])}",
    }


def corridor_covered_at(details: list[dict], corridor_id: str, minute: int) -> bool:
    """某办理分钟上，该过道是否被任一最新获批封道区间覆盖。"""
    return any(
        c["corridor_id"] == corridor_id
        and c["start_minute"] <= minute < c["end_minute"]
        for c in details
    )


def build_fence_todos(
    closure_details: list[dict],
    latest_map: dict[str, tuple[int, str]],
    minute: int,
) -> list[dict]:
    """生成某当日分钟的围栏交接待办列表（仅含现状与应有状态不一致的过道）。

    closure_details: db.load_closure_details 的结果（全部已获批封道+批次信息）。
    latest_map:      db.latest_fence_map 的结果：corridor_id -> (最近确认 id, action)。
    """
    active_by_corridor: dict[str, list[dict]] = {}
    for c in closure_details:
        if c["start_minute"] <= minute < c["end_minute"]:
            active_by_corridor.setdefault(c["corridor_id"], []).append(c)

    todos: list[dict] = []
    for cid in sorted(CORRIDORS):
        version, last_action = latest_map.get(cid, (0, None))
        state = fence_state_of(last_action)
        active = sorted(
            active_by_corridor.get(cid, []),
            key=lambda c: (c["start_minute"], c["closure_id"]),
        )
        covered = bool(active)

        if covered and state == FENCE_STATE_NONE:
            action = FENCE_PLACE
        elif not covered and state == FENCE_STATE_FENCED:
            action = FENCE_REMOVE
        else:
            continue  # 现状与该分钟应有状态一致，无待办

        a, b = CORRIDORS[cid]
        item: dict = {
            "corridor_id": cid,
            "endpoints": [a, b],
            "action": action,
            "action_text": "摆放围栏" if action == FENCE_PLACE else "撤除围栏",
            "current_state": state,
            "current_state_text": "有栏" if state == FENCE_STATE_FENCED else "无栏",
            "fence_version": version,
            "minute": minute,
            "time": hhmm(minute),
            "active_closures": [closure_brief(c) for c in active],
        }

        if action == FENCE_PLACE:
            periods = "、".join(brief["period"] for brief in item["active_closures"])
            item["reason"] = (
                f"{hhmm(minute)} 有 {len(active)} 条获批封道覆盖本过道（{periods}），"
                "按规则围栏应留设；但最近一次摆撤确认的现状为无栏，需摆栏。"
            )
        else:
            history = [c for c in closure_details if c["corridor_id"] == cid]
            latest_closure = max(history, key=lambda c: c["end_minute"]) if history else None
            item["latest_closure"] = closure_brief(latest_closure) if latest_closure else None
            if latest_closure is not None:
                item["reason"] = (
                    f"{hhmm(minute)} 已无获批封道覆盖本过道；最近一段获批封道时段为 "
                    f"{item['latest_closure']['period']}，而最近一次确认现状为有栏，需撤栏。"
                )
            else:
                item["reason"] = (
                    f"{hhmm(minute)} 无获批封道覆盖本过道，而最近一次确认现状为有栏，需撤栏。"
                )
        todos.append(item)

    return todos
