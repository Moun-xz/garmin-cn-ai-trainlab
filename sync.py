"""佳明中国区 -> 本地 SQLite 增量同步。

用法：
    python sync.py --login          # 只验证账号能不能登，打印昵称和设备
    python sync.py                  # 日常增量同步（活动 90 天 + 缺失的健康数据）
    python sync.py --full           # 首次全量拉取所有历史活动
    python sync.py --days 30        # 指定活动回溯天数
    python sync.py --status         # 只看本地库里有什么

设计要点：
1. token 存在 data/tokens/，登录一次之后不再用密码；
2. 每个请求之间 sleep，遇到 429 指数退避，避免把账号打到风控；
3. 只补"缺的天"，日常增量通常只有 1~3 天，几秒钟跑完；
4. 所有原始 JSON 都留档，以后想加字段不用重新拉。
"""

from __future__ import annotations

import argparse
import datetime as dt
import inspect
import json
import os
import sys
import time
import traceback
from pathlib import Path

import store

ROOT = Path(__file__).resolve().parent

# 如果放了 .env（账号密码），自动加载；没有也不影响，走 token 就行
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:
    pass

TOKENS = ROOT / "data" / "tokens"
LOG_PATH = ROOT / "data" / "sync.log"
REQUEST_GAP = 0.8  # 秒，每个请求之后的间隔


def log(msg: str, to_file: bool = True) -> None:
    """注意：日志统一走 stderr。MCP 服务用 stdio 传输，stdout 是协议通道，不能写。"""
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, file=sys.stderr, flush=True)
    if to_file:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def dig(obj, *path, default=None):
    """层层取值，任何一层缺失就返回 default，不抛异常。"""
    cur = obj
    for key in path:
        if cur is None:
            return default
        if isinstance(cur, dict):
            cur = cur.get(key)
        elif isinstance(cur, list):
            try:
                cur = cur[key]
            except (IndexError, TypeError):
                return default
        else:
            return default
    return default if cur is None else cur


# ---------------- 登录 ----------------

def _prompt_mfa() -> str:
    return input("需要双重验证，请输入验证码: ").strip()


def save_tokens(client) -> bool:
    """不同版本的 token 存放接口不一样，挨个试一遍。"""
    for getter in (
        lambda: client.client.dump(str(TOKENS)),   # 0.3.x
        lambda: client.dump(str(TOKENS)),
        lambda: client.garth.dump(str(TOKENS)),    # 0.2.x
    ):
        try:
            getter()
            return True
        except Exception:
            continue
    return False


def tokens_exist() -> bool:
    return TOKENS.exists() and any(TOKENS.iterdir())


def build_client(allow_prompt: bool = True):
    from garminconnect import Garmin

    params = inspect.signature(Garmin.__init__).parameters
    kwargs = {"is_cn": True}          # 中国区关键开关，域名切到 connect.garmin.cn
    if "prompt_mfa" in params:
        kwargs["prompt_mfa"] = _prompt_mfa
    if "return_on_mfa" in params:
        kwargs["return_on_mfa"] = False

    TOKENS.mkdir(parents=True, exist_ok=True)

    # 1) 有 token 就直接用，完全不碰账号密码
    if tokens_exist():
        client = Garmin(**kwargs)
        try:
            client.login(str(TOKENS))
            log("用缓存的 token 登录成功")
            return client
        except Exception as exc:
            log(f"token 失效（{type(exc).__name__}），需要重新登录")

    # 2) 没有可用 token 时才要账号密码
    email = os.getenv("GARMIN_EMAIL")
    password = os.getenv("GARMIN_PASSWORD")
    if not email:
        if not allow_prompt:
            raise RuntimeError("缺少 GARMIN_EMAIL，无法登录")
        email = input("佳明中国区账号（邮箱或手机号）: ").strip()
    if not password:
        if not allow_prompt:
            raise RuntimeError("缺少 GARMIN_PASSWORD，无法登录")
        import getpass
        password = getpass.getpass("密码（输入时不显示）: ")

    client = Garmin(email, password, **kwargs)
    client.login()
    log("登录成功")

    try:
        if save_tokens(client):
            log(f"token 已保存到 {TOKENS}")
        else:
            log("token 保存失败，下次可能还要重新登录（不影响本次同步）")
    except Exception:
        log("token 保存异常，不影响本次同步")

    return client


def call(client, method: str, *args, retries: int = 3, **kwargs):
    """带限速和退避的接口调用。"""
    fn = getattr(client, method)
    for attempt in range(1, retries + 1):
        try:
            result = fn(*args, **kwargs)
            time.sleep(REQUEST_GAP)
            return result
        except Exception as exc:
            name = type(exc).__name__
            if "TooManyRequests" in name or "429" in str(exc):
                wait = 30 * attempt
                log(f"{method} 触发限流，等 {wait}s 后重试（{attempt}/{retries}）")
                time.sleep(wait)
            elif attempt == retries:
                log(f"{method} 失败：{name}: {exc}")
                return None
            else:
                time.sleep(3 * attempt)
    return None


# ---------------- 活动 ----------------

def activity_record(raw: dict) -> dict:
    sport = dig(raw, "activityType", "typeKey", default="unknown")
    speed = raw.get("averageSpeed") or 0        # m/s
    dist = raw.get("distance") or 0
    duration = raw.get("duration") or 0
    pace = (1000.0 / speed) if speed and speed > 0.3 else None
    start = raw.get("startTimeLocal") or ""
    return {
        "activity_id": raw.get("activityId"),
        "start_time": start,
        "date": start[:10] or None,
        "sport": sport,
        "name": raw.get("activityName"),
        "distance_m": dist,
        "duration_s": duration,
        "moving_s": raw.get("movingDuration") or duration,
        "avg_hr": raw.get("averageHR"),
        "max_hr": raw.get("maxHR"),
        "avg_pace_s": pace,
        "avg_power": raw.get("avgPower") or raw.get("averagePower"),
        "elevation_gain": raw.get("elevationGain"),
        "calories": raw.get("calories"),
        "aerobic_te": raw.get("aerobicTrainingEffect"),
        "anaerobic_te": raw.get("anaerobicTrainingEffect"),
        "te_label": raw.get("trainingEffectLabel"),
        "vo2max": raw.get("vO2MaxValue"),
        "raw": json.dumps(raw, ensure_ascii=False),
        "synced_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


def sync_activities(client, conn, days: int, full: bool) -> int:
    known = store.activity_ids(conn)
    stop_date = (dt.date.today() - dt.timedelta(days=days)).isoformat() if not full else None
    page_size = 50
    new_count = 0
    consecutive_known = 0
    page = 0

    while page < 200:  # 硬上限，防止死循环
        batch = call(client, "get_activities", page * page_size, page_size)
        if not batch:
            break

        for raw in batch:
            aid = raw.get("activityId")
            start = (raw.get("startTimeLocal") or "")[:10]
            if stop_date and start and start < stop_date:
                log(f"到达回溯边界 {stop_date}，停止翻页")
                return new_count
            if aid in known:
                consecutive_known += 1
                continue
            consecutive_known = 0
            store.upsert_activity(conn, activity_record(raw))
            new_count += 1

        conn.commit()
        log(f"第 {page + 1} 页：本页 {len(batch)} 条，累计新增 {new_count}")

        if not full and consecutive_known >= 30:
            log("连续 30 条都是已同步过的，判定增量结束")
            break
        if len(batch) < page_size:
            break
        page += 1

    return new_count


# ---------------- 每日健康 ----------------

def sync_daily(client, conn, days: int) -> int:
    have = store.daily_dates(conn)
    today = dt.date.today()
    added = 0
    for i in range(days):
        day = (today - dt.timedelta(days=i)).isoformat()
        if day in have:
            continue
        rec = daily_record(client, day)
        if rec:
            store.upsert_daily(conn, rec)
            added += 1
            log(f"健康数据 {day} 已入库")
    conn.commit()
    return added


def daily_record(client, day: str) -> dict | None:
    stats = call(client, "get_stats", day) or {}
    sleep = call(client, "get_sleep_data", day) or {}
    hrv = call(client, "get_hrv_data", day) or {}
    tstatus = call(client, "get_training_status", day) or {}
    readiness = call(client, "get_training_readiness", day) or {}

    dto = dig(sleep, "dailySleepDTO", default={}) or {}
    if not stats and not dto:
        return None

    # 训练状态：不同设备嵌套层级不一样，两种都试
    latest = dig(tstatus, "mostRecentTrainingStatus", "latestTrainingStatusData", default={}) or {}
    node = next(iter(latest.values()), {}) if isinstance(latest, dict) else {}
    load = dig(node, "acuteTrainingLoadDTO", default={}) or {}

    ready_node = readiness[0] if isinstance(readiness, list) and readiness else (readiness or {})

    return {
        "date": day,
        "resting_hr": stats.get("restingHeartRate"),
        "hrv_last_night": dig(hrv, "hrvSummary", "lastNightAvg"),
        "hrv_status": dig(hrv, "hrvSummary", "status"),
        "sleep_score": dig(dto, "sleepScores", "overall", "value"),
        "sleep_s": dto.get("sleepTimeSeconds"),
        "deep_s": dto.get("deepSleepSeconds"),
        "rem_s": dto.get("remSleepSeconds"),
        "awake_s": dto.get("awakeSleepSeconds"),
        "bb_high": stats.get("bodyBatteryHighestValue"),
        "bb_low": stats.get("bodyBatteryLowestValue"),
        "stress_avg": stats.get("averageStressLevel"),
        "steps": stats.get("totalSteps"),
        "training_status": node.get("trainingStatusFeedbackPhrase") or node.get("trainingStatus"),
        "readiness": ready_node.get("score") if isinstance(ready_node, dict) else None,
        "acute_load": load.get("dailyTrainingLoadAcute"),
        "chronic_load": load.get("dailyTrainingLoadChronic"),
        "raw": json.dumps(
            {"stats": stats, "sleep": sleep, "hrv": hrv,
             "training_status": tstatus, "readiness": readiness},
            ensure_ascii=False,
        ),
        "synced_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


# ---------------- 单条活动明细 ----------------

def sync_laps(client, conn, activity_id: int) -> int:
    splits = call(client, "get_activity_splits", activity_id) or {}
    laps_raw = splits.get("lapDTOs") or splits.get("activityLapDTOs") or []
    laps = []
    for lap in laps_raw:
        speed = lap.get("averageSpeed") or 0
        laps.append({
            "distance_m": lap.get("distance"),
            "duration_s": lap.get("duration"),
            "avg_hr": lap.get("averageHR"),
            "max_hr": lap.get("maxHR"),
            "avg_pace_s": (1000.0 / speed) if speed and speed > 0.3 else None,
            "avg_power": lap.get("averagePower"),
            "raw": lap,
        })
    if laps:
        store.upsert_laps(conn, activity_id, laps)
        conn.commit()
    return len(laps)


# ---------------- 入口 ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="佳明中国区数据同步")
    ap.add_argument("--login", action="store_true", help="只验证登录")
    ap.add_argument("--full", action="store_true", help="全量拉取历史活动")
    ap.add_argument("--days", type=int, default=90, help="活动回溯天数（默认 90）")
    ap.add_argument("--health-days", type=int, default=30, help="健康数据回溯天数（默认 30）")
    ap.add_argument("--no-health", action="store_true", help="跳过健康数据")
    ap.add_argument("--status", action="store_true", help="只打印本地库状态")
    args = ap.parse_args()

    conn = store.connect()

    if args.status:
        print(json.dumps(store.stats(conn), ensure_ascii=False, indent=2))
        return 0

    client = build_client()

    if args.login:
        name = call(client, "get_full_name")
        try:
            devices = client.get_devices() or []
        except Exception:
            devices = []
        print("\n=== 登录成功 ===")
        print("账号:", name)
        print("设备:", [d.get("productDisplayName") for d in devices] or "未读到")
        print("建议下一步: python sync.py --full")
        return 0

    log("开始同步")
    n_act = sync_activities(client, conn, args.days, args.full)
    log(f"活动新增 {n_act} 条")

    n_day = 0
    if not args.no_health:
        n_day = sync_daily(client, conn, args.health_days)
        log(f"健康数据新增 {n_day} 天")

    store.set_meta(conn, "last_sync", dt.datetime.now().isoformat(timespec="seconds"))
    conn.commit()
    log(f"完成。本地库: {json.dumps(store.stats(conn), ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:
        log("同步异常:\n" + traceback.format_exc())
        sys.exit(1)
