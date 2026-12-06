"""
演示数据注入：把「竞品降价 + 换促销话术」写进数据库，用于截图与讲解。

为什么要单独写脚本：
    演示需要在 10 秒内把「基线 → 变化 → AI 建议」整条链路跑出来，
    手动采集要三次，中间还会被护栏的 30 分钟限流拦住。

为什么注入完必须自己跑一遍 analyze_pair：
    直插数据库会绕过 web_app.commit_snapshot 里的
    should_alert → analyze_pair → save_advice 链路，
    结果就是「指标卡显示降了 200 元，下面却说无变化」——自相矛盾。
    所以这里显式补跑一次分析并落库，保证页面读到的是真实结论。

用法：
    python inject_demo.py          # 清掉演示店铺后重新注入，并生成一次 AI 建议
    python inject_demo.py --clean  # 只清演示数据，不注入
"""
import argparse
import sqlite3

import main
import storage

# 演示店铺的特征词：清理时按这个匹配，不会误删用户自己采集的真实数据
DEMO_KEYWORDS = ("华强北", "数码优品", "西羽")

# 演示用自家同款售价：6990 元，高于华强北降价后的 6599 元。
# 这样 AI 必须给出「不跟价」的动作，才能演示守毛利约束
MY_PRICE = 6990.0


def clean():
    """删掉演示店铺的全部数据，保证脚本可以反复执行（幂等）"""
    storage.init_db()
    deleted = []
    with sqlite3.connect(storage.DB_PATH) as conn:
        rows = conn.execute("SELECT DISTINCT item_key FROM snapshot").fetchall()
        for (item_key,) in rows:
            if any(word in (item_key or "") for word in DEMO_KEYWORDS):
                conn.execute("DELETE FROM snapshot WHERE item_key = ?", (item_key,))
                conn.execute("DELETE FROM advice WHERE item_key = ?", (item_key,))
                conn.execute("DELETE FROM product WHERE item_key = ?", (item_key,))
                deleted.append(item_key)
        conn.commit()
    return deleted


def pick_model_key():
    """从库里已有商品取一个型号作演示基准；库里为空就用固定型号"""
    for product in storage.list_products():
        if not any(word in (product["item_key"] or "") for word in DEMO_KEYWORDS):
            return main.split_item_key(product["item_key"])[0]
    return main.normalize_item_key("七彩虹RTX5060Ti 8G")


def push(item_key, title, price, list_price, sales, rate, ship,
         selling_points, promo_points, alias):
    """写一条快照 + 商品档案，返回快照 id（分析要用它做外键）"""
    snapshot_id = storage.save_snapshot({
        "item_key": item_key,
        "model_key": main.split_item_key(item_key)[0],
        "title": title,
        "price": price,
        "list_price": list_price,
        "sales": sales,
        "positive_rate": rate,
        "ship_hours": ship,
        "reviews": [],
        "selling_points": selling_points,
        "promo_points": promo_points,
    })
    storage.save_product(item_key, alias=alias, my_price=MY_PRICE, item_title=title)
    return snapshot_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="注入演示竞品数据")
    parser.add_argument("--clean", action="store_true", help="只清演示数据，不注入")
    args = parser.parse_args()

    removed = clean()
    print(f"① 已清理演示数据：{len(removed)} 个对象")
    if args.clean:
        raise SystemExit(0)

    model_key = pick_model_key()
    print(f"② 演示型号：{model_key}")

    hq_key = main.build_item_key(model_key, "华强北显卡专营店")
    qj_key = main.build_item_key(model_key, "数码优品旗舰店")
    xy_key = main.build_item_key(model_key, "西羽数码专营店")

    title = "显卡 RTX5060Ti 8G DDR7 游戏设计"

    # 基线轮：三家店的原始状态
    push(hq_key, title, 6799, 6999, 305, 97.5, 48,
         ["8G GDDR7 显存", "三风扇散热", "三年质保"], ["赠电源", "包邮"], "华强北显卡专营店")
    push(qj_key, title, 7199, 7399, 128, 98.6, 24,
         ["8G GDDR7 显存", "支持 4K 输出", "三年质保"], ["满3000减100"], "数码优品旗舰店")
    push(xy_key, title, 7799, 8299, 63, 99.0, 8,
         ["16G GDDR7 显存", "支持 4K 144Hz", "五年质保"], ["顺丰包邮", "晒图返10元"], "西羽数码专营店")

    # 变化轮：华强北降价 200，同时换了促销话术、升级了卖点
    # 三个维度同时变，才能在一次演示里覆盖「价格 / 促销 / 描述」
    latest_id = push(hq_key, title, 6599, 6999, 320, 97.2, 48,
                     ["8G GDDR7 显存", "三风扇散热", "双BIOS切换"], ["限时立减200", "赠8G内存条"], "华强北显卡专营店")
    print(f"③ 已写入 4 条快照（含 1 条降价变化）")

    history = storage.load_history(hq_key)
    if len(history) >= 2:
        result = main.analyze_pair(history[-2], history[-1], my_price=MY_PRICE)
        if result["advice"]:
            storage.save_advice(latest_id, result)
            print(f"④ 检测到 {len(result['changes'])} 项变化：")
            for item in result["changes"]:
                print(f"   - {item}")
            fee_text = f"，{result['ai_fee']:.4f} 元" if result.get("ai_fee") else ""
            print(f"⑤ AI 建议（{result['advice_source']}，{result['ai_cost']:.2f}s，"
                  f"token {result.get('tok_in', 0)}+{result.get('tok_out', 0)}"
                  f"={result.get('tok_total', 0)}{fee_text}）：")
            for line in result["advice"].splitlines():
                print(f"   {line}")
        else:
            print("④ 未检测到变化（历史数据不足两条）")

    print("⑥ 完成。刷新网页即可看到：价格走势 2 个点 · 三条运营建议 · 护栏状态")