"""运行 python demo_offline.py。使用内存数据库和虚构记录，无需账号、网络或手表。"""
import sqlite3
import store


def main():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        db.executescript(store.SCHEMA)
        for week, km in enumerate([18, 22, 20, 26]):
            for day, ratio in enumerate([0.25, 0.25, 0.5]):
                date = f"2026-06-{1 + 7 * week + day * 2:02d}"
                record = dict(activity_id=week * 3 + day, date=date, sport="running",
                              distance_m=km * 1000 * ratio)
                store.upsert_activity(db, record)
                store.upsert_activity(db, record)
        rows = store.rows(db, """
            SELECT CAST((CAST(substr(date,9,2) AS INTEGER)-1)/7 AS INTEGER)+1 AS week,
                   COUNT(*) AS sessions, SUM(distance_m)/1000 AS km
            FROM activities GROUP BY week ORDER BY week
        """)
        assert [r["km"] for r in rows] == [18, 22, 20, 26]
        assert all(r["sessions"] == 3 for r in rows)
        print("演示数据 · 四周跑量")
        for r in rows:
            print(f"第{r['week']}周   {r['sessions']}次   {r['km']:g} km")
        print(f"最后一周比前一周增加 {rows[-1]['km'] - rows[-2]['km']:g} km")
    finally:
        db.close()


if __name__ == "__main__":
    main()
