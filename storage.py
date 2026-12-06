"""
淘宝竞品监控 Agent —— 存储层（SQLite）

三张表各司其职：
- product ：商品档案（item_key 主键 / 展示别名 / 自家售价）
- snapshot：每次采集的价格、销量、口碑快照
- advice  ：AI 或规则引擎给出的建议，与快照绑定，用于日报和复盘

为什么 item_key 不能直接用 title：
标题里加一句"顺丰包邮"，历史就会断成两个商品，价格曲线和对比全部失效。
item_key 由 main.normalize_item_key 归一化生成，稳定、可人工指定。
"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime

# 数据库路径支持环境变量覆盖：本机不设就是原来的同目录 monitor.db，
# 容器里用 MONITOR_DB 指向挂载卷，这样 docker rm 之后数据不会跟着消失。
DB_PATH = os.environ.get("MONITOR_DB") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "monitor.db"
)
# 目录可能还不存在（首次指定挂载路径时），先建再连，否则 sqlite3 报 unable to open database file
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

# 时间格式集中一处：SQL 里按字符串比较时间，格式不统一会排错序
TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def _now():
    return datetime.now().strftime(TS_FORMAT)


def _connect():
    """统一建连入口：row_factory 让查询结果可以按列名取值"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_columns(conn, table, columns):
    """
    轻量迁移：老库缺列时补上。
    原型阶段没有 alembic，用 PRAGMA 检查 + ALTER TABLE 是最省事的向前兼容做法。
    """
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_db():
    """建表 + 迁移（幂等，重复调用无副作用）"""
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS product (
                item_key   TEXT PRIMARY KEY,   -- 监控主键 = 型号@店铺
                model_key  TEXT,               -- 型号：横向比价分组用
                shop       TEXT,               -- 店铺名
                alias      TEXT,               -- 展示用别名
                my_price   REAL,               -- 自家同款售价，AI 建议的硬约束
                item_title TEXT,               -- 最近一次采集到的商品标题
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshot (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                ts             TEXT    NOT NULL,   -- 采集时间
                item_key       TEXT,               -- 归属监控对象（型号@店铺）
                model_key      TEXT,               -- 型号：同款聚合
                shop           TEXT,               -- 店铺名
                title          TEXT    NOT NULL,   -- 本次抓到的标题（会变，仅作展示）
                price          REAL    NOT NULL,   -- 到手价：唯一参与对比与告警的口径
                list_price     REAL,               -- 划线原价：只用于算折扣力度
                sales          INTEGER DEFAULT 0,
                positive_rate  REAL,
                ship_hours     INTEGER,
                reviews        TEXT    DEFAULT '[]',
                negative_count INTEGER DEFAULT 0,
                selling_points TEXT    DEFAULT '[]',  -- 描述类卖点：显存/散热/质保等产品说明
                promo_points   TEXT    DEFAULT '[]'   -- 促销信息：立减/赠品/券后/晒图返现等
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS advice (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id   INTEGER NOT NULL,   -- 关联到具体某次快照
                item_key      TEXT    NOT NULL,
                ts            TEXT    NOT NULL,
                changes       TEXT    DEFAULT '[]',
                advice        TEXT    NOT NULL,
                advice_source TEXT,               -- AI（模型名）或 规则兜底
                ai_cost       REAL,
                ai_error      TEXT,
                tok_in        INTEGER DEFAULT 0,  -- 输入 token：由 prompt 长度决定，可控
                tok_out       INTEGER DEFAULT 0,  -- 输出 token：单价通常比输入高，必须分开记
                tok_total     INTEGER DEFAULT 0,
                ai_fee        REAL    DEFAULT 0   -- 估算金额；单价未配置时恒为 0
            )
            """
        )

        # 老库补列，并把历史数据回填到 item_key，避免升级后出现空主键
        _ensure_columns(conn, "snapshot", {
            "item_key": "TEXT", "list_price": "REAL", "model_key": "TEXT", "shop": "TEXT",
            "selling_points": "TEXT", "promo_points": "TEXT",
        })
        _ensure_columns(conn, "product", {"model_key": "TEXT", "shop": "TEXT"})
        # 老库升级：补 token 四列。历史记录的 token 无法追溯，保持 0，
        # 报表里会用 ai_times 区分"有计量的调用"和"升级前的老记录"
        _ensure_columns(conn, "advice", {
            "tok_in": "INTEGER DEFAULT 0", "tok_out": "INTEGER DEFAULT 0",
            "tok_total": "INTEGER DEFAULT 0", "ai_fee": "REAL DEFAULT 0",
        })
        conn.execute("UPDATE snapshot SET item_key = title WHERE item_key IS NULL OR item_key = ''")
        # 老数据的 item_key 没有 @ 分隔，整段当型号、店铺置空，保证横向查询不会崩
        conn.execute("UPDATE snapshot SET model_key = item_key WHERE model_key IS NULL")
        conn.execute("UPDATE snapshot SET shop = '未知店铺' WHERE shop IS NULL")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_item_id ON snapshot(item_key, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_advice_item ON advice(item_key, id)")


def _split_key(item_key):
    """item_key 形如 "型号@店铺"。老数据没有 @，整段按型号处理"""
    model, _, shop = str(item_key or "").partition("@")
    return model, shop


def _row_to_snapshot(row):
    """把数据库行转换成与 main.py 一致的快照字典（JSON 列还原成 list）"""
    snapshot = dict(row)
    for field in ("reviews", "selling_points", "promo_points"):
        try:
            snapshot[field] = json.loads(snapshot.get(field) or "[]")
        except (TypeError, ValueError):
            # 历史脏数据不应该阻塞整个流程，退化成空列表
            snapshot[field] = []
    return snapshot


def save_snapshot(snapshot):
    """
    写入一条快照，返回自增 id（AI 建议要用它做外键）。
    item_key 缺失时退化为 title，防止老调用方写出空主键。
    """
    reviews = snapshot.get("reviews") or []
    selling_points = snapshot.get("selling_points") or []
    promo_points = snapshot.get("promo_points") or []
    item_key = snapshot.get("item_key") or snapshot.get("title") or "unknown-item"
    key_model, key_shop = _split_key(item_key)
    # 优先用识别到的完整店铺名（比归一化后的可读），缺失才退回主键里的
    model_key = snapshot.get("model_key") or key_model
    shop = snapshot.get("shop") or key_shop or "未知店铺"

    with closing(_connect()) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO snapshot (ts, item_key, model_key, shop, title, price, list_price, sales,
                                  positive_rate, ship_hours, reviews, negative_count,
                                  selling_points, promo_points)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now(),
                item_key,
                model_key,
                shop,
                snapshot.get("title", "未知商品"),
                float(snapshot["price"]),
                snapshot.get("list_price"),
                int(snapshot.get("sales") or 0),
                snapshot.get("positive_rate"),
                snapshot.get("ship_hours"),
                json.dumps(reviews, ensure_ascii=False),
                len(reviews),
                json.dumps(selling_points, ensure_ascii=False),
                json.dumps(promo_points, ensure_ascii=False),
            ),
        )
        return cursor.lastrowid


def save_product(item_key, alias=None, my_price=None, item_title=None):
    """
    新增或更新商品档案。调用方每次传完整值，语义是"保存设置"，不做增量合并。
    """
    now = _now()
    model_key, shop = _split_key(item_key)
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO product (item_key, model_key, shop, alias, my_price, item_title, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                model_key  = excluded.model_key,
                shop       = excluded.shop,
                alias      = excluded.alias,
                my_price   = excluded.my_price,
                item_title = COALESCE(excluded.item_title, product.item_title),
                updated_at = excluded.updated_at
            """,
            (item_key, model_key, shop, alias, my_price, item_title, now, now),
        )


def get_product(item_key):
    """取商品档案；不存在返回空字典（调用方按 .get 取值，不用判 None）"""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM product WHERE item_key = ?", (item_key,)).fetchone()
    return dict(row) if row else {}


def load_latest(item_key):
    """取某商品最近一条快照；没有记录返回 None（说明这是首次采集，需建立基线）"""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM snapshot WHERE item_key = ? ORDER BY id DESC LIMIT 1", (item_key,)
        ).fetchone()
    return _row_to_snapshot(row) if row else None


def load_history(item_key, limit=30):
    """取某商品最近 N 条快照，按时间正序返回（画曲线用）"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM snapshot WHERE item_key = ? ORDER BY id DESC LIMIT ?", (item_key, limit)
        ).fetchall()
    return [_row_to_snapshot(r) for r in reversed(rows)]


def list_products():
    """
    商品清单：商品档案 + 最新一条快照拼在一起，供下拉选择、对比矩阵、侧边栏统计使用。

    写法说明：用"最大 id"而不是"最大 ts"取最新一条。
    同一秒内多次写入时 ts 会重复，按 ts 取可能拿到旧的那条。
    """
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT s.item_key                     AS item_key,
                   s.model_key                    AS model_key,
                   s.shop                         AS shop,
                   COALESCE(p.alias, s.title)     AS alias,
                   p.my_price                     AS my_price,
                   s.title                        AS title,
                   s.price                        AS last_price,
                   s.list_price                   AS last_list_price,
                   s.sales                        AS last_sales,
                   s.positive_rate                AS last_rate,
                   s.ts                           AS last_ts,
                   (SELECT COUNT(*) FROM snapshot s2 WHERE s2.item_key = s.item_key) AS times
            FROM snapshot s
            LEFT JOIN product p ON p.item_key = s.item_key
            WHERE s.id = (SELECT MAX(id) FROM snapshot s3 WHERE s3.item_key = s.item_key)
            ORDER BY s.id DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def load_latest_by_model(model_key):
    """
    同款横向比价：同型号下每家店铺只取最新一条，按价格升序。

    这是"竞品比价"的核心查询——竞品不是一个固定链接，而是同款商品的其他卖家。
    """
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT s.*
            FROM snapshot s
            WHERE s.model_key = ?
              AND s.id = (SELECT MAX(s2.id) FROM snapshot s2
                          WHERE s2.model_key = s.model_key AND s2.shop = s.shop)
            ORDER BY s.price ASC
            """,
            (model_key,),
        ).fetchall()
    return [_row_to_snapshot(r) for r in rows]


def save_advice(snapshot_id, result):
    """
    把建议落库，和快照绑定。
    价值不在于"存下来"，而在于能复盘：上次竞品降价时系统建议了什么、执行了没有、效果如何。
    """
    summary = result.get("summary") or {}
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO advice (snapshot_id, item_key, ts, changes, advice, advice_source,
                                ai_cost, ai_error, tok_in, tok_out, tok_total, ai_fee)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot_id,
                summary.get("item_key") or "unknown-item",
                _now(),
                json.dumps(result.get("changes") or [], ensure_ascii=False),
                result.get("advice") or "",
                result.get("advice_source") or "",
                float(result.get("ai_cost") or 0),
                result.get("ai_error") or "",
                int(result.get("tok_in") or 0),
                int(result.get("tok_out") or 0),
                int(result.get("tok_total") or 0),
                float(result.get("ai_fee") or 0),
            ),
        )


def load_advices(item_key, limit=20):
    """取某商品最近的建议，按时间正序返回（日报按时间顺序排版更好读）"""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM advice WHERE item_key = ? ORDER BY id DESC LIMIT ?", (item_key, limit)
        ).fetchall()

    items = []
    for row in rows:
        item = dict(row)
        try:
            item["changes"] = json.loads(item.get("changes") or "[]")
        except (TypeError, ValueError):
            item["changes"] = []
        items.append(item)
    return list(reversed(items))


def delete_product(item_key):
    """删除一个商品的全部数据（档案 + 快照 + 建议），用于清理测试数据"""
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM advice WHERE item_key = ?", (item_key,))
        conn.execute("DELETE FROM snapshot WHERE item_key = ?", (item_key,))
        conn.execute("DELETE FROM product WHERE item_key = ?", (item_key,))


def should_alert(old_price, new_price, threshold_pct):
    """
    阈值判断：价格波动幅度超过阈值才告警。
    真实竞品每天会有几分钱的价格抖动，没有阈值会产生告警风暴（运营会直接把它关掉）。
    :return: (是否告警, 变化百分比)
    """
    if not old_price:
        return True, 0.0
    change_pct = round((new_price - old_price) / old_price * 100, 2)
    return abs(change_pct) >= threshold_pct, change_pct


def token_usage_summary(date_prefix=None):
    """
    Token 消耗汇总：默认统计今天全天，这是"每日运营报表"里成本那一栏的数据来源。

    为什么要把 ai_times 和 fallback_times 分开统计：
    降级的那几次没有消耗 token，但它是"服务可用性"的直接指标——
    只看总调用次数会掩盖故障，只看 token 会漏掉"今天有 3 次没走成 AI"这个事实。
    """
    ts_like = f"{date_prefix or _now()[:10]}%"
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*)                                  AS times,
                   SUM(advice_source LIKE 'AI%')             AS ai_times,
                   SUM(advice_source = '规则兜底')            AS fallback_times,
                   COALESCE(SUM(tok_in), 0)                  AS tok_in,
                   COALESCE(SUM(tok_out), 0)                 AS tok_out,
                   COALESCE(SUM(tok_total), 0)               AS tok_total,
                   COALESCE(SUM(ai_fee), 0)                  AS fee,
                   COALESCE(MAX(ai_cost), 0)                 AS max_cost
            FROM advice WHERE ts LIKE ?
            """,
            (ts_like,),
        ).fetchone()
    return dict(row)
