"""
淘宝竞品监控 AI Agent —— 核心业务层

职责边界：本文件只负责"数据 → 结论"，不关心怎么展示，也不直接碰数据库。
    CLI  → main() 自己调用，命令行输出
    Web  → web_app.py 调用同一批函数，Streamlit 渲染
    存储 → 交给 storage.py，本文件对外只输出 dict

取数入口（两条路，出口结构完全一致，下游无需区分来源）：
1. parse_product_text()          文本：商品页 Ctrl+A 复制内容，正则结构化
2. extract_snapshot_from_image() 截图：视觉大模型结构化，返回 JSON

核心能力：
1. validate_snapshot()  ：完整性校验，脏数据快速失败（退出码 1）
2. compare_data()       ：到手价/折扣/销量/好评率/发货时效/评价 多维对比
3. analyze_with_ai()    ：运营总监人格给 2 条可执行建议，自家价是硬约束
4. fallback_advice()    ：AI 不可用时规则兜底，守同一条毛利边界
5. analyze_pair()       ：编排层，CLI 与 Web 共用同一套对比 + 建议逻辑
6. build_markdown_report()：生成可直接发群的监控日报

依赖：openai（兼容 OpenAI 协议）、json、re、time、sys、traceback、base64、datetime
"""

import base64
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime

from openai import OpenAI

# ============================================================
# 一、配置区（换成你自己的 Key / 地址 / 模型）
# ============================================================
# API Key 从环境变量 MONITOR_API_KEY 读取，禁止再写死到代码里。
# 留空时下方 main() 的 "sk-" not in API_KEY 判断会命中，自动走「规则兜底模式」。
#   本地 PowerShell： $env:MONITOR_API_KEY = "sk-xxx"  然后再 streamlit run
#   Streamlit Cloud：写在 st.secrets 的 MONITOR_API_KEY，由 web_app.py 读出后
#                    通过 analyze_pair(api_key=...) 参数显式传进来
API_KEY = os.environ.get("MONITOR_API_KEY", "")
BASE_URL = "https://api.siliconflow.cn/v1"        # 硅基流动 OpenAI 兼容网关
MODEL = "deepseek-ai/DeepSeek-V3"                 # 硅基流动文本模型；换供应商需同步改 web_app 下拉

# 每 1K token 单价（元）。大模型按 token 计费，输入与输出单价通常不同（输出更贵），
# 所以这里存的是 (输入, 输出) 二元组。
# 填 0 表示"尚未拿到报价"——此时系统只统计 token 用量，不换算金额，
# 目的是绝不往日报里写一个编出来的钱数。拿到网关真实价目表后改这两个数字即可。
TOKEN_PRICE_PER_1K = {
    "deepseek-ai/DeepSeek-V3": (0.0, 0.0),
}

# 自家同款售价（元）：填上数字，AI 与规则兜底都会守住毛利；留 None 表示不设约束
# 演示"守毛利"时填 189（高于竞品降价后的 179），观察建议是否变成"不跟价"
MY_PRICE = None

# 故障注入开关（仅用于演示/演练，正常使用请保持空字符串）
# ""        正常
# "bad_url" 网关地址错误 → 网络不可达 → 降级，exit 0
# "bad_key" Key 无效 → 401 → 降级，exit 0
# "timeout" 超时 1 毫秒 → 降级，exit 0
# "bad_data" 上游返回脏数据 → 致命 → exit 1
FAIL_MODE = ""          # 演示/演练时改成上面任一值，跑完务必改回空字符串
# 判定“差评”的负面关键词（原型阶段用规则粗筛，生产环境建议换成情感分析模型）
NEGATIVE_KEYWORDS = ["慢", "差", "假", "坏", "失望", "投诉", "退货", "退款", "不发货", "没发货", "垃圾"]

# 促销信息关键词：命中即视为「优惠政策 / 服务承诺」，与产品本身的描述区分开
PROMO_KEYWORDS = (
    "立减", "满减", "优惠券", "领券", "券后", "秒杀", "限时", "特价", "补贴", "国补",
    "赠", "送", "包邮", "免运费", "返现", "晒图", "买一送", "第二件", "以旧换新",
    "分期", "免息", "预售", "定金", "尾款", "加价购", "换购",
)
# 描述类关键词：命中即视为「商品本身的产品说明」，用于识别详情页描述的变化
DESC_KEYWORDS = (
    "显存", "内存", "频率", "核心", "功耗", "散热", "风扇", "接口", "支持", "兼容",
    "分辨率", "刷新率", "4K", "2K", "HDR", "材质", "工艺", "尺寸", "重量", "容量",
    "质保", "保修", "正品", "全新", "原装", "国行", "认证",
)

# ============================================================
# 二、数据模拟：两次抓取返回不同的竞品快照
# ============================================================
_MOCK_SNAPSHOTS = [
    # 第 1 次抓取：到手价 199，划线原价 219（9.09 折），无评价
    {
        "title": "某品牌面霜",
        "price": 199,
        "list_price": 219,
        "sales": 1200,
        "positive_rate": 98.5,
        "ship_hours": 24,
        "reviews": [],
    },
    # 第 2 次抓取：原价不变、到手价降到 179（8.17 折），销量涨、好评率跌、发货变慢
    {
        "title": "某品牌面霜",
        "price": 179,
        "list_price": 219,
        "sales": 1258,
        "positive_rate": 98.1,
        "ship_hours": 36,
        "reviews": ["太慢了，等了3天还没发货"],
    },
]

_fetch_counter = 0  # 全局计数器，用来模拟“第 N 次抓取”


def fetch_data():
    """
    模拟抓取竞品数据。
    - 第 1 次调用返回：价格 199、无评价
    - 第 2 次调用返回：价格 179、多一条差评
    用 json 做一次序列化/反序列化，相当于深拷贝，
    防止外部代码修改返回值时污染模块内部的模拟数据。
    """
    global _fetch_counter

    if _fetch_counter < len(_MOCK_SNAPSHOTS):
        snapshot = _MOCK_SNAPSHOTS[_fetch_counter]
    else:
        # 超出模拟范围时，重复返回最后一条，保证程序不会因为越界崩溃
        snapshot = _MOCK_SNAPSHOTS[-1]

    _fetch_counter += 1
    data = json.loads(json.dumps(snapshot, ensure_ascii=False))

    # 故障注入：第 2 次抓取时把价格改成非数字字符串，模拟上游返回脏数据
    if FAIL_MODE == "bad_data" and _fetch_counter == 2:
        data["price"] = "abc"

    return data


# ============================================================
# 二点五、真实数据入口：解析从天猫/淘宝商品页复制的文本
# ============================================================
# 促销词后面的数字才是平台真正结算的到手价
_PROMO_PRICE_PATTERNS = (
    r"到手价[^0-9]{0,8}([0-9]+(?:\.[0-9]{1,2})?)",
    r"券后[^0-9]{0,8}([0-9]+(?:\.[0-9]{1,2})?)",
    r"(?:活动价|秒杀价|直降价|聚划算)[^0-9]{0,8}([0-9]+(?:\.[0-9]{1,2})?)",
)
# "满300减30""领券减50" 里的数字是优惠门槛，不是商品价格，必须排除
_PRICE_NOISE_WORDS = ("满", "减", "券", "立省", "定金", "尾款")

# 标题里的营销词：算"同款"时必须剥掉，否则"顺丰包邮"会让同一款拆成两个型号
_MARKETING_WORDS = (
    "包邮", "顺丰", "赠品", "全新", "现货", "秒发", "旗舰", "正品", "官方",
    "限时", "特价", "补贴", "国补", "直降", "新品", "预售", "免息", "送",
)
# 店铺名：详情页头部通常有"XX旗舰店""XX专营店""工厂店"等字样
_SHOP_PATTERN = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9]{2,20}(?:旗舰店|专营店|专卖店|企业店|自营店|工厂店))")


def normalize_item_key(text):
    """
    把商品别名/标题归一化成稳定的监控主键。

    只保留中文、字母、数字并统一小写，所以这两个其实是同一个商品：
        "七彩虹 RTX5060Ti 8G 显卡"
        "七彩虹rtx5060ti 8g 显卡"
    空格、大小写、标点变化都不会让历史断成两个对象。
    但中文后缀（如"顺丰包邮"）归一化消不掉，所以 Web 端建议人工填别名。
    """
    key = re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]+", "", str(text or "")).lower()
    return key[:40] or "unknown-item"


def _extract_model(title):
    """
    从标题里剥掉营销词，得到可以用于"同款"聚合的型号。

    不做精细 NLP：去掉括号内容和常见促销词就够了。
    "七彩虹 RTX5060Ti 16G 显卡 顺丰包邮 送电源" → "七彩虹 RTX5060Ti 16G 显卡"
    """
    text = re.sub(r"[（(【\[].*?[）)】\]]", " ", str(title or ""))
    for word in _MARKETING_WORDS:
        text = text.replace(word, " ")
    return re.sub(r"\s+", " ", text).strip()[:40]


def build_item_key(model, shop):
    """
    一个监控对象 = 一个型号 + 一家店铺。

    为什么店铺必须进主键：淘宝同款显卡有几十家在卖，只用型号做主键会把不同店铺的报价
    混成一条曲线，系统会报"价格从 6399 涨到 6599"——其实是两家店，对比结论完全错误。
    """
    model_key = normalize_item_key(model)
    shop_key = normalize_item_key(shop) or "未知店铺"
    return f"{model_key}@{shop_key}"


def split_item_key(item_key):
    """拆回 (型号, 店铺)：横向比价分组和页面展示都要用"""
    model, _, shop = str(item_key or "").partition("@")
    return model, shop


def _extract_prices(text):
    """
    从商品页文本里提取 (到手价, 划线原价)。

    为什么单独成函数、并把口径规则写进注释：
    价格是全系统唯一的核心字段，抓错一个数字，后面的对比、告警、AI 建议
    全都建立在错误基准上。而淘宝页面里"长得像价格的数字"特别多——
    优惠券门槛、满减额度、划线原价、分期金额、评价数，正则很容易抓错。

    三条口径规则（对应配置区那两个常量）：
    1. 促销词后面的数字优先。"到手价 6599""券后 6399" 才是平台结算价，
       页面第一个大字号数字完全可能是被划掉的原价。
    2. 命中噪声词的整行丢弃。"满 300 减 30" 里的 300 和 30 都不是商品价格。
    3. 划线原价必须高于到手价，取不到就返回 None，绝不猜。
       宁可少一个折扣字段，也不能把两个价格填反——
       填反之后 compare_data 会算出"1.5 折"这种结论，还看起来挺合理。

    为什么按行扫描而不是全文正则：
    复制出来的页面文本一行一个信息块，按行处理才能用"整行含噪声词就丢弃"
    这条规则。全文扫描会把"满 300 减 30"里的 300 当成一个合法价格捞出来。

    :return: (到手价 float 或 None, 划线原价 float 或 None)
    """
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]

    def is_noise(line):
        """整行含优惠门槛类关键词，说明这行的数字不是商品价格"""
        return any(word in line for word in _PRICE_NOISE_WORDS)

    # ---------- ① 到手价：按促销词模式优先级找，命中即采用 ----------
    price = None
    price_line = ""
    for pattern in _PROMO_PRICE_PATTERNS:
        for line in lines:
            if is_noise(line):
                continue
            match = re.search(pattern, line)
            if not match:
                continue
            value = _to_number(match.group(1))
            if value and value >= 1:
                price, price_line = value, line
                break
        if price:
            break

    # ---------- ② 退回通用价格符号：¥ / ￥ 后面的数字，同样跳过噪声行 ----------
    if price is None:
        for line in lines:
            if is_noise(line):
                continue
            match = re.search(r"[¥￥]\s*([0-9]+(?:\.[0-9]{1,2})?)", line)
            if not match:
                continue
            value = _to_number(match.group(1))
            if value and value >= 1:
                price, price_line = value, line
                break

    # ---------- ③ 划线原价：有显式标签时优先用标签 ----------
    list_price = None
    for line in lines:
        if line == price_line or is_noise(line):
            continue
        match = re.search(
            r"(?:原价|参考价|划线价|吊牌价)[^0-9]{0,8}([0-9]+(?:\.[0-9]{1,2})?)", line)
        if match:
            list_price = _to_number(match.group(1))
            break

    # ---------- ④ 没有标签时：取另一行比到手价高的 ¥ 数字 ----------
    # 业务规则兜底：划线原价必然高于到手价，否则这个字段宁可留空
    if list_price is None and price:
        for line in lines:
            if line == price_line or is_noise(line):
                continue
            for match in re.finditer(r"[¥￥]\s*([0-9]+(?:\.[0-9]{1,2})?)", line):
                value = _to_number(match.group(1))
                if value and value > price:
                    list_price = value
                    break
            if list_price:
                break

    return price, list_price


def parse_product_text(text):
    """
    把"从商品页 Ctrl+A 复制出来的文本"解析成标准快照字典。
    这是合法、稳定、零反爬风险的数据入口：人负责取数，程序负责结构化与对比。
    无法解析出价格时抛 ValueError，交由 validate_snapshot / 外层兜底处理。
    """
    snapshot = {
        "title": "",
        "model": "",            # 型号：把"同款不同店"聚到一组的依据
        "shop": None,           # 店铺名
        "price": None,          # 到手价
        "list_price": None,     # 划线原价
        "reviews": [],
        "sales": 0,
        "positive_rate": None,
        "ship_hours": None,
        "selling_points": [],   # 描述类卖点
        "promo_points": [],     # 促销信息
    }

    # 标题：取第一行有实际内容的文本（复制页面时通常第一行就是商品标题）
    for line in text.splitlines():
        line = line.strip()
        if line and len(line) > 4:
            snapshot["title"] = line[:60]
            break

    # 型号与店铺：横向比价的两个关键维度
    snapshot["model"] = _extract_model(snapshot["title"])
    shop_match = _SHOP_PATTERN.search(text)
    snapshot["shop"] = shop_match.group(1) if shop_match else None

    # 价格：区分到手价与划线原价，避免页面文案顺序变化导致口径漂移
    snapshot["price"], snapshot["list_price"] = _extract_prices(text)

    # 已售数量：如 "已售 51"
    sales_match = re.search(r"已售\s*([0-9]+)", text)
    if sales_match:
        snapshot["sales"] = int(sales_match.group(1))

    # 好评率：如 "好评率99%"
    rate_match = re.search(r"好评率\s*([0-9]+(?:\.[0-9]+)?)\s*%", text)
    if rate_match:
        snapshot["positive_rate"] = float(rate_match.group(1))

    # 发货时效：如 "平均8小时发货"
    ship_match = re.search(r"平均\s*([0-9]+)\s*小时发货", text)
    if ship_match:
        snapshot["ship_hours"] = int(ship_match.group(1))

    # 差评摘要：把含负面关键词的短句抽出来（页面里的"评价"文本块）
    for line in text.splitlines():
        line = line.strip()
        if 6 <= len(line) <= 60 and any(k in line for k in NEGATIVE_KEYWORDS):
            snapshot["reviews"].append(line)

    # 描述与促销信息：题目第 2 条明确要求识别「描述」和「促销信息」。
    # 用关键词分类成短句，而不是把整段页面文本塞进去——
    # 整段文本每轮都会因为推荐位轮播而变，diff 全是噪音，AI 拿不到有用信息。
    seen = set()
    for line in text.splitlines():
        line = line.strip()
        if not (4 <= len(line) <= 40) or line in seen or line == snapshot["title"]:
            continue
        if any(k in line for k in PROMO_KEYWORDS):
            snapshot["promo_points"].append(line)
            seen.add(line)
        elif any(k in line for k in DESC_KEYWORDS):
            snapshot["selling_points"].append(line)
            seen.add(line)
    snapshot["promo_points"] = list(dict.fromkeys(snapshot["promo_points"]))[:5]
    snapshot["selling_points"] = list(dict.fromkeys(snapshot["selling_points"]))[:5]

    if snapshot["price"] is None:
        raise ValueError("未能从文本中识别出价格，请确认复制的是商品详情页内容")

    return snapshot


# ============================================================
# 二点六、图片入口：用视觉大模型把商品页截图直接结构化
# ============================================================
# 读图模型：必须是支持图片输入的模型。硅基流动用 Qwen3-VL 系列（Qwen2.5-VL 未开通会 403）
VISION_MODEL = "Qwen/Qwen3-VL-8B-Instruct"

IMAGE_PARSE_PROMPT = """
你是电商商品页信息抽取器。请从这张商品详情页截图中提取字段，只输出一个 JSON 对象。
禁止输出解释说明，禁止输出 Markdown 代码块，禁止编造截图中不存在的信息。

JSON 结构（字段名必须完全一致）：
{
  "title": "商品标题，取页面中最像标题的一行，最多 60 字",
  "model": "商品型号：去掉包邮/赠品/促销等修饰词，只保留品牌+型号+容量，如「七彩虹RTX5060Ti 16G」",
  "shop": "店铺名称，如「XX数码专营店」；截图中看不到店铺就填 null",
  "price": 数字（当前实际支付价，优先到手价/券后价，不要取划线原价，不带货币符号）,
  "list_price": 数字（划线原价/参考价，截图中没有就填 null）,
  "sales": 整数，已售/月销数量，识别不到填 0,
  "positive_rate": 数字，好评率百分比（如 98.6），识别不到填 null,
  "ship_hours": 整数，平均发货小时数，识别不到填 null,
  "reviews": ["截图中可见的差评原文，最多 5 条，没有则空数组"],
  "selling_points": ["商品描述类卖点原文，如「16G 大显存」「三风扇散热」「三年质保」，最多 5 条，没有则空数组"],
  "promo_points": ["促销信息原文，如「限时立减200」「赠电源」「晒图返10元」，最多 5 条，没有则空数组"]
}
""".strip()


def _to_number(value):
    """把 "¥2399"、"99%"、"8小时" 这类脏值统一转成数字，转不了返回 None"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?[0-9]+(?:\.[0-9]+)?", str(value))
    return float(match.group()) if match else None


def extract_snapshot_from_image(image_bytes, api_key=None, model=None):
    """
    用视觉大模型把"商品页截图"解析成标准快照字典。

    与 parse_product_text 的差别只在"取数方式"：一个读文本、一个读图。
    出口数据结构完全一致，因此 validate_snapshot / compare_data / 落库 / AI 建议全部原样复用，
    不存在第二套业务逻辑。

    :param image_bytes: 已压缩的图片二进制（jpeg）
    :raise ValueError:  模型没按格式返回、或识别不出价格时抛出，交由上层提示人工粘贴
    """
    use_key = api_key or API_KEY
    use_model = model or VISION_MODEL
    client = OpenAI(api_key=use_key, base_url=BASE_URL, timeout=40)

    image_b64 = base64.b64encode(image_bytes).decode("ascii")
    response = client.chat.completions.create(
        model=use_model,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": IMAGE_PARSE_PROMPT},
                    # 走 data URL 直传，避免把图片先落盘再上传
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                ],
            }
        ],
        temperature=0,      # 抽取是确定性任务，温度越低越稳定
    )

    content = (response.choices[0].message.content or "").strip()
    # 兜底：部分模型会自作主张包一层 ```json ... ```
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.MULTILINE).strip()

    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        raise ValueError(f"视觉模型未按要求返回 JSON，原始返回：{content[:120]}")

    raw_reviews = data.get("reviews")
    raw_shop = data.get("shop")
    raw_desc = data.get("selling_points")
    raw_promo = data.get("promo_points")
    snapshot = {
        "title": str(data.get("title") or "").strip()[:60],
        # 模型没给 model 就退回标题剥离，保证横向聚合永远有依据
        "model": _extract_model(data.get("model") or data.get("title") or ""),
        "shop": str(raw_shop).strip()[:30] if isinstance(raw_shop, str) and raw_shop.strip() else None,
        "price": _to_number(data.get("price")),
        "list_price": _to_number(data.get("list_price")),
        # 评价统一转成字符串，防止模型返回数字/对象把后续 diff 搞崩
        "reviews": [str(r).strip() for r in raw_reviews if str(r).strip()][:5]
        if isinstance(raw_reviews, list) else [],
        "sales": int(_to_number(data.get("sales")) or 0),
        "positive_rate": _to_number(data.get("positive_rate")),
        # 0 小时发货没有业务含义，统一归为"未识别"
        "ship_hours": int(_to_number(data.get("ship_hours")) or 0) or None,
        # 描述与促销：截图里这两类和价格一样容易看错，统一转字符串并限 5 条
        "selling_points": [str(p).strip() for p in raw_desc if str(p).strip()][:5]
        if isinstance(raw_desc, list) else [],
        "promo_points": [str(p).strip() for p in raw_promo if str(p).strip()][:5]
        if isinstance(raw_promo, list) else [],
    }

    if snapshot["price"] is None:
        # 把已经识别到的字段回显出来：让人一眼看出是"截图缺价格"，而不是"模型没工作"
        recognized = [
            f"标题「{snapshot['title'][:16]}」" if snapshot["title"] else "",
            f"已售 {snapshot['sales']}" if snapshot["sales"] else "",
            f"好评率 {snapshot['positive_rate']:g}%" if snapshot["positive_rate"] else "",
        ]
        recognized_text = "、".join([item for item in recognized if item]) or "无"
        raise ValueError(
            f"图中未识别到价格（已识别：{recognized_text}）。"
            f"截图必须包含 ¥ 金额那一行，通常在主图下方或标题右下角"
        )

    return snapshot


# ============================================================
# 三、数据对比：算价差、找新增评价、判断是否为差评
# ============================================================


def validate_snapshot(snapshot, stage=""):
    """
    入库前的完整性校验：取值非法直接抛 ValueError，绝不写库。

    为什么必须有这一层：
    上游（复制文本 / 视觉模型 / 模拟数据）给的字段随时可能是 None、空串、
    或者 "abc" 这种脏值。脏数据一旦进了 snapshot 表，价格曲线就会出现一个
    根本不存在的点，之后每一轮对比都拿它当基准——错误会被无限放大。
    所以这里选"快速失败"而不是"容错继续"：宁可这一轮不出结果，也不留脏历史。

    为什么全部用 .get() 而不是直接下标：
    校验的职责是"值对不对"，不是"字段全不全"。
    模拟数据里就没有 shop / selling_points 这些字段，缺字段按"未提供"处理，
    取值非法才拦。否则合法的简化数据会被误杀。

    为什么只校验不修改、也不靠返回值传结果：
    四个调用点都是直接调用、不接收返回值。如果在这里清洗却指望调用方用返回值，
    清洗就会静默失效。规范化在 parse_product_text / extract_snapshot_from_image
    里已经用 _to_number 做过了，这一层只做判断。

    :param snapshot: 待校验的快照字典
    :param stage:    来源标识（"第1次"/"真实商品"/"图片识别"），出现在报错里便于定位
    :raise ValueError: 关键字段缺失或取值非法
    :return: True，仅给自检脚本做断言用，业务流程不依赖它
    """
    prefix = f"「{stage}」" if stage else ""

    if not isinstance(snapshot, dict):
        raise ValueError(f"{prefix}上游返回的不是数据对象，而是 {type(snapshot).__name__}")

    # ---------- 标题：建监控对象的依据，空标题等于对象无法归属 ----------
    if not str(snapshot.get("title") or "").strip():
        raise ValueError(f"{prefix}商品标题为空，无法确定监控对象")

    # ---------- 价格：核心字段，必须是正数 ----------
    # 用 float() 而不是 isinstance：
    # "199" 这种字符串价格是合法输入（正则和视觉模型都可能给字符串），
    # 而 "abc" 会在这里抛 ValueError —— 正好命中故障演练 bad_data 的预期
    price = snapshot.get("price")
    if price is None or str(price).strip() == "":
        raise ValueError(f"{prefix}缺少价格字段，该条数据不予入库")
    try:
        price_value = float(price)
    except (TypeError, ValueError):
        raise ValueError(f"{prefix}价格不是有效数字：{price!r}（上游字段类型/取值异常）")
    if price_value <= 0:
        raise ValueError(f"{prefix}价格必须大于 0，当前为 {price_value:g}")

    # ---------- 划线原价：有值时必须不低于到手价，否则是口径取错 ----------
    list_price = snapshot.get("list_price")
    if list_price not in (None, ""):
        try:
            list_value = float(list_price)
        except (TypeError, ValueError):
            raise ValueError(f"{prefix}划线原价不是有效数字：{list_price!r}")
        # 允许相等（不打折的商品就是这样）；低于到手价说明两个字段取反了
        if list_value < price_value:
            raise ValueError(
                f"{prefix}划线原价 {list_value:g} 低于到手价 {price_value:g}，疑似字段取反"
            )

    # ---------- 好评率：百分比越界说明识别错了 ----------
    rate = snapshot.get("positive_rate")
    if rate not in (None, ""):
        try:
            rate_value = float(rate)
        except (TypeError, ValueError):
            raise ValueError(f"{prefix}好评率不是有效数字：{rate!r}")
        if not 0 <= rate_value <= 100:
            raise ValueError(f"{prefix}好评率应在 0~100 之间，当前为 {rate_value:g}")

    # ---------- 销量 / 发货时效：负数没有业务含义 ----------
    for field, label in (("sales", "已售数量"), ("ship_hours", "平均发货小时数")):
        value = snapshot.get(field)
        if value in (None, ""):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{prefix}{label}不是有效数字：{value!r}")
        if number < 0:
            raise ValueError(f"{prefix}{label}不能为负，当前为 {number:g}")

    # ---------- 列表字段：类型错了会把后面的 diff 静默带跑 ----------
    # compare_data 里对 reviews 做 `r not in old_reviews`、对卖点做集合运算。
    # 如果这里传进来的是字符串，Python 不会报错，而是按"字符"逐个比对，
    # 于是产出「新增卖点：「8」」这种荒谬结论。静默错误比崩溃更难查，必须入口拦死。
    for field, label in (("reviews", "评价列表"),
                         ("selling_points", "描述卖点"),
                         ("promo_points", "促销信息")):
        value = snapshot.get(field)
        if value is None:
            continue                      # 未提供按"没有"处理，模拟数据就没这些字段
        if not isinstance(value, (list, tuple)):
            raise ValueError(
                f"{prefix}{label}应为列表，实际是 {type(value).__name__}"
            )

    return True


def _clean_points(points):
    """去空白 + 保序去重：页面文案常有重复块，重复项会让 diff 出假变化"""
    return list(dict.fromkeys(str(p).strip() for p in (points or []) if str(p).strip()))


def _diff_points(label, old_points, new_points):
    """
    对比两组短句（描述卖点 / 促销信息），返回 (变化描述列表, 新增列表, 撤下列表)。

    为什么要单独写：这类变化不走价格阈值——
    竞品价格一分没动，但把"赠电源"换成"送转接线"，运营动作完全不同。
    只看价格永远发现不了，而这恰恰是竞品最常用的暗招。
    """
    old_list = _clean_points(old_points)
    new_list = _clean_points(new_points)
    old_set, new_set = set(old_list), set(new_list)
    added = [p for p in new_list if p not in old_set]
    removed = [p for p in old_list if p not in new_set]
    changes = [f"新增{label}：「{p}」" for p in added] + [f"撤下{label}：「{p}」" for p in removed]
    return changes, added, removed


def compare_data(old_snapshot, new_snapshot):
    """
    对比新旧两份快照，返回变化描述列表（list[str]）。
    没有变化时返回空列表，方便上层判断“是否需要告警”。
    """
    changes = []

    # ---------- 1. 价格对比 ----------
    old_price = float(old_snapshot.get("price", 0))
    new_price = float(new_snapshot.get("price", 0))
    price_diff = round(new_price - old_price, 2)

    if price_diff < 0:
        changes.append(f"价格下降 {abs(price_diff):g} 元（{old_price:g} → {new_price:g}）")
    elif price_diff > 0:
        changes.append(f"价格上涨 {price_diff:g} 元（{old_price:g} → {new_price:g}）")

    # ---------- 1.5 价格口径：划线原价与折扣力度 ----------
    old_list = old_snapshot.get("list_price")
    new_list = new_snapshot.get("list_price")
    if old_list and new_list and abs(new_list - old_list) >= 0.01:
        changes.append(f"划线原价 {old_list:g} → {new_list:g} 元")

    # 折扣只记"变化"：否则每轮都会因为"当前是 7.99 折"触发一次无谓的 AI 调用
    old_discount = round(old_price / old_list * 10, 2) if old_list and old_list > old_price else None
    new_discount = round(new_price / new_list * 10, 2) if new_list and new_list > new_price else None
    if old_discount and new_discount and abs(new_discount - old_discount) >= 0.1:
        changes.append(f"折扣力度 {old_discount:g} 折 → {new_discount:g} 折")

    # ---------- 2. 评价对比：找出新增的那几条 ----------
    old_reviews = old_snapshot.get("reviews", []) or []
    new_reviews = new_snapshot.get("reviews", []) or []

    # 用集合差集筛出“新增评价”（同时保留原有顺序）
    added_reviews = [r for r in new_reviews if r not in old_reviews]

    negative_count = 0  # 单独统计差评条数，避免在字符串里做奇怪的计算
    for review in added_reviews:
        # 命中任一负面关键词即判定为差评
        is_negative = any(keyword in review for keyword in NEGATIVE_KEYWORDS)
        if is_negative:
            negative_count += 1
            changes.append(f"新增差评：「{review}」")
        else:
            changes.append(f"新增好评/中性评价：「{review}」")

    # ---------- 2.5 运营指标对比：销量 / 好评率 / 发货时效 ----------
    # 这三个字段只有"真实商品"才有，模拟数据里为空，所以全部做 None 判断
    old_sales = int(old_snapshot.get("sales") or 0)
    new_sales = int(new_snapshot.get("sales") or 0)
    if old_sales and new_sales and new_sales != old_sales:
        sales_delta = new_sales - old_sales
        changes.append(f"销量 {old_sales} → {new_sales}（{'增' if sales_delta > 0 else '减'} {abs(sales_delta)}）")

    old_rate = old_snapshot.get("positive_rate")
    new_rate = new_snapshot.get("positive_rate")
    if old_rate is not None and new_rate is not None and abs(new_rate - old_rate) >= 0.1:
        changes.append(f"好评率 {old_rate:g}% → {new_rate:g}%")

    old_ship = old_snapshot.get("ship_hours")
    new_ship = new_snapshot.get("ship_hours")
    if old_ship and new_ship and new_ship != old_ship:
        changes.append(f"平均发货时效 {old_ship} 小时 → {new_ship} 小时")

    # ---------- 2.8 描述与促销信息对比（题目第 2 条：描述 + 促销信息） ----------
    desc_changes, desc_added, desc_removed = _diff_points(
        "卖点", old_snapshot.get("selling_points"), new_snapshot.get("selling_points"))
    promo_changes, promo_added, promo_removed = _diff_points(
        "促销", old_snapshot.get("promo_points"), new_snapshot.get("promo_points"))
    changes.extend(desc_changes)
    changes.extend(promo_changes)

    # ---------- 3. 给出汇总 ----------
    summary = {
        "title": new_snapshot.get("title", "未知商品"),
        # item_key 是"这条建议挂在哪个商品上"的依据，缺了会导致建议查不回来
        "item_key": new_snapshot.get("item_key"),
        "old_price": old_price,
        "new_price": new_price,
        "price_diff": price_diff,
        "new_list_price": new_list,
        "discount": new_discount,
        "added_reviews": added_reviews,
        "negative_count": negative_count,
        # 下面三个字段会一起进 AI 的 prompt，让建议能考虑销量与物流
        "new_sales": new_sales,
        "positive_rate": new_rate,
        "ship_hours": new_ship,
        # 描述与促销：既进 AI prompt，也进日报表格
        "selling_points": new_snapshot.get("selling_points") or [],
        "promo_points": new_snapshot.get("promo_points") or [],
        "desc_added": desc_added,
        "desc_removed": desc_removed,
        "promo_added": promo_added,
        "promo_removed": promo_removed,
    }
    return changes, summary


# ============================================================
# 四、AI 分析大脑：资深电商运营总监人格
# ============================================================
SYSTEM_PROMPT = """
你是一名拥有十年实战经验的资深电商运营总监，擅长在竞品价格、口碑发生波动时快速制定应对策略。

输出硬性要求：
1. 严格输出 3 条建议，每条单独一行，格式为「1. xxx」「2. xxx」「3. xxx」。
2. 三条建议必须分别对应三个方向，顺序固定，不许合并、不许省略：
   第 1 条 → 促销调整（调价、发券、组合装、限时活动）
   第 2 条 → 商品信息优化（标题关键词、卖点文案、详情页结构）
   第 3 条 → 美工素材需求（主图、详情图、短视频、对比图）
3. 单条不超过 25 个字，必须是能立刻派给具体岗位执行的动作。
4. 涉及金额、时效的数字必须与输入数据中的实际值一致，禁止凑整或编造。
5. 禁止复述竞品数据（如「竞品降价20元」），每条必须以动词开头，直接给动作。
6. 禁止输出分析过程、解释说明、Markdown 标题、问候语或任何多余文字。
7. 守毛利：若提供了「自家同款售价」，促销类建议优先用限时券、赠品、组合装等不直接降价的手段；
   竞品到手价已低于自家售价时，禁止建议跟价，改为强化非价格卖点。
8. 即使变化只涉及评价或物流，第 1 条也要给出「维持价格、用服务承接」的动作，不能留空。
9. 禁止出现「指派」「安排」「让」「请」「协调」「对接」「跟进」「联系」等转派词，
   也禁止出现「运营」「文案」「美工」「设计师」「客服」等岗位名。
   建议说什么方向，就默认由该方向的岗位执行，不需要在句子里点名。
   反例：「指派美工制作主图对比图」（错：转派空话，没有动作）
   正例：「主图加发货时效角标」（对：直接就是动作）
10. 第 1 条促销建议必须引用输入数据中的具体金额或折扣，
    例如「补 200 元券承接比价流量」而不是「上线优惠券」。

输出格式示例（只学结构，禁止照抄内容与数字）：
1. 补 200 元券承接比价流量，不跟价
2. 标题前置「48小时发货」，详情补服务承诺
3. 主图加发货时效与售后保障角标
""".strip()


def _read_usage(response):
    """
    从模型返回中取 token 用量。

    为什么要写得这么"啰嗦"：
    - 部分兼容网关根本不返回 usage 字段，直接 response.usage.prompt_tokens 会 AttributeError
    - usage 里某些子字段可能是 None
    - 统计属于附属功能，绝不允许它把主流程带崩
    所以全部 getattr 兜底，取不到就是 0。
    """
    usage = getattr(response, "usage", None)
    tok_in = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
    tok_out = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
    tok_total = int(getattr(usage, "total_tokens", 0) or 0) if usage else 0
    if not tok_total:                     # 网关连 total 都不给时自己加，报表不会出现 0
        tok_total = tok_in + tok_out
    return {"tok_in": tok_in, "tok_out": tok_out, "tok_total": tok_total}


def token_fee(model, tok_in, tok_out):
    """
    按单价表估算本次调用费用（元）。
    单价未配置（为 0）时返回 0，调用方按"未配置单价"处理，不显示假金额。
    """
    price_in, price_out = TOKEN_PRICE_PER_1K.get(model or MODEL, (0.0, 0.0))
    if not price_in and not price_out:
        return 0.0
    return round((tok_in * price_in + tok_out * price_out) / 1000, 6)


def analyze_with_ai(changes, summary, api_key=None, model=None):
    """
    调用大模型生成应对建议。
    :param changes: compare_data 返回的变化描述列表
    :param summary: 结构化对比结果（价格、新增评价等）
    :param api_key: 可选，覆盖默认 Key（Web 端侧边栏传入，留空则用模块级配置）
    :param model:   可选，覆盖默认模型
    :return: (建议文本, token 用量字典)；用量字典含 tok_in / tok_out / tok_total
    """
    # 允许调用方覆盖配置：Web 端切换模型、临时换 Key 都走这里
    use_key = api_key or API_KEY
    use_model = model or MODEL

    # 故障演练：仅演示用，正常模式下等价于原写法
    if FAIL_MODE == "bad_key":
        use_key = "sk-invalid-for-demo"
    # bad_url 基于当前 BASE_URL 拼一个不存在的端点，换供应商后演练不用改代码
    base_url = f"{BASE_URL}-not-exist" if FAIL_MODE == "bad_url" else BASE_URL
    timeout = 0.001 if FAIL_MODE == "timeout" else 20
    client = OpenAI(api_key=use_key, base_url=base_url, timeout=timeout)

    # 自家价是可选的硬约束：没提供就不提成本，避免模型凭空编造毛利
    if summary.get("my_price"):
        gap = summary.get("gap_vs_my", 0)
        price_basis_line = (
            f"自家同款售价：{summary['my_price']:g} 元，"
            f"竞品比自家{'低' if gap < 0 else '高'} {abs(gap):g} 元\n"
        )
    else:
        price_basis_line = "自家同款售价：未提供（不要臆测成本，也禁止建议无底线跟价）\n"

    # 原价与折扣单独占一行：埋在 json 里模型会漏，但这是判断"真降价还是改标价"的关键
    list_line = ""
    if summary.get("new_list_price"):
        list_line = f"划线原价：{summary['new_list_price']:g} 元"
        if summary.get("discount"):
            list_line += f"（当前 {summary['discount']:g} 折）"
        list_line += "\n"

    # 描述与促销单独占行：模型对"藏在 json 里的数组"识别率明显低于显式列出
    points_line = ""
    if summary.get("promo_points"):
        points_line += f"当前促销信息：{'；'.join(summary['promo_points'])}\n"
    if summary.get("selling_points"):
        points_line += f"当前商品描述卖点：{'；'.join(summary['selling_points'])}\n"

    user_prompt = (
        f"竞品监控到以下变化，请给出应对建议：\n"
        f"商品：{summary['title']}\n"
        f"价格：{summary['old_price']:g} 元 → {summary['new_price']:g} 元\n"
        f"{list_line}"
        f"{price_basis_line}"
        f"{points_line}"
        f"变化明细：\n- " + "\n- ".join(changes) + "\n"
        f"原始数据：{json.dumps(summary, ensure_ascii=False)}"
    )

    response = client.chat.completions.create(
        model=use_model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.3,  # 运营建议需要稳定、可复现，温度调低
    )

    # 兼容部分网关返回为空 content 的情况
    content = response.choices[0].message.content
    if not content or not content.strip():
        raise ValueError("模型返回了空内容，请检查模型名称或接口配额")
    return content.strip(), _read_usage(response)


def fallback_advice(summary):
    """
    兜底的规则化建议：当大模型调用失败时（网络不可达、Key 无效、超时、模型不可用等），
    仍然给出可用结论，而不是直接崩溃。

    输出结构与 AI 一致（3 条 / 三个方向），保证降级前后卡片样式与信息量不缩水：
        1 促销调整 → 2 商品信息优化 → 3 美工素材需求
    并且必须守住 SYSTEM_PROMPT 同一条毛利边界：
    竞品到手价已低于自家售价时不能再喊「跟价」，否则降级前后的结论会互相打脸。
    """
    advice = []
    price_diff = summary.get("price_diff", 0)
    my_price = summary.get("my_price")
    new_price = summary.get("new_price", 0)

    # 第 1 条：促销调整，先看毛利边界，再看价差方向
    if my_price and new_price and new_price <= my_price:
        advice.append("1. 竞品已低于自家价，发限量券守转化，不跟价")
    elif price_diff < 0:
        advice.append(f"1. 补 {abs(price_diff):g} 元券承接比价流量")
    elif price_diff > 0:
        advice.append("1. 竞品涨价，主图打低价对比抢流量")
    else:
        advice.append("1. 价格持平，加赠品提升性价比感知")

    # 第 2 条：商品信息优化，优先用竞品本轮新增/撤下的促销话术做对标
    promo_added = summary.get("promo_added") or []
    promo_removed = summary.get("promo_removed") or []
    if promo_added:
        advice.append(f"2. 对标「{str(promo_added[0])[:12]}」，标题同步补该利益点")
    elif promo_removed:
        advice.append(f"2. 竞品撤下「{str(promo_removed[0])[:10]}」，标题强调该权益")
    elif summary.get("negative_count", 0) > 0:
        advice.append("2. 标题前置「48小时发货」，详情补服务承诺")
    elif summary.get("added_reviews"):
        advice.append("2. 拆解竞品新评价，反向补详情页卖点")
    else:
        advice.append("2. 标题补充高转化关键词，优化卖点文案")

    # 第 3 条：美工素材需求，把差异化做成视觉资产
    advice.append("3. 主图增加发货时效与售后保障角标")

    return "\n".join(advice[:3])


def build_markdown_report(item_key, product, history, advices):
    """
    生成可直接发到运营群的监控日报。

    为什么值得做：老板和运营不会打开网页，他们看群消息和附件。
    能导出"可交付物"，项目才从"能跑的 demo"变成"能用的工具"。
    """
    alias = (product or {}).get("alias") or item_key
    latest = history[-1] if history else {}
    price = float(latest.get("price") or 0)

    lines = [
        f"# 竞品监控日报 · {alias}",
        "",
        f"> 生成时间：{datetime.now():%Y-%m-%d %H:%M}　|　数据点：{len(history)} 条　|　"
        f"采集方式：人工录入商品页公开信息（合规，无爬虫）",
        "",
        "## 一、当前快照",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 商品标题 | {latest.get('title', '-')} |",
        f"| 到手价 | {price:g} 元 |",
    ]

    if latest.get("list_price"):
        list_price = float(latest["list_price"])
        lines.append(f"| 划线原价 | {list_price:g} 元（{price / list_price * 10:.2f} 折） |")
    if (product or {}).get("my_price"):
        my_price = float(product["my_price"])
        gap = price - my_price
        relation = "低于" if gap < 0 else "高于"
        lines.append(f"| 自家售价 | {my_price:g} 元（竞品{relation}自家 {abs(gap):g} 元） |")

    # 不能写成 `{x or '-'}%`：None 时会拼出 "-%"，日报表格里就是残字
    rate = latest.get("positive_rate")
    ship = latest.get("ship_hours")
    rate_text = f"{float(rate):g}%" if rate is not None else "-"
    ship_text = f"{ship} 小时" if ship else "-"
    lines.append(f"| 已售 / 好评率 / 发货 | {latest.get('sales') or 0} 件 / {rate_text} / {ship_text} |")

    # 描述与促销进日报：运营看日报时最关心的就是"对方这轮在打什么话术"
    if latest.get("promo_points"):
        lines.append(f"| 促销信息 | {'；'.join(latest['promo_points'])} |")
    if latest.get("selling_points"):
        lines.append(f"| 描述卖点 | {'；'.join(latest['selling_points'])} |")

    lines += [
        "",
        "## 二、价格走势（最近 10 次）",
        "",
        "| 采集时间 | 到手价 | 原价 | 已售 | 好评率 | 差评数 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in history[-10:]:
        lines.append(
            f"| {row.get('ts', '-')} | {float(row.get('price') or 0):g} | "
            f"{row.get('list_price') or '-'} | {row.get('sales') or 0} | "
            f"{row.get('positive_rate') or '-'} | {row.get('negative_count') or 0} |"
        )

    if advices:
        latest_advice = advices[-1]
        lines += [
            "",
            "## 三、最近一次运营建议",
            "",
            f"> 来源：{latest_advice.get('advice_source') or '-'}　|　"
            f"耗时：{float(latest_advice.get('ai_cost') or 0):.2f}s　|　"
            f"Token：{int(latest_advice.get('tok_total') or 0)}"
            f"（入 {int(latest_advice.get('tok_in') or 0)} / 出 {int(latest_advice.get('tok_out') or 0)}）",
            "",
            "**检测到的变化**",
            "",
        ]
        lines += [f"- {item}" for item in latest_advice.get("changes") or []] or ["- 无变化"]
        lines += ["", "**建议动作**", "", latest_advice.get("advice") or "-"]

        if len(advices) > 1:
            lines += ["", "## 四、历史建议", ""]
            for advice in advices[:-1][-5:]:
                action = " / ".join((advice.get("advice") or "").splitlines())
                lines.append(f"- `{advice.get('ts')}`｜{action}")

    lines += ["", "---", "", "数据来源：运营人工采集商品详情页公开信息，仅用于内部竞品分析。"]
    return "\n".join(lines)


# ============================================================
# 五、编排层：一次完整监控（CLI 与 Web 共用同一套逻辑）
# ============================================================
def analyze_pair(first, second, api_key=None, model=None, on_step=None, my_price=None):
    """
    对两份"已经拿到的"快照做对比 + AI 建议，返回结构化结果。
    这个函数不负责抓数据，所以既能服务模拟数据（run_once），
    也能服务真实商品（web_app 里从数据库取上一条 + 本次解析结果）。

    :param my_price: 自家同款售价，选填。填了 AI 才会给出守住毛利的动作，而不是无脑"跟价"
    """
    def notify(stage, payload=None):
        if on_step:
            on_step(stage, payload)

    changes, summary = compare_data(first, second)

    # 自家价只进 summary、不进 changes：
    # changes 决定"是否告警"，把固定信息塞进去会让每一轮都触发 AI 调用（白花钱）
    if my_price:
        summary["my_price"] = float(my_price)
        summary["gap_vs_my"] = round(float(second["price"]) - float(my_price), 2)

    notify("compared", changes)

    result = {
        "first": first,
        "second": second,
        "changes": changes,
        "summary": summary,
        "advice": "",
        "advice_source": "",
        "ai_cost": 0.0,
        "ai_error": "",
        # token 与费用：未调用 / 降级时保持 0。
        # 字段必须存在，否则下游每个渲染点都要判 KeyError，等于把降级差异扩散到全项目
        "tok_in": 0,
        "tok_out": 0,
        "tok_total": 0,
        "ai_fee": 0.0,
    }

    if not changes:
        return result               # 无变化就不调 AI，省一次调用费用

    notify("analyzing")
    ai_start = time.perf_counter()
    try:
        content, usage = analyze_with_ai(changes, summary, api_key=api_key, model=model)
        result["advice"] = content
        result["advice_source"] = f"AI（{model or MODEL}）"
        result.update(usage)
        result["ai_fee"] = token_fee(model or MODEL, usage["tok_in"], usage["tok_out"])
    except Exception as ai_error:
        # 可降级错误：AI 不可用不影响告警，切规则引擎
        status = getattr(ai_error, "status_code", None)
        hint = f"HTTP {status}" if status else "网络异常"
        result["advice"] = fallback_advice(summary)
        result["advice_source"] = "规则兜底"
        result["ai_error"] = f"（{hint}）{type(ai_error).__name__}: {ai_error}"
        # 降级不消耗输出 token，但请求已经发出去了——
        # 失败调用是否计费取决于网关策略，所以这里保持 0 并在 ai_error 里留全信息，不去猜
    result["ai_cost"] = time.perf_counter() - ai_start
    return result


def run_once(api_key=None, model=None, on_step=None, my_price=None):
    """
    模拟数据版本的完整流程：抓取两次 → 校验 → 交给 analyze_pair。
    CLI（main）和 Web 的"模拟演示"标签页都调用它。

    :param my_price: 自家同款售价，透传给 analyze_pair；CLI 用 MY_PRICE 传入
    """
    def notify(stage, payload=None):
        if on_step:
            on_step(stage, payload)

    first = fetch_data()
    validate_snapshot(first, stage="第1次")
    notify("first", first)

    time.sleep(1)                   # 模拟两次抓取之间的时间间隔

    second = fetch_data()
    validate_snapshot(second, stage="第2次")
    notify("second", second)

    return analyze_pair(first, second, api_key=api_key, model=model,
                        on_step=on_step, my_price=my_price)


# ============================================================
# 六、CLI 表现层：只负责把结果打印成人能看的格式
# ============================================================
def format_snapshot(snapshot):
    """
    把一份快照压成一行文字，用于命令行进度输出。

    为什么单独成函数：
    CLI 的 [1/4] 和 [2/4] 要显示同口径的摘要，内联拼两遍很容易写成两种格式，
    之后两次抓取看起来"字段不一样"就会被误读成数据变了。

    为什么用 _to_number 而不是 float()：
    上游给过 "¥2399"、"99%" 这类带符号的值，float() 会直接抛异常。
    展示层不该因为一个脏值把整条流程打断——脏数据该在 validate_snapshot
    那一层被拦住，而不是在这里炸掉。

    为什么分隔符用全角竖线、不用 emoji：
    Windows 控制台字体普遍不支持 emoji，会吞成空白导致排版错乱。
    """
    parts = [str(snapshot.get("title") or "未知商品")[:20],
             f"到手价 {_to_number(snapshot.get('price')) or 0:g} 元"]

    list_price = _to_number(snapshot.get("list_price"))
    if list_price:
        parts.append(f"原价 {list_price:g}")

    sales = _to_number(snapshot.get("sales"))
    if sales:
        parts.append(f"已售 {int(sales)}")

    rate = _to_number(snapshot.get("positive_rate"))
    if rate:
        parts.append(f"好评率 {rate:g}%")

    ship = _to_number(snapshot.get("ship_hours"))
    if ship:
        parts.append(f"发货 {int(ship)} 小时")

    reviews = snapshot.get("reviews") or []
    if isinstance(reviews, (list, tuple)) and reviews:
        parts.append(f"评价 {len(reviews)} 条")

    return "｜".join(parts)


def main():
    print("=" * 56)
    print("淘宝竞品监控 AI Agent")
    # 关键配置打在首屏：演示"守毛利"时不用回代码里翻 MY_PRICE 到底填没填
    my_price_text = f"{MY_PRICE:g} 元" if MY_PRICE else "未设置（AI 只给方向性建议）"
    print(f"模型 {MODEL}｜自家售价 {my_price_text}")
    if FAIL_MODE:
        print(f"[故障演练] {FAIL_MODE}（演示完请把 FAIL_MODE 改回空字符串）")
    print("=" * 56)

    # 前置检查：Key 没配就别浪费一次网络请求了
    if "sk-" not in API_KEY:
        print("[提示] 未配置有效的 API_KEY，将以「规则兜底模式」运行。")

    def cli_progress(stage, payload):
        """进度回调：把编排层的阶段事件翻译成命令行输出"""
        if stage == "first":
            print(f"[1/4] 首次抓取：{format_snapshot(payload)}")
        elif stage == "second":
            print(f"[2/4] 二次抓取：{format_snapshot(payload)}")
        elif stage == "compared":
            if payload:
                print("[3/4] 检测到变化：")
                for item in payload:
                    print(f"      - {item}")
            else:
                print("[3/4] 未检测到价格或评价变化，本次无需告警。")
        elif stage == "analyzing":
            print("[4/4] AI 运营总监分析中……")

    try:
        result = run_once(on_step=cli_progress, my_price=MY_PRICE)
        if not result["changes"]:
            return

        if result["ai_error"]:
            print(f"      [降级] AI 调用失败{result['ai_error']}")
        fee_text = f"｜估算 {result['ai_fee']:.4f} 元" if result["ai_fee"] else "｜单价未配置"
        print(f"      分析耗时 {result['ai_cost']:.2f} 秒"
              f"｜token {result['tok_in']}+{result['tok_out']}={result['tok_total']}{fee_text}")

        summary = result["summary"]
        print()
        print("=" * 56)
        # CLI 用纯 ASCII 标记：Windows 控制台字体普遍不支持 emoji，会被吞成空白导致排版错乱
        print(f"[告警] {summary['title']}（{time.strftime('%Y-%m-%d %H:%M:%S')}）")
        print("-" * 56)
        print(f"[价格] 到手价 {summary['old_price']:g} → {summary['new_price']:g} 元"
              f"（{'降' if summary['price_diff'] < 0 else '涨'} {abs(summary['price_diff']):g} 元）")

        if summary.get("new_list_price"):
            print(f"[原价] {summary['new_list_price']:g} 元（当前 {summary['discount']:g} 折）")

        if summary.get("my_price"):
            gap = summary.get("gap_vs_my", 0)
            print(f"[自家] {summary['my_price']:g} 元"
                  f"（竞品{'低' if gap < 0 else '高'} {abs(gap):g} 元）")

        print(f"[指标] 销量 {summary.get('new_sales') or 0}｜好评率 {summary.get('positive_rate') or '-'}%"
              f"｜发货 {summary.get('ship_hours') or '-'} 小时")
        print(f"[评价] 新增 {len(summary['added_reviews'])} 条")
        for review in summary["added_reviews"]:
            print(f"        「{review}」")
        print("-" * 56)
        print(f"[建议] 来源 {result['advice_source']}｜耗时 {result['ai_cost']:.2f}s")
        print(result["advice"])
        print("=" * 56)

    except Exception as e:
        # 最外层兜底：任何未预期的异常都不会让程序静默崩溃
        print(f"[异常] 监控流程发生异常：{type(e).__name__}: {e}")
        # 按异常类型给出有意义的排查方向，避免"数据错误却提示检查网络"
        if isinstance(e, ValueError):
            print("   排查建议：上游数据字段类型/取值异常，请检查抓取与解析逻辑。")
        else:
            print("   排查建议：检查网络连通性、API Key 额度、base_url 是否可访问。")
        # 显式指定 file=sys.stdout，避免与 stdout 缓冲顺序错乱
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)


if __name__ == "__main__":
    main()