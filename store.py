"""SQLite 层：建表、读写、聚合查询。

数据库里只存三类东西：
  activities     一次活动一行（摘要字段，便于快速统计）
  activity_laps  分段明细（按需从佳明拉，拉过就缓存）
  daily          一天一行（睡眠 / HRV / 静息心率 / 训练状态 / 负荷）
每行都留了 raw 字段存原始 JSON，以后想加字段不用重新拉数据。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "garmin.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    activity_id     INTEGER PRIMARY KEY,
    start_time      TEXT,          -- 本地时间 YYYY-MM-DD HH:MM:SS
    date            TEXT,          -- YYYY-MM-DD，便于按天分组
    sport           TEXT,          -- running / cycling / ...
    name            TEXT,
    distance_m      REAL,
    duration_s      REAL,          -- 总时长
    moving_s        REAL,          -- 移动时长
    avg_hr          REAL,
    max_hr          REAL,
    avg_pace_s      REAL,          -- 每公里秒数，跑步才有意义
    avg_power       REAL,
    elevation_gain  REAL,
    calories        REAL,
    aerobic_te      REAL,          -- 有氧训练效果
    anaerobic_te    REAL,          -- 无氧训练效果
    te_label        TEXT,
    vo2max          REAL,
    raw             TEXT,
    synced_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_act_date ON activities(date);

CREATE TABLE IF NOT EXISTS activity_laps (
    activity_id  INTEGER,
    lap_index    INTEGER,
    distance_m   REAL,
    duration_s   REAL,
    avg_hr       REAL,
    max_hr       REAL,
    avg_pace_s   REAL,
    avg_power    REAL,
    raw          TEXT,
    PRIMARY KEY (activity_id, lap_index)
);

CREATE TABLE IF NOT EXISTS daily (
    date           TEXT PRIMARY KEY,
    resting_hr     REAL,
    hrv_last_night REAL,
    hrv_status     TEXT,
    sleep_score    REAL,
    sleep_s        REAL,
    deep_s         REAL,
    rem_s          REAL,
    awake_s        REAL,
    bb_high        REAL,   -- Body Battery 当日最高
    bb_low         REAL,   -- Body Battery 当日最低
    stress_avg     REAL,
    steps          INTEGER,
    training_status TEXT,
    readiness      REAL,
    acute_load     REAL,   -- 短期负荷
    chronic_load   REAL,   -- 长期负荷
    raw            TEXT,
    synced_at      TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    # WAL 模式：同步进程在写的时候，MCP 服务仍然可以读，不会互相锁死
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.OperationalError:
        pass
    conn.executescript(SCHEMA)
    return conn


def set_meta(conn: sqlite3.Connection, k: str, v) -> None:
    conn.execute(
        "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (k, str(v)),
    )


def get_meta(conn: sqlite3.Connection, k: str, default=None):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


# ---------- 写 ----------

def upsert_activity(conn: sqlite3.Connection, rec: dict) -> None:
    cols = [
        "activity_id", "start_time", "date", "sport", "name", "distance_m",
        "duration_s", "moving_s", "avg_hr", "max_hr", "avg_pace_s", "avg_power",
        "elevation_gain", "calories", "aerobic_te", "anaerobic_te", "te_label",
        "vo2max", "raw", "synced_at",
    ]
    placeholders = ",".join("?" for _ in cols)
    updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "activity_id")
    conn.execute(
        f"INSERT INTO activities({','.join(cols)}) VALUES({placeholders}) "
        f"ON CONFLICT(activity_id) DO UPDATE SET {updates}",
        [rec.get(c) for c in cols],
    )


def upsert_daily(conn: sqlite3.Connection, rec: dict) -> None:
    cols = [
        "date", "resting_hr", "hrv_last_night", "hrv_status", "sleep_score",
        "sleep_s", "deep_s", "rem_s", "awake_s", "bb_high", "bb_low", "stress_avg",
        "steps", "training_status", "readiness", "acute_load", "chronic_load",
        "raw", "synced_at",
    ]
    placeholders = ",".join("?" for _ in cols)
    updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "date")
    conn.execute(
        f"INSERT INTO daily({','.join(cols)}) VALUES({placeholders}) "
        f"ON CONFLICT(date) DO UPDATE SET {updates}",
        [rec.get(c) for c in cols],
    )


def upsert_laps(conn: sqlite3.Connection, activity_id: int, laps: list[dict]) -> None:
    conn.execute("DELETE FROM activity_laps WHERE activity_id=?", (activity_id,))
    for i, lap in enumerate(laps, 1):
        conn.execute(
            "INSERT OR REPLACE INTO activity_laps VALUES(?,?,?,?,?,?,?,?,?)",
            (
                activity_id, i,
                lap.get("distance_m"), lap.get("duration_s"),
                lap.get("avg_hr"), lap.get("max_hr"),
                lap.get("avg_pace_s"), lap.get("avg_power"),
                json.dumps(lap.get("raw"), ensure_ascii=False),
            ),
        )


# ---------- 读 ----------

def rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def activity_ids(conn: sqlite3.Connection) -> set[int]:
    return {r["activity_id"] for r in conn.execute("SELECT activity_id FROM activities")}


def daily_dates(conn: sqlite3.Connection) -> set[str]:
    return {r["date"] for r in conn.execute("SELECT date FROM daily")}


def stats(conn: sqlite3.Connection) -> dict:
    a = conn.execute(
        "SELECT COUNT(*) n, MIN(date) first, MAX(date) last FROM activities"
    ).fetchone()
    d = conn.execute("SELECT COUNT(*) n, MAX(date) last FROM daily").fetchone()
    return {
        "活动数": a["n"], "最早活动": a["first"], "最新活动": a["last"],
        "健康数据天数": d["n"], "最新健康日期": d["last"],
    }
