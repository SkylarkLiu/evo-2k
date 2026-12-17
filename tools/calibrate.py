"""街头 3v3 截图画面标定工具。

拿到真实的 2KOL2 无裁剪原图（推荐 1920x1080 或 2560x1440）后使用：
1. 生成画面参照模板：
   python3 tools/calibrate.py save-template street_box_score captures/box.png
2. 绘制技术统计表（Box Score）行列网格预览图，直观微调 config/box_score_street.json：
   python3 tools/calibrate.py preview-box captures/box.png -o captures/box_preview.png
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.layout import map_box
from src.paths import TEMPLATE_DIR, load_json_config


def cmd_save_template(screen_name: str, image_path: Path) -> None:
    cfg = load_json_config("screens_street.json")
    screens = cfg.get("screens", {})
    if screen_name not in screens:
        raise SystemExit(f"未知画面名：{screen_name}，可选：{', '.join(screens.keys())}")
    spec = screens[screen_name]
    base_size = tuple(cfg.get("base_resolution", [1920, 1080]))
    with Image.open(image_path) as img:
        x1, y1, x2, y2 = map_box(spec["template_box"], img.size, base_size=base_size, anchor=spec.get("anchor", "center"))
        tpl = img.crop((x1, y1, x2, y2)).convert("L")
        TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
        out = TEMPLATE_DIR / spec["template"]
        tpl.save(out)
        print(f"已生成参照模板：{out}（尺寸 {tpl.size[0]}x{tpl.size[1]}）")


def cmd_preview_box(image_path: Path, out_path: Path) -> None:
    cfg = load_json_config("box_score_street.json")
    base_size = tuple(cfg.get("base_resolution", [1920, 1080]))
    anchor = cfg.get("anchor", "center")

    with Image.open(image_path) as img:
        canvas = img.convert("RGB")
        draw = ImageDraw.Draw(canvas)

        for name, box in cfg.get("header", {}).items():
            x1, y1, x2, y2 = map_box(box, canvas.size, base_size=base_size, anchor=anchor)
            draw.rectangle([x1, y1, x2, y2], outline="#f59e0b", width=2)
            draw.text((x1 + 3, max(0, y1 - 14)), name, fill="#f59e0b")

        cols = cfg.get("columns", {})
        for row in cfg.get("rows", []):
            color = "#22c55e" if row["side"] == "ally" else "#ef4444"
            y, h = row["y"], row["h"]
            for col_name, (cx, cw) in cols.items():
                x1, y1, x2, y2 = map_box([cx, y, cw, h], canvas.size, base_size=base_size, anchor=anchor)
                draw.rectangle([x1, y1, x2, y2], outline=color, width=2)
                if row["slot"] == 1 and row["side"] == "ally":
                    draw.text((x1 + 2, max(0, y1 - 14)), col_name, fill=color)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(out_path)
        print(f"已输出网格预览图：{out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evo-2K 街头 3v3 截图标定工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("save-template", help="从真实无裁剪截图中裁出参照模板")
    p1.add_argument("screen_name", help="screens_street.json 中的画面键名")
    p1.add_argument("image", type=Path, help="无裁剪截图路径")

    p2 = sub.add_parser("preview-box", help="把 Box Score 行列 ROI 画在截图上核对坐标")
    p2.add_argument("image", type=Path, help="街头技术统计页无裁剪截图路径")
    p2.add_argument("-o", "--out", type=Path, default=Path("captures/box_preview.png"), help="预览图输出路径")

    args = parser.parse_args()
    if args.cmd == "save-template":
        cmd_save_template(args.screen_name, args.image)
    elif args.cmd == "preview-box":
        cmd_preview_box(args.image, args.out)


if __name__ == "__main__":
    main()
