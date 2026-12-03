"""SQLite 存储：获批的封道批次/明细，以及围栏摆撤确认流水。

并发安全：校验/确认 + 入库在同一把写锁和同一个 BEGIN IMMEDIATE 事务里完成，
保证"同时到达的申报/确认"被串行处理——后执行者一定能看到先提交者的
封道与围栏记录，审批与摆撤确认碰撞时按实际提交顺序核对。
"""

import os
import sqlite3
import threading
from contextlib import contextmanager

DB_PATH = os.environ.get("DB_PATH", "closures.db")

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    note       TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS closures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES batches (id),
    corridor_id  TEXT NOT NULL,
    start_minute INTEGER NOT NULL,
    end_minute   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_closures_batch ON closures (batch_id);
-- 围栏摆撤确认流水：每条记录是一次"摆栏/撤栏已办理"的确认。
-- 某过道的现状 = 其 id 最大（最近一次）确认：place => 有栏，remove => 无栏；
-- 该过道从无记录时初始记为无栏（fence_version = 0）。
CREATE TABLE IF NOT EXISTS fence_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    corridor_id    TEXT NOT NULL,
    action         TEXT NOT NULL CHECK (action IN ('place', 'remove')),
    handled_minute INTEGER NOT NULL,
    note           TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_fence_events_corridor ON fence_events (corridor_id, id);
"""


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        db_dir = os.path.dirname(os.path.abspath(DB_PATH))
        os.makedirs(db_dir, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
        _conn.execute("PRAGMA busy_timeout = 5000")
        _conn.executescript(SCHEMA)
    return _conn


@contextmanager
def write_txn():
    """写事务：进程内写锁 + BEGIN IMMEDIATE，串行化"校验并入库"。"""
    with _lock:
        conn = connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


@contextmanager
def read_txn():
    """只读访问：与写事务共用同一把进程内锁，避免多线程并发使用共享连接。"""
    with _lock:
        yield connect()


def load_approved_closures(conn: sqlite3.Connection) -> list[tuple[str, int, int]]:
    """读出全部已获批封道：(corridor_id, start_minute, end_minute)。"""
    rows = conn.execute(
        "SELECT corridor_id, start_minute, end_minute FROM closures"
    ).fetchall()
    return [(r["corridor_id"], r["start_minute"], r["end_minute"]) for r in rows]


def load_closure_details(conn: sqlite3.Connection) -> list[dict]:
    """读出全部已获批封道及其批次信息（待办展示用），按封道明细 id 排序。"""
    rows = conn.execute(
        "SELECT c.id AS closure_id, c.batch_id AS batch_id, b.note AS batch_note, "
        "c.corridor_id AS corridor_id, c.start_minute AS start_minute, "
        "c.end_minute AS end_minute "
        "FROM closures c JOIN batches b ON b.id = c.batch_id "
        "ORDER BY c.id"
    ).fetchall()
    return [dict(row) for row in rows]


def insert_batch(
    conn: sqlite3.Connection, note: str | None, closures: list[tuple[str, int, int]]
) -> int:
    """把获批批次及其封道明细写入库，返回批次号。须在写事务内调用。"""
    cur = conn.execute("INSERT INTO batches (note) VALUES (?)", (note,))
    batch_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO closures (batch_id, corridor_id, start_minute, end_minute)"
        " VALUES (?, ?, ?, ?)",
        [(batch_id, cid, start, end) for cid, start, end in closures],
    )
    return batch_id


def list_batches() -> list[dict]:
    """列出全部获批批次及其封道明细。"""
    conn = connect()
    with _lock:
        batches = [
            dict(row)
            for row in conn.execute(
                "SELECT id, note, created_at FROM batches ORDER BY id"
            ).fetchall()
        ]
        for batch in batches:
            batch["closures"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT corridor_id, start_minute, end_minute FROM closures"
                    " WHERE batch_id = ? ORDER BY id",
                    (batch["id"],),
                ).fetchall()
            ]
    return batches


# ---------------------------------------------------------------------------
# 围栏摆撤确认记录（fence_events）
# ---------------------------------------------------------------------------

def latest_fence_event(conn: sqlite3.Connection, corridor_id: str) -> dict | None:
    """某过道最近一次摆撤确认（id 最大者）；从无记录返回 None。须在事务/锁内调用。"""
    row = conn.execute(
        "SELECT id, corridor_id, action, handled_minute, note, created_at "
        "FROM fence_events WHERE corridor_id = ? ORDER BY id DESC LIMIT 1",
        (corridor_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_fence_map(conn: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """每条过道最近一次确认：corridor_id -> (event_id, action)。

    无任何确认的过道不在映射中，调用方按 (0, None) 处理，即初始无栏。
    """
    latest: dict[str, tuple[int, str]] = {}
    rows = conn.execute(
        "SELECT id, corridor_id, action FROM fence_events ORDER BY id"
    ).fetchall()
    for row in rows:
        latest[row["corridor_id"]] = (row["id"], row["action"])
    return latest


def insert_fence_event(
    conn: sqlite3.Connection,
    corridor_id: str,
    action: str,
    handled_minute: int,
    note: str | None,
) -> int:
    """写入一条摆撤确认，返回确认记录 id（即该过道的新 fence_version）。须在写事务内调用。"""
    cur = conn.execute(
        "INSERT INTO fence_events (corridor_id, action, handled_minute, note)"
        " VALUES (?, ?, ?, ?)",
        (corridor_id, action, handled_minute, note),
    )
    return int(cur.lastrowid)


def list_fence_events(corridor_id: str | None = None) -> list[dict]:
    """列出摆撤确认流水（按记录顺序），可按过道过滤。"""
    conn = connect()
    with _lock:
        if corridor_id is None:
            rows = conn.execute(
                "SELECT id, corridor_id, action, handled_minute, note, created_at "
                "FROM fence_events ORDER BY id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, corridor_id, action, handled_minute, note, created_at "
                "FROM fence_events WHERE corridor_id = ? ORDER BY id",
                (corridor_id,),
            ).fetchall()
    return [dict(row) for row in rows]
