"""
采集风险护栏：访问频率控制 / 重复请求去重 / 异常熔断 / 自动暂停

对应面试题第 4 条「管理采集风险」。四项机制缺一不可——
平台对异常访问的判定是累积的，单次请求正常不代表整体行为正常。

1. 访问频率控制：同一商品两次采集必须间隔 >= MIN_INTERVAL_MINUTES
2. 重复请求去重：内容指纹相同则不再入库，避免一条数据刷出多个历史点
3. 异常响应识别：采集失败累计到阈值 → 熔断
4. 自动暂停：熔断后进入冷却期，期间拒绝采集，到期自动恢复

为什么状态必须落库而不是放内存：
    Web 与 scheduler 是两个独立进程，内存态互不可见，进程重启还会丢失。
    护栏一旦失效，风险控制就只剩文档上的一句话。

自检：python guard.py
"""
import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

DB_FILE = Path(__file__).with_name("monitor.db")

MIN_INTERVAL_MINUTES = 30      # 同一商品最小采集间隔（演示时可临时调到 1）
MAX_FAIL_STREAK = 3            # 连续失败多少次触发熔断
PAUSE_MINUTES = 30             # 熔断后暂停时长
TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def _now():
    return datetime.now().strftime(TS_FORMAT)


def _connect():
    # timeout 兜底：Web 与调度器并发写同一个库时不至于直接抛 database is locked
    conn = sqlite3.connect(DB_FILE, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def init_table():
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS collect_state (
                item_key      TEXT PRIMARY KEY,
                last_at       TEXT,
                last_fp       TEXT,
                fail_streak   INTEGER NOT NULL DEFAULT 0,
                paused_until  TEXT,
                paused_reason TEXT
            )
            """
        )


def fingerprint(snapshot):
    """内容指纹：标题+价格+销量+好评率+发货，任一变化即视为新数据"""
    raw = "|".join(str(snapshot.get(key) or "") for key in
                   ("title", "price", "sales", "positive_rate", "ship_hours"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def check(item_key, snapshot):
    """
    采集前检查，返回 (allowed, code, message)。
    allowed 为 False 时调用方必须拒收，不允许写库。
    """
    init_table()
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM collect_state WHERE item_key = ?", (item_key,)).fetchone()

    if row is None:
        return True, "ok", ""

    if row["paused_until"] and datetime.strptime(row["paused_until"], TS_FORMAT) > datetime.now():
        return False, "paused", (
            f"该商品连续采集失败 {row['fail_streak']} 次，已自动暂停，"
            f"{row['paused_until']} 后恢复"
        )

    if row["last_at"]:
        gap = (datetime.now() - datetime.strptime(row["last_at"], TS_FORMAT)).total_seconds() / 60
        if gap < MIN_INTERVAL_MINUTES:
            return False, "rate_limited", (
                f"距上次采集仅 {gap:.0f} 分钟，需再等 {MIN_INTERVAL_MINUTES - gap:.0f} 分钟"
                f"（访问频率控制：{MIN_INTERVAL_MINUTES} 分钟/次）"
            )

    if row["last_fp"] and row["last_fp"] == fingerprint(snapshot):
        return False, "duplicate", "各项指标与上次完全一致，已去重跳过（避免无效请求与冗余历史点）"

    return True, "ok", ""


def record_success(item_key, snapshot):
    """采集成功后重置失败计数与暂停状态"""
    init_table()
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO collect_state (item_key, last_at, last_fp, fail_streak)
            VALUES (?, ?, ?, 0)
            ON CONFLICT(item_key) DO UPDATE SET
                last_at = excluded.last_at,
                last_fp = excluded.last_fp,
                fail_streak = 0,
                paused_until = NULL,
                paused_reason = NULL
            """,
            (item_key, _now(), fingerprint(snapshot)),
        )


def record_failure(item_key, reason):
    """
    采集失败后累计计数，达到阈值即熔断并自动暂停。
    返回 (是否触发熔断, 恢复时间)。
    """
    init_table()
    with closing(_connect()) as conn, conn:
        row = conn.execute(
            "SELECT fail_streak FROM collect_state WHERE item_key = ?", (item_key,)
        ).fetchone()
        streak = (row["fail_streak"] if row else 0) + 1

        if streak >= MAX_FAIL_STREAK:
            paused_until = (datetime.now() + timedelta(minutes=PAUSE_MINUTES)).strftime(TS_FORMAT)
            conn.execute(
                """
                INSERT INTO collect_state (item_key, last_at, fail_streak, paused_until, paused_reason)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(item_key) DO UPDATE SET
                    fail_streak = excluded.fail_streak,
                    last_at = excluded.last_at,
                    paused_until = excluded.paused_until,
                    paused_reason = excluded.paused_reason
                """,
                (item_key, _now(), streak, paused_until, str(reason)[:120]),
            )
            return True, paused_until

        conn.execute(
            """
            INSERT INTO collect_state (item_key, last_at, fail_streak)
            VALUES (?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                fail_streak = excluded.fail_streak,
                last_at = excluded.last_at
            """,
            (item_key, _now(), streak),
        )
    return False, None


def status(item_key):
    """页面展示用：是否暂停、连续失败次数、距上次采集多久"""
    init_table()
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM collect_state WHERE item_key = ?", (item_key,)).fetchone()
    if row is None:
        return {"paused": False, "fail_streak": 0, "minutes_since": None, "paused_until": None}

    minutes_since = None
    if row["last_at"]:
        minutes_since = (datetime.now() - datetime.strptime(row["last_at"], TS_FORMAT)).total_seconds() / 60
    paused = bool(row["paused_until"]) and datetime.strptime(row["paused_until"], TS_FORMAT) > datetime.now()
    return {
        "paused": paused,
        "fail_streak": row["fail_streak"] or 0,
        "minutes_since": minutes_since,
        "paused_until": row["paused_until"] if paused else None,
    }


def reset(item_key=None):
    """排障/演示用：解除限流与暂停。传空则清空全部"""
    init_table()
    with closing(_connect()) as conn, conn:
        if item_key:
            conn.execute("DELETE FROM collect_state WHERE item_key = ?", (item_key,))
        else:
            conn.execute("DELETE FROM collect_state")


def _rewind(item_key, minutes):
    """自检专用：把 last_at 拨回 N 分钟前，用来绕过限流单独验证去重"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            "UPDATE collect_state SET last_at = ? WHERE item_key = ?",
            ((datetime.now() - timedelta(minutes=minutes)).strftime(TS_FORMAT), item_key),
        )


if __name__ == "__main__":
    demo = "自检@演示店"
    sample = {"title": "T", "price": 100, "sales": 10, "positive_rate": 98.0, "ship_hours": 8}

    init_table()
    reset(demo)

    print("1) 首次采集        →", check(demo, sample))
    record_success(demo, sample)

    print("2) 30 分钟内再采   →", check(demo, sample))

    _rewind(demo, 40)
    print("3) 隔 40 分钟同数据 →", check(demo, sample))

    print("4) 换价格再采      →", check(demo, {**sample, "price": 99}))

    for index in range(MAX_FAIL_STREAK):
        fired, until = record_failure(demo, "模拟上游超时")
        print(f"5.{index + 1}) 第 {index + 1} 次失败 → 熔断={fired} 恢复={until}")

    print("6) 暂停中再采      →", check(demo, {**sample, "price": 95}))

    reset(demo)
    print("7) 重置后恢复      →", check(demo, {**sample, "price": 95}))
    reset(demo)