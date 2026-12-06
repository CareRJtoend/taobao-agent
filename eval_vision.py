"""
视觉解析准确率评估 —— 对应说明书「缺口 3」

为什么需要它：目前"详情页截图交给多模态模型结构化"这一步是人工核对可用就上线的，
没有量化依据。要正式给运营用，必须有一版抽样评估。

怎么用（三步）：
1. 准备 50 张详情页截图，放进 shots/ 目录
2. 打开 labels.csv，人工填写每张图的"标准答案"（这就是唯一不能自动化的部分）
3. 运行：.venv\\Scripts\\python.exe eval_vision.py

输出：每个字段的准确率 + 整体完全正确率 + 错得最多的字段
"""

import csv
from pathlib import Path

import main

SHOT_DIR = Path(__file__).parent / "shots"
LABEL_FILE = Path(__file__).parent / "labels.csv"

FIELDS = ["title", "price", "list_price", "sales", "positive_rate", "ship_hours"]


def load_labels():
    """读标注表。第一列必须是图片文件名，其余列对应要评估的字段"""
    if not LABEL_FILE.exists():
        raise FileNotFoundError(
            f"缺少标注文件 {LABEL_FILE}\n"
            "请先用 labels_template() 生成模板，人工填好标准答案再运行评估。"
        )
    with open(LABEL_FILE, encoding="utf-8-sig", newline="") as fp:
        return list(csv.DictReader(fp))


def labels_template():
    """生成标注模板：把 shots/ 里的文件名填进去，答案列留空等人工填"""
    rows = [{"file": p.name, **{f: "" for f in FIELDS}} for p in sorted(SHOT_DIR.glob("*.jpg"))]
    with open(LABEL_FILE, "w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=["file", *FIELDS])
        writer.writeheader()
        writer.writerows(rows)
    print(f"已生成模板 {LABEL_FILE.name}，共 {len(rows)} 行，请人工填写后重跑。")


def same(got, want):
    """
    数值字段按浮点比较（"2999.0" 和 "2999" 应算一致），
    文本字段去空格后比较。不做模糊匹配——模糊匹配会把错误判成正确。
    """
    if got is None or want == "":
        return False
    try:
        return abs(float(got) - float(want)) < 0.01
    except (TypeError, ValueError):
        return str(got).strip() == str(want).strip()


def run():
    if not SHOT_DIR.exists():
        print(f"请把待评估截图放入 {SHOT_DIR}")
        return
    if not LABEL_FILE.exists():
        labels_template()
        return

    hit = {f: 0 for f in FIELDS}
    total = all_ok = 0

    for label in load_labels():
        img = SHOT_DIR / label["file"]
        if not img.exists():
            print(f"[跳过] 找不到图片 {label['file']}")
            continue

        total += 1
        try:
            parsed = main.parse_detail_image(str(img))       # ← 按项目里实际的解析入口改这一行
        except Exception as exc:
            print(f"[失败] {label['file']}：{type(exc).__name__}: {exc}")
            continue

        row_ok = True
        for field in FIELDS:
            if same(parsed.get(field), label[field]):
                hit[field] += 1
            else:
                row_ok = False
                print(f"[不符] {label['file']} · {field}："
                      f"标注={label[field]}  解析={parsed.get(field)}")
        all_ok += int(row_ok)

    if not total:
        print("没有有效样本。")
        return

    print("=" * 48)
    print(f"样本数 {total} · 完全正确 {all_ok}（{all_ok / total * 100:.1f}%）")
    for field in FIELDS:
        print(f"  {field:<14} {hit[field]}/{total}  {hit[field] / total * 100:.1f}%")
    worst = min(FIELDS, key=lambda f: hit[f])
    print(f"最弱字段：{worst} —— 优先优化它的 prompt")


if __name__ == "__main__":
    run()