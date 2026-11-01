"""早上起床后的恢复汇报（给人看的版本，不是给机器看的）。

直接运行：
    .venv/Scripts/python.exe briefing.py

设计原则：
1. 先说结论，再说数字。数字是证据，不是主角。
2. 语气像朋友提醒你，不像仪表盘报警。
3. 每天的说法随状态变，不是模板填空。
4. 最后一行留个简版数据，方便扫一眼核对。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import store  # noqa: E402


def _greet() -> str:
    h = dt.datetime.now().hour
    if h < 5:
        return "这个点还没睡？"
    if h < 10:
        return "早"
    if h < 13:
        return "上午好"
    if h < 18:
        return "下午好"
    return "晚上好"


def _dur(h: float) -> str:
    hh = int(h)
    mm = int(round((h - hh) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{hh} 小时 {mm} 分" if mm else f"{hh} 小时"


def _sleep_line(h, avg7, streak, bed, wake):
    """返回两段：时长评价 / 入睡时间。分开写，读着不累。"""
    h = round(h, 1)
    first, second = [], []
    d = _dur(h)

    verdict = None
    if h >= 7.5:
        verdict = "够数了。"
    elif h >= 7.2:
        verdict = "差不多算够。"
    elif h >= 7.0:
        verdict = "勉强够，还差一点点。"
    elif h >= 6.5:
        verdict = "偏短，但在你最近这个节奏里不算离谱。"
    elif h >= 6.0:
        verdict = "说实话偏短了。"
    else:
        verdict = "这个时长，身体是没修完的。"

    if avg7:
        diff = h - avg7
        if diff >= 0.8:
            first.append(f"昨晚 {d}，是你这一周睡得最阔气的一晚（7 日均值才 {avg7:.1f} 小时）。")
        elif diff >= 0.2:
            first.append(f"昨晚 {d}，比你这周的平均（{avg7:.1f} 小时）好一点。")
        elif diff > -0.3:
            first.append(f"昨晚 {d}，跟你这周的平均（{avg7:.1f} 小时）差不多。")
        else:
            first.append(f"昨晚只有 {d}，比你这周的平均（{avg7:.1f} 小时）还短。")
    else:
        first.append(f"昨晚 {d}。")
    first.append(verdict)

    if bed and wake:
        hh, mm = int(bed[:2]), int(bed[3:])
        if hh * 60 + mm > 60:
            second.append(f"{bed} 才躺下、{wake} 起，入睡这块还是老问题。")
        else:
            second.append(f"{bed} 躺下、{wake} 起，这个入睡时间算你近期偏早的。")
    if streak >= 3 and h < 7:
        second.append(f"算上昨晚，你已经连着 {streak} 天没睡够 7 小时。")

    return "".join(first), "".join(second)


def _body_line(hrv, rhr, b_hrv, b_rhr, deep, rem):
    bits = []
    if hrv and b_hrv:
        d = (hrv - b_hrv) / b_hrv * 100
        if d >= 10:
            bits.append(f"夜间 HRV {hrv:.0f}，比你 28 天的基线（{b_hrv:.0f}）高了一截，恢复是往上走的。")
        elif d >= 3:
            bits.append(f"夜间 HRV {hrv:.0f}，略高于基线（{b_hrv:.0f}），状态平稳偏好。")
        elif d > -5:
            bits.append(f"夜间 HRV {hrv:.0f}，跟基线（{b_hrv:.0f}）基本持平，没什么异常。")
        elif d > -15:
            bits.append(f"夜间 HRV {hrv:.0f}，比基线（{b_hrv:.0f}）低了一些，身体有点压着。")
        else:
            bits.append(f"夜间 HRV 只有 {hrv:.0f}，比基线（{b_hrv:.0f}）低了 {abs(d):.0f}%，这个信号不好看。")
    elif hrv:
        bits.append(f"夜间 HRV {hrv:.0f}。")

    if rhr and b_rhr:
        d = rhr - b_rhr
        if d >= 4:
            bits.append(f"静息心率 {rhr:.0f}，比基线高 {d:.0f} 拍，要么疲劳没消，要么有点着凉。")
        elif d >= 2:
            bits.append(f"静息心率 {rhr:.0f}，比基线略高 {d:.0f} 拍，留意一下。")
        elif d <= -2:
            bits.append(f"静息心率 {rhr:.0f}，比基线还低 {abs(d):.0f} 拍，这是好现象。")
        else:
            bits.append(f"静息心率 {rhr:.0f}，跟平时一样。")

    if deep and deep < 15 and rem and rem > 22:
        bits.append(f"深睡 {deep:.0f}% 偏浅，但 REM {rem:.0f}% 接住了，整体不算亏。")
    elif deep and deep < 15:
        bits.append(f"深睡只有 {deep:.0f}%，偏浅。")
    return "".join(bits)


def _advice(ready, h, debt7, y_hard):
    if ready and ready >= 70:
        head = f"今天准备度 {ready:.0f}，是最近少见的高位。"
        if y_hard:
            head += "不过昨天刚上过强度，今天更适合轻松跑，把这个窗口留给明天。"
            tail = "轻松跑 40 分钟，心率压在 145 以下，别管配速。"
        else:
            head += "昨天没怎么动，别浪费。"
            tail = "想练就今天练：4×2km 按 4:00 左右跑，组间慢跑 90 秒；懒得算配速就跑到喘不上整句话为止。"
    elif ready and ready >= 60:
        head = f"今天准备度 {ready:.0f}，正常水平，按计划走就行。"
        tail = "质量课或者 10km 稳态都可以，看今天有多少时间。"
    elif ready and ready >= 40:
        head = f"今天准备度 {ready:.0f}，中下。"
        tail = "轻松跑 40-50 分钟就够，强度课往后挪一天，不差这一次。"
    elif ready:
        head = f"今天准备度只有 {ready:.0f}，身体在明说别硬来。"
        tail = "要么彻底休息，要么出去跑 30 分钟、心率 140 以下，当散步。"
    else:
        head = "今天没读到准备度，按感觉走。"
        tail = "起床要是就觉得腿沉，那就别练。"

    if h and h < 6:
        head = f"昨晚不到 6 小时，今天这个准备度 {ready or 0:.0f} 也不太可信。"
        tail = "别上强度，轻松跑或者休息。"
    debt_note = ""
    if debt7 >= 8:
        debt_note = f"另外这 7 天欠了 {debt7:.1f} 小时睡眠，差不多一整宿，今晚一定早点收工。"
    elif debt7 >= 4:
        debt_note = f"这 7 天还欠着 {debt7:.1f} 小时睡眠，今晚补一点回来。"
    return head, tail, debt_note


def build_briefing(do_sync: bool = True) -> str:
    note = ""
    if do_sync:
        try:
            import sync as gsync

            client = gsync.build_client(allow_prompt=False)
            conn = store.connect()
            gsync.sync_activities(client, conn, 2, False)
            gsync.sync_daily(client, conn, 3)
            store.set_meta(conn, "last_sync", dt.datetime.now().isoformat(timespec="seconds"))
            conn.commit()
        except Exception as exc:
            note = f"（这次没连上佳明：{type(exc).__name__}，下面用的是本地已有数据）\n\n"

    conn = store.connect()
    rows = store.rows(conn, "SELECT * FROM daily ORDER BY date DESC LIMIT 40")
    if not rows:
        return "本地还没有健康数据，先跑一次 sync.py --full。"

    today = dt.date.today().isoformat()
    night = rows[0]
    stale = night["date"] != today

    def avg(xs):
        return sum(xs) / len(xs) if xs else None

    base = rows[1:29]
    b_hrv = avg([r["hrv_last_night"] for r in base if r["hrv_last_night"]])
    b_rhr = avg([r["resting_hr"] for r in base if r["resting_hr"]])

    week = [r for r in rows[:7] if r["sleep_s"]]
    avg7 = avg([(r["sleep_s"] or 0) / 3600 for r in week])
    debt7 = sum(max(0.0, 7.5 - (r["sleep_s"] or 0) / 3600) for r in week)

    streak = 0
    for r in rows:
        if r["sleep_s"] and (r["sleep_s"] or 0) / 3600 < 7:
            streak += 1
        else:
            break

    h = (night["sleep_s"] or 0) / 3600 if night["sleep_s"] else None
    deep = (night["deep_s"] / night["sleep_s"] * 100) if night["sleep_s"] and night["deep_s"] else None
    rem = (night["rem_s"] / night["sleep_s"] * 100) if night["sleep_s"] and night["rem_s"] else None

    bed = wake = None
    try:
        dto = json.loads(night["raw"])["sleep"]["dailySleepDTO"]
        ts, te = dto.get("sleepStartTimestampLocal"), dto.get("sleepEndTimestampLocal")
        if ts:
            bed = dt.datetime.fromtimestamp(ts / 1000, dt.timezone.utc).strftime("%H:%M")
        if te:
            wake = dt.datetime.fromtimestamp(te / 1000, dt.timezone.utc).strftime("%H:%M")
    except Exception:
        pass

    y_day = (dt.date.fromisoformat(night["date"]) - dt.timedelta(days=1)).isoformat()
    ya = store.rows(conn, "SELECT * FROM activities WHERE date=? ORDER BY distance_m DESC", (y_day,))
    y_hard = False
    if ya:
        a = ya[0]
        y_txt = f"昨天跑了 {a['distance_m'] / 1000:.1f} 公里"
        if a["avg_pace_s"]:
            p = int(a["avg_pace_s"])
            y_txt += f"，平均 {p // 60}:{p % 60:02d}"
        y_hard = bool(a["avg_pace_s"] and a["avg_pace_s"] < 285) or (a["aerobic_te"] or 0) >= 4
        if y_hard:
            y_txt += "，强度不低"
        y_txt += "。"
    else:
        y_txt = "昨天休息了。"

    weekday = dt.date.fromisoformat(night["date"]).weekday()

    p = [f"{_greet()}，小智。"]
    if stale:
        p.append("先提一句，今天的数据还没同步上来，手表可能还躺在那儿，下面是最近一次的记录。")

    if h:
        s1, s2 = _sleep_line(h, avg7, streak, bed, wake)
        p.append(s1)
        if s2:
            p.append(s2)
    else:
        p.append("昨晚没读到睡眠记录，要么没戴表，要么没同步上。")

    body = _body_line(night["hrv_last_night"], night["resting_hr"], b_hrv, b_rhr, deep, rem)
    if body:
        p.append(body)

    p.append(y_txt)

    head, tail, debt_note = _advice(night["readiness"], h, debt7, y_hard)
    p.append(head)
    p.append(tail)
    if debt_note:
        p.append(debt_note)

    if h and h >= 7.5 and (night["readiness"] or 0) >= 60:
        p.append("就这些，跑完回来跟我说说感觉。")
    elif h and h < 6.5:
        p.append("别的先不管，今晚早点睡。")
    elif weekday >= 5:
        p.append("周末了，有空多睡半小时。")
    else:
        p.append("有事随时喊我。")

    if h:
        tail_data = (f"睡眠 {h:.1f}h｜深睡 {deep or 0:.0f}%｜REM {rem or 0:.0f}%"
                     f"｜评分 {night['sleep_score'] or 0:.0f}")
    else:
        tail_data = "睡眠 无数据"
    tail_data += f"｜HRV {night['hrv_last_night'] or 0:.0f}（基线 {b_hrv or 0:.0f}）"
    tail_data += f"｜静息 {night['resting_hr'] or 0:.0f}（基线 {b_rhr or 0:.0f}）"
    tail_data += (f"｜BB 低 {night['bb_low'] or 0:.0f}｜准备度 {night['readiness'] or 0:.0f}"
                  f"｜7 日债 {debt7:.1f}h")

    return note + "\n\n".join(p) + "\n\n——\n" + tail_data


def main() -> int:
    try:
        print(build_briefing(do_sync=True))
        return 0
    except Exception:
        print("生成汇报失败：\n" + traceback.format_exc(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
