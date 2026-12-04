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
from datetime import datetime
from pathlib import Path

TARGETS = {"高峰", "栾云平"}          # 精确匹配，「高筱贝」「高玉凯」自然落不进来
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

# 这些版面块里没有正文，跳过
SKIP_LABELS = {"header", "footer", "number", "header_image", "footer_image", "image", "seal", "chart"}

# 日期行形如「2026年11月10日（星期二）晚场」；页顶的「11月9日-11月15日」没有星期和场次，据此排除
DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
WEEK_RE = re.compile(r"[（(]\s*星期\s*[一二三四五六日天]\s*[)）]")
ANCHOR_RE = re.compile(r"星期|午场|晚场")
SESSION_RE = re.compile(r"午场|下午场")                        # 判断是否午场
SESSION_WORD_RE = re.compile(r"下午场|晚上场|午场|晚场")         # 剥离场次字样
VENUE_RE = re.compile(r"德云社剧场|德云社|剧场|戏院|会馆|书场")
VENUE_TAIL = re.compile(r"(剧场|戏院|会馆|书场)$")

PROGRAM_RE = re.compile(r"[《【\[]([^》】\]]+)[》】\]]")   # 节目名，兼容《》【】[]
SEQ_RE = re.compile(r"^\s*\d{1,2}\s*[.、]")               # 行首序号「6.」
SPLIT_SEQ = re.compile(r"(?=\d{1,2}\s*[.、])")            # 整块被缩成一行时按序号补切
ACTOR_SEP = re.compile(r"[、，,/／]")
SPACE_RE = re.compile(r"\s+")

HEADERS = ["日期", "逗哏", "捧哏", "泥缝", "节目", "备注", "是否已有", "剧场", "", "自动生成的名称"]
WIDTHS = [11, 9, 9, 10, 16, 6, 9, 9, 8, 24]


# --------------------------------------------------------------------------- #
# 识别
# --------------------------------------------------------------------------- #


def read_lines(pipeline, image_path):
    """识别一张图，返回按阅读顺序排好的文本行。"""
    output = pipeline.predict(str(image_path))
    if not output:
        raise RuntimeError(f"没有解析出内容：{image_path}")

    lines = []
    for block in output[0].json["res"]["parsing_res_list"]:
        if block["block_label"] in SKIP_LABELS:
            continue
        for raw in block["block_content"].splitlines():
            # VLM 偶尔把整段压成一行，这里按行首序号再切一次
            lines += [part.strip() for part in SPLIT_SEQ.split(raw) if part.strip()]
    return [SPACE_RE.sub("", line) for line in lines]     # OCR 常在「高 峰」中间插空格


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #


def venue_name(text):
    """从一行里抠出场地名：「三里屯德云社剧场」-> 「三里屯」。日期和场次可能混在同一行里，先剥掉。"""
    for pattern in (DATE_RE, WEEK_RE, SESSION_WORD_RE):
        text = pattern.sub("", text)
    match = VENUE_RE.search(text)
    if not match:
        return ""
    return VENUE_TAIL.sub("", text[: match.end()].replace("德云社", ""))


def collect_blocks(lines):
    """日期行开启一个场次块；场地行可能在上方也可能在下方，两种版式都接住。"""
    blocks = []
    pending_venue = ""
    for text in lines:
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
    match = PROGRAM_RE.search(text)
    if not match:
        return None
    actors = [a for a in ACTOR_SEP.split(SEQ_RE.sub("", text[: match.start()])) if a]
    return (actors, match.group(1).strip()) if actors else None


def scan(pipeline, image_path):
    """识别一张图，返回 (记录列表, 行数, 场次数)。"""
    lines = read_lines(pipeline, image_path)
    blocks = collect_blocks(lines)
    records = []
    for block in blocks:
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
    return records, len(lines), len(blocks)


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

    from paddleocr import PaddleOCRVL

    pipeline = PaddleOCRVL(pipeline_version="v1.6", device="gpu:0")

    records = []
    for image in images:
        hits, line_count, block_count = scan(pipeline, image)
        print(f"  {image.name}: {line_count} 行, {block_count} 场, 命中 {len(hits)} 条")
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
