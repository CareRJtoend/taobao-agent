"""
淘宝竞品监控 AI Agent —— Streamlit 控制台（表现层，单页双栏）

布局：
- 左栏（窄）：采集（粘贴文本 / 上传截图）+ 商品别名 + 自家售价 + 告警阈值
- 右栏（宽）：看板（商品切换 → 指标卡 → 变化/建议 → 价格走势 → 日报 → 对比矩阵）
- 侧边栏 ：系统配置、故障演练、模拟链路、数据管理

业务逻辑零重复：解析/校验/对比/AI 在 main.py，存档/历史/阈值/日报数据在 storage.py。

运行：& ".venv\\Scripts\\python.exe" -m streamlit run web_app.py
"""

import difflib
import io

import pandas as pd
import streamlit as st
from PIL import Image

import main
import storage
import guard

# altair 是 streamlit 的依赖，为防极端环境缺失，缺失时回退到 st.line_chart
try:
    import altair as alt
except ImportError:      # pragma: no cover
    alt = None

storage.init_db()

# 从 Streamlit Secrets 读取 API Key（云端部署用）：
#   - Streamlit Cloud：App settings → Secrets 里写 MONITOR_API_KEY="sk-xxx"
#   - 本地：可选在项目根建 .streamlit/secrets.toml（已被 .gitignore 屏蔽）
# 文件不存在时 st.secrets 会抛 FileNotFoundError，这里静默兜底为空串，
# 让下游 api_key or None 参数继续走 main.API_KEY（即环境变量 MONITOR_API_KEY）。
try:
    SECRETS_API_KEY = st.secrets.get("MONITOR_API_KEY", "") or ""
except (FileNotFoundError, KeyError):
    SECRETS_API_KEY = ""

FAIL_MODE_OPTIONS = {
    "正常": "",
    "网络不可达（自动降级）": "bad_url",
    "Key 无效（自动降级）": "bad_key",
    "请求超时（自动降级）": "timeout",
    "脏数据（快速失败）": "bad_data",
}

SAMPLE_TEXT = (
    "七彩虹 RTX5060Ti 8G 显卡 DDR7\n"
    "¥2999\n"
    "到手价 ¥2399\n"
    "已售 51\n"
    "好评率99%\n"
    "平均8小时发货\n"
    "太慢了，等了3天还没发货"
)

st.set_page_config(page_title="淘宝竞品监控 Agent", page_icon="🛒", layout="wide")


# ============================================================
# 一、工具函数
# ============================================================
def compress_image(uploaded_file, max_side=1600, quality=85):
    """压缩截图：视觉模型按像素计费，长边压到 1600 足够看清价格与标题，体积可降一个数量级"""
    image = Image.open(uploaded_file).convert("RGB")
    image.thumbnail((max_side, max_side))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def find_similar_product(title, products, current_key, threshold=0.82):
    """
    防重复建档：标题高度相似但主键不同，说明别名可能填错了，提示人去确认。
    没有这一步，运营会不小心把同一个商品建出两套历史，之后对比全部错位。
    """
    for item in products:
        if item.get("item_key") == current_key:
            continue
        ratio = difflib.SequenceMatcher(None, title or "", item.get("title") or "").ratio()
        if ratio >= threshold:
            return item
    return None


def render_metric_cards(current, previous):
    """
    四个指标卡。delta 颜色按"敌我关系"设：
    - 竞品涨价 / 发货变慢：对我们有利 → 默认（上涨显示绿色）
    - 竞品销量涨 / 好评率涨：对我们不利 → inverse（上涨显示红色）
    """
    c1, c2, c3, c4 = st.columns(4)

    price = current["price"]
    if previous:
        price_delta = price - previous["price"]
        pct = price_delta / previous["price"] * 100
        c1.metric("到手价", f"{price:g} 元", f"{price_delta:+g} 元（{pct:+.2f}%）")
    else:
        c1.metric("到手价", f"{price:g} 元", "基线")

    # 原价不参与告警，只用来算折扣力度，所以放 caption 而不是指标卡
    if current.get("list_price"):
        c1.caption(f"划线原价 {current['list_price']:g} 元 · {price / current['list_price'] * 10:.2f} 折")

    sales = current.get("sales") or 0
    prev_sales = (previous or {}).get("sales") or 0
    if previous:
        sales_delta = sales - prev_sales
        c2.metric("已售", f"{sales} 件",
                  f"{sales_delta:+d} 件" if sales_delta else None,
                  delta_color="inverse")
    else:
        c2.metric("已售", f"{sales} 件")

    rate = current.get("positive_rate")
    prev_rate = (previous or {}).get("positive_rate")
    if previous and rate is not None and prev_rate is not None:
        rate_delta = rate - prev_rate
        c3.metric("好评率", f"{rate:g}%",
                  f"{rate_delta:+.2f} pt" if abs(rate_delta) >= 0.005 else None,
                  delta_color="inverse")
    else:
        c3.metric("好评率", f"{rate:g}%" if rate is not None else "—")

    ship = current.get("ship_hours")
    prev_ship = (previous or {}).get("ship_hours")
    if previous and ship and prev_ship:
        ship_delta = ship - prev_ship
        # delta 传 None 才不画箭头；传 "+0" 会显示一个朝上的绿箭头，看起来像发货变慢了
        c4.metric("平均发货", f"{ship} 小时", f"{ship_delta:+d} 小时" if ship_delta else None)
    else:
        c4.metric("平均发货", f"{ship} 小时" if ship else "—")


def render_my_price_line(current, my_price):
    """自家价对比单独一行：它是"建议能不能落地"的边界，塞进指标卡会挤"""
    if not my_price:
        st.caption("💡 未设置自家同款售价，AI 只能给通用动作。在下方「商品设置」里补上，建议才会守毛利。")
        return

    gap = current["price"] - my_price
    if gap < 0:
        st.caption(f"💡 自家售价 {my_price:g} 元 · 竞品低 {abs(gap):g} 元"
                   f"（{abs(gap) / my_price * 100:.1f}%）→ **价格劣势**")
    elif gap > 0:
        st.caption(f"💡 自家售价 {my_price:g} 元 · 竞品高 {gap:g} 元"
                   f"（{gap / my_price * 100:.1f}%）→ **价格优势**")
    else:
        st.caption(f"💡 自家售价 {my_price:g} 元 · 与竞品持平")


def render_change_and_advice(result):
    """变化明细 + AI 建议并排，避免上下堆叠把页面拉长"""
    left, right = st.columns([1, 1.3], gap="large")

    with left:
        st.markdown("**🔍 本次检测到的变化**")
        if not result["changes"]:
            st.success("价格、销量、口碑均无变化，本次不告警。")
        for item in result["changes"]:
            st.markdown(f"- {item}")

    with right:
        fee_text = f" · ≈{result['ai_fee']:.4f} 元" if result.get("ai_fee") else ""
        st.markdown(
            f"**🧠 应对建议** · {result['advice_source']} · {result['ai_cost']:.2f}s · "
            f"{result.get('tok_total') or 0} tokens{fee_text}"
        )
        if result["ai_error"]:
            st.warning(f"AI 调用失败，已自动降级为规则引擎，告警未中断。\n\n{result['ai_error']}")
        st.info(result["advice"])
        with st.expander("复制建议文本"):
            st.code(result["advice"], language=None)


def result_from_advice(advice):
    """
    把库里存着的建议记录还原成渲染所需的字典。

    为什么要这一步：session_state 只活在当前会话，页面一刷新就没了；
    建议已经落库，就应该能重新展示，而不是让人以为"这次没分析"。
    """
    return {
        "changes": advice.get("changes") or [],
        "advice": advice.get("advice") or "",
        "advice_source": advice.get("advice_source") or "",
        "ai_cost": float(advice.get("ai_cost") or 0),
        "ai_error": advice.get("ai_error") or "",
        "tok_in": int(advice.get("tok_in") or 0),
        "tok_out": int(advice.get("tok_out") or 0),
        "tok_total": int(advice.get("tok_total") or 0),
        "ai_fee": float(advice.get("ai_fee") or 0),
        "summary": {},
    }


def render_price_chart(history):
    """价格走势：zero=False 是关键，否则 2399→2599 会被 0 基线压成一条直线"""
    if len(history) < 2:
        st.caption("目前只有 1 个数据点，再采集一次即可看到价格走势。")
        return

    df = pd.DataFrame(history)[["ts", "price", "list_price"]]
    df = df.rename(columns={"ts": "采集时间", "price": "到手价", "list_price": "划线原价"})
    df["采集时间"] = pd.to_datetime(df["采集时间"])

    if alt is None:
        st.line_chart(df.set_index("采集时间")["到手价"], height=240)
        return

    # 到手价与划线原价两条线：折扣是不是"假降价"，一眼就能看出来
    long_df = df.melt("采集时间", var_name="价格类型", value_name="价格").dropna()
    chart = (
        alt.Chart(long_df)
        .mark_line(point=True, strokeWidth=2)
        .encode(
            x=alt.X("采集时间:T", title=None),
            y=alt.Y("价格:Q", title="价格（元）", scale=alt.Scale(zero=False)),
            color=alt.Color("价格类型:N", title=None),
            tooltip=["采集时间:T", "价格类型:N", "价格:Q"],
        )
        .properties(height=240)
    )
    st.altair_chart(chart)


def render_history_table(history):
    """历史采集记录，并支持导出 CSV（运营可以直接拿去对账）"""
    df = pd.DataFrame(history)[["ts", "price", "list_price", "sales", "positive_rate", "ship_hours"]]
    df = df.rename(columns={
        "ts": "采集时间", "price": "到手价", "list_price": "划线原价",
        "sales": "已售", "positive_rate": "好评率%", "ship_hours": "发货小时",
    })
    st.dataframe(df, hide_index=True)
    st.download_button(
        "⬇️ 导出 CSV",
        data=df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{history[-1].get('item_key') or 'product'}_snapshots.csv",
        mime="text/csv",
    )


def render_price_matrix(model_key, my_price):
    """
    同款横向比价：每家店铺一行，按到手价升序。

    和上面的价格走势图是两个维度：
    - 走势图 = 同一家店随时间怎么变（纵向）
    - 比价表 = 同一时刻几家店谁便宜（横向）
    """
    rows = storage.load_latest_by_model(model_key)
    if len(rows) < 2:
        if my_price:
            st.caption("目前只采集了 1 家店铺。再传一张同款的其他店铺截图，这里就会出现横向比价。")
        else:
            st.caption("同款至少采集 2 家店铺，并在「商品设置」填上自家售价，这里会出现横向比价。")
        return

    table = []
    for row in rows:
        price = float(row.get("price") or 0)
        list_price = row.get("list_price")
        item = {
            "店铺": row.get("shop") or "未知店铺",
            "到手价": price,
            "划线原价": f"{float(list_price):g}" if list_price else "—",
            "折扣": f"{price / float(list_price) * 10:.2f} 折" if list_price and float(list_price) > price else "—",
            "已售": row.get("sales") or 0,
            "好评率": f"{float(row['positive_rate']):g}%" if row.get("positive_rate") is not None else "—",
            "发货": f"{row.get('ship_hours')} 小时" if row.get("ship_hours") else "—",
            "最近采集": row.get("ts", "")[5:16],
        }
        if my_price:
            gap = price - float(my_price)
            item["vs 自家"] = f"{gap:+g} 元（{gap / float(my_price) * 100:+.2f}%）"
        table.append(item)

    df = pd.DataFrame(table)
    cheapest = min(item["到手价"] for item in table)
    st.dataframe(
        df.style.apply(
            lambda col: ["background-color: rgba(46,160,67,0.22)" if v == cheapest else "" for v in col],
            subset=["到手价"],
        ),
        hide_index=True,
        use_container_width=True,
    )
    st.caption(f"共 {len(table)} 家店铺在售 · 最低价 {cheapest:g} 元（已高亮）"
               + (f" · 自家 {float(my_price):g} 元" if my_price else ""))


def render_sim_result(result):
    """模拟链路演练的精简结果，只占右侧一个折叠区，不挤占真实商品看板"""
    if result.get("error"):
        st.error(f"数据校验未通过，本次不告警：{result['error']}")
        return
    if not result["changes"]:
        st.success("未检测到价格或评价变化，本次无需告警。")
        return

    c1, c2, c3 = st.columns(3)
    c1.metric("模拟价差", f"{result['summary']['price_diff']:+g} 元")
    c2.metric("新增差评", f"{result['summary']['negative_count']} 条")
    c3.metric("分析链路", "规则兜底" if result["ai_error"] else "AI 大模型")
    st.info(result["advice"])
    if result["ai_error"]:
        st.warning(result["ai_error"])


def commit_snapshot(snapshot, item_key, alias, my_price, threshold, api_key_input, model):
    """
    入库 → 阈值判断 → AI 分析 → 建议落库。

    顺序不能变：先取上一条（否则读到刚写的这条，永远没有对比对象），
    再写快照（拿到 snapshot_id），最后写建议（建议要挂在快照上）。
    """
    previous = storage.load_latest(item_key)
    snapshot["item_key"] = item_key

    # 采集风险护栏：限流 / 去重 / 自动暂停，任一不过就直接拒收，绝不写库
    allowed, guard_code, guard_msg = guard.check(item_key, snapshot)
    if not allowed:
        st.session_state["notice"] = f"🛑 已拦截：{guard_msg}"
        return

    snapshot_id = storage.save_snapshot(snapshot)
    guard.record_success(item_key, snapshot)

    # 这一轮没填自家价时，沿用档案里的旧值，避免把已配置的成本覆盖成空
    existing = storage.get_product(item_key) or {}
    effective_my_price = my_price or existing.get("my_price")
    storage.save_product(
        item_key,
        alias=alias or existing.get("alias") or snapshot["title"][:30],
        my_price=effective_my_price,
        item_title=snapshot["title"],
    )

    st.session_state["active_key"] = item_key
    st.session_state["last_result"] = None
    st.session_state["notice"] = ""

    if previous is None:
        st.session_state["notice"] = f"✅ 已建立「{alias or item_key}」的监控基线，下次采集同一商品即可自动对比。"
        return

    need_alert, change_pct = storage.should_alert(previous["price"], snapshot["price"], threshold)
    if not need_alert:
        st.session_state["notice"] = (
            f"本次到手价波动 {change_pct:+.2f}% 未超过阈值 {threshold:g}%，已记录但不告警。"
        )
        return

    with st.spinner("AI 运营总监分析中……"):
        result = main.analyze_pair(
            previous, snapshot,
            api_key=api_key_input or None, model=model, my_price=effective_my_price,
        )
    st.session_state["last_result"] = result
    storage.save_advice(snapshot_id, result)      # 日报与复盘都靠这条记录


# ============================================================
# 二、侧边栏：配置 + 故障演练 + 模拟链路 + 数据管理
# ============================================================
with st.sidebar:
    st.header("⚙️ 系统配置")
    api_key_input = st.text_input(
        "API Key（留空则使用 Secrets 中配置的 Key）",
        type="password",
        placeholder="已在 Secrets 中配置 ✅" if SECRETS_API_KEY else "sk-...",
    )
    # 用户没手输 → 用 Secrets 兜底；两者都空则保持空串，
    # 交给 main.analyze_pair 内部的 `api_key or API_KEY` 走环境变量
    if not api_key_input:
        api_key_input = SECRETS_API_KEY
    model = st.selectbox("建议模型", [
        "deepseek-ai/DeepSeek-V3",
        "Qwen/Qwen2.5-72B-Instruct",
        "THUDM/GLM-4-9B-0414",
    ])
    vision_model = st.text_input("读图模型（需支持图片输入）", value=main.VISION_MODEL,
                                 help="截图解析用，硅基流动需选 VL 系列视觉模型")

    st.divider()
    fail_label = st.selectbox("故障演练", list(FAIL_MODE_OPTIONS.keys()),
                              help="外部依赖故障走降级（告警照发），脏数据走快速失败（不告警）")

    st.divider()
    st.caption("🧪 模拟链路演练")
    # 模拟数据是 199 → 179，填 189 就能演示"竞品已低于自家价 → 不跟价"
    sim_my_price = st.number_input(
        "模拟用自家售价（选填）", min_value=0.0, value=0.0, step=10.0,
        help="填了才会触发守毛利约束。建议填 189 观察建议是否变成「不跟价」",
    )
    if st.button("跑一次模拟数据", use_container_width=True):
        main.FAIL_MODE = FAIL_MODE_OPTIONS[fail_label]
        main._fetch_counter = 0
        try:
            with st.spinner("模拟抓取 + AI 分析中……"):
                st.session_state["sim_result"] = main.run_once(
                    api_key=api_key_input or None, model=model,
                    my_price=sim_my_price or None,
                )
        except ValueError as data_error:
            st.session_state["sim_result"] = {"error": str(data_error)}

    products_all = storage.list_products()
    st.caption(f"📦 已存档 {sum(p['times'] for p in products_all)} 条快照 / {len(products_all)} 个商品")

    with st.expander("🗑️ 数据管理"):
        st.caption("清理测试数据用。正式使用前建议先导出 CSV 备份。")
        if st.button("清空所有监控数据", use_container_width=True):
            for item in storage.list_products():
                storage.delete_product(item["item_key"])
            for key in ("active_key", "last_result", "notice", "pending", "error", "dup_hint"):
                st.session_state[key] = None
            st.rerun()


# ============================================================
# 三、页面头部
# ============================================================
st.title("🛒 淘宝竞品监控 Agent")
st.caption("采集 → 校验 → 存档 → 差异识别 → AI 运营建议；AI 不可用时自动降级为规则引擎，告警不中断")

if FAIL_MODE_OPTIONS[fail_label]:
    st.warning(f"⚠️ 当前处于故障演练模式：{fail_label}，AI 调用会被刻意打断，仅用于演示降级行为。")

left_col, right_col = st.columns([0.95, 2.05], gap="large")


# ============================================================
# 四、左栏：采集
# ============================================================
with left_col:
    st.markdown("#### ① 采集竞品数据")

    source = st.radio("数据来源", ["📋 粘贴文本", "🖼️ 上传截图"],
                      horizontal=True, label_visibility="collapsed")

    product_text = ""
    uploaded = None

    if source == "📋 粘贴文本":
        product_text = st.text_area(
            "商品页文本", height=210, placeholder=SAMPLE_TEXT,
            label_visibility="collapsed",
            help="打开商品详情页 → Ctrl+A → Ctrl+C → 粘贴到这里",
        )
    else:
        uploaded = st.file_uploader(
            "商品页截图", type=["png", "jpg", "jpeg", "webp"], label_visibility="collapsed",
            help="截取包含标题、价格、已售、好评率的区域，越清晰识别越准",
        )
        if uploaded:
            st.image(uploaded, caption="待解析截图", width=280)
        st.caption("⚠️ 截图必须包含 **¥ 金额** 那一行（通常在主图下方）。只有主图和标题的截图无法解析。")

    st.markdown("#### ② 归属与基准")
    # 已监控的型号：同款换店时直接选，避免手打导致归一化结果不一致、横向比价聚不起来
    existing_models = sorted({
        p.get("model_key") for p in storage.list_products() if p.get("model_key")
    })
    model_choice = st.selectbox(
        "商品型号（用于聚合同款）", ["＋ 新建型号"] + existing_models,
        help="同一款商品的不同店铺必须归到同一个型号；已有同款时直接选，不要重新输入",
    )
    if model_choice == "＋ 新建型号":
        alias_input = st.text_input(
            "新型号名称", placeholder="如：七彩虹 RTX5060Ti 16G",
            help="填短型号即可，不用复制完整标题。留空则会自动从标题剥离营销词生成",
        )
    else:
        alias_input = model_choice

    shop_input = st.text_input(
        "店铺名（选填）", placeholder="如：某某数码专营店",
        help="上传截图后 AI 会自动识别；识别不到再手填。留空记为「未知店铺」",
    )
    my_price_input = st.number_input(
        "自家同款售价（元，选填）", min_value=0.0, value=0.0, step=1.0, format="%.2f",
        help="填了它，AI 才会给出守住毛利的动作，而不是无脑'跟价'；留 0 表示沿用档案里已存的值",
    )

    threshold = st.slider("价格告警阈值（%）", 0.0, 20.0, 1.0, 0.5,
                          help="波动小于该比例时只记录不告警，避免几分钱抖动造成告警风暴")
    # 存一份到 session_state：右栏"未达阈值"的提示要显示真实阈值，
    # 否则滑块拖到 5% 页面上还是写着 1.0%，自相矛盾
    st.session_state["alert_threshold"] = threshold

    submitted = st.button("📥 解析并监控", type="primary", use_container_width=True)

    if submitted:
        st.session_state["pending"] = None
        st.session_state["error"] = ""
        st.session_state["notice"] = ""
        st.session_state["dup_hint"] = ""
        try:
            if source == "📋 粘贴文本":
                snapshot = main.parse_product_text(product_text)
                main.validate_snapshot(snapshot, stage="真实商品")
            else:
                if uploaded is None:
                    raise ValueError("请先上传一张商品页截图")
                with st.spinner("视觉模型正在读取截图……"):
                    snapshot = main.extract_snapshot_from_image(
                        compress_image(uploaded),
                        api_key=api_key_input or None,
                        model=vision_model,
                    )
                main.validate_snapshot(snapshot, stage="图片识别")

            item_key = main.build_item_key(
                alias_input or snapshot.get("model") or snapshot["title"],
                shop_input or snapshot.get("shop") or "未知店铺",
            )
            snapshot["item_key"] = item_key
            snapshot["model_key"] = main.split_item_key(item_key)[0]

            similar = find_similar_product(snapshot["title"], storage.list_products(), item_key)
            if similar:
                st.session_state["dup_hint"] = (
                    f"⚠️ 该商品与已有对象「{similar['alias']}」标题高度相似。"
                    f"如果其实是同一个商品，请把别名填成 `{similar['item_key']}` 再提交，"
                    f"否则会建出第二套历史。"
                )
        except Exception as err:
            # 解析/校验失败属于致命错误：不写库、不告警，把问题直接暴露给使用者
            st.session_state["error"] = f"{type(err).__name__}: {err}"
        else:
            if source == "🖼️ 上传截图":
                # 图片识别有误差，必须人工核对后再入库，避免一次错识别污染整条曲线
                st.session_state["pending"] = {
                    "snapshot": snapshot, "item_key": item_key,
                    "alias": alias_input, "my_price": my_price_input,
                }
            else:
                commit_snapshot(snapshot, item_key, alias_input, my_price_input,
                                threshold, api_key_input, model)

    if st.session_state.get("error"):
        st.error(f"❌ 解析/校验失败，本次不写库、不告警：{st.session_state['error']}")

    pending = st.session_state.get("pending")
    if pending:
        st.markdown("**🔎 识别结果（请核对后入库）**")
        st.json(pending["snapshot"])
        st.caption(f"将归入商品：`{pending['item_key']}`")
        confirm_col, drop_col = st.columns(2)
        if confirm_col.button("✅ 确认入库", type="primary", use_container_width=True):
            commit_snapshot(pending["snapshot"], pending["item_key"], pending["alias"],
                            pending["my_price"], threshold, api_key_input, model)
            st.session_state["pending"] = None
            st.rerun()
        if drop_col.button("✖ 丢弃", use_container_width=True):
            st.session_state["pending"] = None
            st.rerun()

    if st.session_state.get("dup_hint"):
        st.warning(st.session_state["dup_hint"])
    if st.session_state.get("notice"):
        st.success(st.session_state["notice"])


# ============================================================
# 五、右栏：看板
# ============================================================
with right_col:
    if st.session_state.get("sim_result"):
        with st.expander("🧪 模拟链路演练结果（不写入数据库）", expanded=True):
            render_sim_result(st.session_state["sim_result"])
            if st.button("清除演练结果", key="clear_sim"):
                st.session_state["sim_result"] = None
                st.rerun()

    products = storage.list_products()
    if not products:
        st.info("左栏录入第一条竞品数据后，这里会出现指标卡、AI 建议与价格走势。")
        st.stop()

    keys = [p["item_key"] for p in products]
    labels = {p["item_key"]: (p["alias"] or p["title"]) for p in products}

    active = st.session_state.get("active_key")
    if active not in keys:
        active = keys[0]
        st.session_state["active_key"] = active

    head_left, head_right = st.columns([2, 1])
    picked = head_left.selectbox(
        "查看商品", keys, index=keys.index(active),
        format_func=lambda key: labels.get(key, key),
        label_visibility="collapsed",
    )
    head_right.caption(f"共 {len(keys)} 个监控对象")

    # 全局总览放在商品切换下方：它是"我监控了什么、价差多大"的答案，属于第一层级信息。
    # 但用折叠而不是展开——展开会挤压单商品看板，而看板才是每天真正要看的东西。
    prices = [p["last_price"] for p in products if p.get("last_price")]
    overview_text = (
        f"{len(products)} 个商品 · 到手价 {min(prices):g}~{max(prices):g} 元"
        if prices else f"{len(products)} 个商品"
    )
    with st.expander(f"📊 全量竞品对比（{overview_text}）"):
        rows = []
        for p in products:
            model = p.get("model_key") or "未知型号"
            shop = p.get("shop") or "未知店铺"
            rows.append({
                "商品": f"{model} @ {shop}",
                "型号": model,
                "店铺": shop,
                "到手价": p.get("last_price"),
                "划线原价": p.get("last_list_price"),
                "自家价": p.get("my_price"),
                "销量": p.get("last_sales"),
                "好评率%": p.get("last_rate"),
                "采集次数": p.get("times"),
                "最后采集": p.get("last_ts"),
            })
        matrix = pd.DataFrame(rows)
        st.dataframe(matrix.drop(columns=["商品"]), hide_index=True, use_container_width=True)

        # 同一型号有多家店时提示一下，避免"明明采了两家却没聚起来"的困惑
        model_counts = matrix["型号"].value_counts()
        if len(model_counts) == len(matrix) and len(matrix) > 1:
            st.caption("⚠️ 当前每个商品都是独立型号，没有可横向对比的同款。"
                       "换店采集时请在左栏下拉里选择**已存在的型号**。")

        if alt is not None and len(matrix) > 1:
            bar_df = matrix.dropna(subset=["到手价"])
            if not bar_df.empty:
                bar = (
                    alt.Chart(bar_df)
                    .mark_bar()
                    .encode(
                        x=alt.X("到手价:Q", title="到手价（元）"),
                        y=alt.Y("商品:N", sort="-x", title=None),
                        tooltip=["商品:N", "到手价:Q", "自家价:Q"],
                    )
                    .properties(height=max(140, 44 * len(bar_df)))
                )
                st.altair_chart(bar)

    if picked != active:
        # 切换对象只看历史，不带出上一个商品的分析结果
        st.session_state["active_key"] = picked
        st.session_state["last_result"] = None
        st.session_state["notice"] = ""
        st.session_state["dup_hint"] = ""
        active = picked

    product = storage.get_product(active) or {}
    history = storage.load_history(active)
    advices = storage.load_advices(active)
    current = history[-1]
    previous = history[-2] if len(history) > 1 else None
    my_price = product.get("my_price")

    render_metric_cards(current, previous)
    render_my_price_line(current, my_price)

    guard_state = guard.status(active)
    if guard_state["paused"]:
        st.error(f"⏸️ 该商品连续失败 {guard_state['fail_streak']} 次已自动暂停采集，"
                 f"{guard_state['paused_until']} 后恢复")
    elif guard_state["minutes_since"] is not None:
        st.caption(
            f"🛡️ 采集护栏｜距上次采集 {guard_state['minutes_since']:.0f} 分钟 · "
            f"限流 {guard.MIN_INTERVAL_MINUTES} 分钟/次 · "
            f"连续失败 {guard_state['fail_streak']}/{guard.MAX_FAIL_STREAK} 次自动暂停"
        )
    else:
        # 该对象还没走过护栏通道（例如演示数据是直接写库的）。
        # 这里必须显示"已就绪"，否则页面看起来像没接护栏——截图时会被问住。
        st.caption(
            f"🛡️ 采集护栏已就绪｜限流 {guard.MIN_INTERVAL_MINUTES} 分钟/次 · "
            f"连续失败 {guard.MAX_FAIL_STREAK} 次自动暂停 · 内容指纹去重开启"
            f"（该对象尚未经过护栏通道，从左侧提交一次后开始计时）"
        )
    st.divider()

    last_result = st.session_state.get("last_result")
    if last_result and last_result["summary"].get("item_key") == active:
        render_change_and_advice(last_result)
    elif advices:
        # 本次没有触发新的 AI 调用，但历史上有建议：读回来展示，避免"看起来什么都没发生"
        st.caption(f"以下为最近一次已存档建议（{advices[-1]['ts']}），本次未触发新的分析")
        render_change_and_advice(result_from_advice(advices[-1]))
    elif previous is None:
        st.info("✅ 已建立基线，再采集一次同一商品即可生成对比与 AI 建议。")
    else:
        # 走到这里说明本次已入库但没触发 AI（价格波动小于阈值）。
        # 不能直接写"无变化"——指标卡可能明明显示降了 200 元，
        # 只是没过阈值，说"无变化"就是自相矛盾，面试时一戳就破。
        diff_changes, _ = main.compare_data(previous, current)
        if diff_changes:
            st.warning(
                f"本次检测到 {len(diff_changes)} 项变化，但未达到自动告警条件"
                f"（价格阈值 {st.session_state.get('alert_threshold', 1.0):g}%）：\n\n- "
                + "\n- ".join(diff_changes)
            )
        else:
            st.info("本次与前一次采集完全一致，已记录，无需处理。")

        if st.button("🧠 立即生成 AI 运营建议", key=f"force_{active}"):
            with st.spinner("AI 运营总监分析中……"):
                forced = main.analyze_pair(
                    previous, current,
                    api_key=api_key_input or None,
                    model=model,
                    my_price=my_price,
                )
            st.session_state["last_result"] = forced
            if forced.get("advice"):
                storage.save_advice(current["id"], forced)
            st.rerun()

    st.divider()
    st.markdown(f"**📊 同款横向比价**（型号 `{main.split_item_key(active)[0]}`）")
    render_price_matrix(main.split_item_key(active)[0], my_price)

    st.divider()
    st.markdown("**📈 价格走势**")
    render_price_chart(history)

    with st.expander("⚙️ 商品设置（别名 / 自家售价）"):
        new_alias = st.text_input("展示别名", value=product.get("alias") or "", key=f"alias_{active}")
        new_my_price = st.number_input(
            "自家同款售价（元，0 表示未填）",
            value=float(my_price or 0), step=1.0, format="%.2f", key=f"myprice_{active}",
        )
        st.caption(f"监控主键：`{active}`（由别名归一化生成，标题怎么变都不会影响它）")
        if st.button("保存设置", key=f"save_{active}"):
            storage.save_product(
                active,
                alias=new_alias or product.get("alias") or active,
                my_price=new_my_price or None,
                item_title=product.get("item_title"),
            )
            st.success("已保存，重新采集后 AI 会按新的自家售价给建议。")
            st.rerun()

    with st.expander("📄 监控日报（可直接发运营群）"):
        report = main.build_markdown_report(active, product, history, advices)
        st.download_button(
            "⬇️ 下载 Markdown 日报",
            data=report.encode("utf-8"),
            file_name=f"竞品日报_{active[:16]}.md",
            mime="text/markdown",
        )
        st.markdown(report)

    with st.expander(f"历史采集记录（{len(history)} 条）"):
        render_history_table(history)

    with st.expander(f"🧾 历史建议（{len(advices)} 条，含降级记录）"):
        if advices:
            st.dataframe(
                pd.DataFrame([{
                    "时间": item["ts"],
                    "来源": item.get("advice_source"),
                    "耗时(s)": round(float(item.get("ai_cost") or 0), 2),
                    "Token": int(item.get("tok_total") or 0),
                    "费用(元)": round(float(item.get("ai_fee") or 0), 6),
                    "建议": " / ".join((item.get("advice") or "").splitlines()),
                    "错误": item.get("ai_error") or "",
                } for item in reversed(advices)]),
                hide_index=True,
            )
        else:
            st.caption("还没有产生过建议。")

    with st.expander("💰 今日 AI 调用与 Token 消耗"):
        usage = storage.token_usage_summary()
        u1, u2, u3, u4, u5 = st.columns(5)
        u1.metric("调用次数", usage.get("times") or 0)
        u2.metric("走 AI 成功", usage.get("ai_times") or 0)
        u3.metric("降级次数", usage.get("fallback_times") or 0,
                  help="降级不消耗 token，但代表当天有调用没走通")
        u4.metric("Token 合计", usage.get("tok_total") or 0,
                  f"入 {usage.get('tok_in') or 0} / 出 {usage.get('tok_out') or 0}")
        fee = float(usage.get("fee") or 0)
        u5.metric("估算费用", f"{fee:.4f} 元" if fee else "未配置单价")
        st.caption("口径：仅统计 advice 表当天记录，即「竞品分析」这一类调用；"
                   "图片解析等未落库的调用不计入。单价需在 main.TOKEN_PRICE_PER_1K 配置。")

    with st.expander("查看原始数据（JSON）"):
        st.json({"latest": current, "baseline": previous})