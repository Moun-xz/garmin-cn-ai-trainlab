"""本地 MCP 服务：把 SQLite 里的佳明数据暴露给 AI。

传输方式是 stdio，标准输出走协议，所有日志一律走 stderr —— 否则会污染协议。

启动：python mcp_server.py
在 WorkBuddy / Claude Desktop 里配置成 mcpServers 的一项即可。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import traceback
from pathlib import Path

from mcp.server.mcpserver import MCPServer

import store

ROOT = Path(__file__).resolve().parent
mcp = MCPServer("garmin-cn")


def _log(msg: str) -> None:
    print(f"[garmin-cn] {msg}", file=sys.stderr, flush=True)


def _fmt_pace(sec: float | None) -> str:
    if not sec or sec <= 0 or sec > 1800:
        return "-"
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def _fmt_dur(sec: float | None) -> str:
    if not sec:
        return "-"
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def _n(v) -> str:
    """数字统一显示：整数不带小数点，空值显示 -。"""
    if v is None or v == "":
        return "-"
    try:
        f = float(v)
        return f"{f:.0f}" if f == int(f) else f"{f:.1f}"
    except (TypeError, ValueError):
        return str(v)


def _client():
    """复用 sync.build_client，但禁止交互式输入（MCP 里没有终端）。"""
    import os

    import sync

    has_token = sync.tokens_exist()
    if not has_token and not os.getenv("GARMIN_EMAIL"):
        raise RuntimeError(
            "还没有登录凭证。请先在项目目录下运行一次：\n"
            "  python sync.py --login\n"
            "（Windows 用 .venv\\Scripts\\python.exe sync.py --login）\n"
            "登录成功后本服务就能用了。"
        )
    return sync.build_client(allow_prompt=False)


def _ensure_fresh(max_age_hours: float = 6.0) -> str:
    """数据太旧就先自动同步一次，代替原来的定时任务。

    同步失败不报错、不打断查询，只在结果前面加一句提示。
    """
    conn = store.connect()
    last = store.get_meta(conn, "last_sync")
    age = None
    if last:
        try:
            age = (dt.datetime.now() - dt.datetime.fromisoformat(last)).total_seconds() / 3600
            if age < max_age_hours:
                return ""
        except Exception:
            age = None

    # 按上次同步距今多久决定回溯窗口，太久没问就多拉一点
    days = 3 if age is None else min(max(int(age / 24) + 2, 3), 30)
    try:
        import sync as gsync

        client = _client()
        gsync.sync_activities(client, conn, days, False)
        gsync.sync_daily(client, conn, min(days, 30))
        store.set_meta(conn, "last_sync", dt.datetime.now().isoformat(timespec="seconds"))
        conn.commit()
        return ""
    except Exception as exc:
        _log(traceback.format_exc())
        return f"（同步没成功：{type(exc).__name__}，下面是 {last or '已有的'} 的数据）\n\n"


# ---------------- 工具 ----------------

@mcp.tool()
def db_info() -> str:
    """查看本地库状态：有多少条活动、数据到哪一天、上次同步时间。"""
    conn = store.connect()
    info = store.stats(conn)
    last = store.get_meta(conn, "last_sync", "从未")
    if not info["活动数"]:
        return ("## 本地库还是空的\n\n"
                "先跑一次全量同步：\n"
                "```\n.venv/Scripts/python.exe sync.py --full\n```\n"
                f"数据库位置：{store.DB_PATH}")
    lines = [
        "## 本地数据状态",
        f"- 活动记录：{info['活动数']} 条（{info['最早活动']} ~ {info['最新活动']}）",
        f"- 每日健康：{info['健康数据天数']} 天（最新 {info['最新健康日期']}）",
        f"- 上次同步：{last}",
        f"- 数据库：{store.DB_PATH}",
    ]
    return "\n".join(lines)


@mcp.tool()
def sync_now(days: int = 7) -> str:
    """立刻从佳明增量同步最新数据（活动 + 健康），用于用户问"最新"数据之前。

    days: 只回溯多少天，默认 7，够覆盖最近一次同步以来的空档。
    """
    try:
        import sync as gsync

        client = _client()
        conn = store.connect()
        n_act = gsync.sync_activities(client, conn, days, False)
        n_day = gsync.sync_daily(client, conn, min(days, 14))
        store.set_meta(conn, "last_sync", dt.datetime.now().isoformat(timespec="seconds"))
        conn.commit()
        info = store.stats(conn)
        return (f"同步完成：新增活动 {n_act} 条、健康 {n_day} 天。"
                f"库内现有活动 {info['活动数']} 条，最新到 {info['最新活动']}。")
    except Exception as exc:
        _log(traceback.format_exc())
        return f"同步失败：{type(exc).__name__}: {exc}"


@mcp.tool()
def list_activities(days: int = 30, sport: str = "") -> str:
    """列出最近若干次训练（默认 30 天，全部运动，可筛 sport=running/cycling）。"""
    note = _ensure_fresh()
    conn = store.connect()
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    sql = "SELECT * FROM activities WHERE date >= ?"
    params: list = [since]
    if sport:
        sql += " AND sport LIKE ?"
        params.append(f"%{sport}%")
    sql += " ORDER BY start_time DESC"
    rows = store.rows(conn, sql, tuple(params))
    if not rows:
        return f"最近 {days} 天没有记录。可以用 sync_now 先同步一次。"

    out = [f"## 最近 {days} 天训练（{len(rows)} 次）", "",
           "| 日期 | 项目 | 距离(km) | 时长 | 配速 | 平均心率 | 最大心率 | 爬升(m) | 有氧TE |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        dist = f"{r['distance_m'] / 1000:.2f}" if r["distance_m"] else "-"
        out.append(
            f"| {(r['start_time'] or '')[:16]} | {r['sport']} | {dist} "
            f"| {_fmt_dur(r['duration_s'])} | {_fmt_pace(r['avg_pace_s'])} "
            f"| {int(r['avg_hr']) if r['avg_hr'] else '-'} "
            f"| {int(r['max_hr']) if r['max_hr'] else '-'} "
            f"| {int(r['elevation_gain'] or 0)} | {_n(r['aerobic_te'])} |"
        )
    return note + "\n".join(out)


@mcp.tool()
def activity_detail(activity_id: int) -> str:
    """看某一次训练的分段明细（每公里/每圈），第一次调用会从佳明拉取并缓存。"""
    import sync

    conn = store.connect()
    rows = store.rows(conn, "SELECT * FROM activity_laps WHERE activity_id=? ORDER BY lap_index",
                      (activity_id,))
    if not rows:
        try:
            client = _client()
            n = sync.sync_laps(client, conn, activity_id)
            if not n:
                return "没拿到分段数据，可能这项运动本身没有计圈。"
            rows = store.rows(conn, "SELECT * FROM activity_laps WHERE activity_id=? ORDER BY lap_index",
                              (activity_id,))
        except Exception as exc:
            return f"拉取失败：{type(exc).__name__}: {exc}"

    head = store.rows(conn, "SELECT * FROM activities WHERE activity_id=?", (activity_id,))
    out = []
    if head:
        h = head[0]
        out.append(f"## {h['name']}（{h['start_time'][:16]}，{h['sport']}）")
        out.append(f"总距离 {h['distance_m'] / 1000:.2f} km，总时长 {_fmt_dur(h['duration_s'])}，"
                   f"平均配速 {_fmt_pace(h['avg_pace_s'])}，平均心率 {h['avg_hr']}")
    out += ["", "| 圈 | 距离(m) | 时长 | 配速 | 平均心率 | 最大心率 |", "|---|---|---|---|---|---|"]
    for r in rows:
        d = f"{r['distance_m']:.0f}" if r["distance_m"] else "-"
        out.append(f"| {r['lap_index']} | {d} | {_fmt_dur(r['duration_s'])} "
                   f"| {_fmt_pace(r['avg_pace_s'])} | {_n(r['avg_hr'])} | {_n(r['max_hr'])} |")
    return "\n".join(out)


@mcp.tool()
def daily_health(days: int = 14) -> str:
    """最近若干天的恢复指标：静息心率、HRV、睡眠、Body Battery、训练状态、负荷。"""
    note = _ensure_fresh()
    conn = store.connect()
    since = (dt.date.today() - dt.timedelta(days=max(days - 1, 0))).isoformat()
    rows = store.rows(conn, "SELECT * FROM daily WHERE date >= ? ORDER BY date DESC", (since,))
    if not rows:
        return "还没有健康数据。先 sync_now 同步一次。"

    out = ["| 日期 | 静息心率 | HRV | HRV状态 | 睡眠分 | 睡眠时长 | BB高/低 | 压力 | 训练状态 | 准备度 | 负荷(急/慢) |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        sleep_h = f"{r['sleep_s'] / 3600:.1f}h" if r["sleep_s"] else "-"
        out.append(
            f"| {r['date']} | {_n(r['resting_hr'])} | {_n(r['hrv_last_night'])} "
            f"| {r['hrv_status'] or '-'} | {_n(r['sleep_score'])} | {sleep_h} "
            f"| {_n(r['bb_high'])}/{_n(r['bb_low'])} | {_n(r['stress_avg'])} "
            f"| {r['training_status'] or '-'} | {_n(r['readiness'])} "
            f"| {_n(r['acute_load'])}/{_n(r['chronic_load'])} |"
        )
    return note + "## 最近 {} 天恢复与负荷\n\n{}".format(days, "\n".join(out))


@mcp.tool()
def training_summary(weeks: int = 4) -> str:
    """按周汇总训练：跑量、次数、平均配速、平均心率、爬升、负荷走势。

    这是给 AI 做周期分析用的主入口，建议先调这个再追问细节。
    """
    note = _ensure_fresh()
    conn = store.connect()
    since = (dt.date.today() - dt.timedelta(weeks=weeks, days=1)).isoformat()
    acts = store.rows(
        conn,
        "SELECT * FROM activities WHERE date >= ? AND sport LIKE '%running%' "
        "ORDER BY start_time",
        (since,),
    )
    if not acts:
        return "这段时间没有跑步记录。"

    buckets: dict[str, list[dict]] = {}
    for a in acts:
        d = dt.date.fromisoformat(a["date"])
        key = (d - dt.timedelta(days=d.weekday())).isoformat()  # 周一
        buckets.setdefault(key, []).append(a)

    out = [f"## 最近 {weeks} 周跑步汇总（按周一归组）", "",
           "| 周起始 | 次数 | 距离(km) | 时长 | 平均配速 | 平均心率 | 爬升(m) |",
           "|---|---|---|---|---|---|---|"]
    for wk in sorted(buckets):
        rs = buckets[wk]
        dist = sum(r["distance_m"] or 0 for r in rs) / 1000
        dur = sum(r["duration_s"] or 0 for r in rs)
        pace = (dur / dist) if dist else None
        hr = [r["avg_hr"] for r in rs if r["avg_hr"]]
        hr_txt = f"{sum(hr) / len(hr):.0f}" if hr else "-"
        climb = sum(r["elevation_gain"] or 0 for r in rs)
        out.append(f"| {wk} | {len(rs)} | {dist:.1f} | {_fmt_dur(dur)} "
                   f"| {_fmt_pace(pace)} | {hr_txt} | {climb:.0f} |")

    # 负荷与恢复走势
    drows = store.rows(conn, "SELECT * FROM daily WHERE date >= ? ORDER BY date", (since,))
    if drows:
        acutes = [d["acute_load"] for d in drows if d["acute_load"]]
        chronics = [d["chronic_load"] for d in drows if d["chronic_load"]]
        hrvs = [d["hrv_last_night"] for d in drows if d["hrv_last_night"]]
        rhrs = [d["resting_hr"] for d in drows if d["resting_hr"]]
        sleeps = [d["sleep_s"] for d in drows if d["sleep_s"]]
        out += ["", "### 恢复与负荷", ""]
        if acutes and chronics:
            a, c = acutes[-1], chronics[-1]
            ratio = a / c if c else None
            out.append(f"- 急性/慢性负荷：{a:.0f} / {c:.0f}"
                       + (f"，负荷比 {ratio:.2f}" if ratio else ""))
            out.append("  - 比值 0.8~1.3 属于维持区间，>1.5 连续多天要警惕")
        if rhrs:
            out.append(f"- 静息心率：最近 {rhrs[-1]:.0f}，区间 {min(rhrs):.0f}~{max(rhrs):.0f}")
        if hrvs:
            out.append(f"- HRV 夜间均值：最近 {hrvs[-1]:.0f}，区间 {min(hrvs):.0f}~{max(hrvs):.0f}")
        if sleeps:
            out.append(f"- 平均睡眠：{sum(sleeps) / len(sleeps) / 3600:.1f} 小时")

    # 配速-心率漂移：取每次跑步的 配速 与 心率，看同样配速下心率是否在降
    pts = [(r["avg_pace_s"], r["avg_hr"]) for r in acts if r["avg_pace_s"] and r["avg_hr"]]
    if len(pts) >= 6:
        half = len(pts) // 2
        p1 = sum(p for p, _ in pts[:half]) / half
        h1 = sum(h for _, h in pts[:half]) / half
        p2 = sum(p for p, _ in pts[half:]) / len(pts[half:])
        h2 = sum(h for _, h in pts[half:]) / len(pts[half:])
        out += ["", "### 前后半段对比（判断有氧能力是否在改善）",
                f"- 前半段：平均配速 {_fmt_pace(p1)}，平均心率 {h1:.0f}",
                f"- 后半段：平均配速 {_fmt_pace(p2)}，平均心率 {h2:.0f}",
                f"- 差值：配速 {p1 - p2:+.0f} 秒/km，心率 {h2 - h1:+.0f} bpm",
                "  - 配速变快、心率不变或下降 → 有氧能力在涨；配速没变但心率上升 → 疲劳累积"]

    return note + "\n".join(out)


@mcp.tool()
def morning_briefing(do_sync: bool = True) -> str:
    """早上起床后的恢复汇报：先同步最新数据，再用大白话汇报昨晚睡眠、HRV/静息心率相对基线的变化，并给出今天怎么练。

    这是每天早晨的固定入口，内容由 briefing.py 生成。
    """
    from briefing import build_briefing

    return build_briefing(do_sync=do_sync)


@mcp.tool()
def sleep_report(days: int = 14) -> str:
    """睡眠与恢复情况检测：每晚明细 + 睡眠债 + 作息规律性 + HRV/静息心率基线偏离 + 红旗提醒。

    这是"我最近恢复得怎么样"的主入口。days 建议 14（看细节）或 28（看基线）。
    """
    note = _ensure_fresh()
    conn = store.connect()
    since = (dt.date.today() - dt.timedelta(days=max(days - 1, 1))).isoformat()
    rows = store.rows(conn, "SELECT * FROM daily WHERE date >= ? ORDER BY date", (since,))
    if not rows:
        return "还没有健康数据，先 sync_now。"

    def clock(ts_ms):
        """佳明本地时间戳(ms) -> HH:MM"""
        if not ts_ms:
            return None
        return dt.datetime.utcfromtimestamp(ts_ms / 1000).strftime("%H:%M")

    def start_minute(ts_ms):
        """入睡钟点换算成"距离 22:00 多少分钟"（可正可负），跨零点也能比较。"""
        if not ts_ms:
            return None
        t = dt.datetime.utcfromtimestamp(ts_ms / 1000)
        m = t.hour * 60 + t.minute
        return ((m - 22 * 60 + 720) % 1440) - 720

    recs = []
    for r in rows:
        raw = {}
        try:
            raw = json.loads(r["raw"]).get("sleep", {}).get("dailySleepDTO", {}) or {}
        except Exception:
            pass
        recs.append({
            "date": r["date"],
            "bed": clock(raw.get("sleepStartTimestampLocal")),
            "wake": clock(raw.get("sleepEndTimestampLocal")),
            "bed_m": start_minute(raw.get("sleepStartTimestampLocal")),
            "sleep_h": (r["sleep_s"] or 0) / 3600 if r["sleep_s"] else None,
            "deep_pct": (r["deep_s"] / r["sleep_s"] * 100) if r["sleep_s"] and r["deep_s"] else None,
            "rem_pct": (r["rem_s"] / r["sleep_s"] * 100) if r["sleep_s"] and r["rem_s"] else None,
            "score": r["sleep_score"],
            "rhr": r["resting_hr"],
            "hrv": r["hrv_last_night"],
            "hrv_status": r["hrv_status"],
            "ready": r["readiness"],
            "bb_low": r["bb_low"],
            "acute": r["acute_load"],
        })

    valid = [x for x in recs if x["sleep_h"]]
    if not valid:
        return "这段时间没有有效的睡眠记录。"

    out = [f"## 睡眠与恢复检测（{recs[0]['date']} ~ {recs[-1]['date']}，{len(recs)} 天）", "",
           "| 日期 | 入睡 | 起床 | 时长 | 深睡 | REM | 评分 | 静息心率 | HRV | 准备度 |",
           "|---|---|---|---|---|---|---|---|---|---|"]

    # 明细只列最近 10 天，避免刷屏
    for x in recs[-10:]:
        out.append(
            f"| {x['date'][5:]} | {x['bed'] or '-'} | {x['wake'] or '-'} "
            f"| {x['sleep_h']:.1f}h | {_n(x['deep_pct'])}% | {_n(x['rem_pct'])}% "
            f"| {_n(x['score'])} | {_n(x['rhr'])} | {_n(x['hrv'])} | {_n(x['ready'])} |"
        )

    # ---- 汇总 ----
    avg = lambda xs: sum(xs) / len(xs) if xs else None
    hours = [x["sleep_h"] for x in valid]
    debt = sum(max(0.0, 7.5 - h) for h in hours)
    out += ["", "### 汇总", ""]
    out.append(f"- 平均睡眠 **{avg(hours):.1f} 小时**，最长 {max(hours):.1f}h，最短 {min(hours):.1f}h")
    out.append(f"- 累计睡眠债：**{debt:.1f} 小时**（按每晚 7.5h 目标算）")
    deep = [x["deep_pct"] for x in valid if x["deep_pct"]]
    rem = [x["rem_pct"] for x in valid if x["rem_pct"]]
    if deep:
        out.append(f"- 深睡占比 {avg(deep):.1f}%（理想 15-25%），REM 占比 {avg(rem):.1f}%（理想 20-25%）")
    scores = [x["score"] for x in valid if x["score"]]
    if scores:
        out.append(f"- 睡眠评分均值 {avg(scores):.0f}，最低 {min(scores):.0f}")

    # 作息规律性
    beds = [x["bed_m"] for x in recs if x["bed_m"] is not None]
    if len(beds) >= 5:
        mean_b = avg(beds)
        sd = (sum((b - mean_b) ** 2 for b in beds) / len(beds)) ** 0.5
        hh = int((22 * 60 + mean_b) % 1440 // 60)
        mm = int((22 * 60 + mean_b) % 60)
        verdict = "规律" if sd < 30 else ("偏乱" if sd < 60 else "很乱")
        out.append(f"- 入睡时间平均 {hh:02d}:{mm:02d}，波动 ±{sd:.0f} 分钟 → **{verdict}**"
                   + ("，作息晃动大会直接压 HRV" if sd >= 30 else ""))

    # HRV / 静息心率：最近 3 天 vs 整段基线
    hrvs = [x["hrv"] for x in recs if x["hrv"]]
    rhrs = [x["rhr"] for x in recs if x["rhr"]]
    out += ["", "### 对比基线", ""]
    if len(hrvs) >= 7:
        base = avg(hrvs[:-3]) if len(hrvs) > 3 else avg(hrvs)
        last = avg(hrvs[-3:])
        delta = (last - base) / base * 100
        flag = "偏低，恢复压力大" if delta < -15 else ("偏高，状态好" if delta > 10 else "在基线附近")
        out.append(f"- HRV：最近 3 天 {last:.0f} vs 基线 {base:.0f}（{delta:+.0f}%）→ {flag}")
    if len(rhrs) >= 7:
        base = avg(rhrs[:-3]) if len(rhrs) > 3 else avg(rhrs)
        last = avg(rhrs[-3:])
        out.append(f"- 静息心率：最近 3 天 {last:.1f} vs 基线 {base:.1f}（{last - base:+.1f} bpm）")

    # 睡眠与当日跑量的关系
    acts = store.rows(conn, "SELECT date, SUM(distance_m) km FROM activities WHERE date >= ? GROUP BY date",
                      (since,))
    km_by_day = {a["date"]: (a["km"] or 0) / 1000 for a in acts}

    def pearson(pairs):
        if len(pairs) < 6:
            return None
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        mx, my = avg(xs), avg(ys)
        num = sum((x - mx) * (y - my) for x, y in pairs)
        dx = sum((x - mx) ** 2 for x in xs) ** 0.5
        dy = sum((y - my) ** 2 for y in ys) ** 0.5
        return num / (dx * dy) if dx and dy else None

    pairs = [(km_by_day.get(x["date"], 0), x["sleep_h"]) for x in valid if x["date"] in km_by_day]
    c = pearson(pairs)
    if c is not None and abs(c) > 0.2:
        out.append(f"- 当天跑量与当晚睡眠的相关性：r = {c:+.2f} "
                   + ("（跑得越多睡得越长）" if c > 0 else "（跑得多反而睡短了，留意训练时间太晚）"))
    late = [x for x in recs if x["bed_m"] is not None and x["bed_m"] > 60]
    if late:
        out.append(f"- 有 {len(late)} 天在 23:00 之后才睡")

    # 红旗
    alerts = []
    if hours and avg(hours) < 7:
        alerts.append(f"平均睡眠 {avg(hours):.1f}h 低于 7 小时，长期会拖垮恢复")
    if deep and avg(deep) < 15:
        alerts.append(f"深睡占比 {avg(deep):.1f}%，低于 15%，睡眠质量偏浅")
    if len(hrvs) >= 7 and (avg(hrvs[-3:]) - avg(hrvs[:-3])) / avg(hrvs[:-3]) * 100 < -15:
        alerts.append("HRV 连续下滑超过 15%，身体在提示负荷过高")
    if len(rhrs) >= 7 and avg(rhrs[-3:]) - avg(rhrs[:-3]) > 3:
        alerts.append(f"静息心率比基线高 {avg(rhrs[-3:]) - avg(rhrs[:-3]):.1f} bpm，可能有疲劳或轻微感染")
    if debt > 8:
        alerts.append(f"睡眠债累积 {debt:.1f} 小时，超过一整晚")
    readies = [x["ready"] for x in recs if x["ready"]]
    if readies and avg(readies) < 50:
        alerts.append(f"训练准备度均值 {avg(readies):.0f}，长期偏低")

    out += ["", "### 需要注意"]
    out += [f"- {a}" for a in alerts] if alerts else ["- 没发现明显问题，保持现在的节奏。"]

    return note + "\n".join(out)


@mcp.tool()
def query_sql(sql: str) -> str:
    """对本地库执行只读 SQL（仅 SELECT/WITH），用于自定义统计。

    表结构：
      activities(activity_id, start_time, date, sport, name, distance_m, duration_s,
                 moving_s, avg_hr, max_hr, avg_pace_s, avg_power, elevation_gain,
                 calories, aerobic_te, anaerobic_te, te_label, vo2max)
      activity_laps(activity_id, lap_index, distance_m, duration_s, avg_hr, max_hr,
                    avg_pace_s, avg_power)
      daily(date, resting_hr, hrv_last_night, hrv_status, sleep_score, sleep_s,
            deep_s, rem_s, awake_s, bb_high, bb_low, stress_avg, steps,
            training_status, readiness, acute_load, chronic_load)
    """
    low = sql.strip().lower()
    if not (low.startswith("select") or low.startswith("with")):
        return "只允许查询语句（SELECT / WITH）。"
    if ";" in sql.strip().rstrip(";"):
        return "一次只能执行一条语句。"
    conn = store.connect()
    try:
        rows = conn.execute(sql).fetchmany(500)
        if not rows:
            return "查询没有结果。"
        cols = rows[0].keys()
        out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        for r in rows:
            out.append("| " + " | ".join(str(v) if v is not None else "-" for v in r) + " |")
        return "\n".join(out)
    except Exception as exc:
        return f"SQL 出错：{exc}"


if __name__ == "__main__":
    _log("启动 garmin-cn MCP 服务")
    mcp.run()
