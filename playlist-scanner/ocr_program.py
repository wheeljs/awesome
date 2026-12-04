#!/usr/bin/env python3
"""playlist-scanner — 从德云社节目单图片里提取高峰/栾云平的节目，汇总为一个 Excel

用法:
    python ocr_program.py --input 图片目录
    python ocr_program.py --input a.jpg b.jpg

输出:
    output/节目单_YYYYmmdd_HHMMSS.xlsx，生成后自动打开
"""

import argparse
import os
import re
import subprocess
import sys
from collections import namedtuple
from datetime import datetime
from pathlib import Path

from PIL import Image

TARGETS = {"高峰", "栾云平"}          # 精确匹配，「高筱贝」「高玉凯」自然落不进来
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

# 日期行形如「2026年11月10日（星期二）晚场」；页顶的「11月9日-11月15日」没有星期和场次，据此排除
DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
ANCHOR_RE = re.compile(r"星期|午场|晚场")
SESSION_RE = re.compile(r"午场|下午场")
VENUE_RE = re.compile(r"德云社剧场|德云社|剧场|戏院|会馆|书场")
VENUE_TAIL = re.compile(r"(德云社剧场|德云社|剧场|戏院|会馆|书场)$")

PROGRAM_RE = re.compile(r"[《【\[]([^》】\]]+)[》】\]]")   # 节目名，兼容《》【】[]
SEQ_RE = re.compile(r"^\s*\d{1,2}\s*[.、]")               # 行首序号「6.」
ACTOR_SEP = re.compile(r"[、，,/／]")
SPACE_RE = re.compile(r"\s+")

HEADERS = ["日期", "逗哏", "捧哏", "泥缝", "节目", "备注", "是否已有", "剧场", "", "自动生成的名称"]
WIDTHS = [11, 9, 9, 10, 16, 6, 9, 9, 8, 24]

Line = namedtuple("Line", "text x1 y1 x2 y2")


# --------------------------------------------------------------------------- #
# 识别
# --------------------------------------------------------------------------- #


def read_boxes(ocr, image_path):
    """识别一张图，返回 Line 列表。"""
    res = ocr.predict(str(image_path))[0]
    # OCRResult 是 dict 子类；个别版本要经 .json 取，且外层可能多包一层 "res"
    data = res if isinstance(res, dict) else res.json
    data = data.get("res", data)
    return [
        Line(str(text), *(float(v) for v in rect))
        for text, rect in zip(data["rec_texts"], data["rec_boxes"])
    ]


# --------------------------------------------------------------------------- #
# 版面：切栏 -> 聚行 -> 切场次块
# --------------------------------------------------------------------------- #


def split_columns(boxes, width):
    """在两栏文字框中心 x 的最大断裂处切分；断口不够宽就当作单栏。"""
    centers = sorted((b.x1 + b.x2) / 2 for b in boxes)
    gaps = [(centers[i + 1] - centers[i], i) for i in range(len(centers) - 1)]
    gap, index = max(gaps, default=(0, 0))
    if gap < width * 0.1:
        return [boxes]
    cut = (centers[index] + centers[index + 1]) / 2
    left = [b for b in boxes if (b.x1 + b.x2) / 2 < cut]
    right = [b for b in boxes if (b.x1 + b.x2) / 2 >= cut]
    return [column for column in (left, right) if column]


def group_rows(boxes):
    """按 y 中心把框聚成行，容差取框高中位数的一半，适配不同分辨率。"""
    heights = sorted(b.y2 - b.y1 for b in boxes)
    tolerance = heights[len(heights) // 2] * 0.6
    rows = []
    for b in sorted(boxes, key=lambda b: (b.y1 + b.y2) / 2):
        center = (b.y1 + b.y2) / 2
        if rows and abs(center - rows[-1][0]) <= tolerance:
            rows[-1][1].append(b)
        else:
            rows.append([center, [b]])
    return [sorted(row, key=lambda b: b.x1) for _, row in rows]


def venue_name(text):
    """「三里屯德云社剧场」-> 「三里屯」"""
    match = VENUE_RE.search(text)
    return VENUE_TAIL.sub("", text[: match.end()]) if match else ""


def collect_blocks(rows):
    """日期行开启一个场次块；场地行可能在上方也可能在下方，两种版式都接住。"""
    blocks = []
    pending_venue = ""
    for row in rows:
        text = SPACE_RE.sub("", "".join(b.text for b in row))
        match = DATE_RE.search(text)
        if match and ANCHOR_RE.search(text):
            blocks.append({
                "date": f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}",
                "session": "午" if SESSION_RE.search(text) else "",
                "venue": venue_name(text) or pending_venue,
                "rows": [],
            })
            pending_venue = ""
        elif VENUE_RE.search(text):
            if blocks and not blocks[-1]["venue"]:
                blocks[-1]["venue"] = venue_name(text)      # 场地写在日期下方
            else:
                pending_venue = venue_name(text)            # 场地写在日期上方，先存着
        elif blocks:
            blocks[-1]["rows"].append(text)
    return blocks


def parse_program(text):
    """「6. 高峰、栾云平【白吃猴】」-> (['高峰', '栾云平'], '白吃猴')；不是节目行返回 None。"""
    text = SPACE_RE.sub("", text)          # OCR 常在「高 峰」中间插空格
    match = PROGRAM_RE.search(text)
    if not match:
        return None
    actors = [a for a in ACTOR_SEP.split(SEQ_RE.sub("", text[: match.start()])) if a]
    return (actors, match.group(1).strip()) if actors else None


def scan(ocr, image_path):
    """识别一张图，返回 (记录列表, 文本框数, 场次数)。"""
    boxes = read_boxes(ocr, image_path)
    if not boxes:
        return [], 0, 0

    width = Image.open(image_path).width
    records = []
    block_count = 0
    for column in split_columns(boxes, width):
        for block in collect_blocks(group_rows(column)):
            block_count += 1
            for text in block["rows"]:
                parsed = parse_program(text)
                if not parsed:
                    continue
                actors, program = parsed
                if not TARGETS.intersection(actors):
                    continue
                records.append([
                    block["date"],
                    actors[0],
                    actors[1] if len(actors) > 1 else "",
                    "".join(actors[2:]),
                    program,
                    block["session"],
                    "",
                    block["venue"],
                    "",
                    "",
                ])
    return records, len(boxes), block_count


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #


def write_excel(records, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "节目单"
    ws.append(HEADERS)
    for record in records:
        ws.append(record)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for i, width in enumerate(WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    wb.save(path)


def open_result(path):
    """打开文件所在目录并选中它。"""
    if "WSL_DISTRO_NAME" in os.environ:
        win_path = subprocess.run(
            ["wslpath", "-w", str(path)], capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["explorer.exe", f"/select,{win_path}"], check=False)
    elif sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.run(["xdg-open", str(path.parent)], check=False)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def main():
    parser = argparse.ArgumentParser(description="提取节目单里含高峰/栾云平的节目")
    parser.add_argument("--input", nargs="+", required=True, help="图片文件或目录，可给多个")
    args = parser.parse_args()

    images = []
    for item in args.input:
        path = Path(item)
        found = path.rglob("*") if path.is_dir() else [path]
        images += sorted(p for p in found if p.suffix.lower() in IMAGE_SUFFIXES)
    if not images:
        sys.exit(f"没有找到图片：{args.input}")
    print(f"共 {len(images)} 张图片")

    from paddleocr import PaddleOCR

    ocr = PaddleOCR(
        device="gpu",
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        text_det_limit_type="max",
        text_det_limit_side_len=2560,     # 默认 960 会把长图压小、整行黏连
    )

    records = []
    for image in images:
        hits, box_count, block_count = scan(ocr, image)
        print(f"  {image.name}: {box_count} 个文本框, {block_count} 场, 命中 {len(hits)} 条")
        records += hits

    if not records:
        sys.exit("没有匹配到含高峰或栾云平的节目，未生成 Excel")

    records.sort(key=lambda record: (record[0], record[5] != "午"))   # 日期升序，午场在前

    out_dir = Path(__file__).parent / "output"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"节目单_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    write_excel(records, out_path)

    print(f"已生成 {out_path}（{len(records)} 条）")
    open_result(out_path)


if __name__ == "__main__":
    main()
