"""
调度层：APScheduler 驱动的定时任务（独立进程，与 web_app 并行运行）

三个 job：
1. 采集超时提醒：每 10 分钟检查，哪些竞品超过 6 小时没更新 → 提醒运营去采集
2. 链路自检：每 2 小时跑一次完整流程，证明"定时 → 解析 → 对比 → 建议"链路是通的
3. 每日日报：每天 18:00 导出全部商品的 Markdown 日报

为什么不是"定时爬虫"：淘宝商品页有 mtop 签名 + 设备指纹风控，爬虫方案存活周期极短，
且存在合规风险。这里把"定时"做在调度层，把"取数"做成可替换接口——
生产环境换成官方 API / 服务商接口时，调度层一行都不用改。

运行：& ".venv\\Scripts\\python.exe" scheduler.py（窗口保持打开）
"""

import logging
from datetime import datetime
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler

import main
import storage

STALE_HOURS = 6                 # 超过 6 小时未采集则告警；演示时可临时改为 0.01
HEARTBEAT_HOURS = 2             # 链路自检间隔
REPORT_HOUR = 18                # 每天几点出日报
REPORT_DIR = Path(__file__).parent / "reports"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("scheduler")

# APScheduler 自身的 INFO 日志太吵，会淹没业务输出；只保留 WARNING 以上
logging.getLogger("apscheduler").setLevel(logging.WARNING)


def check_stale():
    """采集超时提醒：监控的价值取决于数据新鲜度"""
    products = storage.list_products()
    if not products:
        log.info("暂无监控对象，跳过超时检查")
        return

    now = datetime.now()
    stale = []
    for item in products:
        name = item.get("alias") or item.get("item_key")
        last_ts = item.get("last_ts")
        if not last_ts:
            stale.append((name, None))
            continue
        gap = (now - datetime.strptime(last_ts, storage.TS_FORMAT)).total_seconds() / 3600
        if gap >= STALE_HOURS:
            stale.append((name, gap))

    if not stale:
        log.info("超时检查通过：%d 个对象均在 %g 小时内更新", len(products), STALE_HOURS)
        return

    for name, gap in stale:
        if gap is None:
            log.warning("[待采集] %s 尚未采集过，监控未建立基线", name)
        else:
            log.warning("[已超时] %s 已 %.1f 小时未采集（阈值 %g 小时）", name, gap, STALE_HOURS)
    log.warning("共 %d 个对象需要人工补采，这是「合规取数」的代价，也是调度存在的意义", len(stale))


def heartbeat():
    """链路自检：完整跑一次 解析 → 对比 → 建议，证明调度不是摆设"""
    main._fetch_counter = 0
    try:
        result = main.run_once()
        log.info(
            "链路自检完成：变化 %d 项 / 建议来源 %s / 耗时 %.2fs",
            len(result["changes"]), result["advice_source"], result["ai_cost"],
        )
    except Exception as exc:
        # 调度进程不能因为一次失败就退出
        log.error("链路自检失败：%s: %s", type(exc).__name__, exc)


def daily_report():
    """定时产出可交付物：老板不看网页，看群里的日报"""
    REPORT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d")
    count = 0
    for item in storage.list_products():
        key = item["item_key"]
        report = main.build_markdown_report(
            key,
            storage.get_product(key),
            storage.load_history(key),
            storage.load_advices(key),
        )
        (REPORT_DIR / f"{stamp}_{key[:20]}.md").write_text(report, encoding="utf-8")
        count += 1
    log.info("日报已导出 %d 份 → %s", count, REPORT_DIR)


if __name__ == "__main__":
    scheduler = BlockingScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(check_stale, "interval", minutes=10, next_run_time=datetime.now())
    # 演示期先关掉：每 2 小时会真实调一次大模型，产生费用；要截"链路自检"日志时再打开
    # scheduler.add_job(heartbeat, "interval", hours=HEARTBEAT_HOURS)
    scheduler.add_job(daily_report, "cron", hour=REPORT_HOUR, minute=0)

    log.info("调度器启动：超时检查 10min / 链路自检 %dh / 日报每日 %d:00",
             HEARTBEAT_HOURS, REPORT_HOUR)
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("调度器已停止")